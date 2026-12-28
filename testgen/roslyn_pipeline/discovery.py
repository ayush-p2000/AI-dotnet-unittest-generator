"""
Interactive Repository Discovery & Offline xUnit Test Project Creator
=====================================================================
Scans any .NET repository for `.csproj` files using Regex + XML rules:
- Identifies existing Unit Test `.csproj` files and their referenced source projects.
- Finds source projects/folders that do NOT have a Unit Test `.csproj`.
- Scaffolds a new offline SDK-style xUnit `.csproj` using versions already present
  in the local NuGet cache (NEVER runs `dotnet restore`).
"""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from testgen.dotnet import write_text_resilient
from testgen.roslyn_pipeline.preflight import (
    EXCLUDED_SCAN_DIRS,
    _discover_csprojs,
    _get_nuget_package_folders,
    _read_csproj_project_references,
)

# Regex patterns to identify unit test projects by filename or contents
TEST_CSPROJ_NAME_RE = re.compile(
    r"(?i)(?:^|[._-])(?:unit\s*tests?|integration\s*tests?|tests?)\.csproj$"
)
TEST_PROP_RE = re.compile(r"<IsTestProject>\s*true\s*</IsTestProject>", re.IGNORECASE)
TEST_PKG_RE = re.compile(
    r'<PackageReference\s+[^>]*Include\s*=\s*"(?:'
    r"xunit(?:\.v3)?|nunit|mstest\.testframework|microsoft\.net\.test\.sdk"
    r')"',
    re.IGNORECASE,
)

# Regex patterns to classify source project roles and skip obvious non-business data libraries
NON_LOGIC_PROJECT_RE = re.compile(
    r"(?i)(?:viewmodel|models?|dto|contracts?|common|shared|migrations?|entities|constants|resources|samples?|templates?|benchmarks?|demos?)"
)
LOGIC_PROJECT_RE = re.compile(
    r"(?i)(?:\.bl(?:\.|$)|business|service|services|\.api(?:\.|$)|webapi|webservice|core|domain|handler)"
)
TFM_RE = re.compile(r"<TargetFrameworks?>\s*([^<\s]+)\s*</TargetFrameworks?>", re.IGNORECASE)
PROP_VAR_RE = re.compile(r"\$\(([^)]+)\)")


@dataclass
class DiscoveredProject:
    path: Path
    rel_path: str
    name: str
    tfm: str
    is_test: bool
    matched_reason: str = ""
    project_refs: List[Path] = field(default_factory=list)
    is_logic_candidate: bool = False


@dataclass
class RepoScanResult:
    root: Path
    test_projects: List[DiscoveredProject] = field(default_factory=list)
    source_projects: List[DiscoveredProject] = field(default_factory=list)
    uncovered_source_projects: List[DiscoveredProject] = field(default_factory=list)


def _detect_tfm_simple(csproj_path: Path) -> str:
    """Extracts the primary TargetFramework from `.csproj` or ancestor `Directory.Build.props`."""
    files_to_check: List[Path] = [csproj_path]
    cur = csproj_path.parent
    for _ in range(5):
        props = cur / "Directory.Build.props"
        if props.is_file() and props not in files_to_check:
            files_to_check.append(props)
        if cur == cur.parent:
            break
        cur = cur.parent

    for fpath in files_to_check:
        try:
            text = fpath.read_text(encoding="utf-8-sig", errors="ignore")
        except OSError:
            continue
        m = TFM_RE.search(text)
        if not m:
            continue
        raw = m.group(1).strip()
        first = raw.split(";", 1)[0].strip()
        if first and "$(" not in first:
            return first
        var_m = PROP_VAR_RE.search(first)
        if var_m:
            var_name = var_m.group(1).strip()
            pat = re.compile(rf"<{re.escape(var_name)}(?:\s+[^>]*)?>([^<]+)</{re.escape(var_name)}>", re.IGNORECASE)
            for pf in files_to_check:
                try:
                    ptext = pf.read_text(encoding="utf-8-sig", errors="ignore")
                except OSError:
                    continue
                pm = pat.search(ptext)
                if pm and "$(" not in pm.group(1):
                    return pm.group(1).strip().split(";", 1)[0].strip()
    return "net10.0"


