"""
xUnit Test Project Scaffolder (.NET 8 and .NET 10+ Only)
========================================================
Creates isolated xUnit test projects matching the target project's TFM
(strictly .NET 8 or .NET 10+), wiring NuGet packages, project references,
InternalsVisibleTo, and analyzer isolation.
"""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Set

from testgen.dotnet import (
    ensure_test_nuget_config,
    get_base_tfm,
    get_dotnet_cmd,
    get_nuget_package_version_override,
    get_nuget_source_cli_args,
    get_nuget_source_url,
    get_supported_installed_sdks,
    is_supported_tfm,
    parse_tfm_major,
    run_subprocess_safe,
    select_supported_tfm,
    write_text_resilient,
)
from testgen.logger import get_logger
from testgen.model_client import parse_float_env
from testgen.scanner import find_csproj_files

TFM_RE = re.compile(r"<TargetFramework>\s*([^<\s]+)\s*</TargetFramework>", re.IGNORECASE)
TFMS_RE = re.compile(r"<TargetFrameworks>\s*([^<\s]+)\s*</TargetFrameworks>", re.IGNORECASE)


def run(cmd: List[str], cwd: Optional[Path] = None, timeout: Optional[float] = None) -> subprocess.CompletedProcess:
    logger = get_logger()
    cmd = list(cmd)
    if cmd and cmd[0] == "dotnet":
        cmd[0] = get_dotnet_cmd()
    effective_timeout = timeout if timeout is not None else parse_float_env(["DOTNET_COMMAND_TIMEOUT"], 300.0)
    logger.info(f"$ {' '.join(cmd)}")
    try:
        result = run_subprocess_safe(
            cmd,
            cwd=cwd,
            timeout=effective_timeout,
        )
    except subprocess.TimeoutExpired as exc:
        partial_out = (str(exc.stderr or "") + "\n" + str(exc.stdout or "")).strip()
        if partial_out:
            logger.error(partial_out[:1500])
        raise RuntimeError(
            f"Command timed out after {effective_timeout:.0f}s: {' '.join(cmd)}"
        ) from exc
    if result.stdout.strip():
        logger.info(result.stdout.strip())
    if result.returncode != 0:
        err_out = (result.stderr.strip() + "\n" + result.stdout.strip()).strip()
        logger.error(err_out)
        err_lines = [
            line.strip() for line in err_out.splitlines()
            if any(k in line for k in [": error ", "Error(s)", "Build FAILED", "error MSB", "error CS", "error CA", "Nearest version:"])
        ]
        summary = "\n".join(err_lines[:15]) if err_lines else err_out[:500]
        raise RuntimeError(f"Command failed with exit code {result.returncode}: {' '.join(cmd)}\n{summary}")
    return result


def _resolve_msbuild_property(prop_name: str, start_file: Path, depth: int = 0) -> str:
    """
    Recursively resolves an MSBuild property $(PropertyName) by checking
    <Import Project="..." /> and ancestor Directory.Build.props / common.props / Directory.Build.targets.
    """
    if depth > 5:
        return ""
    cand_files: List[Path] = []

    try:
        text = start_file.read_text(encoding="utf-8-sig", errors="ignore")
        for imp in re.findall(r"<Import\s+Project=[\"\x27]([^\"\x27]+)[\"\x27]", text, re.IGNORECASE):
            imp_path = (start_file.parent / imp).resolve()
            if imp_path.is_file() and imp_path not in cand_files:
                cand_files.append(imp_path)
    except Exception:
        pass

    cur = start_file.parent
    while cur != cur.parent:
        for name in ["Directory.Build.props", "common.props", "Directory.Build.targets"]:
            p = cur / name
            if p.is_file() and p not in cand_files:
                cand_files.append(p)
        cur = cur.parent

    pattern = rf"<{re.escape(prop_name)}(?:\s+[^>]*)?>([^<]+)</{re.escape(prop_name)}>"
    for f in cand_files:
        try:
            content = f.read_text(encoding="utf-8-sig", errors="ignore")
            m = re.search(pattern, content, re.IGNORECASE)
            if m:
                val = m.group(1).strip()
                if "$(" in val:
                    sub_m = re.search(r"\$\(([^)]+)\)", val)
                    if sub_m:
                        sub_val = _resolve_msbuild_property(sub_m.group(1), f, depth + 1)
                        if sub_val:
                            return sub_val
                return val
        except Exception:
            pass
    return ""


def detect_target_framework(csproj_path: Path) -> str:
    """
    Detects target framework, handling <TargetFramework>, <TargetFrameworks>,
    MSBuild property variables, and Directory.Build.props.
    Strictly enforces .NET 8 (net8.0) and .NET 10+ (net10.0+) compatibility.
    """
    text = csproj_path.read_text(encoding="utf-8-sig", errors="ignore")
    raw_candidates: List[str] = []

    def _collect_from_text(xml_text: str, origin_file: Path) -> None:
        for regex in (TFM_RE, TFMS_RE):
            m = regex.search(xml_text)
            if m:
                val = m.group(1).strip()
                if "$(" in val:
                    sub = re.search(r"\$\(([^)]+)\)", val)
                    if sub:
                        resolved = _resolve_msbuild_property(sub.group(1), origin_file)
                        if resolved:
                            raw_candidates.append(resolved)
                else:
                    raw_candidates.append(val)

    _collect_from_text(text, csproj_path)

    cur = csproj_path.parent
    while cur != cur.parent:
        props = cur / "Directory.Build.props"
        if props.is_file():
            try:
                p_text = props.read_text(encoding="utf-8-sig", errors="ignore")
                _collect_from_text(p_text, props)
            except Exception:
                pass
        cur = cur.parent

    all_tokens: List[str] = []
    for cand in raw_candidates:
        for tok in cand.split(";"):
            cleaned = tok.strip()
            if cleaned and not cleaned.startswith("$"):
                all_tokens.append(cleaned)

    if all_tokens:
        selected = select_supported_tfm(all_tokens)
        if selected:
            return selected
        raise ValueError(
            f"Unsupported TargetFramework(s) {all_tokens} in '{csproj_path.name}'. "
            "Only .NET 8 (net8.0) and .NET 10+ (net10.0+) are supported."
        )

    # No explicit TFM element found anywhere -> pick default matching installed supported SDK
    sdks = get_supported_installed_sdks()
    if any(maj >= 10 for maj, _, _ in sdks):
        max_maj = max(maj for maj, _, _ in sdks if maj >= 10)
        return f"net{max_maj}.0"
    return "net8.0"


