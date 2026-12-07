"""
testgen.memory
File & Method Iteration Memory Cache for Unit Test Generation & Refinement.
Tracks generation history, detects regressions, provides bounded memory context
to AuthorAgent, and rolls back poisoned code to the best-known baseline.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from testgen.model_client import parse_int_env


@dataclass
class IterationRecord:
    iteration: int
    code: str
    status: str
    coverage_pct: float
    passed: bool
    total_tests: int = 0
    passed_tests: int = 0
    failed_tests: int = 0
    failures: List[str] = field(default_factory=list)
    compile_errors: List[str] = field(default_factory=list)


class FileIterationMemory:
    """
    In-memory cache of iteration results for a target file or single method scope.
    """

    def __init__(self, target_file: str):
        self.target_file = target_file
        self.records: List[IterationRecord] = []
        self.last_rollback_from: Optional[int] = None
        self.last_rollback_to: Optional[int] = None

    def record_iteration(
        self,
        iteration: int,
        code: str,
        eval_result: Dict[str, Any],
    ) -> None:
        test_counts = eval_result.get("test_counts") or {}
        self.records.append(
            IterationRecord(
                iteration=iteration,
                code=code,
                status=eval_result.get("status", "UNKNOWN"),
                coverage_pct=float(eval_result.get("coverage_pct", 0.0)),
                passed=bool(eval_result.get("passed", False)),
                total_tests=int(test_counts.get("total", 0)),
                passed_tests=int(test_counts.get("passed", 0)),
                failed_tests=int(test_counts.get("failed", 0)),
                failures=(eval_result.get("test_failures") or [])[:5],
                compile_errors=(eval_result.get("compile_errors") or [])[:5],
            )
        )

    def get_best_record(self) -> Optional[IterationRecord]:
        """Returns the record with highest coverage among 100% passing versions, or highest compiling version."""
        passing = [r for r in self.records if r.passed]
        if passing:
            return max(passing, key=lambda r: (r.coverage_pct, r.passed_tests))
        compiling = [r for r in self.records if r.status not in ("COMPILE_ERROR", "NO_TESTS")]
        if compiling:
            return max(compiling, key=lambda r: (r.coverage_pct, r.passed_tests, -r.failed_tests))
        return self.records[-1] if self.records else None

    def get_base_code_for_next_iteration(self, current_code: str) -> str:
        """
        Determines the base code for the next iteration.
        If the latest iteration caused a regression (compile error, 0 tests, 0% coverage
        after positive coverage, or broke previously passing tests with lower coverage),
        rolls back to the best-known record and tracks the rollback for `format_memory_prompt`.
        """
        self.last_rollback_from = None
        self.last_rollback_to = None

        if len(self.records) < 2:
            return current_code

        latest = self.records[-1]
        best = self.get_best_record()
        if not best or best.iteration == latest.iteration or not best.code:
            return current_code

        is_regression = (
            (latest.coverage_pct == 0.0 and best.coverage_pct > 0.0)
            or (latest.status == "COMPILE_ERROR" and best.status != "COMPILE_ERROR")
            or (latest.status == "NO_TESTS" and best.status != "NO_TESTS")
            or (latest.passed_tests < best.passed_tests and latest.coverage_pct < best.coverage_pct)
        )

        if is_regression:
            self.last_rollback_from = latest.iteration
            self.last_rollback_to = best.iteration
            return best.code

        return current_code

    def format_memory_prompt(self) -> str:
        """
        Builds a concise summary of recent attempts for the Author prompt,
        bounded by `ITERATION_MEMORY_MAX_RECORDS` and `ITERATION_MEMORY_MAX_CHARS`.
        Only emits a rollback notice when `get_base_code_for_next_iteration` actually rolled back.
        """
        if not self.records:
            return ""

        max_records = parse_int_env(["ITERATION_MEMORY_MAX_RECORDS"], 2)
        max_chars = parse_int_env(["ITERATION_MEMORY_MAX_CHARS"], 1800)

        best = self.get_best_record()
        recent_records = self.records[-max_records:] if max_records > 0 else self.records

        lines = [
            "### ITERATION MEMORY CACHE (Lessons Learned from Previous Attempts):",
            "Review what was previously attempted to avoid repeating past errors:",
        ]

        for r in recent_records:
            is_best = " [BEST VERSION]" if best and r.iteration == best.iteration else ""
            summary = (
                f"- Iteration {r.iteration}: Status={r.status}, Coverage={r.coverage_pct:.1f}%, "
                f"Tests={r.passed_tests}/{r.total_tests} passed{is_best}"
            )
            if r.failures:
                first_fail = r.failures[0].splitlines()[0] if r.failures[0] else ""
                summary += f" | Issue: {first_fail[:120]}"
            elif r.compile_errors:
                first_err = r.compile_errors[0] if r.compile_errors else ""
                summary += f" | Compiler: {first_err[:120]}"
            lines.append(summary)

        if self.last_rollback_from is not None and self.last_rollback_to is not None and best:
            lines.append(
                f"\n[REGRESSION NOTICE] Iteration {self.last_rollback_from} caused a regression. "
                f"The base code below has been ROLLED BACK to Iteration {self.last_rollback_to} "
                f"({best.coverage_pct:.1f}% coverage). Build upon Iteration {self.last_rollback_to} "
                f"and avoid repeating the changes that broke Iteration {self.last_rollback_from}."
            )

        out = "\n".join(lines)
        if max_chars > 0 and len(out) > max_chars:
            out = out[:max_chars] + "\n// ... [Memory trimmed]"
        return out

    def clear(self) -> None:
        """Clears the iteration cache once generation completes."""
        self.records.clear()
        self.last_rollback_from = None
        self.last_rollback_to = None
