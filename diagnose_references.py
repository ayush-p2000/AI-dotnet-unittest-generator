"""
Reference Diagnostics
=====================
Shows which projects the test project will reference and which are currently missing.

Run from the directory that contains `scan_output.json`:

    python diagnose_references.py --project RIM.BOS.BL
    python diagnose_references.py --project RIM.BOS.BL --fix

`--fix` writes the missing <ProjectReference> entries into the test csproj.
"""

import argparse
import json
import re
from pathlib import Path

from testgen.logger import setup_logger
from testgen.scaffold import (
    detect_target_framework,
    discover_referenceable_projects,
    ensure_referenced_projects_linked,
    find_solution_file,
)


def _read_references(csproj: Path) -> list:
    if not csproj.exists():
        return []
    text = csproj.read_text(encoding="utf-8-sig", errors="ignore")
    refs = []
    for inc in re.findall(r'<ProjectReference\s+[^>]*\bInclude="([^"]+)"', text, re.IGNORECASE):
        resolved = (csproj.parent / inc.replace("\\", "/")).resolve()
        refs.append(resolved)
    return refs


def main() -> None:
    parser = argparse.ArgumentParser(description="Diagnose test-project reference wiring.")
    parser.add_argument("--manifest", default="scan_output.json")
    parser.add_argument("--project", default=None, help="Source project name (e.g. RIM.BOS.BL)")
    parser.add_argument("--test-csproj", default=None, help="Override the test csproj path")
    parser.add_argument("--fix", action="store_true", help="Add missing project references")
    args = parser.parse_args()

    setup_logger(session_name="testgen_diagnose")

    manifest_path = Path(args.manifest)
    if not manifest_path.exists():
        raise SystemExit(f"Manifest not found: {manifest_path}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    projects = manifest.get("projects", [])
    if not projects:
        raise SystemExit("Manifest contains no projects.")

    if args.project:
        matches = [p for p in projects if p["project_name"].lower() == args.project.lower()]
        if not matches:
            names = ", ".join(p["project_name"] for p in projects)
            raise SystemExit(f"Project '{args.project}' not found. Available: {names}")
        target = matches[0]
    elif len(projects) == 1:
        target = projects[0]
    else:
        names = ", ".join(p["project_name"] for p in projects)
        raise SystemExit(f"Multiple projects in manifest; pass --project. Available: {names}")

    root = Path(manifest["root"]).resolve()
    main_csproj = Path(target["csproj"]).resolve()
    project_name = target["project_name"]
    test_csproj = (
        Path(args.test_csproj).resolve()
        if args.test_csproj
        else (root / "tests" / f"{project_name}.Tests" / f"{project_name}.Tests.csproj")
    )

    print("=" * 78)
    print(f"Manifest:            {manifest_path.resolve()}")
    print(f"Manifest projects:   {len(projects)}")
    print(f"Manifest root:       {root}")
    print(f"Main project:        {main_csproj}")
    print(f"Test project:        {test_csproj}  ({'exists' if test_csproj.exists() else 'MISSING'})")
    solution = find_solution_file(root, main_csproj) or find_solution_file(main_csproj.parent, main_csproj)
    print(f"Solution file:       {solution or 'NOT FOUND (scanned folder + manifest only)'}")
    print("=" * 78)

    current = set(_read_references(test_csproj))
    print(f"\nCurrent <ProjectReference> count: {len(current)}")
    for ref in sorted(current):
        print(f"  [ok]      {ref}")

    all_manifest = [Path(p["csproj"]) for p in projects]
    try:
        test_tfm = detect_target_framework(main_csproj)
    except Exception:
        test_tfm = str(target.get("resolved_target_framework") or target.get("target_framework") or "").split(";")[0]

    discovered = discover_referenceable_projects(
        root_path=root,
        main_csproj=main_csproj,
        test_csproj=test_csproj,
        test_tfm=test_tfm,
        additional_projects=all_manifest,
    )

    missing = [p for p in discovered if p.resolve() not in current]
    print(f"\nDiscoverable source projects: {len(discovered)}")
    for project in discovered:
        status = "ok" if project.resolve() in current else "MISSING"
        print(f"  [{status:7}] {project}")

    print("\n" + "-" * 78)
    if missing:
        print(f"RESULT: {len(missing)} project(s) are not referenced by the test project.")
        if args.fix:
            added = ensure_referenced_projects_linked(
                main_csproj,
                test_csproj,
                all_manifest,
                root=root,
            )
            print(f"FIXED: added {added} project reference(s).")
        else:
            print("Run again with --fix to add them.")
    else:
        print("RESULT: all discoverable projects are already referenced.")
    print("-" * 78)


if __name__ == "__main__":
    main()