def set_target_framework(csproj_path: Path, tfm: str) -> None:
    if not is_supported_tfm(tfm):
        raise ValueError(
            f"Unsupported TargetFramework '{tfm}'. Only .NET 8 (net8.0) and .NET 10+ (net10.0+) are supported."
        )

    raw_bytes = csproj_path.read_bytes()
    has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    encoding = "utf-8-sig" if has_bom else "utf-8"

    text = raw_bytes.decode(encoding, errors="ignore")
    if TFM_RE.search(text):
        new_text = TFM_RE.sub(f"<TargetFramework>{tfm}</TargetFramework>", text, count=1)
    elif TFMS_RE.search(text):
        new_text = TFMS_RE.sub(f"<TargetFramework>{tfm}</TargetFramework>", text, count=1)
    else:
        new_text = text
    write_text_resilient(csproj_path, new_text, encoding=encoding)


def ensure_internals_visible_to(main_csproj: Path, test_project_name: str) -> None:
    """Grants the test project access to internal classes and methods."""
    logger = get_logger()
    raw_bytes = main_csproj.read_bytes()
    has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    encoding = "utf-8-sig" if has_bom else "utf-8"

    text = raw_bytes.decode(encoding, errors="ignore")
    if f'InternalsVisibleTo Include="{test_project_name}"' in text or 'InternalsVisibleTo Include="$(AssemblyName).Tests"' in text:
        return

    internals_xml = (
        f"\n  <ItemGroup>\n"
        f"    <InternalsVisibleTo Include=\"{test_project_name}\" />\n"
        f"  </ItemGroup>\n"
    )
    if "</Project>" in text:
        new_text = text.replace("</Project>", f"{internals_xml}</Project>")
        write_text_resilient(main_csproj, new_text, encoding=encoding)
        logger.info(f"Granted InternalsVisibleTo to {test_project_name} in {main_csproj.name}")


def ensure_main_project_excludes_tests(main_csproj: Path) -> bool:
    """
    Prevents the main C# project from compiling test files if tests/ is a subfolder.
    Returns True if the project file was modified.
    """
    logger = get_logger()
    raw_bytes = main_csproj.read_bytes()
    has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    encoding = "utf-8-sig" if has_bom else "utf-8"

    text = raw_bytes.decode(encoding, errors="ignore")
    if "tests\\**" in text or "tests/**" in text:
        return False

    exclude_xml = (
        "\n  <PropertyGroup>\n"
        "    <DefaultItemExcludes>$(DefaultItemExcludes);tests\\**</DefaultItemExcludes>\n"
        "  </PropertyGroup>\n"
    )
    if "</Project>" in text:
        new_text = text.replace("</Project>", f"{exclude_xml}</Project>")
        write_text_resilient(main_csproj, new_text, encoding=encoding)
        logger.info(f"Added tests folder exclusion to {main_csproj.name}")
        return True
    return False


_NU1102_NEAREST_RE = re.compile(
    r"error\s+NU1102:\s*Unable\s+to\s+find\s+package\s+([^\s]+)\s+with\s+version\s*\([^)]*\)"
    r"(?:(?!error\s+NU\d+)[\s\S])*?Nearest\s+version:\s*([^\s\]\r\n]+)",
    re.IGNORECASE,
)

# Matches "error NU1102: Unable to find package <name>" (with or without nearest version)
_NU1102_PACKAGE_RE = re.compile(
    r"error\s+NU1102:\s*Unable\s+to\s+find\s+package\s+([^\s]+)",
    re.IGNORECASE,
)

# Matches NU1603 range warnings: "<pkg> (>= x.y.z) but ... was not found"
_NU1603_RANGE_RE = re.compile(
    r"depends\s+on\s+([^\s]+)\s+\((?:>=|>|<|<=)?\s*([^\s,)]+)",
    re.IGNORECASE,
)


def _update_csproj_package_version(test_csproj: Path, package_name: str, version: str) -> bool:
    """Updates `<PackageReference Include="..." Version="..." />` if present, returning True if modified."""
    raw_bytes = test_csproj.read_bytes()
    has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    encoding = "utf-8-sig" if has_bom else "utf-8"
    text = raw_bytes.decode(encoding, errors="ignore")

    pat_attr = re.compile(
        rf'(<PackageReference\s+[^>]*Include="{re.escape(package_name)}"[^>]*\bVersion=")([^"]+)(")',
        re.IGNORECASE,
    )
    new_text, count = pat_attr.subn(rf"\g<1>{version}\g<3>", text)
    if count > 0 and new_text != text:
        write_text_resilient(test_csproj, new_text, encoding=encoding)
        return True
    return False


def _apply_env_package_versions(test_csproj: Path) -> None:
    """Applies optional `.env` package version pins to `test_csproj`."""
    logger = get_logger()
    for pkg in ("xunit", "xunit.runner.visualstudio", "Microsoft.NET.Test.Sdk", "coverlet.collector"):
        ver = get_nuget_package_version_override(pkg)
        if ver and _update_csproj_package_version(test_csproj, pkg, ver):
            logger.info(f"Pinned {pkg} to version {ver} from .env in {test_csproj.name}")


