"""
Phase 1: Pre-Flight `.csproj` Validator & Transitive ProjectReference Sync
=========================================================================
Enforces hard constraints:
- Never executes `dotnet restore` (strictly offline `--no-restore`).
- Never modifies production source `.csproj` or `.cs` files.
- Updates ONLY missing `<ProjectReference>` entries in the target unit test `.csproj`.
- Verifies locked test stack packages exist in `project.assets.json` / local offline cache.
- Executes baseline `dotnet build "<TestCsprojPath>" --no-restore` and halts on failure.
"""

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple
from xml.etree import ElementTree as ET

from testgen.dotnet import get_dotnet_cmd, run_subprocess_safe, write_text_resilient
from testgen.logger import get_logger
from testgen.model_client import parse_float_env

# Optional strict baseline package pin set (use --flex-packages for any .NET 10 repo)
LOCKED_TEST_PACKAGES: Dict[str, str] = {
    "xunit": "2.9.2",
    "xunit.runner.visualstudio": "2.8.2",
    "xunit.analyzers": "1.17.0",
    "Moq": "4.20.72",
    "coverlet.collector": "6.0.0",
    "coverlet.msbuild": "6.0.4",
    "Microsoft.EntityFrameworkCore.InMemory": "10.0.9",
    "Microsoft.Extensions.Configuration.Json": "10.0.9",
}

EXCLUDED_SCAN_DIRS = {
    "bin", "obj", ".git", ".vs", "node_modules", ".venv", "TestResults",
    "nuke", "samples", "sample", "templates", "template", "benchmarks", "benchmark", "demos", "demo", "docs",
}

TEST_PROJECT_SUFFIXES = (".unittests.csproj", ".tests.csproj", ".unittest.csproj", ".test.csproj")


class PreflightError(RuntimeError):
    """Raised when Phase 1 offline pre-flight validation fails and execution must halt."""


@dataclass
class PreflightResult:
    test_csproj: Path
    solution_root: Path
    target_csprojs: List[Path] = field(default_factory=list)
    added_references: List[str] = field(default_factory=list)
    verified_packages: Dict[str, str] = field(default_factory=dict)
    baseline_build_ok: bool = False
    baseline_build_output: str = ""


def _read_csproj_project_references(csproj_path: Path) -> List[Path]:
    """Parses `<ProjectReference Include="...">` paths relative to `csproj_path` (supports external paths)."""
    refs: List[Path] = []
    try:
        raw = csproj_path.read_text(encoding="utf-8-sig", errors="ignore")
    except OSError:
        return refs

    for match in re.finditer(r'<ProjectReference\s+[^>]*Include="([^"]+)"', raw, re.IGNORECASE):
        rel = match.group(1).strip().replace("\\", os.sep).replace("/", os.sep)
        resolved = (csproj_path.parent / rel).resolve()
        if resolved.is_file() and resolved not in refs:
            refs.append(resolved)
    return refs


def _read_csproj_package_references(csproj_path: Path) -> Dict[str, str]:
    """Reads `<PackageReference Include="..." Version="..." />` entries (lowercased keys)."""
    pkgs: Dict[str, str] = {}
    try:
        raw = csproj_path.read_text(encoding="utf-8-sig", errors="ignore")
        root = ET.fromstring(raw.lstrip("\ufeff"))
    except Exception:
        return pkgs

    for elem in root.iter():
        if elem.tag.split("}")[-1].lower() != "packagereference":
            continue
        inc = (elem.attrib.get("Include") or elem.attrib.get("Update") or "").strip()
        if not inc:
            continue
        ver = (elem.attrib.get("Version") or "").strip()
        if not ver:
            for child in elem:
                if child.tag.split("}")[-1].lower() == "version" and child.text:
                    ver = child.text.strip()
                    break
        pkgs[inc.lower()] = ver
    return pkgs


def _is_test_csproj(csproj_path: Path) -> bool:
    name_l = csproj_path.name.lower()
    if any(name_l.endswith(suf) for suf in TEST_PROJECT_SUFFIXES):
        return True
    try:
        text = csproj_path.read_text(encoding="utf-8-sig", errors="ignore").lower()
        return "<istestproject>true</istestproject>" in text
    except OSError:
        return False


def _discover_csprojs(root_dir: Path) -> List[Path]:
    found: List[Path] = []
    if not root_dir.exists():
        return found
    for dirpath, dirnames, filenames in os.walk(root_dir):
        dirnames[:] = [d for d in sorted(dirnames) if d not in EXCLUDED_SCAN_DIRS]
        for fname in sorted(filenames):
            if fname.lower().endswith(".csproj"):
                found.append((Path(dirpath) / fname).resolve())
    return found


