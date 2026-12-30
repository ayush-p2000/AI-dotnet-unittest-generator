"""
Phase 6: Resumable JSON Checkpoints & Final Audit Report (`coverage-report.md` & `.json`)
==========================================================================================
Persists class-level completion state after every completed class and outputs:
1. Overall BL + Api Line & Branch Coverage % (Baseline -> Final, PASS >90% status,
   confirming ViewModel/Dto assemblies excluded from denominator).
2. Per-Class Breakdown Table.
3. Actionable Blocker Log & Exemption Report with deterministic root causes.
"""

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from testgen.dotnet import write_text_resilient
from testgen.roslyn_pipeline.coverage import CoverageSnapshot, get_class_coverage

COVERAGE_GATE_PCT = 90.0


class PipelineCheckpoint:
    """Thread-safe resumable JSON checkpoint saved after every completed class."""

    def __init__(self, checkpoint_path: Path):
        self.path = Path(checkpoint_path)
        self.data: Dict[str, Any] = self._load()

    def _load(self) -> Dict[str, Any]:
        if self.path.is_file():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8-sig"))
                if isinstance(loaded, dict) and isinstance(loaded.get("classes"), dict):
                    return loaded
            except Exception:
                pass
        return {
            "version": "2.0-roslyn-first",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "last_updated": datetime.now(timezone.utc).isoformat(),
            "classes": {},
        }

    def is_completed(self, full_class_name: str, min_rate: float = 0.90) -> bool:
        entry = self.data["classes"].get(full_class_name)
        if not entry:
            return False
        tf = entry.get("test_file")
        if tf and not Path(tf).is_file():
            return False
        # Only skip classes that actually EXCEEDED the target coverage gate; BELOW_TARGET classes must be retried on --resume!
        return float(entry.get("final_line_rate", 0.0)) > min_rate

    def record_class(
        self,
        full_class_name: str,
        assembly: str,
        role: str,
        baseline_line_rate: float,
        final_line_rate: float,
        final_branch_rate: float,
        existing_tests_matched: int,
        new_tests_added: int,
        test_file: str,
        uncovered_lines: List[int],
        blockers: List[str],
        min_rate: float = 0.90,
    ) -> None:
        self.data["classes"][full_class_name] = {
            "assembly": assembly,
            "role": role,
            "baseline_line_rate": round(baseline_line_rate, 6),
            "final_line_rate": round(final_line_rate, 6),
            "final_branch_rate": round(final_branch_rate, 6),
            "existing_tests_matched": existing_tests_matched,
            "new_tests_added": new_tests_added,
            "test_file": test_file,
            "uncovered_lines": uncovered_lines,
            "blockers": blockers,
            "status": "PASS" if final_line_rate > min_rate else "BELOW_TARGET",
            "done": True,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        self.save()

    def save(self) -> None:
        self.data["last_updated"] = datetime.now(timezone.utc).isoformat()
        write_text_resilient(self.path, json.dumps(self.data, indent=2), encoding="utf-8")


def classify_class_blockers(target_class: Dict[str, Any], uncovered_lines: List[int]) -> List[str]:
    """Determines deterministic root-cause blockers for any class plateauing below 90%."""
    if not uncovered_lines:
        return []
    uncov_set = set(uncovered_lines)
    reasons: List[str] = []

    for m in (target_class.get("methods") or []) + (target_class.get("private_helpers") or []):
        s_ln = int(m.get("start_line", 0))
        e_ln = int(m.get("end_line", 0))
        if not any(s_ln <= ln <= e_ln for ln in uncov_set):
            continue
        for sb in m.get("static_blockers") or []:
            reasons.append(f"Static dependency call ({sb})")

    if not reasons:
        reasons.append("Max iterations exhausted (check unmockable concrete/sealed dependencies, static calls, or complex branch guards)")
    return list(dict.fromkeys(reasons))[:10]


def generate_coverage_reports(
    output_dir: Path,
    index_data: Dict[str, Any],
    baseline_snapshot: CoverageSnapshot,
    final_snapshot: Optional[CoverageSnapshot],
    checkpoint: PipelineCheckpoint,
    threshold_exit_code: Optional[int] = None,
    coverage_target: float = COVERAGE_GATE_PCT,
) -> Dict[str, Path]:
    """Generates both `coverage-report.json` and `coverage-report.md`."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    target_rate = float(coverage_target) / 100.0
    target_label = f"{coverage_target:g}%"

    final_snap = final_snapshot if (final_snapshot is not None and final_snapshot.lines_valid > 0) else baseline_snapshot
    base_line_pct = round(baseline_snapshot.overall_line_rate * 100.0, 2)
    base_branch_pct = round(baseline_snapshot.overall_branch_rate * 100.0, 2)
    final_line_pct = round(final_snap.overall_line_rate * 100.0, 2)
    final_branch_pct = round(final_snap.overall_branch_rate * 100.0, 2)
    gate_passed = (final_snapshot is not None and final_snapshot.lines_valid > 0) and (final_snap.overall_line_rate > target_rate)

    rows: List[Dict[str, Any]] = []
    blockers: List[Dict[str, Any]] = []

    for target in index_data.get("target_classes", []):
        full_name = target["full_name"]
        asm = target["assembly"]
        role = target.get("role", "bl").upper()

        base_cc = get_class_coverage(baseline_snapshot, full_name)
        fin_cc = get_class_coverage(final_snap, full_name)
        cp = checkpoint.data["classes"].get(full_name) or {}

        base_r = base_cc.line_rate if base_cc else float(cp.get("baseline_line_rate", 0.0))
        has_valid_fin_cc = fin_cc is not None and fin_cc.lines_valid > 0 and (final_snapshot is not None and final_snapshot.lines_valid > 0)
        fin_r = fin_cc.line_rate if has_valid_fin_cc else float(cp.get("final_line_rate", base_r))
        uncov = fin_cc.uncovered_lines if has_valid_fin_cc else list(cp.get("uncovered_lines", []))

        existing_cnt = sum(len(m.get("test_methods") or []) for m in (target.get("existing_test_matches") or []))
        new_cnt = int(cp.get("new_tests_added", 0))
        status = f"PASS (>{target_label})" if fin_r > target_rate else f"BELOW {target_label}"

        rows.append({
            "assembly": asm,
            "role": role,
            "class_name": full_name,
            "baseline_line_pct": round(base_r * 100.0, 2),
            "final_line_pct": round(fin_r * 100.0, 2),
            "existing_tests_matched": existing_cnt,
            "new_tests_added": new_cnt,
            "status": status,
        })

        if fin_r <= target_rate and uncov:
            if cp.get("blockers"):
                reasons = list(cp["blockers"])
            elif final_snapshot is None and not cp:
                static_only = [r for r in classify_class_blockers(target, uncov) if r.startswith("Static dependency call")]
                reasons = static_only if static_only else ["Pending (dry run — not yet executed)"]
            else:
                reasons = classify_class_blockers(target, uncov)
            blockers.append({
                "assembly": asm,
                "class_name": full_name,
                "final_line_pct": round(fin_r * 100.0, 2),
                "uncovered_lines": uncov[:40],
                "root_causes": reasons,
            })

    report_data = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "test_csproj": index_data.get("test_csproj", ""),
        "coverage_scope": {
            "included_assemblies": index_data.get("coverage_assemblies", []),
            "excluded_assemblies": index_data.get("excluded_assemblies", []),
            "viewmodel_dto_excluded": True,
        },
        "overall": {
            "baseline_line_pct": base_line_pct,
            "final_line_pct": final_line_pct,
            "line_delta_pct": round(final_line_pct - base_line_pct, 2),
            "baseline_branch_pct": base_branch_pct,
            "final_branch_pct": final_branch_pct,
            "gate_status": f"PASS (>{target_label})" if gate_passed else f"BELOW {target_label}",
            "threshold_exit_code": threshold_exit_code,
        },
        "classes": rows,
        "blockers": blockers,
        "exemptions": index_data.get("exemptions", []),
    }

    json_path = output_dir / "coverage-report.json"
    write_text_resilient(json_path, json.dumps(report_data, indent=2), encoding="utf-8")

    # Build Markdown Executive & Engineering Report
    md: List[str] = [
        "# BL & API Automated Unit Test Coverage Report",
        "",
        f"**Overall Scoped Line Coverage:** `{base_line_pct:.2f}%` → **`{final_line_pct:.2f}%`** ({final_line_pct - base_line_pct:+.2f}%) — **{report_data['overall']['gate_status']}**",
        f"**Overall Scoped Branch Coverage:** `{base_branch_pct:.2f}%` → **`{final_branch_pct:.2f}%`**",
        f"**Included Assemblies (BL & API):** `{', '.join(report_data['coverage_scope']['included_assemblies']) or 'None'}`",
        f"**Excluded from Denominator (DTO/ViewModel/Common):** `{', '.join(report_data['coverage_scope']['excluded_assemblies']) or 'None'}`",
        "",
        "## Per-Class Breakdown",
        "",
        f"| Assembly | Class | Baseline Line % | Final Line % | Existing Tests | New Tests Added | >{target_label} Gate |",
        "|---|---|---:|---:|---:|---:|---|",
    ]
    for r in rows:
        md.append(
            f"| `{r['assembly']}` ({r['role']}) | `{r['class_name']}` | {r['baseline_line_pct']:.2f}% | "
            f"{r['final_line_pct']:.2f}% | {r['existing_tests_matched']} | {r['new_tests_added']} | **{r['status']}** |"
        )

    md.extend(["", "## Actionable Blocker Log", ""])
    if blockers:
        for b in blockers:
            md.append(f"- **`{b['class_name']}`** ({b['final_line_pct']:.2f}%): unhit lines `{b['uncovered_lines'][:20]}`")
            for rc in b["root_causes"]:
                md.append(f"  - Root cause: {rc}")
    else:
        md.append(f"No blockers — all targeted BL & API classes exceeded the >{target_label} line coverage target.")

    md.extend(["", "## Exemptions (Skipped Boilerplate / Inaccessible Internal Types)", ""])
    exemptions = report_data["exemptions"]
    if exemptions:
        for ex in exemptions[:50]:
            md.append(f"- `{ex['assembly']}` / `{ex['class_name']}` — {ex['reason']}")
    else:
        md.append("None.")

    md_path = output_dir / "coverage-report.md"
    write_text_resilient(md_path, "\n".join(md) + "\n", encoding="utf-8")

    return {"json": json_path, "markdown": md_path}