def _sync_template_packages_to_available_versions(test_csproj: Path) -> None:
    """
    Replaces stale SDK template versions (e.g. `xunit 2.5.3` / `Microsoft.NET.Test.Sdk 17.8.0`
    from `dotnet new xunit`) with whichever compatible versions are available on the configured
    Artifactory / NuGet source (`NUGET_USE_AVAILABLE_VERSIONS=true` when custom source is active).
    Any package with an explicit `.env` pin (`NUGET_*_VERSION`) keeps its pinned version.
    """
    logger = get_logger()
    source_args = get_nuget_source_cli_args(search_from=test_csproj.parent)
    if not source_args:
        return

    template_pkgs = ("Microsoft.NET.Test.Sdk", "xunit", "xunit.runner.visualstudio", "coverlet.collector")
    raw_bytes = test_csproj.read_bytes()
    has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    orig_encoding = "utf-8-sig" if has_bom else "utf-8"
    orig_text = raw_bytes.decode(orig_encoding, errors="ignore")

    to_refresh = [
        pkg for pkg in template_pkgs
        if not get_nuget_package_version_override(pkg) and f'include="{pkg.lower()}"' in orig_text.lower()
    ]
    if not to_refresh:
        return

    restore_timeout = parse_float_env(["DOTNET_RESTORE_TIMEOUT", "DOTNET_COMMAND_TIMEOUT"], 600.0)
    # Strip all stale template versions in ONE single write so sibling broken versions
    # cannot block `dotnet add`, and avoid multiple rapid file rewrites on Windows.
    stripped_text = orig_text
    for pkg in to_refresh:
        pat = re.compile(
            rf'^[ \t]*<PackageReference\s+[^>]*Include="{re.escape(pkg)}"[^>]*/>\s*\r?\n?',
            re.IGNORECASE | re.MULTILINE,
        )
        stripped_text = pat.sub("", stripped_text)
    if stripped_text != orig_text:
        write_text_resilient(test_csproj, stripped_text, encoding=orig_encoding)

    for pkg in to_refresh:
        try:
            run(["dotnet", "add", str(test_csproj), "package", pkg] + source_args, timeout=restore_timeout)
        except RuntimeError as e:
            logger.warning(f"Could not resolve latest available `{pkg}` from feed ({e}); restoring original reference.")
            write_text_resilient(test_csproj, orig_text, encoding=orig_encoding)
            return
    logger.info(f"Synced template test packages in {test_csproj.name} to latest available feed versions.")


def repair_nuget_nu1102(test_csproj: Path, error_output: str) -> bool:
    """
    Self-heals NuGet `error NU1102` when a feed/Artifactory lacks an exact pinned version
    (for instance, `dotnet new xunit` defaulting to `xunit 2.5.3` -> `2.8.1` when Artifactory
    only mirrors `xunit 2.9.2`) by aligning the package reference with the feed's nearest version.
    """
    logger = get_logger()
    matches = _NU1102_NEAREST_RE.findall(error_output or "")
    if not matches:
        return False

    modified = False
    aligned_xunit = False
    for missing_pkg, nearest_ver in matches:
        pkg_clean = missing_pkg.strip()
        ver_clean = nearest_ver.strip().rstrip(",;)")
        if not pkg_clean or not ver_clean:
            continue

        if _update_csproj_package_version(test_csproj, pkg_clean, ver_clean):
            logger.warning(f"NuGet NU1102 auto-heal: updated `{pkg_clean}` -> `{ver_clean}` in {test_csproj.name}")
            modified = True
            continue

        pkg_lower = pkg_clean.lower()
        if pkg_lower.startswith("xunit.") and not pkg_lower.startswith("xunit.runner"):
            if _update_csproj_package_version(test_csproj, "xunit", ver_clean):
                logger.warning(
                    f"NuGet NU1102 auto-heal: aligned `xunit` -> `{ver_clean}` "
                    f"(required by missing `{pkg_clean}`)"
                )
                modified = True
                aligned_xunit = True
                continue
            if aligned_xunit:
                continue

        # Direct fallback pin so NuGet can satisfy the transitive dependency from the feed
        raw_bytes = test_csproj.read_bytes()
        has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
        encoding = "utf-8-sig" if has_bom else "utf-8"
        text = raw_bytes.decode(encoding, errors="ignore")
        if f'include="{pkg_lower}"' not in text.lower() and "</Project>" in text:
            pkg_xml = f'\n  <ItemGroup>\n    <PackageReference Include="{pkg_clean}" Version="{ver_clean}" />\n  </ItemGroup>\n'
            write_text_resilient(test_csproj, text.replace("</Project>", f"{pkg_xml}</Project>"), encoding=encoding)
            logger.warning(f"NuGet NU1102 auto-heal: added `{pkg_clean}` version `{ver_clean}` in {test_csproj.name}")
            modified = True

    return modified


def add_package_if_missing(test_csproj: Path, package_name: str, version: Optional[str] = None) -> None:
    logger = get_logger()
    ensure_test_nuget_config(test_csproj.parent)

    text = test_csproj.read_text(encoding="utf-8-sig", errors="ignore")
    if f'include="{package_name.lower()}"' in text.lower():
        logger.info(f"Package {package_name} already referenced in {test_csproj.name}")
        return

    effective_version = version or get_nuget_package_version_override(package_name)
    source_args = get_nuget_source_cli_args(search_from=test_csproj.parent)
    restore_timeout = parse_float_env(["DOTNET_RESTORE_TIMEOUT", "DOTNET_COMMAND_TIMEOUT"], 600.0)
    cmd = ["dotnet", "add", str(test_csproj), "package", package_name]
    if effective_version:
        cmd.extend(["--version", effective_version])
    cmd.extend(source_args)
    try:
        run(cmd, timeout=restore_timeout)
    except RuntimeError as e:
        logger.warning(f"Warning: Failed to add package {package_name}: {e}")
        healed = False
        if "NU1102" in str(e):
            if effective_version:
                # Feed lacked that specific version (e.g. `8.*`): fall back to whichever version is available
                try:
                    run(["dotnet", "add", str(test_csproj), "package", package_name] + source_args, timeout=restore_timeout)
                    healed = True
                except RuntimeError:
                    pass
            if not healed:
                m = _NU1102_NEAREST_RE.search(str(e))
                if m and m.group(1).strip().lower() == package_name.lower():
                    nearest_ver = m.group(2).strip().rstrip(",;)")
                    try:
                        cmd_nearest = ["dotnet", "add", str(test_csproj), "package", package_name, "--version", nearest_ver] + source_args
                        run(cmd_nearest, timeout=restore_timeout)
                        healed = True
                    except RuntimeError:
                        pass
        if healed:
            return
        # Offline/restricted Artifactory fallback: try `--no-restore` if package isn't already listed
        try:
            cmd_offline = ["dotnet", "add", str(test_csproj), "package", package_name]
            if effective_version:
                cmd_offline.extend(["--version", effective_version])
            cmd_offline.append("--no-restore")
            run(cmd_offline, timeout=restore_timeout)
            logger.info(f"Added {package_name} with --no-restore fallback; restore will resolve from local cache/NuGet.config.")
        except RuntimeError:
            pass