def classify_csproj(csproj_path: Path, root_dir: Path) -> DiscoveredProject:
    """Classifies a single `.csproj` using regex on filename and XML content."""
    resolved = csproj_path.resolve()
    try:
        rel = os.path.relpath(str(resolved), str(root_dir.resolve()))
    except ValueError:
        rel = str(resolved)

    try:
        text = resolved.read_text(encoding="utf-8-sig", errors="ignore")
    except OSError:
        text = ""

    is_test = False
    reason = ""
    if TEST_CSPROJ_NAME_RE.search(resolved.name):
        is_test = True
        reason = "filename regex"
    elif TEST_PROP_RE.search(text):
        is_test = True
        reason = "<IsTestProject>true</IsTestProject>"
    elif TEST_PKG_RE.search(text):
        is_test = True
        reason = "test package reference"

    refs = _read_csproj_project_references(resolved)
    tfm = _detect_tfm_simple(resolved)
    stem = resolved.stem

    is_logic = (not is_test) and (
        bool(LOGIC_PROJECT_RE.search(stem)) or not bool(NON_LOGIC_PROJECT_RE.search(stem))
    )

    return DiscoveredProject(
        path=resolved,
        rel_path=rel,
        name=stem,
        tfm=tfm,
        is_test=is_test,
        matched_reason=reason,
        project_refs=refs,
        is_logic_candidate=is_logic,
    )


def discover_repo_projects(root_dir: Path) -> RepoScanResult:
    """
    Scans `root_dir` recursively for all `.csproj` files (excluding build/cache/sample dirs),
    separating existing Unit Test projects from source projects without unit tests.
    """
    root = Path(root_dir).resolve()
    all_csprojs = _discover_csprojs(root)

    test_projects: List[DiscoveredProject] = []
    source_projects: List[DiscoveredProject] = []
    covered_source_paths: Set[Path] = set()

    for cp in all_csprojs:
        dp = classify_csproj(cp, root)
        if dp.is_test:
            test_projects.append(dp)
            for ref in dp.project_refs:
                covered_source_paths.add(ref.resolve())
        else:
            source_projects.append(dp)

    # Also treat any source project sharing a sibling folder with a test project referencing it as covered
    uncovered: List[DiscoveredProject] = []
    for sp in source_projects:
        if sp.path in covered_source_paths:
            continue
        if not sp.is_logic_candidate:
            continue
        uncovered.append(sp)

    test_projects.sort(key=lambda p: (0 if "unittest" in p.name.lower() else 1, p.rel_path.lower()))
    source_projects.sort(key=lambda p: p.rel_path.lower())
    uncovered.sort(
        key=lambda p: (0 if LOGIC_PROJECT_RE.search(p.name) else 1, p.rel_path.lower())
    )

    return RepoScanResult(
        root=root,
        test_projects=test_projects,
        source_projects=source_projects,
        uncovered_source_projects=uncovered,
    )


def derive_solution_root(test_csproj: Path, repo_root: Path) -> Path:
    """
    Derives the logical parent folder for a selected test `.csproj`.
    E.g. `...\\FooService\\FooService.UnitTests\\FooService.UnitTests.csproj`
    -> `...\\FooService` (never escaping above `repo_root`).
    """
    repo_root = Path(repo_root).resolve()
    parent = Path(test_csproj).resolve().parent
    grand = parent.parent
    try:
        grand.relative_to(repo_root)
        # Step past a grouping `tests\` folder (`repo\tests\Foo.Tests\Foo.Tests.csproj` -> `repo`)
        if grand.name.lower() in ("tests", "test") and grand != repo_root:
            great = grand.parent
            try:
                great.relative_to(repo_root)
                return great
            except ValueError:
                pass
        return grand
    except ValueError:
        return parent if parent.is_dir() else repo_root


def _parse_version_key(ver: str) -> Tuple[int, ...]:
    nums = [int(x) for x in re.findall(r"\d+", ver)[:4]]
    return tuple(nums + [0] * (4 - len(nums)))


