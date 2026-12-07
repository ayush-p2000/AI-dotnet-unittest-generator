"""
Dual-Agent Test Generation Loop (Method-by-Method + Fallback Verification)
=========================================================================
Builds deterministic test class structure from scanned metadata, processes ONE
entry method at a time (Author -> Critic -> Method Coverage Check -> Bounded
Repair/Fallback), locks passing regions, and runs final file-level verification.
"""

import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from testgen.author import AuthorAgent, ModelNotConfiguredError, ModelRateLimitError
from testgen.chunker import (
    MethodChunk,
    build_test_class_skeleton,
    detect_forbidden_libraries,
    ensure_usings_in_test_file,
    get_region_block,
    prioritize_methods,
    salvage_region_without_failing_tests,
    select_helper_methods,
    splice_method_region,
)
from testgen.context import ContextBuilder
from testgen.critic import CriticAgent, _get_project_lock
from testgen.logger import get_logger, log_critic_evaluation, log_file_final_summary
from testgen.memory import FileIterationMemory
from testgen.model_client import parse_bool_env, parse_int_env
from testgen.scaffold import add_project_references, get_installed_test_packages


class TestGenLoop:
    def __init__(
        self,
        context_builder: ContextBuilder,
        test_csproj: Path,
        model_name: Optional[str] = None,
        target_coverage_pct: float = 90.0,
        max_retries: int = 4,
        author_agent: Optional[AuthorAgent] = None,
        provider: Optional[str] = None,
    ):
        self.context_builder = context_builder
        self.test_csproj = Path(test_csproj).resolve()
        self.author = author_agent or AuthorAgent(model_name=model_name, provider=provider)
        self.critic = CriticAgent(
            test_csproj=self.test_csproj,
            target_coverage_pct=target_coverage_pct,
        )
        self.max_retries = max_retries
        self.target_coverage_pct = target_coverage_pct
        self.logger = get_logger()

    def get_test_file_path(self, target_file_name: str, sub_folder: str = "") -> Path:
        """Mirrors the directory structure of the target file inside the test project, ending with Test.cs."""
        test_dir = self.test_csproj.parent
        destination_dir = (test_dir / sub_folder) if sub_folder else test_dir
        destination_dir.mkdir(parents=True, exist_ok=True)
        stem = Path(target_file_name).stem
        return destination_dir / f"{stem}Test.cs"

    def _migrate_legacy_test_file(self, test_file_path: Path, stem: str, sub_folder: str) -> None:
        test_dir = self.test_csproj.parent
        legacy_nested_tests = test_file_path.parent / f"{stem}Tests.cs"
        legacy_flat_test = test_dir / f"{stem}Test.cs"
        legacy_flat_tests = test_dir / f"{stem}Tests.cs"

        if not test_file_path.exists():
            if legacy_nested_tests.exists():
                legacy_nested_tests.replace(test_file_path)
                self.logger.info(f"[MIGRATED] Renamed legacy test file '{legacy_nested_tests.name}' -> '{test_file_path.name}'")
            elif legacy_flat_test.exists() and legacy_flat_test != test_file_path:
                test_file_path.parent.mkdir(parents=True, exist_ok=True)
                legacy_flat_test.replace(test_file_path)
                self.logger.info(f"[MIGRATED] Moved '{legacy_flat_test.name}' into nested directory '{sub_folder}/'")
            elif legacy_flat_tests.exists() and legacy_flat_tests != test_file_path:
                test_file_path.parent.mkdir(parents=True, exist_ok=True)
                legacy_flat_tests.replace(test_file_path)
                self.logger.info(f"[MIGRATED] Moved and renamed '{legacy_flat_tests.name}' -> '{test_file_path.name}' in '{sub_folder}/'")

    def _auto_inject_missing_usings(
        self,
        test_code: str,
        file_context: Dict[str, Any],
        extra_missing_symbols: Optional[List[str]] = None,
    ) -> str:
        """
        Deterministically resolves missing PascalCase type names from `symbol_table` /
        multi-project references and adds their `using <Namespace>;` to `test_code`.
        """
        identifiers: Set[str] = set(extra_missing_symbols or [])
        identifiers.update(re.findall(r"\b[A-Z][A-Za-z0-9_]*\b", test_code))
        resolved_ns = self.context_builder.resolve_namespaces_for_identifiers(
            identifiers=identifiers,
            source_namespace=file_context.get("namespace"),
            usings=[*(file_context.get("usings") or []), *(file_context.get("global_usings") or [])],
            source_project=file_context.get("project_name"),
        )
        base_ns: List[str] = []
        if file_context.get("namespace"):
            base_ns.append(file_context["namespace"])
        for ns in resolved_ns:
            if ns not in base_ns:
                base_ns.append(ns)
        return ensure_usings_in_test_file(test_code, base_ns)

    def _auto_heal_missing_project_references(self, missing_symbols: Optional[List[str]]) -> bool:
        """
        Resolves missing type/namespace identifiers from the scan manifest and adds the
        owning project as a `<ProjectReference>` to the test project. This fixes
        CS0234/CS0246 errors caused by a missing project reference without an LLM retry.
        """
        if not missing_symbols:
            return False
        try:
            project_names = self.context_builder.resolve_projects_for_identifiers(set(missing_symbols))
        except Exception as exc:
            self.logger.warning(f"   [AUTO-HEAL] Could not resolve missing symbols to projects: {exc}")
            return False
        if not project_names:
            return False

        csproj_by_name = {
            p.get("project_name"): p.get("csproj")
            for p in self.context_builder.projects
            if p.get("project_name") and p.get("csproj")
        }
        candidates: List[Path] = []
        for project_name in project_names:
            csproj = csproj_by_name.get(project_name)
            if csproj:
                candidates.append(Path(csproj))
        if not candidates:
            return False

        added = add_project_references(self.test_csproj, candidates)
        if added:
            names = ", ".join(p.stem for p in added)
            self.logger.info(f"   [AUTO-HEAL] Added {len(added)} missing project reference(s): {names}")
            return True
        return False

    def _extract_class_fixture_preamble(self, skeleton_code: str) -> str:
        """Extracts class declaration + Mock fields + CreateSut helper from the test file for Author prompt."""
        lines = []
        for ln in skeleton_code.splitlines():
            if ln.strip().startswith("#region "):
                break
            lines.append(ln)
        return "\n".join(lines).strip()

    def _synthetic_forbidden_lib_eval(self, bad_libs: List[str], coverage_pct: float = 0.0) -> Dict[str, Any]:
        return {
            "status": "COMPILE_ERROR",
            "passed": False,
            "coverage_pct": coverage_pct,
            "total_lines": 0,
            "covered_lines": 0,
            "uncovered_lines": [],
            "target_met": False,
            "test_counts": {"total": 0, "passed": 0, "failed": 0, "skipped": 0, "duration_s": 0.0},
            "compile_errors": [
                f"error CS0246: Forbidden/uninstalled testing library referenced: {', '.join(bad_libs)}. "
                "Use ONLY Xunit, Moq, and FluentAssertions."
            ],
            "feedback_message": (
                f"Disallowed libraries used: {', '.join(bad_libs)}. "
                "Rewrite using ONLY xUnit ([Fact]/[Theory]), Moq (Mock<T>), and FluentAssertions."
            ),
            "raw_output": f"CS0246: Uninstalled library {', '.join(bad_libs)}",
        }

    def process_file(
        self,
        target_file_name_or_path: str,
        project_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Runs the Author/Critic test generation pipeline for a single source file."""
        file_start_time = time.time()
        context = self.context_builder.build_prompt_context(
            target_file_name_or_path,
            project_name=project_name,
        )
        target_file_name = context.get("file_name", "")
        target_full_path = context.get("full_path")
        sub_folder = context.get("sub_folder", "")
        test_file_path = self.get_test_file_path(target_file_name, sub_folder)
        stem = Path(target_file_name).stem

        main_csproj = Path(context["csproj"]) if context.get("csproj") else None
        installed_packages = get_installed_test_packages(self.test_csproj, main_csproj)

        self.logger.info(f"\n{'='*76}")
        self.logger.info(f"  TARGET FILE TO TEST: {target_file_name} (Project: {context.get('project_name', 'Unknown')}, Folder: '{sub_folder}')")
        self.logger.info(f"  Output Test File:    {test_file_path}")
        self.logger.info(f"  Target Coverage:     >={self.target_coverage_pct:.1f}%")
        self.logger.info(f"{'='*76}\n")

        self._migrate_legacy_test_file(test_file_path, stem, sub_folder)

        original_existing_code: Optional[str] = (
            test_file_path.read_text(encoding="utf-8", errors="ignore")
            if test_file_path.exists()
            else None
        )

        initial_coverage = 0.0
        baseline_eval: Optional[Dict[str, Any]] = None

        # Step 1: Evaluate existing test file baseline if present
        if test_file_path.exists() and test_file_path.stat().st_size > 50:
            self.logger.info(f"[FOUND] Existing test file found: {test_file_path}")
            self.logger.info("[INFO] Critic Agent evaluating existing tests baseline...")
            baseline_eval = self.critic.run_tests_and_evaluate(
                target_file_name,
                target_full_path=target_full_path,
            )
            initial_coverage = float(baseline_eval.get("coverage_pct", 0.0))
            log_critic_evaluation(target_file_name, 0, baseline_eval, self.target_coverage_pct)

            if baseline_eval.get("target_met"):
                self.logger.info(f"[ALREADY PASSED] Existing test file meets coverage target: {initial_coverage:.1f}% >= {self.target_coverage_pct}%\n")
                log_file_final_summary(
                    target_file=target_file_name,
                    test_file_path=str(test_file_path),
                    status="SUCCESS",
                    initial_cov=initial_coverage,
                    final_cov=initial_coverage,
                    iterations_used=0,
                    duration_sec=time.time() - file_start_time,
                    target_coverage_pct=self.target_coverage_pct,
                )
                return {
                    "file": target_file_name,
                    "test_file": str(test_file_path),
                    "status": "SUCCESS",
                    "coverage_pct": initial_coverage,
                    "iterations": 0,
                }

        # Step 2: Choose Method-by-Method Orchestration vs Whole-File Path
        # Method-by-method is the default and preferred path. Whole-file is only
        # used as a last resort when there are zero extractable methods or the
        # operator explicitly disables method batching AND no methods exist.
        method_batch_enabled = parse_bool_env("METHOD_BATCH_ENABLED", True)
        method_batch_min = parse_int_env(["METHOD_BATCH_MIN_METHODS"], 1)
        all_chunks: List[MethodChunk] = prioritize_methods(context.get("method_chunks") or [])
        entry_chunks = [c for c in all_chunks if c.is_public]
        if not entry_chunks and all_chunks:
            entry_chunks = list(all_chunks)

        can_method_batch = (
            method_batch_enabled
            and len(entry_chunks) >= method_batch_min
            and hasattr(self.author, "generate_method_tests")
        )

        if can_method_batch:
            self.logger.info(
                f"[MODE] Method-by-method generation: {len(entry_chunks)} entry method(s) "
                f"({len(all_chunks)} total method(s))"
            )
            return self._process_file_method_by_method(
                context=context,
                test_file_path=test_file_path,
                stem=stem,
                all_chunks=all_chunks,
                entry_chunks=entry_chunks,
                installed_packages=installed_packages,
                original_existing_code=original_existing_code,
                baseline_eval=baseline_eval,
                initial_coverage=initial_coverage,
                file_start_time=file_start_time,
            )

        # Fallback: whole-file path (no testable methods found, or method batching
        # explicitly disabled with zero methods). Log clearly so operators know why.
        self.logger.warning(
            "[MODE] Whole-file fallback: no entry methods detected or method batching "
            "disabled. Generating a single complete test file."
        )
        return self._process_file_whole(
            context=context,
            test_file_path=test_file_path,
            installed_packages=installed_packages,
            original_existing_code=original_existing_code,
            baseline_eval=baseline_eval,
            initial_coverage=initial_coverage,
            file_start_time=file_start_time,
        )

    def _process_file_method_by_method(
        self,
        context: Dict[str, Any],
        test_file_path: Path,
        stem: str,
        all_chunks: List[MethodChunk],
        entry_chunks: List[MethodChunk],
        installed_packages: List[str],
        original_existing_code: Optional[str],
        baseline_eval: Optional[Dict[str, Any]],
        initial_coverage: float,
        file_start_time: float,
    ) -> Dict[str, Any]:
        """
        Builds a deterministic `<Stem>Test.cs` skeleton and generates/repairs
        ONLY ONE entry method at a time until covered or bounded retries finish.
        """
        target_file_name = context["file_name"]
        target_full_path = context.get("full_path")

        max_total_methods = parse_int_env(["METHOD_BATCH_MAX_TOTAL_METHODS"], 7)
        max_method_source_chars = parse_int_env(["METHOD_BATCH_MAX_SOURCE_CHARS"], 10000)
        method_retries = parse_int_env(["METHOD_BATCH_MAX_RETRIES"], 3)
        allow_full_fallback = parse_bool_env("METHOD_REFINEMENT_FULL_FILE_FALLBACK", True)

        # Initialize clean class skeleton when starting fresh or if existing file has compile error/no valid class
        if original_existing_code and f"class {stem}Test" in original_existing_code and (not baseline_eval or baseline_eval.get("status") != "COMPILE_ERROR"):
            current_best_file_code = original_existing_code
            current_best_cov = initial_coverage if (baseline_eval and baseline_eval.get("passed")) else 0.0
            current_best_passed = bool(baseline_eval and baseline_eval.get("passed"))
        else:
            current_best_file_code = build_test_class_skeleton(context, stem)
            current_best_cov = 0.0
            current_best_passed = False
            test_file_path.write_text(current_best_file_code, encoding="utf-8")

        fixture_preamble = self._extract_class_fixture_preamble(current_best_file_code)
        total_llm_iterations = 0
        rate_limit_error: Optional[str] = None

        self.logger.info(
            f"[METHOD BATCH] Processing {len(entry_chunks)} entry method(s) one at a time "
            f"(max {method_retries} attempt(s)/method)..."
        )

        for m_idx, entry_chunk in enumerate(entry_chunks, 1):
            # Check if previous tests/baseline already covered this entry method cleanly
            if baseline_eval and baseline_eval.get("passed"):
                m_baseline = CriticAgent.evaluate_method_coverage(baseline_eval, entry_chunk, self.target_coverage_pct)
                if m_baseline["covered_enough"]:
                    self.logger.info(
                        f"[METHOD {m_idx}/{len(entry_chunks)}] `{entry_chunk.name}` already covered "
                        f"({m_baseline['coverage_pct']:.1f}%). Advancing to next method."
                    )
                    continue

            helper_chunks = select_helper_methods(
                entry_chunk,
                all_chunks,
                max_total_methods=max_total_methods,
                max_source_chars=max_method_source_chars,
            )
            method_dep_ctx = self.context_builder.build_method_prompt_context(
                context,
                entry_chunk,
                helper_chunks=helper_chunks,
            )

            # Ensure verified namespaces for this method are already imported in the class file
            current_best_file_code = ensure_usings_in_test_file(
                current_best_file_code,
                method_dep_ctx.get("dependency_namespaces", []),
            )
            test_file_path.write_text(current_best_file_code, encoding="utf-8")
            fixture_preamble = self._extract_class_fixture_preamble(current_best_file_code)

            pre_method_snapshot = current_best_file_code
            method_memory = FileIterationMemory(f"{stem}_{entry_chunk.region_key}")
            critic_feedback: Optional[Dict[str, Any]] = None
            current_region_code = get_region_block(current_best_file_code, entry_chunk.region_key)

            best_method_passing_file: Optional[str] = None
            best_method_passing_cov: float = current_best_cov
            best_method_compiling_file: Optional[str] = None
            best_method_compiling_cov: float = 0.0
            infra_error_abort = False

            self.logger.info(
                f"\n>>> [METHOD {m_idx}/{len(entry_chunks)}] Targeting `{entry_chunk.name}` "
                f"(Lines {entry_chunk.start_line}-{entry_chunk.end_line}, {len(helper_chunks)} local helper(s))..."
            )

            for attempt in range(1, method_retries + 1):
                total_llm_iterations += 1
                try:
                    ai_code = self.author.generate_method_tests(
                        file_context=context,
                        entry_chunk=entry_chunk,
                        helper_chunks=helper_chunks,
                        method_dep_context=method_dep_ctx,
                        fixture_preamble=fixture_preamble,
                        current_region_code=current_region_code,
                        critic_feedback=critic_feedback,
                        iteration=total_llm_iterations,
                        memory_prompt=method_memory.format_memory_prompt(),
                        installed_packages=installed_packages,
                    )
                except ModelNotConfiguredError:
                    method_memory.clear()
                    raise
                except ModelRateLimitError as e:
                    rate_limit_error = str(e)
                    self.logger.error(f"   [RATE LIMITED] Model quota/rate limit reached during `{entry_chunk.name}`: {e}")
                    break
                except Exception as e:
                    self.logger.warning(f"   [MODEL ERROR] Attempt {attempt}/{method_retries} for `{entry_chunk.name}` failed: {e}")
                    synth_err = {
                        "status": "MODEL_ERROR",
                        "passed": False,
                        "coverage_pct": 0.0,
                        "total_lines": 0,
                        "covered_lines": 0,
                        "uncovered_lines": [],
                        "target_met": False,
                        "test_counts": {"total": 0, "passed": 0, "failed": 0, "skipped": 0, "duration_s": 0.0},
                        "compile_errors": [],
                        "feedback_message": str(e),
                        "raw_output": str(e),
                    }
                    method_memory.record_iteration(attempt, current_region_code, synth_err)
                    critic_feedback = synth_err
                    continue

                has_tests = bool(ai_code and ("[Fact]" in ai_code or "[Theory]" in ai_code))
                if not has_tests:
                    self.logger.warning(f"   [INVALID CODE] Output for `{entry_chunk.name}` (attempt {attempt}/{method_retries}) lacked `[Fact]`/`[Theory]`.")
                    synth = {
                        "status": "NO_TESTS",
                        "passed": False,
                        "coverage_pct": 0.0,
                        "total_lines": 0,
                        "covered_lines": 0,
                        "uncovered_lines": [],
                        "target_met": False,
                        "test_counts": {"total": 0, "passed": 0, "failed": 0, "skipped": 0, "duration_s": 0.0},
                        "compile_errors": [],
                        "feedback_message": f"Output lacked `[Fact]` or `[Theory]` test methods for `{entry_chunk.name}`.",
                        "raw_output": "",
                    }
                    method_memory.record_iteration(attempt, current_region_code, synth)
                    critic_feedback = synth
                    continue

                bad_libs = detect_forbidden_libraries(ai_code)
                if bad_libs and attempt < method_retries:
                    synth_lib = self._synthetic_forbidden_lib_eval(bad_libs, coverage_pct=current_best_cov)
                    method_memory.record_iteration(attempt, ai_code, synth_lib)
                    critic_feedback = synth_lib
                    current_region_code = ai_code
                    continue

                self.logger.info(f"   [CRITIC] Splicing & evaluating `{entry_chunk.name}`...")
                try:
                    # Deterministically splice ONLY this method's #region into the verified snapshot
                    base_for_splice = pre_method_snapshot
                    candidate_file_code = splice_method_region(
                        base_for_splice,
                        entry_chunk.region_key,
                        ai_code,
                        test_class_name=f"{stem}Test",
                    )

                    # Proactively inject all known dependency namespaces before compiling
                    all_dep_namespaces = list(
                        dict.fromkeys(
                            [
                                *(method_dep_ctx.get("dependency_namespaces") or []),
                                *(context.get("dependency_namespaces") or []),
                                *(context.get("usings") or []),
                                *(context.get("global_usings") or []),
                            ]
                        )
                    )
                    candidate_file_code = ensure_usings_in_test_file(
                        candidate_file_code,
                        [ns for ns in all_dep_namespaces if ns],
                    )
                    candidate_file_code = self._auto_inject_missing_usings(candidate_file_code, context)

                    with _get_project_lock(self.test_csproj):
                        test_file_path.write_text(candidate_file_code, encoding="utf-8")

                        eval_result = self.critic.run_tests_and_evaluate(
                            target_file_name,
                            target_full_path=target_full_path,
                        )

                        # Deterministic namespace/type self-healing before burning an LLM retry
                        if eval_result.get("status") == "COMPILE_ERROR":
                            failure_cls = CriticAgent.classify_failure(eval_result)
                            if failure_cls["category"] in (
                                "COMPILE_NAMESPACE_TYPE",
                                "COMPILE_SIGNATURE_CONTRACT",
                            ) and failure_cls["missing_symbols"]:
                                healed = self._auto_inject_missing_usings(
                                    candidate_file_code,
                                    context,
                                    extra_missing_symbols=failure_cls["missing_symbols"],
                                )
                                if healed != candidate_file_code:
                                    self.logger.info(
                                        f"   [AUTO-HEAL] Injected missing namespace using(s) for: "
                                        f"{', '.join(failure_cls['missing_symbols'])}"
                                    )
                                    candidate_file_code = healed
                                    test_file_path.write_text(candidate_file_code, encoding="utf-8")
                                    eval_result = self.critic.run_tests_and_evaluate(
                                        target_file_name,
                                        target_full_path=target_full_path,
                                    )

                        # If the type is still missing, add the owning project reference from the scan manifest.
                        if eval_result.get("status") == "COMPILE_ERROR":
                            failure_cls = CriticAgent.classify_failure(eval_result)
                            if self._auto_heal_missing_project_references(
                                failure_cls.get("missing_symbols") or [],
                            ):
                                candidate_file_code = self._auto_inject_missing_usings(
                                    candidate_file_code,
                                    context,
                                    extra_missing_symbols=failure_cls.get("missing_symbols") or [],
                                )
                                test_file_path.write_text(candidate_file_code, encoding="utf-8")
                                eval_result = self.critic.run_tests_and_evaluate(
                                    target_file_name,
                                    target_full_path=target_full_path,
                                )

                        # Never leave an uncompilable candidate on disk for concurrent workers
                        if eval_result.get("status") == "COMPILE_ERROR":
                            test_file_path.write_text(pre_method_snapshot, encoding="utf-8")
                except Exception as eval_exc:
                    self.logger.warning(f"   [CRITIC ERROR] Evaluation failed for `{entry_chunk.name}`: {eval_exc}")
                    with _get_project_lock(self.test_csproj):
                        test_file_path.write_text(pre_method_snapshot, encoding="utf-8")
                    synth_eval_err = {
                        "status": "TEST_FAILURE",
                        "passed": False,
                        "coverage_pct": 0.0,
                        "total_lines": 0,
                        "covered_lines": 0,
                        "uncovered_lines": [],
                        "target_met": False,
                        "test_counts": {"total": 0, "passed": 0, "failed": 0, "skipped": 0, "duration_s": 0.0},
                        "compile_errors": [],
                        "test_failures": [f"Test splice/evaluation error: {eval_exc}"],
                        "feedback_message": f"Evaluation error: {eval_exc}",
                        "raw_output": str(eval_exc),
                    }
                    method_memory.record_iteration(attempt, current_region_code, synth_eval_err)
                    critic_feedback = synth_eval_err
                    continue

                log_critic_evaluation(target_file_name, total_llm_iterations, eval_result, self.target_coverage_pct)
                new_region_code = get_region_block(candidate_file_code, entry_chunk.region_key)
                method_memory.record_iteration(attempt, new_region_code or ai_code, eval_result)

                if eval_result.get("infra_error"):
                    self.logger.error(
                        f"   [INFRA ERROR] Stopping `{entry_chunk.name}` retries due to NuGet/SDK environment error. "
                        "Check NUGET_SOURCE_URL / Artifactory connectivity."
                    )
                    critic_feedback = dict(eval_result)
                    infra_error_abort = True
                    break

                file_cov = float(eval_result.get("coverage_pct", 0.0))
                status = eval_result.get("status", "UNKNOWN")
                passed_all = bool(eval_result.get("passed", False))
                m_cov = CriticAgent.evaluate_method_coverage(eval_result, entry_chunk, self.target_coverage_pct)

                if status not in ("COMPILE_ERROR", "NO_TESTS"):
                    if best_method_compiling_file is None or file_cov >= best_method_compiling_cov:
                        best_method_compiling_file = candidate_file_code
                        best_method_compiling_cov = file_cov
                    if passed_all and (best_method_passing_file is None or file_cov >= best_method_passing_cov):
                        best_method_passing_file = candidate_file_code
                        best_method_passing_cov = file_cov

                if passed_all and (m_cov["covered_enough"] or eval_result.get("target_met")):
                    self.logger.info(
                        f"   [METHOD COVERED] `{entry_chunk.name}` passed with {m_cov['coverage_pct']:.1f}% method coverage "
                        f"(Overall file: {file_cov:.1f}%)."
                    )
                    current_best_file_code = candidate_file_code
                    current_best_cov = file_cov
                    current_best_passed = True
                    baseline_eval = eval_result
                    break

                # Method needs repair/more coverage
                critic_feedback = dict(eval_result)
                critic_feedback["method_uncovered_lines"] = m_cov.get("uncovered_lines") or []
                current_region_code = method_memory.get_base_code_for_next_iteration(new_region_code or ai_code)

            else:
                # Method exhausted `method_retries` without fully meeting target
                if best_method_passing_file is not None:
                    self.logger.info(
                        f"   [METHOD PARTIAL] Keeping best passing tests for `{entry_chunk.name}` "
                        f"(File coverage: {best_method_passing_cov:.1f}%)."
                    )
                    current_best_file_code = best_method_passing_file
                    current_best_cov = best_method_passing_cov
                    current_best_passed = True
                    test_file_path.write_text(current_best_file_code, encoding="utf-8")
                elif best_method_compiling_file is not None and method_memory.records:
                    # Attempt targeted test-method salvage (remove only failing [Fact]/[Theory] tests in this region)
                    last_eval = critic_feedback or {}
                    fail_names = CriticAgent.classify_failure(last_eval).get("failed_test_names", [])
                    try:
                        salvaged = salvage_region_without_failing_tests(
                            best_method_compiling_file,
                            entry_chunk.region_key,
                            fail_names,
                        )
                    except Exception as salv_exc:
                        self.logger.warning(f"   [SALVAGE ERROR] Could not parse/salvage `{entry_chunk.name}`: {salv_exc}")
                        salvaged = None
                    if salvaged:
                        try:
                            with _get_project_lock(self.test_csproj):
                                test_file_path.write_text(salvaged, encoding="utf-8")
                            salv_eval = self.critic.run_tests_and_evaluate(target_file_name, target_full_path=target_full_path)
                        except Exception as salv_eval_exc:
                            self.logger.warning(f"   [SALVAGE EVAL ERROR] `{entry_chunk.name}` salvage failed: {salv_eval_exc}")
                            salv_eval = {"passed": False}
                        if salv_eval.get("passed"):
                            current_best_file_code = salvaged
                            current_best_cov = float(salv_eval.get("coverage_pct", 0.0))
                            current_best_passed = True
                            baseline_eval = salv_eval
                            self.logger.info(
                                f"   [SALVAGED METHOD] Removed failing test(s) from `{entry_chunk.name}`; "
                                f"remaining tests pass ({current_best_cov:.1f}% file coverage)."
                            )
                        else:
                            current_best_file_code = pre_method_snapshot
                            test_file_path.write_text(pre_method_snapshot, encoding="utf-8")
                            self.logger.warning(f"   [ROLLBACK METHOD] Restored pre-method snapshot after `{entry_chunk.name}` salvage failed.")
                    else:
                        current_best_file_code = pre_method_snapshot
                        test_file_path.write_text(pre_method_snapshot, encoding="utf-8")
                        self.logger.warning(f"   [ROLLBACK METHOD] `{entry_chunk.name}` did not pass; rolled back cleanly.")
                else:
                    current_best_file_code = pre_method_snapshot
                    test_file_path.write_text(pre_method_snapshot, encoding="utf-8")
                    self.logger.warning(f"   [ROLLBACK METHOD] `{entry_chunk.name}` failed to compile; rolled back to safe baseline.")

            method_memory.clear()
            if rate_limit_error or infra_error_abort:
                break

        # Final File Verification & Bounded Whole-File Resolve Pass
        if rate_limit_error:
            test_file_path.write_text(current_best_file_code, encoding="utf-8")
            log_file_final_summary(
                target_file=target_file_name,
                test_file_path=str(test_file_path),
                status="RATE_LIMITED",
                initial_cov=initial_coverage,
                final_cov=current_best_cov,
                iterations_used=total_llm_iterations,
                duration_sec=time.time() - file_start_time,
                target_coverage_pct=self.target_coverage_pct,
            )
            return {
                "file": target_file_name,
                "test_file": str(test_file_path),
                "status": "RATE_LIMITED",
                "coverage_pct": current_best_cov,
                "iterations": total_llm_iterations,
                "error": rate_limit_error,
            }

        # Bounded full-file fallback resolve pass if target not yet met and fallback enabled
        has_any_test_attr = "[Fact]" in current_best_file_code or "[Theory]" in current_best_file_code
        if not original_existing_code and not has_any_test_attr:
            if test_file_path.exists():
                try:
                    test_file_path.unlink(missing_ok=True)
                except Exception:
                    pass
            log_file_final_summary(
                target_file=target_file_name,
                test_file_path="",
                status="ERROR",
                initial_cov=initial_coverage,
                final_cov=0.0,
                iterations_used=total_llm_iterations,
                duration_sec=time.time() - file_start_time,
                target_coverage_pct=self.target_coverage_pct,
            )
            return {
                "file": target_file_name,
                "test_file": "",
                "status": "ERROR",
                "coverage_pct": 0.0,
                "iterations": total_llm_iterations,
            }

        self.logger.info(f"\n>>> [FINAL RESOLVE CHECK] Verifying full test suite for {target_file_name}...")
        test_file_path.write_text(current_best_file_code, encoding="utf-8")
        final_eval = self.critic.run_tests_and_evaluate(target_file_name, target_full_path=target_full_path)
        log_critic_evaluation(target_file_name, total_llm_iterations, final_eval, self.target_coverage_pct)
        final_cov = float(final_eval.get("coverage_pct", 0.0))
        final_passed = bool(final_eval.get("passed", False))

        # Bounded full-file fallback resolve pass if target not yet met and fallback enabled
        skip_resolve_for_infra = bool(final_eval.get("infra_error"))
        if not final_eval.get("target_met") and allow_full_fallback and self.max_retries > 0 and not skip_resolve_for_infra:
            resolve_budget = min(2, self.max_retries)
            self.logger.info(
                f"[RESOLVE PASS] Running up to {resolve_budget} full-file resolve iteration(s) "
                f"(Current: {final_cov:.1f}%, Target: >={self.target_coverage_pct:.1f}%)..."
            )
            resolve_res = self._process_file_whole(
                context=context,
                test_file_path=test_file_path,
                installed_packages=installed_packages,
                original_existing_code=current_best_file_code,
                baseline_eval=final_eval,
                initial_coverage=initial_coverage,
                file_start_time=file_start_time,
                override_retries=resolve_budget,
                prior_iterations=total_llm_iterations,
                skip_initial_eval=True,
            )
            return resolve_res

        if final_eval.get("target_met"):
            final_status = "SUCCESS"
        elif final_passed and final_eval.get("test_counts", {}).get("total", 0) > 0:
            final_status = "PARTIAL_SUCCESS"
        elif final_eval.get("status") == "COMPILE_ERROR":
            final_status = "COMPILE_ERROR"
        else:
            final_status = "TESTS_FAILED"

        log_file_final_summary(
            target_file=target_file_name,
            test_file_path=str(test_file_path),
            status=final_status,
            initial_cov=initial_coverage,
            final_cov=final_cov if final_passed else current_best_cov,
            iterations_used=total_llm_iterations,
            duration_sec=time.time() - file_start_time,
            target_coverage_pct=self.target_coverage_pct,
        )

        return {
            "file": target_file_name,
            "test_file": str(test_file_path),
            "status": final_status,
            "coverage_pct": final_cov if final_passed else current_best_cov,
            "iterations": total_llm_iterations,
        }

    def _process_file_whole(
        self,
        context: Dict[str, Any],
        test_file_path: Path,
        installed_packages: List[str],
        original_existing_code: Optional[str],
        baseline_eval: Optional[Dict[str, Any]],
        initial_coverage: float,
        file_start_time: float,
        override_retries: Optional[int] = None,
        prior_iterations: int = 0,
        skip_initial_eval: bool = False,
    ) -> Dict[str, Any]:
        """Whole-file Author/Critic loop (used when method batching is disabled, 0 methods exist, or during final resolve pass)."""
        target_file_name = context["file_name"]
        target_full_path = context.get("full_path")
        retries = override_retries if override_retries is not None else self.max_retries

        file_memory = FileIterationMemory(target_file_name)
        critic_feedback: Optional[Dict[str, Any]] = None
        previous_code: Optional[str] = None

        best_passing_code: Optional[str] = None
        best_passing_coverage: float = 0.0
        best_passing_iteration: int = 0

        best_compiling_code: Optional[str] = None
        best_compiling_coverage: float = 0.0
        best_compiling_iteration: int = 0

        if baseline_eval is not None and original_existing_code:
            cov = float(baseline_eval.get("coverage_pct", 0.0))
            file_memory.record_iteration(0, original_existing_code, baseline_eval)
            if baseline_eval.get("status") not in ("COMPILE_ERROR", "NO_TESTS"):
                best_compiling_code = original_existing_code
                best_compiling_coverage = cov
                best_compiling_iteration = 0
            if baseline_eval.get("passed", False):
                best_passing_code = original_existing_code
                best_passing_coverage = cov
                best_passing_iteration = 0
            critic_feedback = baseline_eval
            previous_code = original_existing_code
            if not skip_initial_eval:
                self.logger.info(f"[REFINE NEEDED] Existing tests have status: {baseline_eval['status']} ({cov:.1f}% coverage).")

        def current_best_coverage() -> float:
            if best_passing_code is not None:
                return best_passing_coverage
            if best_compiling_code is not None:
                return best_compiling_coverage
            return initial_coverage

        for step in range(1, retries + 1):
            iteration = prior_iterations + step
            action_desc = "refining existing test cases" if previous_code else "writing test cases from scratch"
            self.logger.info(f"\n>>> [ITERATION {step}/{retries}] Author Agent ({self.author.provider.title()}: {self.author.model_name}) {action_desc}...")
            try:
                test_code = self.author.generate_tests(
                    context=context,
                    critic_feedback=critic_feedback,
                    previous_code=previous_code,
                    iteration=iteration,
                    memory_prompt=file_memory.format_memory_prompt(),
                    installed_packages=installed_packages,
                )
            except ModelNotConfiguredError:
                file_memory.clear()
                raise
            except ModelRateLimitError as e:
                best_cov = current_best_coverage()
                self.logger.error(f"   [RATE LIMITED] Model quota/rate limit reached: {e}")
                log_file_final_summary(
                    target_file=target_file_name,
                    test_file_path=str(test_file_path) if test_file_path.exists() else "",
                    status="RATE_LIMITED",
                    initial_cov=initial_coverage,
                    final_cov=best_cov,
                    iterations_used=iteration - 1,
                    duration_sec=time.time() - file_start_time,
                    target_coverage_pct=self.target_coverage_pct,
                )
                file_memory.clear()
                return {
                    "file": target_file_name,
                    "test_file": str(test_file_path) if test_file_path.exists() else "",
                    "status": "RATE_LIMITED",
                    "coverage_pct": best_cov,
                    "iterations": iteration - 1,
                    "error": str(e),
                }
            except Exception as e:
                self.logger.warning(f"   [MODEL ERROR] Iteration {step}/{retries} for `{target_file_name}` failed: {e}")
                synth_err = {
                    "status": "MODEL_ERROR",
                    "passed": False,
                    "coverage_pct": current_best_coverage(),
                    "total_lines": 0,
                    "covered_lines": 0,
                    "uncovered_lines": [],
                    "target_met": False,
                    "test_counts": {"total": 0, "passed": 0, "failed": 0, "skipped": 0, "duration_s": 0.0},
                    "compile_errors": [],
                    "feedback_message": str(e),
                    "raw_output": str(e),
                }
                file_memory.record_iteration(step, previous_code or "", synth_err)
                critic_feedback = synth_err
                continue

            is_valid_csharp = bool(test_code and ("class " in test_code or "namespace " in test_code))
            if not is_valid_csharp:
                self.logger.warning(f"   [INVALID CODE] Author Agent response on iteration {iteration} did not contain a valid C# class definition.")
                if previous_code and ("class " in previous_code or "namespace " in previous_code):
                    self.logger.warning("   [RECOVERY] Preserving previous test code instead of overwriting with invalid output.")
                    test_code = previous_code
                else:
                    eval_result = {
                        "status": "COMPILE_ERROR",
                        "passed": False,
                        "coverage_pct": 0.0,
                        "total_lines": 0,
                        "covered_lines": 0,
                        "uncovered_lines": [],
                        "target_met": False,
                        "test_counts": {"total": 0, "passed": 0, "failed": 0, "skipped": 0, "duration_s": 0.0},
                        "compile_errors": ["Generated output was empty or did not contain a valid C# test class."],
                        "feedback_message": "Your previous output was empty or missing a valid C# `namespace` / `class`. Output a complete xUnit test file inside ```csharp ... ```.",
                        "raw_output": "",
                    }
                    file_memory.record_iteration(step, test_code or "", eval_result)
                    critic_feedback = eval_result
                    continue

            test_code = self._auto_inject_missing_usings(test_code, context)

            # Proactively inject all known dependency namespaces before compiling.
            all_dep_namespaces = list(
                dict.fromkeys(
                    [
                        *(context.get("dependency_namespaces") or []),
                        *(context.get("usings") or []),
                        *(context.get("global_usings") or []),
                    ]
                )
            )
            for ns in all_dep_namespaces:
                if ns:
                    test_code = ensure_usings_in_test_file(test_code, [ns])

            test_file_path.write_text(test_code, encoding="utf-8")

            self.logger.info(f">>> [ITERATION {step}/{retries}] Critic Agent executing tests & measuring coverage...")
            eval_result = self.critic.run_tests_and_evaluate(
                target_file_name,
                target_full_path=target_full_path,
            )

            if eval_result.get("status") == "COMPILE_ERROR":
                failure_cls = CriticAgent.classify_failure(eval_result)
                if failure_cls["category"] in (
                    "COMPILE_NAMESPACE_TYPE",
                    "COMPILE_SIGNATURE_CONTRACT",
                ) and failure_cls["missing_symbols"]:
                    healed = self._auto_inject_missing_usings(
                        test_code,
                        context,
                        extra_missing_symbols=failure_cls["missing_symbols"],
                    )
                    if healed != test_code:
                        test_code = healed
                        test_file_path.write_text(test_code, encoding="utf-8")
                        eval_result = self.critic.run_tests_and_evaluate(
                            target_file_name,
                            target_full_path=target_full_path,
                        )

                # If the type is still missing, add the owning project reference from the scan manifest.
                if eval_result.get("status") == "COMPILE_ERROR":
                    failure_cls = CriticAgent.classify_failure(eval_result)
                    if self._auto_heal_missing_project_references(
                        failure_cls.get("missing_symbols") or [],
                    ):
                        test_code = self._auto_inject_missing_usings(
                            test_code,
                            context,
                            extra_missing_symbols=failure_cls.get("missing_symbols") or [],
                        )
                        test_file_path.write_text(test_code, encoding="utf-8")
                        eval_result = self.critic.run_tests_and_evaluate(
                            target_file_name,
                            target_full_path=target_full_path,
                        )

            status = eval_result["status"]
            coverage = float(eval_result.get("coverage_pct", 0.0))

            log_critic_evaluation(target_file_name, iteration, eval_result, self.target_coverage_pct)
            file_memory.record_iteration(step, test_code, eval_result)

            passed_all = bool(eval_result.get("passed", False))
            if status not in ("COMPILE_ERROR", "NO_TESTS"):
                if coverage >= best_compiling_coverage or best_compiling_code is None:
                    best_compiling_coverage = coverage
                    best_compiling_code = test_code
                    best_compiling_iteration = step

                if passed_all and (coverage >= best_passing_coverage or best_passing_code is None):
                    best_passing_coverage = coverage
                    best_passing_code = test_code
                    best_passing_iteration = step

            if eval_result["target_met"]:
                file_memory.clear()
                self.logger.info(f"\n[TARGET MET] Coverage: {coverage:.1f}% >= {self.target_coverage_pct}% achieved on iteration {iteration}!")
                log_file_final_summary(
                    target_file=target_file_name,
                    test_file_path=str(test_file_path),
                    status="SUCCESS",
                    initial_cov=initial_coverage,
                    final_cov=coverage,
                    iterations_used=iteration,
                    duration_sec=time.time() - file_start_time,
                    target_coverage_pct=self.target_coverage_pct,
                )
                return {
                    "file": target_file_name,
                    "test_file": str(test_file_path),
                    "status": "SUCCESS",
                    "coverage_pct": coverage,
                    "iterations": iteration,
                }

            self.logger.info(f"[RETRY SCHEDULED] Status: {status} | Coverage: {coverage:.1f}% (Best passing: {best_passing_coverage:.1f}%)")
            critic_feedback = eval_result
            previous_code = file_memory.get_base_code_for_next_iteration(test_code)

        best_code_to_restore: Optional[str] = None
        best_cov_final: float = 0.0
        best_iter_final: int = 0
        is_fully_passing = False

        if best_passing_code is not None:
            best_code_to_restore = best_passing_code
            best_cov_final = best_passing_coverage
            best_iter_final = best_passing_iteration
            is_fully_passing = True
        elif best_compiling_code is not None:
            best_code_to_restore = best_compiling_code
            best_cov_final = best_compiling_coverage
            best_iter_final = best_compiling_iteration
            is_fully_passing = False

        total_iters_used = prior_iterations + retries
        self.logger.info(f"\n[MAX RETRIES REACHED] Finished {retries} iteration(s). Best achieved passing coverage: {best_passing_coverage:.1f}%")

        final_status = "TESTS_FAILED"
        if best_code_to_restore and test_file_path.exists():
            current_on_disk = test_file_path.read_text(encoding="utf-8", errors="ignore")
            if current_on_disk != best_code_to_restore:
                test_file_path.write_text(best_code_to_restore, encoding="utf-8")
                pass_label = "all tests passed" if is_fully_passing else "compiling with test failures"
                self.logger.info(
                    f"   [RESTORE TO BEST] Restored best test code ({best_cov_final:.1f}% coverage, {pass_label}, from iteration {best_iter_final}) to '{test_file_path.name}'."
                )
            if is_fully_passing and best_cov_final >= self.target_coverage_pct:
                final_status = "SUCCESS"
            elif is_fully_passing:
                final_status = "PARTIAL_SUCCESS"
            else:
                final_status = "TESTS_FAILED"
        elif not best_code_to_restore:
            if original_existing_code:
                test_file_path.write_text(original_existing_code, encoding="utf-8")
                self.logger.warning(f"   [REVERT TO ORIGINAL] Reverted '{test_file_path.name}' to original pre-run code.")
            else:
                self.logger.warning(
                    f"   [NOTIFICATION] Test file '{test_file_path.name}' retained on disk with compilation issues for review."
                )
            final_status = "COMPILE_ERROR"

        log_file_final_summary(
            target_file=target_file_name,
            test_file_path=str(test_file_path) if test_file_path.exists() else "",
            status=final_status,
            initial_cov=initial_coverage,
            final_cov=best_cov_final,
            iterations_used=total_iters_used,
            duration_sec=time.time() - file_start_time,
            target_coverage_pct=self.target_coverage_pct,
        )

        file_memory.clear()

        return {
            "file": target_file_name,
            "test_file": str(test_file_path) if test_file_path.exists() else "",
            "status": final_status,
            "coverage_pct": best_cov_final,
            "iterations": total_iters_used,
        }