def auto_resolve_nuget_restore(
    test_csproj: Path,
    source_args: List[str],
    max_attempts: int = 3,
) -> bool:
    """
    Automatically resolve NuGet restore failures by querying Artifactory
    for available versions of missing or mis-versioned packages.

    Runs `dotnet restore`, parses NU1102/NU1603 errors for missing package names,
    and either:
      - Adds packages not yet referenced (without version pin, letting Artifactory
        resolve the latest available version), or
      - Updates packages already referenced but with a wrong version to the nearest
        available version reported by Artifactory.
    Retries restore up to `max_attempts` times.

    Returns True if restore eventually succeeds, False otherwise.
    """
    logger = get_logger()
    restore_timeout = parse_float_env(["DOTNET_RESTORE_TIMEOUT", "DOTNET_COMMAND_TIMEOUT"], 600.0)

    for attempt in range(1, max_attempts + 1):
        try:
            run(["dotnet", "restore", str(test_csproj)] + source_args, timeout=restore_timeout)
            logger.info(f"[NUGET] Restore succeeded on attempt {attempt}.")
            return True
        except RuntimeError as e:
            error_text = str(e)
            logger.warning(f"[NUGET] Restore attempt {attempt} failed: {error_text[:300]}")

            # Collect (package_name, nearest_version) pairs from NU1102 errors
            pkg_version_map: Dict[str, Optional[str]] = {}
            for m in _NU1102_NEAREST_RE.finditer(error_text):
                pkg = m.group(1).strip()
                nearest = m.group(2).strip().rstrip(",;)")
                if pkg:
                    pkg_version_map[pkg] = nearest or None

            # Also collect packages from NU1603 range warnings (no nearest version)
            for m in _NU1603_RANGE_RE.finditer(error_text):
                pkg = m.group(1).strip()
                if pkg and pkg not in pkg_version_map:
                    pkg_version_map[pkg] = None

            if not pkg_version_map:
                logger.warning("[NUGET] No parseable missing packages in restore error; cannot auto-heal.")
                return False

            logger.info(
                f"[NUGET] Attempting to auto-resolve {len(pkg_version_map)} package(s): "
                f"{', '.join(f'{k} (nearest: {v})' for k, v in sorted(pkg_version_map.items()))}"
            )

            healed_any = False
            try:
                csproj_text = test_csproj.read_text(encoding="utf-8-sig", errors="ignore")
            except Exception:
                csproj_text = ""

            for pkg in sorted(pkg_version_map):
                nearest_ver = pkg_version_map[pkg]
                is_referenced = f'include="{pkg.lower()}"' in csproj_text.lower()

                if is_referenced and nearest_ver:
                    # Package is referenced but with wrong version → update to nearest available
                    try:
                        if _update_csproj_package_version(test_csproj, pkg, nearest_ver):
                            logger.info(
                                f"[NUGET] Auto-updated '{pkg}' to {nearest_ver} "
                                f"(nearest available on Artifactory)."
                            )
                            healed_any = True
                    except Exception as upd_err:
                        logger.warning(f"[NUGET] Could not update '{pkg}': {upd_err}")
                elif not is_referenced:
                    # Package not referenced → add without version pin
                    try:
                        run(
                            ["dotnet", "add", str(test_csproj), "package", pkg] + source_args,
                            timeout=restore_timeout,
                        )
                        logger.info(f"[NUGET] Auto-added package '{pkg}' (latest from Artifactory).")
                        healed_any = True
                    except RuntimeError as heal_err:
                        logger.warning(f"[NUGET] Could not auto-add '{pkg}': {heal_err}")
                # If referenced but no nearest version known, skip (can't determine correct version)

            if not healed_any:
                logger.warning("[NUGET] No packages could be auto-resolved; restore cannot proceed.")
                return False

    return False


def get_installed_test_packages(test_csproj: Path, main_csproj: Optional[Path] = None) -> List[str]:
    """Reads actual installed PackageReference and FrameworkReference names for prompt grounding."""
    packages: List[str] = []
    seen: Set[str] = set()
    for p in [test_csproj, main_csproj]:
        if not p or not p.exists():
            continue
        try:
            text = p.read_text(encoding="utf-8-sig", errors="ignore")
            for inc in re.findall(r'<(?:PackageReference|FrameworkReference)\s+[^>]*Include="([^"]+)"', text, re.IGNORECASE):
                key = inc.strip()
                if key and key.lower() not in seen:
                    seen.add(key.lower())
                    packages.append(key)
        except Exception:
            pass
    return packages


def _collect_transitive_csproj_paths(main_csproj: Path) -> List[Path]:
    """BFS over all `<ProjectReference>` chains starting from `main_csproj`."""
    visited: Set[Path] = set()
    ordered: List[Path] = []
    queue: List[Path] = [main_csproj.resolve()]

    while queue:
        cur = queue.pop(0)
        if cur in visited or not cur.exists():
            continue
        visited.add(cur)
        ordered.append(cur)
        try:
            text = cur.read_text(encoding="utf-8-sig", errors="ignore")
            for rel in re.findall(r'<ProjectReference\s+[^>]*Include="([^"]+)"', text, re.IGNORECASE):
                nxt = (cur.parent / rel).resolve()
                if nxt.exists() and nxt not in visited:
                    queue.append(nxt)
        except Exception:
            pass
    return ordered


_TEST_PROJECT_NAME_RE = re.compile(
    r"(?:^|[._-])(?:tests?|unittests?|integrationtests?|e2etests?)$",
    re.IGNORECASE,
)
_PROJECT_REF_XML_RE = re.compile(
    r'<ProjectReference\s+[^>]*\bInclude="([^"]+)"',
    re.IGNORECASE,
)


def _looks_like_test_project(csproj: Path, main_csproj: Optional[Path] = None) -> bool:
    """Conservatively detects test projects by name or explicit IsTestProject, never by packages."""
    try:
        if main_csproj is not None and csproj.resolve() == main_csproj.resolve():
            return False
    except Exception:
        pass
    if _TEST_PROJECT_NAME_RE.search(csproj.stem):
        return True
    try:
        text = csproj.read_text(encoding="utf-8-sig", errors="ignore")
        if re.search(r"<IsTestProject>\s*true\s*</IsTestProject>", text, re.IGNORECASE):
            return True
    except Exception:
        pass
    return False