def find_cached_package_version(
    package_name: str,
    preferred_versions: Optional[List[str]] = None,
    cache_folders: Optional[List[Path]] = None,
) -> Optional[str]:
    """Finds a matching or latest version of `package_name` in the local offline NuGet cache."""
    folders = cache_folders if cache_folders is not None else _get_nuget_package_folders(None)
    pkg_l = package_name.lower()
    found_versions: List[str] = []

    for folder in folders:
        pkg_dir = folder / pkg_l
        if not pkg_dir.is_dir():
            continue
        try:
            for child in pkg_dir.iterdir():
                if child.is_dir():
                    found_versions.append(child.name)
        except OSError:
            continue

    if not found_versions:
        return None

    found_set = set(found_versions)
    if preferred_versions:
        for pref in preferred_versions:
            if pref in found_set:
                return pref

    # Prefer stable releases (no `-preview`/`-alpha`/`-beta`/`-rc`) sorted numerically descending
    stable = [v for v in found_set if "-" not in v]
    pool = stable if stable else list(found_set)
    pool.sort(key=_parse_version_key, reverse=True)
    return pool[0]


def create_offline_xunit_test_project(
    source_csproj: Path,
    test_project_dir: Optional[Path] = None,
    cache_folders: Optional[List[Path]] = None,
) -> Tuple[Path, Dict[str, str], List[str]]:
    """
    Creates a new SDK-style xUnit `.csproj` wired to `source_csproj` using ONLY package
    versions already present in the local offline NuGet cache.
    NEVER runs `dotnet restore`.

    Returns `(created_csproj_path, selected_packages, missing_optional_packages)`.
    """
    src = Path(source_csproj).resolve()
    tfm = _detect_tfm_simple(src)
    proj_name = f"{src.stem}.UnitTests"
    target_dir = Path(test_project_dir).resolve() if test_project_dir else (src.parent.parent / proj_name)
    target_dir.mkdir(parents=True, exist_ok=True)
    target_csproj = target_dir / f"{proj_name}.csproj"

    if target_csproj.exists():
        raise FileExistsError(f"Test project already exists: {target_csproj}")

    desired_packages: List[Tuple[str, List[str], bool]] = [
        ("Microsoft.NET.Test.Sdk", ["17.12.0", "17.11.1", "17.14.0"], True),
        ("xunit", ["2.9.2", "2.9.3"], True),
        ("xunit.runner.visualstudio", ["2.8.2", "2.8.1", "3.0.0"], True),
        ("xunit.analyzers", ["1.17.0"], False),
        ("Moq", ["4.20.72"], False),
        ("coverlet.collector", ["6.0.0", "6.0.2", "6.0.4"], False),
        ("coverlet.msbuild", ["6.0.4", "6.0.2", "6.0.0"], False),
        ("Microsoft.EntityFrameworkCore.InMemory", ["10.0.15", "10.0.9"], False),
        ("Microsoft.Extensions.Configuration.Json", ["10.0.9", "10.0.15"], False),
    ]

    selected: Dict[str, str] = {}
    missing: List[str] = []
    for pkg, prefs, _required in desired_packages:
        ver = find_cached_package_version(pkg, preferred_versions=prefs, cache_folders=cache_folders)
        if ver:
            selected[pkg] = ver
        else:
            missing.append(pkg)

    # Fall back to standard locked version strings only if cache is completely empty
    # (so the generated .csproj is valid XML ready for the user's one-time manual restore)
    if not selected:
        for pkg, prefs, required in desired_packages:
            if required or pkg in ("Moq", "coverlet.collector"):
                selected[pkg] = prefs[0]

    rel_src = os.path.relpath(str(src), start=str(target_dir)).replace("/", "\\")
    pkg_lines = [f'    <PackageReference Include="{pkg}" Version="{ver}" />' for pkg, ver in selected.items()]
    pkg_block = "\n".join(pkg_lines)

    csproj_xml = f"""<Project Sdk="Microsoft.NET.Sdk">

  <PropertyGroup>
    <TargetFramework>{tfm}</TargetFramework>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>enable</Nullable>
    <IsPackable>false</IsPackable>
    <IsTestProject>true</IsTestProject>
  </PropertyGroup>

  <ItemGroup>
{pkg_block}
  </ItemGroup>

  <ItemGroup>
    <Using Include="Xunit" />
  </ItemGroup>

  <ItemGroup>
    <ProjectReference Include="{rel_src}" />
  </ItemGroup>

</Project>
"""
    write_text_resilient(target_csproj, csproj_xml, encoding="utf-8")
    return target_csproj, selected, missing