def discover_test_csproj(solution_or_root: Path, test_csproj_hint: Optional[Path] = None) -> Path:
    """Locates the target unit test `.csproj`."""
    if test_csproj_hint is not None:
        hint = Path(test_csproj_hint).resolve()
        if not hint.is_file():
            raise PreflightError(f"Specified unit test project does not exist: {hint}")
        return hint

    root = Path(solution_or_root).resolve()
    if root.is_file() and root.name.lower().endswith(".csproj") and _is_test_csproj(root):
        return root

    scan_dir = root.parent if root.is_file() else root
    candidates = [p for p in _discover_csprojs(scan_dir) if _is_test_csproj(p)]
    if not candidates:
        raise PreflightError(f"No unit test `.csproj` found under '{scan_dir}'. Pass --test-csproj explicitly.")
    # Prefer UnitTests projects matching solution naming
    candidates.sort(key=lambda p: (0 if "unittests" in p.name.lower() else 1, len(str(p))))
    return candidates[0]


def collect_transitive_project_references(seed_csprojs: List[Path]) -> List[Path]:
    """
    Follows all transitive `<ProjectReference>` links across both sibling folders
    and external relative library paths (e.g., `..\\..\\..\\..\\Library\\...`).
    """
    visited: Set[Path] = set()
    ordered: List[Path] = []
    queue: List[Path] = [Path(p).resolve() for p in seed_csprojs if Path(p).is_file()]

    while queue:
        cur = queue.pop(0)
        if cur in visited or not cur.is_file():
            continue
        visited.add(cur)
        ordered.append(cur)
        for dep in _read_csproj_project_references(cur):
            if dep not in visited:
                queue.append(dep)
    return ordered


def sync_project_references(test_csproj: Path, target_csprojs: List[Path]) -> List[str]:
    """
    Adds any missing `<ProjectReference>` entries to `test_csproj` using exact relative paths.
    NEVER modifies any production source `.csproj`.
    """
    logger = get_logger()
    test_csproj = Path(test_csproj).resolve()
    existing_resolved = {p.resolve() for p in _read_csproj_project_references(test_csproj)}

    all_needed = collect_transitive_project_references(target_csprojs + list(existing_resolved))
    missing: List[Path] = [
        p for p in all_needed
        if p.resolve() != test_csproj and p.resolve() not in existing_resolved and not _is_test_csproj(p)
    ]
    if not missing:
        return []

    raw_bytes = test_csproj.read_bytes()
    has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    encoding = "utf-8-sig" if has_bom else "utf-8"
    text = raw_bytes.decode(encoding, errors="ignore")

    if "</Project>" not in text:
        raise PreflightError(f"Malformed `.csproj` (missing `</Project>`): {test_csproj}")

    added_rel_paths: List[str] = []
    ref_lines: List[str] = []
    for proj in missing:
        rel = os.path.relpath(str(proj), start=str(test_csproj.parent)).replace("/", "\\")
        # Double-check exact path-boundary presence (avoids `Order.csproj` matching `MyOrder.csproj`)
        if rel.lower() in text.lower() or re.search(rf'["\\/]{re.escape(proj.name)}"', text, re.IGNORECASE):
            continue
        ref_lines.append(f'    <ProjectReference Include="{rel}" />')
        added_rel_paths.append(rel)

    if not ref_lines:
        return []

    item_group = "\n  <ItemGroup>\n" + "\n".join(ref_lines) + "\n  </ItemGroup>\n"
    new_text = text.replace("</Project>", f"{item_group}</Project>", 1)
    write_text_resilient(test_csproj, new_text, encoding=encoding)
    for rel in added_rel_paths:
        logger.info(f"[PREFLIGHT] Added missing <ProjectReference Include=\"{rel}\" /> to {test_csproj.name}")
    return added_rel_paths


def _get_nuget_package_folders(assets_data: Optional[dict]) -> List[Path]:
    folders: List[Path] = []
    if assets_data and isinstance(assets_data.get("packageFolders"), dict):
        for pf in assets_data["packageFolders"].keys():
            p = Path(pf)
            if p.is_dir() and p not in folders:
                folders.append(p)
    env_pkgs = (os.environ.get("NUGET_PACKAGES") or "").strip()
    if env_pkgs:
        p = Path(env_pkgs)
        if p.is_dir() and p not in folders:
            folders.append(p)
    default_pkgs = Path.home() / ".nuget" / "packages"
    if default_pkgs.is_dir() and default_pkgs not in folders:
        folders.append(default_pkgs)
    return folders