def _project_target_frameworks(csproj: Path) -> List[str]:
    """Reads raw TargetFramework(s) tokens without enforcing the .NET 8/10 support policy."""
    try:
        text = csproj.read_text(encoding="utf-8-sig", errors="ignore")
    except Exception:
        return []
    tokens: List[str] = []
    for regex in (TFM_RE, TFMS_RE):
        m = regex.search(text)
        if not m:
            continue
        for tok in m.group(1).split(";"):
            tok = tok.strip()
            if tok and "$(" not in tok and tok not in tokens:
                tokens.append(tok)
    return tokens


def _is_tfm_referenceable(candidate_tfm: str, test_tfm: str) -> bool:
    """Returns True when a project targeting `candidate_tfm` can be referenced by `test_tfm`."""
    cand = (candidate_tfm or "").strip().lower()
    test = (test_tfm or "").strip().lower()
    if not cand or not test:
        return True
    if cand.startswith("netstandard"):
        return True
    m_cand = re.match(r"net(\d+)\.(\d+)", cand)
    m_test = re.match(r"net(\d+)\.(\d+)", test)
    if not m_cand or not m_test:
        # net48, net472, etc. cannot be referenced from modern .NET projects.
        return not re.match(r"net\d+$", cand)
    cand_major, cand_minor = int(m_cand.group(1)), int(m_cand.group(2))
    test_major, test_minor = int(m_test.group(1)), int(m_test.group(2))
    if cand_major < 5 or (cand_major, cand_minor) > (test_major, test_minor):
        return False
    platform_markers = ("-windows", "-android", "-ios", "-maccatalyst", "-macos")
    cand_platform = any(marker in cand for marker in platform_markers)
    test_platform = any(marker in test for marker in platform_markers)
    if cand_platform and not test_platform:
        return False
    return True


def _is_project_reference_compatible(candidate: Path, test_tfm: str) -> bool:
    tfms = _project_target_frameworks(candidate)
    return True if not tfms else any(_is_tfm_referenceable(t, test_tfm) for t in tfms)


def _parse_solution_project_paths(sln_path: Path) -> List[Path]:
    """Extracts every .csproj path referenced by a .sln/.slnx file."""
    try:
        text = sln_path.read_text(encoding="utf-8-sig", errors="ignore")
    except Exception:
        return []

    results: List[Path] = []
    seen: Set[Path] = set()

    def add(rel: str) -> None:
        rel = rel.strip().replace("\\", "/")
        if not rel.lower().endswith(".csproj"):
            return
        p = (sln_path.parent / rel).resolve()
        if p.is_file() and p not in seen:
            seen.add(p)
            results.append(p)

    # Classic .sln: Project("{GUID}") = "Name", "relative\path.csproj", "{GUID}"
    for m in re.finditer(
        r'Project\s*\(\s*"[^"]+"\s*\)\s*=\s*"[^"]*"\s*,\s*"([^"]+)"',
        text,
        re.IGNORECASE,
    ):
        add(m.group(1))

    # .slnx: <Project Path="relative/path.csproj" />
    for m in re.finditer(r'<Project\s+[^>]*\bPath="([^"]+)"', text, re.IGNORECASE):
        add(m.group(1))

    return results


def _references_project(csproj: Path, target: Path) -> bool:
    """Returns True when `csproj` already has a ProjectReference to `target`."""
    try:
        target_resolved = target.resolve()
        text = csproj.read_text(encoding="utf-8-sig", errors="ignore")
    except Exception:
        return False
    for inc in _PROJECT_REF_XML_RE.findall(text):
        try:
            if (csproj.parent / inc.replace("\\", "/")).resolve() == target_resolved:
                return True
        except Exception:
            continue
    return False


def _find_project_workspace(main_csproj: Path) -> Optional[Path]:
    """
    Finds the nearest ancestor that looks like a repository/workspace root.

    Used when no .sln/.slnx exists: starts at the project directory and walks up
    until a directory contains a repo marker (.git, Directory.Build.props,
    global.json) or at least two sibling project directories.
    """
    try:
        start = main_csproj.parent.resolve()
    except Exception:
        return None

    excluded = {"bin", "obj", ".git", ".vs", "node_modules", "packages"}
    curr = start
    for _ in range(5):
        try:
            has_marker = any(
                (curr / marker).exists()
                for marker in (".git", "Directory.Build.props", "Directory.Packages.props", "global.json")
            )
            if not has_marker:
                has_marker = any(curr.glob("*.sln")) or any(curr.glob("*.slnx"))
            if curr != start and has_marker:
                return curr

            direct_projects = list(curr.glob("*.csproj"))
            for child in curr.iterdir():
                if child.is_dir() and child.name.lower() not in excluded:
                    direct_projects.extend(child.glob("*.csproj"))
            if len(direct_projects) >= 2:
                return curr
        except Exception:
            pass
        if curr == curr.parent:
            break
        curr = curr.parent
    return None


def discover_referenceable_projects(
    root_path: Path,
    main_csproj: Path,
    test_csproj: Path,
    test_tfm: str,
    additional_projects: Optional[List[Path]] = None,
) -> List[Path]:
    """
    Discovers every source project the test project should reference.

    Sources (merged, in priority order):
      1. Explicit projects supplied by the scan manifest.
      2. Every .csproj under the scan root.
      3. Every .csproj listed in the nearest .sln/.slnx (found from root or main project).
      4. Every .csproj under the solution directory when it differs from the scan root.

    This makes scaffolding independent of whether the scan was run on the solution
    directory or on a single project directory. Incompatible TFM projects and test
    projects are skipped so the resulting build does not break.
    """
    logger = get_logger()
    candidates: List[Path] = []
    seen: Set[Path] = set()
    main_resolved = main_csproj.resolve()
    test_resolved = test_csproj.resolve()

    def add(candidate: Path) -> None:
        try:
            resolved = Path(candidate).resolve()
        except Exception:
            return
        if not resolved.is_file() or resolved.suffix.lower() != ".csproj":
            return
        if resolved in (main_resolved, test_resolved) or resolved in seen:
            return
        seen.add(resolved)
        candidates.append(resolved)

    for project in additional_projects or []:
        add(Path(project))

    for project in find_csproj_files(root_path):
        add(project)

    solution = find_solution_file(root_path, main_csproj) or find_solution_file(main_csproj.parent, main_csproj)
    if solution:
        for project in _parse_solution_project_paths(solution):
            add(project)
        solution_root = solution.parent.resolve()
        if solution_root != root_path.resolve():
            for project in find_csproj_files(solution_root):
                add(project)
    else:
        workspace = _find_project_workspace(main_resolved)
        if workspace and workspace.resolve() != root_path.resolve():
            logger.info(f"No solution file found; scanning workspace root '{workspace}' for source projects.")
            for project in find_csproj_files(workspace):
                add(project)

    filtered: List[Path] = []
    skipped_test = 0
    skipped_cycle = 0
    skipped_incompatible: List[str] = []
    for project in candidates:
        if _looks_like_test_project(project, main_csproj):
            skipped_test += 1
            continue
        if _references_project(project, test_resolved):
            # Adding it would create a test-project <-> source-project cycle.
            skipped_cycle += 1
            continue
        if not _is_project_reference_compatible(project, test_tfm):
            skipped_incompatible.append(project.name)
            continue
        filtered.append(project)

    if skipped_test:
        logger.info(f"Reference discovery: skipped {skipped_test} test project(s).")
    if skipped_cycle:
        logger.info(f"Reference discovery: skipped {skipped_cycle} project(s) that already reference the test project.")
    if skipped_incompatible:
        preview = ", ".join(skipped_incompatible[:8])
        suffix = ", ..." if len(skipped_incompatible) > 8 else ""
        logger.warning(f"Reference discovery: skipped incompatible project(s): {preview}{suffix}")

    logger.info(f"Reference discovery: {len(filtered)} source project(s) will be referenced by {test_csproj.name}.")
    return filtered


