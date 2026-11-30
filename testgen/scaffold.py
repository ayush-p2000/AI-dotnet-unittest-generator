"""
xUnit Test Project Scaffolder (.NET 8 and .NET 10+ Only)
========================================================
Creates isolated xUnit test projects matching the target project's TFM
(strictly .NET 8 or .NET 10+), wiring NuGet packages, project references,
InternalsVisibleTo, and analyzer isolation.
"""

import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

from testgen.dotnet import (
    get_base_tfm,
    get_dotnet_cmd,
    get_supported_installed_sdks,
    is_supported_tfm,
    parse_tfm_major,
    select_supported_tfm,
)
from testgen.logger import get_logger

TFM_RE = re.compile(r"<TargetFramework>\s*([^<\s]+)\s*</TargetFramework>", re.IGNORECASE)
TFMS_RE = re.compile(r"<TargetFrameworks>\s*([^<\s]+)\s*</TargetFrameworks>", re.IGNORECASE)


def run(cmd: List[str], cwd: Optional[Path] = None, timeout: float = 180.0) -> subprocess.CompletedProcess:
    logger = get_logger()
    cmd = list(cmd)
    if cmd and cmd[0] == "dotnet":
        cmd[0] = get_dotnet_cmd()
    logger.info(f"$ {' '.join(cmd)}")
    result = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="ignore",
        timeout=timeout,
    )
    if result.stdout.strip():
        logger.info(result.stdout.strip())
    if result.returncode != 0:
        err_out = (result.stderr.strip() + "\n" + result.stdout.strip()).strip()
        logger.error(err_out)
        err_lines = [
            line.strip() for line in err_out.splitlines()
            if any(k in line for k in [": error ", "Error(s)", "Build FAILED", "error MSB", "error CS", "error CA"])
        ]
        summary = "\n".join(err_lines[:5]) if err_lines else err_out[:300]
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
    csproj_path.write_text(new_text, encoding=encoding)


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
        main_csproj.write_text(new_text, encoding=encoding)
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
        main_csproj.write_text(new_text, encoding=encoding)
        logger.info(f"Added tests folder exclusion to {main_csproj.name}")
        return True
    return False


def add_package_if_missing(test_csproj: Path, package_name: str, version: Optional[str] = None) -> None:
    logger = get_logger()
    text = test_csproj.read_text(encoding="utf-8-sig", errors="ignore")
    if f'include="{package_name.lower()}"' in text.lower():
        logger.info(f"Package {package_name} already referenced in {test_csproj.name}")
        return

    cmd = ["dotnet", "add", str(test_csproj), "package", package_name]
    if version:
        cmd.extend(["--version", version])
    try:
        run(cmd)
    except RuntimeError as e:
        logger.warning(f"Warning: Failed to add package {package_name}: {e}")


