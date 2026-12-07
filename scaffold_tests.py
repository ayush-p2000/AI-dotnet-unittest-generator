import argparse
import json
from pathlib import Path

from testgen.scaffold import scaffold_test_project

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Scaffold xUnit test projects from a scan manifest.")
    parser.add_argument("--manifest", default="scan_output.json", help="Path to scan manifest JSON")
    parser.add_argument("--project", default=None, help="Only scaffold the named project")
    parser.add_argument("--no-build", action="store_true", help="Skip restore/build verification")
    args = parser.parse_args()

    with open(args.manifest, "r", encoding="utf-8") as f:
        manifest = json.load(f)

    root = manifest["root"]
    all_manifest_projects = [p["csproj"] for p in manifest.get("projects", [])]

    targets = manifest.get("projects", [])
    if args.project:
        targets = [p for p in targets if p["project_name"].lower() == args.project.lower()]
        if not targets:
            raise SystemExit(
                f"Project '{args.project}' not found. Available: "
                + ", ".join(p["project_name"] for p in manifest.get("projects", []))
            )

    for project in targets:
        test_csproj = scaffold_test_project(
            root,
            project["csproj"],
            project["project_name"],
            verify_build=not args.no_build,
            additional_projects=all_manifest_projects,
        )
        print(f"Test project ready: {test_csproj}")