def add_project_references(test_csproj: Path, projects: List[Path]) -> List[Path]:
    """
    Adds all missing `<ProjectReference>` entries in a single csproj write.
    Returns the list of projects that were newly added.
    """
    logger = get_logger()
    if not projects:
        return []

    try:
        text = test_csproj.read_text(encoding="utf-8-sig", errors="ignore")
    except Exception as exc:
        logger.warning(f"Could not read {test_csproj.name} to add project references: {exc}")
        return []

    try:
        target_tfm = detect_target_framework(test_csproj)
    except Exception:
        target_tfm = ""

    existing: Set[str] = set()
    for inc in _PROJECT_REF_XML_RE.findall(text):
        try:
            resolved = (test_csproj.parent / inc.replace("\\", "/")).resolve()
            existing.add(os.path.normcase(str(resolved)))
        except Exception:
            existing.add(os.path.normcase(inc))

    additions: List[Path] = []
    for project in projects:
        try:
            resolved = Path(project).resolve()
        except Exception:
            continue
        if not resolved.is_file():
            continue
        if target_tfm and not _is_project_reference_compatible(resolved, target_tfm):
            logger.warning(f"Skipping incompatible project reference {resolved.name} for {test_csproj.name} ({target_tfm}).")
            continue
        key = os.path.normcase(str(resolved))
        if key in existing:
            continue
        existing.add(key)
        additions.append(resolved)

    if not additions:
        return []
    if "</Project>" not in text:
        logger.warning(f"Could not add project references: no closing </Project> in {test_csproj.name}.")
        return []

    lines: List[str] = []
    for project in additions:
        try:
            rel = os.path.relpath(str(project), str(test_csproj.parent))
        except ValueError:
            rel = str(project)
        rel = rel.replace("/", "\\")
        lines.append(f'    <ProjectReference Include="{rel}" />')

    block = "\n  <ItemGroup>\n" + "\n".join(lines) + "\n  </ItemGroup>\n"
    new_text = text.replace("</Project>", f"{block}</Project>", 1)
    write_text_resilient(test_csproj, new_text, encoding="utf-8")

    for project in additions:
        logger.info(f"Added project reference to {project.name}")
    logger.info(f"Added {len(additions)} project reference(s) to {test_csproj.name}")
    return additions



def get_efcore_version(main_csproj: Path, tfm: str) -> Optional[str]:
    for csproj in _collect_transitive_csproj_paths(main_csproj):
        try:
            text = csproj.read_text(encoding="utf-8-sig", errors="ignore")
        except Exception:
            continue
        if "Microsoft.EntityFrameworkCore" not in text and "Npgsql.EntityFrameworkCore" not in text:
            continue

        m = re.search(r'Include="Microsoft\.EntityFrameworkCore(?:\.[\w]+)?"\s+Version="([^"]+)"', text)
        if m:
            ver_major = m.group(1).split(".")[0]
            if ver_major.isdigit() and (int(ver_major) == 8 or int(ver_major) >= 10):
                return f"{ver_major}.*"

        major = parse_tfm_major(tfm)
        if major is not None and (major == 8 or major >= 10):
            return f"{major}.*"
        return "8.*"
    return None


def clean_obj_bin(folder: Path) -> None:
    """Removes obj/ and bin/ directly inside `folder` to avoid stale generated attributes."""
    for sub in ("obj", "bin"):
        p = folder / sub
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)


def ensure_test_project_isolation(test_csproj: Path, tests_dir: Path) -> None:
    """
    Isolates test projects from parent solution's code analysis / StyleCop / editorconfig rules.
    """
    logger = get_logger()

    editorconfig_path = tests_dir / ".editorconfig"
    if not editorconfig_path.exists():
        editorconfig_content = (
            "root = true\n\n"
            "[*]\n"
            "dotnet_analyzer_diagnostic.severity = none\n\n"
            "[*.cs]\n"
            "dotnet_analyzer_diagnostic.severity = none\n"
            "dotnet_diagnostic.CA1707.severity = none\n"
            "dotnet_diagnostic.SA1600.severity = none\n"
            "dotnet_diagnostic.SA1200.severity = none\n"
            "dotnet_diagnostic.SA1101.severity = none\n"
        )
        write_text_resilient(editorconfig_path, editorconfig_content, encoding="utf-8")
        logger.info(f"Created isolated .editorconfig at {editorconfig_path}")

    text = test_csproj.read_text(encoding="utf-8-sig", errors="ignore")
    if "RunAnalyzersDuringBuild" not in text:
        isolation_xml = (
            "\n  <PropertyGroup>\n"
            "    <RollForward>Major</RollForward>\n"
            "    <ManagePackageVersionsCentrally>false</ManagePackageVersionsCentrally>\n"
            "    <RunAnalyzersDuringBuild>false</RunAnalyzersDuringBuild>\n"
            "    <EnableNETAnalyzers>false</EnableNETAnalyzers>\n"
            "    <AnalysisMode>None</AnalysisMode>\n"
            "    <TreatWarningsAsErrors>false</TreatWarningsAsErrors>\n"
            "    <CodeAnalysisTreatWarningsAsErrors>false</CodeAnalysisTreatWarningsAsErrors>\n"
            "    <NoWarn>$(NoWarn);NU1605;CA1707;CS1591;SA1600;SA1200;SA1101;SA1633;SA1601</NoWarn>\n"
            "  </PropertyGroup>\n"
        )
        if "</Project>" in text:
            if "<NoWarn>$(NoWarn);NU1605</NoWarn>" in text:
                text = re.sub(r"\s*<PropertyGroup>\s*<NoWarn>\$\(NoWarn\);NU1605</NoWarn>\s*</PropertyGroup>", "", text)
            new_text = text.replace("</Project>", f"{isolation_xml}</Project>")
            write_text_resilient(test_csproj, new_text, encoding="utf-8")
            logger.info(f"Added build isolation properties to {test_csproj.name}")