def get_efcore_version(main_csproj: Path, tfm: str) -> Optional[str]:
    text = main_csproj.read_text(encoding="utf-8-sig", errors="ignore")
    if "Microsoft.EntityFrameworkCore" not in text and "Npgsql.EntityFrameworkCore" not in text:
        return None

    m = re.search(r'Include="Microsoft\.EntityFrameworkCore(?:\.[\w]+)?"\s+Version="([^"]+)"', text)
    if m:
        ver_major = m.group(1).split(".")[0]
        if ver_major.isdigit() and (int(ver_major) == 8 or int(ver_major) >= 10):
            return f"{ver_major}.*"

    major = parse_tfm_major(tfm)
    if major is not None and (major == 8 or major >= 10):
        return f"{major}.*"
    return "8.*"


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
        editorconfig_path.write_text(editorconfig_content, encoding="utf-8")
        logger.info(f"Created isolated .editorconfig at {editorconfig_path}")

    text = test_csproj.read_text(encoding="utf-8-sig", errors="ignore")
    if "RunAnalyzersDuringBuild" not in text:
        isolation_xml = (
            "\n  <PropertyGroup>\n"
            "    <RollForward>Major</RollForward>\n"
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
            test_csproj.write_text(new_text, encoding="utf-8")
            logger.info(f"Added build isolation properties to {test_csproj.name}")


def ensure_aspnetcore_reference_if_needed(main_csproj: Path, test_csproj: Path) -> None:
    """Ensures test project has Microsoft.AspNetCore.App framework reference when testing web apps or APIs."""
    logger = get_logger()
    main_text = main_csproj.read_text(encoding="utf-8-sig", errors="ignore")
    test_text = test_csproj.read_text(encoding="utf-8-sig", errors="ignore")

    is_web = (
        'sdk="microsoft.net.sdk.web"' in main_text.lower()
        or "Microsoft.AspNetCore.App" in main_text
        or "Microsoft.AspNetCore" in main_text
    )
    if is_web and "Microsoft.AspNetCore.App" not in test_text:
        framework_ref = (
            "\n  <ItemGroup>\n"
            "    <FrameworkReference Include=\"Microsoft.AspNetCore.App\" />\n"
            "  </ItemGroup>\n"
        )
        if "</Project>" in test_text:
            new_text = test_text.replace("</Project>", f"{framework_ref}</Project>")
            test_csproj.write_text(new_text, encoding="utf-8")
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
            test_csproj.write_text(new_text, encoding="utf-8")
            logger.info(f"Added ElectronExecutable AssemblyMetadata to {test_csproj.name}")


def ensure_referenced_projects_linked(main_csproj: Path, test_csproj: Path) -> None:
    """Wires sibling ProjectReferences from main project into the test project for multi-project solutions."""
    logger = get_logger()
    main_text = main_csproj.read_text(encoding="utf-8-sig", errors="ignore")
    ref_matches = re.findall(r'<ProjectReference\s+Include="([^"]+)"', main_text, re.IGNORECASE)
    for ref_rel in ref_matches:
        referenced_path = (main_csproj.parent / ref_rel).resolve()
        if referenced_path.exists() and referenced_path != test_csproj:
            test_text = test_csproj.read_text(encoding="utf-8-sig", errors="ignore")
            if referenced_path.name.lower() in test_text.lower():
                continue
            try:
                run(["dotnet", "add", str(test_csproj), "reference", str(referenced_path)])
                logger.info(f"Added sibling project reference to {referenced_path.name}")
            except Exception as e:
                logger.warning(f"Could not link sibling reference {referenced_path.name}: {e}")


def find_solution_file(root_path: Path) -> Optional[Path]:
    """Finds an existing .sln or .slnx file in root_path or up to 3 parent directories."""
    for pattern in ["*.sln", "*.slnx"]:
        matches = list(root_path.glob(pattern))
        if matches:
            return matches[0]

    curr = root_path.parent
    depth = 0
    while curr != curr.parent and depth < 3:
        for pattern in ["*.sln", "*.slnx"]:
            matches = list(curr.glob(pattern))
            if matches:
                return matches[0]
        curr = curr.parent
        depth += 1

    return None


def scaffold_test_project(
    root: str,
    csproj_path: str,
    project_name: str,
    verify_build: bool = True,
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

    ensure_test_project_isolation(test_csproj, tests_dir)
    ensure_aspnetcore_reference_if_needed(main_csproj, test_csproj)
    ensure_electronnet_metadata_if_needed(main_csproj, test_csproj)
    ensure_referenced_projects_linked(main_csproj, test_csproj)

    add_package_if_missing(test_csproj, "Moq")
    add_package_if_missing(test_csproj, "FluentAssertions")

    ef_ver = get_efcore_version(main_csproj, tfm)
    if ef_ver:
        add_package_if_missing(test_csproj, "Microsoft.EntityFrameworkCore.InMemory", ef_ver)

    sln_path = find_solution_file(root_path)
    if not sln_path:
        sln_path = root_path / f"{project_name}.sln"
        try:
            run(["dotnet", "new", "sln", "-n", project_name, "-o", str(root_path), "--force"])
            sln_path = find_solution_file(root_path) or sln_path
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

        logger.info("\n--- Verifying test project build ---")
        try:
            run(["dotnet", "build", str(test_csproj)])
            logger.info("Test project built successfully!\n")
        except RuntimeError as e:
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