def _parse_assets_libraries(assets_path: Path) -> Tuple[Optional[dict], Dict[str, Set[str]]]:
    """Returns `(assets_json, {package_name_lower: {resolved_versions}})`."""
    if not assets_path.is_file():
        return None, {}
    try:
        data = json.loads(assets_path.read_text(encoding="utf-8-sig", errors="ignore"))
    except Exception:
        return None, {}

    libs: Dict[str, Set[str]] = {}
    for key in (data.get("libraries") or {}).keys():
        if "/" in key:
            name, ver = key.split("/", 1)
            libs.setdefault(name.strip().lower(), set()).add(ver.strip())
    return data, libs


def verify_locked_packages_offline(
    test_csproj: Path,
    locked_packages: Optional[Dict[str, str]] = None,
    strict_locked: bool = True,
) -> Dict[str, str]:
    """
    Strictly verifies offline packages exist in `project.assets.json` AND in the
    local offline NuGet cache without running `dotnet restore`.
    - When `strict_locked=True` (default), enforces exact versions in `LOCKED_TEST_PACKAGES`.
    - When `strict_locked=False` (`--flex-packages`), allows any version resolved in `project.assets.json`
      and present in the local cache for arbitrary `.NET 10` repos (still halting if missing).
    """
    required = locked_packages if locked_packages is not None else LOCKED_TEST_PACKAGES
    csproj_pkgs = _read_csproj_package_references(test_csproj)
    assets_path = test_csproj.parent / "obj" / "project.assets.json"
    assets_data, assets_libs = _parse_assets_libraries(assets_path)
    cache_folders = _get_nuget_package_folders(assets_data)

    missing_issues: List[str] = []
    verified: Dict[str, str] = {}

    if not assets_path.is_file():
        missing_issues.append(
            f"`{assets_path}` is missing (offline build requires pre-restored `obj/project.assets.json`; `dotnet restore` is disabled)."
        )

    check_items = required.items() if strict_locked else [
        (k, "") for k in ("xunit", "xunit.runner.visualstudio", "Moq")
    ]
    if not strict_locked:
        # Accept either coverlet.collector OR coverlet.msbuild (direct ref OR inherited via Directory.Build.props / assets)
        has_collector_ref = "coverlet.collector" in csproj_pkgs or "coverlet.collector" in assets_libs
        has_msbuild_ref = "coverlet.msbuild" in csproj_pkgs or "coverlet.msbuild" in assets_libs
        if has_collector_ref:
            check_items.append(("coverlet.collector", ""))
        elif has_msbuild_ref:
            check_items.append(("coverlet.msbuild", ""))
        else:
            missing_issues.append(
                f"No coverage collector referenced in `{test_csproj.name}` (need `coverlet.collector` or `coverlet.msbuild`)."
            )

    for pkg_name, req_ver in check_items:
        pkg_l = pkg_name.lower()
        ref_ver = csproj_pkgs.get(pkg_l)
        resolved_versions = assets_libs.get(pkg_l, set())
        # In flex mode, allow packages inherited via Directory.Build.props / Central Package Management when resolved in assets
        if ref_ver is None:
            if not strict_locked and resolved_versions:
                ref_ver = next(iter(sorted(resolved_versions, reverse=True)))
            else:
                missing_issues.append(
                    f"Package `{pkg_name}`" + (f" ({req_ver})" if req_ver else "") + f" is not referenced in `{test_csproj.name}`."
                )
                continue

        if assets_data is not None and not resolved_versions:
            missing_issues.append(
                f"Package `{pkg_name}` is missing from `{assets_path.name}`."
            )
            continue

        effective_ver = (
            req_ver
            if (strict_locked and req_ver in resolved_versions)
            else (next(iter(sorted(resolved_versions, reverse=True)), ref_ver))
        )
        if strict_locked and assets_data is not None and req_ver and req_ver not in resolved_versions:
            missing_issues.append(
                f"Package `{pkg_name}` version mismatch: expected locked `{req_ver}`, found `{sorted(resolved_versions)}` in `{assets_path.name}`."
            )
            continue

        found_on_disk = any((folder / pkg_l / effective_ver).is_dir() for folder in cache_folders)
        if not found_on_disk:
            missing_issues.append(
                f"Package `{pkg_name}` `{effective_ver}` not found in local NuGet cache ({[str(f) for f in cache_folders]})."
            )
            continue

        verified[pkg_name] = effective_ver

    if missing_issues:
        details = "\n".join(f"  - {issue}" for issue in missing_issues)
        raise PreflightError(
            "Pre-flight offline package verification FAILED (halting; `dotnet restore` is forbidden):\n"
            f"{details}"
        )

    return verified