def ensure_aspnetcore_reference_if_needed(main_csproj: Path, test_csproj: Path) -> None:
    """Ensures test project has Microsoft.AspNetCore.App framework reference when testing web apps or APIs (including referenced projects)."""
    logger = get_logger()
    test_text = test_csproj.read_text(encoding="utf-8-sig", errors="ignore")
    if "Microsoft.AspNetCore.App" in test_text:
        return

    is_web = False
    for csproj in _collect_transitive_csproj_paths(main_csproj):
        try:
            main_text = csproj.read_text(encoding="utf-8-sig", errors="ignore")
            if (
                'sdk="microsoft.net.sdk.web"' in main_text.lower()
                or "Microsoft.AspNetCore.App" in main_text
                or "Microsoft.AspNetCore" in main_text
            ):
                is_web = True
                break
        except Exception:
            pass

    if is_web:
        framework_ref = (
            "\n  <ItemGroup>\n"
            "    <FrameworkReference Include=\"Microsoft.AspNetCore.App\" />\n"
            "  </ItemGroup>\n"
        )
        if "</Project>" in test_text:
            new_text = test_text.replace("</Project>", f"{framework_ref}</Project>")
            write_text_resilient(test_csproj, new_text, encoding="utf-8")
            logger.info(f"Added Microsoft.AspNetCore.App framework reference to {test_csproj.name}")


def ensure_electronnet_metadata_if_needed(main_csproj: Path, test_csproj: Path) -> None:
    """Ensures test project has ElectronExecutable AssemblyMetadata if testing Electron.NET apps."""
    logger = get_logger()
    main_text = main_csproj.read_text(encoding="utf-8-sig", errors="ignore")
    test_text = test_csproj.read_text(encoding="utf-8-sig", errors="ignore")

    if "ElectronNET" in main_text and "ElectronExecutable" not in test_text:
        electron_metadata = (
            "\n  <ItemGroup>\n"
            "    <AssemblyAttribute Include=\"System.Reflection.AssemblyMetadata\">\n"
            "      <_Parameter1>ElectronExecutable</_Parameter1>\n"
            "      <_Parameter2>electron</_Parameter2>\n"
            "    </AssemblyAttribute>\n"
            "  </ItemGroup>\n"
        )
        if "</Project>" in test_text:
            new_text = test_text.replace("</Project>", f"{electron_metadata}</Project>")
            write_text_resilient(test_csproj, new_text, encoding="utf-8")
            logger.info(f"Added ElectronExecutable AssemblyMetadata to {test_csproj.name}")


def ensure_referenced_projects_linked(
    main_csproj: Path,
    test_csproj: Path,
    additional_projects: Optional[List[Path]] = None,
    root: Optional[Path] = None,
) -> int:
    """
    Wires every source project in the solution into the test project.

    The reference set is the union of:
      - the main project and all of its transitive `<ProjectReference>` dependencies,
      - every csproj discovered from the scan root / solution file / manifest
        (`additional_projects`).

    Projects are added in one bulk csproj edit instead of spawning
    `dotnet add reference` per project, which is dramatically faster and avoids
    partial failures on large solutions. Returns the number of references added.
    """
    logger = get_logger()
    main_resolved = main_csproj.resolve()
    test_resolved = test_csproj.resolve()
    root_path = Path(root).resolve() if root else main_resolved.parent

    try:
        test_tfm = detect_target_framework(main_resolved)
    except Exception:
        test_tfm = ""

    transitive = [
        p.resolve()
        for p in _collect_transitive_csproj_paths(main_resolved)
        if p.resolve() not in (main_resolved, test_resolved)
    ]
    discovered = discover_referenceable_projects(
        root_path=root_path,
        main_csproj=main_resolved,
        test_csproj=test_resolved,
        test_tfm=test_tfm,
        additional_projects=additional_projects,
    )

    ordered: List[Path] = []
    seen: Set[Path] = set()
    for project in [main_resolved, *transitive, *discovered]:
        try:
            resolved = Path(project).resolve()
        except Exception:
            continue
        if resolved == test_resolved:
            continue
        if resolved in seen:
            continue
        if _looks_like_test_project(resolved, main_resolved):
            continue
        seen.add(resolved)
        ordered.append(resolved)

    added = add_project_references(test_resolved, ordered)
    if not added:
        logger.info(f"All {len(ordered)} project reference(s) already present in {test_resolved.name}.")
    return len(added)



def find_solution_file(
    root_path: Path,
    preferred_project: Optional[Path] = None,
) -> Optional[Path]:
    """Finds an existing .sln/.slnx in root_path or up to 6 parent directories.

    When several solutions exist in the same directory, prefers the one that
    actually lists `preferred_project`.
    """
    def pick(matches: List[Path]) -> Optional[Path]:
        if not matches:
            return None
        if preferred_project is not None and len(matches) > 1:
            try:
                target = preferred_project.resolve()
                for candidate in matches:
                    if target in _parse_solution_project_paths(candidate):
                        return candidate
            except Exception:
                pass
        return matches[0]

    for pattern in ["*.sln", "*.slnx"]:
        match = pick(sorted(root_path.glob(pattern)))
        if match:
            return match

    curr = root_path.parent
    depth = 0
    while curr != curr.parent and depth < 6:
        for pattern in ["*.sln", "*.slnx"]:
            match = pick(sorted(curr.glob(pattern)))
            if match:
                return match
        curr = curr.parent
        depth += 1

    return None


