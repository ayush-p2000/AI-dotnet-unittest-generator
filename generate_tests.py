"""
CLI entry point for the AI-powered C# unit test generator (.NET 8 & .NET 10+).
"""

import argparse
import json
import os
import sys
from pathlib import Path

try:
    from testgen.agent_loop import TestGenLoop
    from testgen.author import ModelNotConfiguredError, ModelRateLimitError
    from testgen.context import ContextBuilder
    from testgen.logger import get_current_log_file, get_logger, setup_logger
    from testgen.scaffold import scaffold_test_project, ensure_referenced_projects_linked
except KeyboardInterrupt:
    print("\n\n[STOPPED] Execution cancelled by user (Ctrl+C). Exiting cleanly.")
    sys.exit(130)


def find_project(manifest: dict, project_hint: str = None) -> dict:
    """Select the source project from the manifest."""
    logger = get_logger()
    projects = manifest.get("projects", [])
    if not projects:
        logger.error("[ERROR] No projects found in manifest. Run scan_project.py first.")
        sys.exit(1)

    if project_hint:
        matches = [p for p in projects if p["project_name"].lower() == project_hint.lower()]
        if not matches:
            available = ", ".join(p["project_name"] for p in projects)
            logger.error(f"[ERROR] Project '{project_hint}' not found. Available: {available}")
            sys.exit(1)
        return matches[0]

    if len(projects) == 1:
        return projects[0]

    logger.info("[INFO] Multiple projects found in manifest:")
    for i, p in enumerate(projects, 1):
        logger.info(f"  {i}. {p['project_name']} ({p['csproj']})")
    logger.error("Re-run with --project <name> to select one.")
    sys.exit(1)


def main() -> None:
    parser = argparse.ArgumentParser(description="AI-powered C# unit test generator (.NET 8 & .NET 10+)")
    parser.add_argument("target_file", help="Name or relative path of the C# file to generate tests for")
    parser.add_argument("--manifest", default="scan_output.json", help="Path to scan manifest JSON (default: scan_output.json)")
    parser.add_argument("--project", default=None, help="Project name when manifest has multiple projects")
    parser.add_argument("--provider", default=os.environ.get("MODEL_PROVIDER", "custom"), choices=["custom", "gemini"], help="AI provider (default: from MODEL_PROVIDER or custom)")
    parser.add_argument("--model", default=None, help="Model identifier (default from .env)")
    parser.add_argument("--coverage", type=float, default=90.0, help="Target coverage %% (default: 90)")
    parser.add_argument("--retries", type=int, default=4, help="Max author/critic iterations (default: 4)")
    args = parser.parse_args()

    target_stem = Path(args.target_file).stem
    logger = setup_logger(session_name=f"testgen_{target_stem}")

    manifest_path = Path(args.manifest)
    if not manifest_path.exists():
        logger.error(f"[ERROR] Manifest not found at '{manifest_path}'. Run scan_project.py first.")
        sys.exit(1)

    with open(manifest_path, "r", encoding="utf-8") as f:
        manifest = json.load(f)

    project = find_project(manifest, args.project)
    root = Path(manifest["root"]).resolve()
    project_name = project["project_name"]
    test_csproj = root / "tests" / f"{project_name}.Tests" / f"{project_name}.Tests.csproj"
    all_manifest_projects = [p["csproj"] for p in manifest.get("projects", [])]

    if not test_csproj.exists():
        logger.info(f"[INFO] Test project not found at {test_csproj}. Scaffolding...")
        test_csproj = Path(
            scaffold_test_project(
                str(root),
                project["csproj"],
                project_name,
                additional_projects=all_manifest_projects,
            )
        ).resolve()
    else:
        # Repair an existing test project: ensure every manifest project is referenced.
        added = ensure_referenced_projects_linked(
            Path(project["csproj"]),
            test_csproj,
            [Path(p) for p in all_manifest_projects],
            root=root,
        )
        if added:
            logger.info(f"[SCAFFOLD] Linked {added} missing project reference(s) into {test_csproj.name}.")

    context_builder = ContextBuilder(manifest)
    loop = TestGenLoop(
        context_builder=context_builder,
        test_csproj=test_csproj,
        model_name=args.model,
        target_coverage_pct=args.coverage,
        max_retries=args.retries,
        provider=args.provider,
    )

    try:
        result = loop.process_file(args.target_file, project_name=project_name)
        logger.info("\n" + "=" * 50)
        logger.info("[SUMMARY] EXECUTION SUMMARY:")
        logger.info(json.dumps(result, indent=2))
        logger.info(f"[LOG SAVED] Log file written to: {get_current_log_file()}")
        logger.info("=" * 50)
    except ModelNotConfiguredError as e:
        logger.error(f"\n[CUSTOM MODEL NOT IMPLEMENTED] {e}")
        sys.exit(2)
    except ModelRateLimitError:
        logger.warning("\n[RATE LIMIT EXHAUSTED] Custom model rate/quota limit reached.")
        logger.info(f"Progress has been logged to: {get_current_log_file()}")
        sys.exit(1)
    except KeyboardInterrupt:
        logger.warning("\n[STOPPED] Test generation interrupted by user (Ctrl+C).")
        logger.info(f"Log file written to: {get_current_log_file()}")
        sys.exit(130)
    except Exception as e:
        logger.error(f"\n[FATAL ERROR] Unexpected exception: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n\n[STOPPED] Execution interrupted by user (Ctrl+C). Exiting cleanly.")
        sys.exit(130)
