"""
Deterministic Roslyn-First, Two-Agent Unit Test Generation Pipeline
===================================================================
Targets .NET 10 business logic (BL) and API assemblies with strict:
- Zero `dotnet restore` (offline `--no-restore` builds & tests only)
- Locked xUnit + Moq + EF Core InMemory + Coverlet stack (no FluentAssertions)
- Collision-safe `global::` Roslyn metadata indexing & deterministic scaffolding
- Context-window-safe two-agent loop using the existing unmodified CustomModelClient
- Scoped >90% BL & API Cobertura coverage gate, checkpointing, and audit reports
"""

from testgen.roslyn_pipeline.discovery import (
    RepoScanResult,
    classify_csproj,
    create_offline_xunit_test_project,
    derive_solution_root,
    discover_repo_projects,
)
from testgen.roslyn_pipeline.preflight import LOCKED_TEST_PACKAGES, PreflightError, run_preflight
from testgen.roslyn_pipeline.indexer import (
    parse_test_methods_roslyn,
    remove_test_methods_roslyn,
    run_roslyn_index,
)
from testgen.roslyn_pipeline.coverage import (
    CoverageSnapshot,
    MethodWorkItem,
    build_coverlet_scope_filters,
    build_work_queue,
    parse_cobertura_xml,
    run_baseline_coverage,
    run_scoped_coverage,
    run_final_threshold_gate,
)
from testgen.roslyn_pipeline.scaffolder import (
    AGENT_ANCHOR,
    inject_methods_at_anchor,
    scaffold_target_test_file,
)
from testgen.roslyn_pipeline.agents import (
    BuildAndCoverageAgent,
    TestGeneratorAgent,
    build_method_prompt,
)
from testgen.roslyn_pipeline.reporter import (
    PipelineCheckpoint,
    generate_coverage_reports,
)
from testgen.roslyn_pipeline.test_fixer import (
    FailingTestCase,
    TestFixResult,
    build_fix_prompt,
    discover_failing_tests,
    fix_failing_tests,
)

__all__ = [
    "AGENT_ANCHOR",
    "LOCKED_TEST_PACKAGES",
    "PreflightError",
    "CoverageSnapshot",
    "FailingTestCase",
    "MethodWorkItem",
    "PipelineCheckpoint",
    "RepoScanResult",
    "TestFixResult",
    "TestGeneratorAgent",
    "BuildAndCoverageAgent",
    "build_coverlet_scope_filters",
    "build_fix_prompt",
    "build_method_prompt",
    "build_work_queue",
    "classify_csproj",
    "create_offline_xunit_test_project",
    "derive_solution_root",
    "discover_failing_tests",
    "discover_repo_projects",
    "fix_failing_tests",
    "generate_coverage_reports",
    "inject_methods_at_anchor",
    "parse_cobertura_xml",
    "parse_test_methods_roslyn",
    "remove_test_methods_roslyn",
    "run_baseline_coverage",
    "run_final_threshold_gate",
    "run_preflight",
    "run_roslyn_index",
    "run_scoped_coverage",
    "scaffold_target_test_file",
]