def scaffold_test_project(
    root: str,
    csproj_path: str,
    project_name: str,
    verify_build: bool = True,
    additional_projects: Optional[List[str]] = None,
) -> Path:
    logger = get_logger()
    root_path = Path(root).resolve()
    main_csproj = Path(csproj_path).resolve()
    tfm = detect_target_framework(main_csproj)
    base_tfm = get_base_tfm(tfm)

    excluded_added = ensure_main_project_excludes_tests(main_csproj)
    ensure_internals_visible_to(main_csproj, f"{project_name}.Tests")

    tests_dir = root_path / "tests" / f"{project_name}.Tests"
    test_csproj = tests_dir / f"{project_name}.Tests.csproj"

    if not test_csproj.exists():
        tests_dir.parent.mkdir(parents=True, exist_ok=True)
        try:
            run(["dotnet", "new", "xunit", "-n", f"{project_name}.Tests", "-o", str(tests_dir), "-f", base_tfm])
        except RuntimeError:
            run(["dotnet", "new", "xunit", "-n", f"{project_name}.Tests", "-o", str(tests_dir)])

        set_target_framework(test_csproj, tfm)
        logger.info(f"Set {test_csproj.name} TargetFramework to {tfm}")

        run(["dotnet", "add", str(test_csproj), "reference", str(main_csproj)])

        default_test_file = tests_dir / "UnitTest1.cs"
        if default_test_file.exists():
            default_test_file.unlink()
            logger.info(f"Removed boilerplate {default_test_file.name}")
    else:
        logger.info(f"Test project already exists at {test_csproj}")
        set_target_framework(test_csproj, tfm)
        default_test_file = tests_dir / "UnitTest1.cs"
        if default_test_file.exists():
            default_test_file.unlink()

    nuget_cfg = ensure_test_nuget_config(tests_dir)
    nuget_url = get_nuget_source_url(search_from=tests_dir)
    if nuget_cfg:
        logger.info(f"Configured isolated NuGet source ({nuget_url or 'NuGet.config'}) at {nuget_cfg}")

    _apply_env_package_versions(test_csproj)
    _sync_template_packages_to_available_versions(test_csproj)

    ensure_test_project_isolation(test_csproj, tests_dir)
    ensure_aspnetcore_reference_if_needed(main_csproj, test_csproj)
    ensure_electronnet_metadata_if_needed(main_csproj, test_csproj)

    # Wire every source project from the manifest, the scan root, and the nearest
    # solution file. This is idempotent: re-running it repairs existing test csproj files.
    manifest_projects = [Path(p) for p in (additional_projects or [])]
    ensure_referenced_projects_linked(
        main_csproj,
        test_csproj,
        additional_projects=manifest_projects,
        root=root_path,
    )

    add_package_if_missing(test_csproj, "Moq")
    add_package_if_missing(test_csproj, "FluentAssertions")

    ef_ver = get_efcore_version(main_csproj, tfm)
    if ef_ver:
        add_package_if_missing(test_csproj, "Microsoft.EntityFrameworkCore.InMemory", ef_ver)

    sln_path = find_solution_file(root_path, main_csproj)
    if not sln_path:
        sln_path = root_path / f"{project_name}.sln"
        try:
            run(["dotnet", "new", "sln", "-n", project_name, "-o", str(root_path), "--force"])
            sln_path = find_solution_file(root_path, main_csproj) or sln_path
            logger.info(f"Created new solution file: {sln_path}")
        except Exception as sln_err:
            logger.warning(f"Could not create solution file: {sln_err}")
            sln_path = None

    if sln_path and sln_path.exists():
        try:
            run(["dotnet", "sln", str(sln_path), "add", str(main_csproj)])
        except Exception:
            pass
        try:
            run(["dotnet", "sln", str(sln_path), "add", str(test_csproj)])
        except Exception:
            pass

    if verify_build:
        if excluded_added:
            clean_obj_bin(main_csproj.parent)

        restore_timeout = parse_float_env(["DOTNET_RESTORE_TIMEOUT", "DOTNET_COMMAND_TIMEOUT"], 600.0)
        build_timeout = parse_float_env(["DOTNET_BUILD_TIMEOUT", "DOTNET_COMMAND_TIMEOUT"], 600.0)
        source_args = get_nuget_source_cli_args(search_from=tests_dir)

        logger.info("\n--- Restoring & verifying test project build ---")
        restore_cmd = ["dotnet", "restore", str(test_csproj)] + source_args
        for repair_pass in range(3):
            try:
                run(restore_cmd, timeout=restore_timeout)
                break
            except RuntimeError as rest_err:
                if repair_pass < 2 and repair_nuget_nu1102(test_csproj, str(rest_err)):
                    logger.info("Retrying `dotnet restore` after NuGet NU1102 version alignment...")
                    continue
                # Auto-resolve missing packages from Artifactory (transitive deps, etc.)
                if auto_resolve_nuget_restore(test_csproj, source_args):
                    break
                logger.warning(f"Restore warning (attempting build with existing cache): {rest_err}")
                break

        try:
            run(["dotnet", "build", str(test_csproj), "--no-restore"], timeout=build_timeout)
            logger.info("Test project built successfully!\n")
        except RuntimeError:
            try:
                run(["dotnet", "build", str(test_csproj)] + source_args, timeout=build_timeout)
                logger.info("Test project built successfully!\n")
            except RuntimeError as e:
                if repair_nuget_nu1102(test_csproj, str(e)):
                    try:
                        run(restore_cmd, timeout=restore_timeout)
                        run(["dotnet", "build", str(test_csproj), "--no-restore"], timeout=build_timeout)
                        logger.info("Test project built successfully after NuGet NU1102 alignment!\n")
                        return test_csproj
                    except RuntimeError as e2:
                        e = e2
                existing_tests = [f for f in tests_dir.glob("**/*.cs") if f.name != "UnitTest1.cs"]
                if existing_tests:
                    logger.warning(f"Build verification warning on existing test files: {e}")
                    logger.info("Test project scaffolded; existing test files will be addressed during generation loop.\n")
                else:
                    raise

    return test_csproj


if __name__ == "__main__":
    if len(sys.argv) != 4:
        print("Usage: python -m testgen.scaffold <root> <csproj_path> <project_name>")
        sys.exit(1)
    scaffold_test_project(sys.argv[1], sys.argv[2], sys.argv[3])