def run_baseline_build_no_restore(test_csproj: Path) -> str:
    """Executes `dotnet build "<TestCsprojPath>" --no-restore` and halts on any failure."""
    logger = get_logger()
    dotnet_cmd = get_dotnet_cmd()
    timeout_sec = parse_float_env(["DOTNET_BUILD_TIMEOUT", "DOTNET_COMMAND_TIMEOUT"], 600.0)
    cmd = [dotnet_cmd, "build", str(test_csproj), "--no-restore"]
    logger.info(f"[PREFLIGHT] Baseline build: {' '.join(cmd)}")

    try:
        proc = run_subprocess_safe(cmd, timeout=timeout_sec)
    except Exception as exc:
        raise PreflightError(f"Baseline `dotnet build --no-restore` failed to complete: {exc}") from exc

    combined = f"{proc.stdout}\n{proc.stderr}".strip()
    if proc.returncode != 0:
        err_lines = [
            ln.strip() for ln in combined.splitlines()
            if any(k in ln for k in (": error ", "Build FAILED", "error MSB", "error CS", "error NU"))
        ]
        summary = "\n".join(err_lines[:20]) if err_lines else combined[-1500:]
        hint = ""
        if "AutoGenerated" in summary and "AutoGenTests.cs" in summary:
            ag_dir = test_csproj.parent / "AutoGenerated"
            hint = (
                f"\n\n[HINT] Errors are inside previously scaffolded files in `{ag_dir}`.\n"
                f"Delete stale generated files and re-run:\n"
                f'  rmdir /s /q "{ag_dir}"'
            )
        raise PreflightError(
            f"Baseline `dotnet build --no-restore` FAILED (exit={proc.returncode}). Halting execution.\n{summary}{hint}"
        )
    logger.info("[PREFLIGHT] Baseline `dotnet build --no-restore` succeeded.")
    return combined


def run_preflight(
    solution_or_root: Path,
    test_csproj_hint: Optional[Path] = None,
    locked_packages: Optional[Dict[str, str]] = None,
    strict_locked: bool = True,
    sync_refs: bool = False,
    skip_build: bool = False,
) -> PreflightResult:
    """
    Runs all Phase 1 pre-flight steps:
    1.1 Discover unit test `.csproj` (and optionally sync transitive `<ProjectReference>` entries when `sync_refs=True`).
    1.2 Strictly verify offline NuGet packages in `project.assets.json` & local cache.
    1.3 Execute baseline `dotnet build "<TestCsprojPath>" --no-restore`.
    """
    logger = get_logger()
    root = Path(solution_or_root).resolve()
    test_csproj = discover_test_csproj(root, test_csproj_hint=test_csproj_hint)
    solution_root = root.parent if root.is_file() else root

    # Seed from existing `<ProjectReference>` entries in the test project + any BL/Api source projects
    # (never blindly pull in build tooling like `nuke/`, `samples/`, or `templates/`).
    direct_refs = _read_csproj_project_references(test_csproj)
    if direct_refs:
        target_csprojs = collect_transitive_project_references(direct_refs)
    else:
        all_source_csprojs = [p for p in _discover_csprojs(solution_root) if not _is_test_csproj(p)]
        target_csprojs = collect_transitive_project_references(all_source_csprojs)

    logger.info(
        f"[PREFLIGHT] Test project: {test_csproj} | Discovered {len(target_csprojs)} transitive source project(s)"
    )

    added_refs: List[str] = []
    if sync_refs:
        added_refs = sync_project_references(test_csproj, target_csprojs)
    else:
        missing_count = len([
            p for p in target_csprojs
            if p.resolve() != test_csproj.resolve()
            and p.resolve() not in {d.resolve() for d in direct_refs}
            and not _is_test_csproj(p)
        ])
        if missing_count:
            logger.info(
                f"[PREFLIGHT] Keeping existing `<ProjectReference>` entries untouched "
                f"({missing_count} transitive ref(s) resolved via MSBuild; pass --sync-refs to add explicitly)."
            )

    verified_pkgs = verify_locked_packages_offline(
        test_csproj,
        locked_packages=locked_packages,
        strict_locked=strict_locked,
    )

    build_out = ""
    build_ok = True
    if not skip_build:
        build_out = run_baseline_build_no_restore(test_csproj)

    return PreflightResult(
        test_csproj=test_csproj,
        solution_root=solution_root,
        target_csprojs=target_csprojs,
        added_references=added_refs,
        verified_packages=verified_pkgs,
        baseline_build_ok=build_ok,
        baseline_build_output=build_out,
    )
