"""
Phase 3: Scoped Cobertura Coverage Analyzer (BL & API Assemblies Only)
=======================================================================
Measures, maps, and enforces >90% line coverage strictly across Business Logic (BL)
and API assemblies while explicitly excluding pure DTO/ViewModel/Models/Migrations
assemblies from the coverage denominator.
Always runs `dotnet test --no-restore --no-build` with Coverlet MSBuild properties.
"""

import re
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from testgen.dotnet import get_dotnet_cmd, run_subprocess_safe
from testgen.logger import get_logger

DEFAULT_EXCLUDE_FILTER = "[*ViewModel*]*,[*Models*]*,[*Dto*]*,[*Tests*]*,[*]*.Migrations.*,[*]*Program,[*]*Startup"
DEFAULT_EXCLUDE_ATTRS = "Obsolete,GeneratedCodeAttribute,CompilerGeneratedAttribute,ExcludeFromCodeCoverageAttribute"


@dataclass
class ClassCoverage:
    assembly: str
    full_name: str
    filename: str
    line_rate: float
    branch_rate: float
    lines_valid: int
    lines_covered: int
    uncovered_lines: List[int] = field(default_factory=list)
    partial_branch_lines: Dict[int, str] = field(default_factory=dict)
    line_hits: Dict[int, int] = field(default_factory=dict)


@dataclass
class CoverageSnapshot:
    overall_line_rate: float
    overall_branch_rate: float
    lines_valid: int
    lines_covered: int
    branches_valid: int
    branches_covered: int
    classes: Dict[str, ClassCoverage] = field(default_factory=dict)
    xml_path: Optional[Path] = None
    trx_path: Optional[Path] = None
    command: str = ""
    returncode: int = 0
    raw_output: str = ""
    timed_out: bool = False


@dataclass
class MethodWorkItem:
    target_class: Dict[str, Any]
    method: Dict[str, Any]
    attached_private_helpers: List[Dict[str, Any]] = field(default_factory=list)
    uncovered_lines: List[int] = field(default_factory=list)
    partial_branch_lines: Dict[int, str] = field(default_factory=dict)
    baseline_line_rate: float = 0.0


def _encode_coverlet_list(items: str) -> str:
    """URL-encodes commas as `%2c` for MSBuild `/p:Include=` / `/p:Exclude=` lists."""
    return items.replace(",", "%2c")


def build_coverlet_scope_filters(
    coverage_assemblies: Optional[List[str]] = None,
    excluded_assemblies: Optional[List[str]] = None,
) -> Tuple[str, str, str]:
    """
    Builds dynamic Coverlet `(include_filter, exclude_filter, exclude_attrs)` strings
    strictly targeting BL & API assemblies and excluding pure DTO/ViewModel/Models/Migrations.
    """
    if coverage_assemblies:
        include_parts = [f"[{asm}]*" for asm in dict.fromkeys(coverage_assemblies) if asm]
        include_filter = ",".join(include_parts)
    else:
        include_filter = "[*.BL*]*,[*.Api*]*"

    exclude_parts = list(DEFAULT_EXCLUDE_FILTER.split(","))
    if excluded_assemblies:
        for asm in excluded_assemblies:
            token = f"[{asm}]*"
            if asm and token not in exclude_parts:
                exclude_parts.append(token)
    return include_filter, ",".join(exclude_parts), DEFAULT_EXCLUDE_ATTRS


def _normalize_cobertura_class_name(raw_name: str) -> str:
    """Strips compiler-generated async/lambda display suffixes (`/<Method>d__12`)."""
    cleaned = (raw_name or "").strip()
    if "/" in cleaned:
        cleaned = cleaned.split("/", 1)[0]
    cleaned = re.sub(r"`\d+", "", cleaned)
    return cleaned


def parse_cobertura_xml(xml_path: Path, allowed_assemblies: Optional[Set[str]] = None) -> CoverageSnapshot:
    """Parses a Cobertura XML report into exact per-class line rates, hits=0 lines, and partial branches."""
    if not xml_path.is_file():
        return CoverageSnapshot(
            overall_line_rate=0.0,
            overall_branch_rate=0.0,
            lines_valid=0,
            lines_covered=0,
            branches_valid=0,
            branches_covered=0,
            xml_path=xml_path,
        )

    try:
        root = ET.parse(xml_path).getroot()
    except ET.ParseError:
        return CoverageSnapshot(
            overall_line_rate=0.0,
            overall_branch_rate=0.0,
            lines_valid=0,
            lines_covered=0,
            branches_valid=0,
            branches_covered=0,
            xml_path=xml_path,
        )

    allowed_l = {a.lower() for a in allowed_assemblies} if allowed_assemblies else None
    merged_classes: Dict[str, ClassCoverage] = {}

    for pkg in root.findall(".//package"):
        asm_name = (pkg.attrib.get("name") or "").strip()
        if allowed_l is not None and asm_name.lower() not in allowed_l:
            continue

        for cls in pkg.findall(".//class"):
            raw_cls_name = cls.attrib.get("name") or ""
            base_name = _normalize_cobertura_class_name(raw_cls_name)
            filename = (cls.attrib.get("filename") or "").strip()

            cc = merged_classes.get(base_name)
            if cc is not None and cc.assembly.lower() != asm_name.lower():
                scoped_key = f"{asm_name}:{base_name}"
                cc = merged_classes.get(scoped_key)
                dict_key = scoped_key
            else:
                dict_key = base_name
            if cc is None:
                cc = ClassCoverage(
                    assembly=asm_name,
                    full_name=base_name,
                    filename=filename,
                    line_rate=0.0,
                    branch_rate=0.0,
                    lines_valid=0,
                    lines_covered=0,
                )
                merged_classes[dict_key] = cc

            for line_el in cls.findall("./lines/line"):
                try:
                    ln = int(line_el.attrib.get("number", "0"))
                    hits = int(line_el.attrib.get("hits", "0"))
                except ValueError:
                    continue
                if ln <= 0:
                    continue
                prev = cc.line_hits.get(ln)
                cc.line_hits[ln] = hits if prev is None else max(prev, hits)

                if line_el.attrib.get("branch", "false").lower() == "true":
                    cond = (line_el.attrib.get("condition-coverage") or "").strip()
                    if cond and not cond.startswith("100%"):
                        cc.partial_branch_lines[ln] = cond

    total_valid = 0
    total_covered = 0
    total_b_valid = int(float(root.attrib.get("branches-valid", "0") or 0))
    total_b_covered = int(float(root.attrib.get("branches-covered", "0") or 0))

    for cc in merged_classes.values():
        cc.lines_valid = len(cc.line_hits)
        cc.lines_covered = sum(1 for h in cc.line_hits.values() if h > 0)
        cc.uncovered_lines = sorted(ln for ln, h in cc.line_hits.items() if h == 0)
        cc.line_rate = (cc.lines_covered / cc.lines_valid) if cc.lines_valid > 0 else 1.0
        # Remove partial branch markers where line is already 0 hits (listed as uncovered)
        cc.partial_branch_lines = {
            ln: cond for ln, cond in cc.partial_branch_lines.items() if cc.line_hits.get(ln, 0) > 0
        }
        total_valid += cc.lines_valid
        total_covered += cc.lines_covered

    overall_lr = (total_covered / total_valid) if total_valid > 0 else 0.0
    overall_br = (total_b_covered / total_b_valid) if total_b_valid > 0 else float(root.attrib.get("branch-rate", "0") or 0.0)

    return CoverageSnapshot(
        overall_line_rate=overall_lr,
        overall_branch_rate=overall_br,
        lines_valid=total_valid,
        lines_covered=total_covered,
        branches_valid=total_b_valid,
        branches_covered=total_b_covered,
        classes=merged_classes,
        xml_path=xml_path,
    )


def _has_package_ref(test_csproj: Path, package_name: str) -> bool:
    """Returns True when `package_name` is referenced in `test_csproj` or `obj/project.assets.json`."""
    pkg_l = package_name.lower()
    try:
        text = Path(test_csproj).read_text(encoding="utf-8-sig", errors="ignore").lower()
        if re.search(rf'include\s*=\s*["\']{re.escape(pkg_l)}["\']', text):
            return True
    except OSError:
        pass
    assets = Path(test_csproj).parent / "obj" / "project.assets.json"
    if assets.is_file():
        try:
            if f'"{pkg_l}/' in assets.read_text(encoding="utf-8-sig", errors="ignore").lower():
                return True
        except OSError:
            pass
    return False


def _has_coverlet_msbuild(test_csproj: Path) -> bool:
    """Returns True when `coverlet.msbuild` is referenced in `test_csproj`."""
    return _has_package_ref(test_csproj, "coverlet.msbuild")


def _has_coverlet_collector(test_csproj: Path) -> bool:
    """Returns True when `coverlet.collector` is referenced in `test_csproj` or assets."""
    return _has_package_ref(test_csproj, "coverlet.collector")


def _summarize_test_output(combined: str) -> str:
    """Extracts a concise 1–2 line summary from `dotnet test` stdout/stderr."""
    lines = [ln.strip() for ln in (combined or "").splitlines() if ln.strip()]
    key_lines = [
        ln for ln in lines
        if any(k in ln for k in ("Test summary:", "Failed!", "Passed!", "Total tests:", "Build failed", "error TESTERROR"))
    ]
    if key_lines:
        return " | ".join(key_lines[-2:])[:240]
    return (lines[-1][:200] if lines else "no output")


def _build_coverlet_cmd(
    test_csproj: Path,
    output_xml: Path,
    collector_dir: Path,
    use_msbuild: bool,
    include_filter: str,
    exclude_filter: Optional[str],
    exclude_attrs: str,
    test_filter: Optional[str],
    threshold_line: Optional[int],
    trx_file: Optional[Path] = None,
) -> List[str]:
    cmd = [
        get_dotnet_cmd(),
        "test",
        str(test_csproj),
        "--no-restore",
        "--no-build",
    ]
    if test_filter:
        cmd.extend(["--filter", test_filter])

    if use_msbuild:
        if trx_file is not None:
            trx_file.parent.mkdir(parents=True, exist_ok=True)
            cmd.extend(["--logger", f"trx;LogFileName={trx_file.name}", "--results-directory", str(trx_file.parent)])
        cmd.extend([
            "/p:CollectCoverage=true",
            "/p:CoverletOutputFormat=cobertura",
            f"/p:Include={_encode_coverlet_list(include_filter)}",
        ])
        if exclude_filter:
            cmd.append(f"/p:Exclude={_encode_coverlet_list(exclude_filter)}")
        cmd.extend([
            f"/p:ExcludeByAttribute={_encode_coverlet_list(exclude_attrs)}",
            f"/p:CoverletOutput={output_xml}",
        ])
        if threshold_line is not None:
            cmd.extend([
                f"/p:Threshold={int(threshold_line)}",
                "/p:ThresholdType=line",
                "/p:ThresholdStat=total",
            ])
    else:
        import shutil
        if collector_dir.exists():
            shutil.rmtree(collector_dir, ignore_errors=True)
        collector_dir.mkdir(parents=True, exist_ok=True)
        if trx_file is not None:
            cmd.extend(["--logger", f"trx;LogFileName={trx_file.name}"])
        cmd.extend([
            "--collect:XPlat Code Coverage",
            "--results-directory",
            str(collector_dir),
            "--",
            "DataCollectionRunSettings.DataCollectors.DataCollector.Configuration.Format=cobertura",
            f"DataCollectionRunSettings.DataCollectors.DataCollector.Configuration.Include={include_filter}",
        ])
        if exclude_filter:
            cmd.append(f"DataCollectionRunSettings.DataCollectors.DataCollector.Configuration.Exclude={exclude_filter}")
        cmd.append(f"DataCollectionRunSettings.DataCollectors.DataCollector.Configuration.ExcludeByAttribute={exclude_attrs}")
    return cmd


def _run_coverlet_test(
    test_csproj: Path,
    output_xml: Path,
    include_filter: str,
    exclude_filter: Optional[str] = None,
    exclude_attrs: str = DEFAULT_EXCLUDE_ATTRS,
    test_filter: Optional[str] = None,
    timeout_sec: float = 45.0,
    threshold_line: Optional[int] = None,
    allowed_assemblies: Optional[Set[str]] = None,
) -> CoverageSnapshot:
    logger = get_logger()
    output_xml = Path(output_xml).resolve()
    output_xml.parent.mkdir(parents=True, exist_ok=True)
    if output_xml.exists():
        try:
            output_xml.unlink(missing_ok=True)
        except OSError:
            pass

    use_msbuild = _has_coverlet_msbuild(test_csproj)
    has_collector = _has_coverlet_collector(test_csproj)
    collector_dir = output_xml.parent / f"_collector_{output_xml.stem}"

    def _invoke(msbuild_mode: bool) -> Tuple[CoverageSnapshot, bool]:
        run_trx = (output_xml.parent if msbuild_mode else collector_dir) / f"{output_xml.stem}.trx"
        if run_trx.exists():
            try:
                run_trx.unlink(missing_ok=True)
            except OSError:
                pass
        cmd = _build_coverlet_cmd(
            test_csproj=test_csproj,
            output_xml=output_xml,
            collector_dir=collector_dir,
            use_msbuild=msbuild_mode,
            include_filter=include_filter,
            exclude_filter=exclude_filter,
            exclude_attrs=exclude_attrs,
            test_filter=test_filter,
            threshold_line=threshold_line,
            trx_file=run_trx if test_filter else None,
        )
        cmd_str = " ".join(cmd)
        logger.info(f"[COVERAGE] $ {cmd_str}")
        proc = run_subprocess_safe(cmd, timeout=timeout_sec)
        combined = f"{proc.stdout}\n{proc.stderr}".strip()
        xml_to_parse = output_xml
        if not msbuild_mode and collector_dir.is_dir():
            found = sorted(collector_dir.glob("**/coverage.cobertura.xml"), key=lambda p: p.stat().st_mtime, reverse=True)
            if found:
                xml_to_parse = found[0]
        xml_exists = xml_to_parse.is_file()
        snap = parse_cobertura_xml(xml_to_parse, allowed_assemblies=allowed_assemblies)
        snap.trx_path = run_trx if (test_filter and run_trx.is_file()) else None
        snap.command = cmd_str
        snap.returncode = proc.returncode
        snap.raw_output = combined
        return snap, xml_exists

    try:
        snap, xml_exists = _invoke(use_msbuild)
        # Fallback: coverlet.msbuild skips emitting XML whenever any test fails or under certain .NET 10/11 runners.
        if not xml_exists and use_msbuild and has_collector:
            logger.warning(
                f"[COVERAGE] coverlet.msbuild produced no XML (exit={snap.returncode}: {_summarize_test_output(snap.raw_output)}); "
                "retrying with coverlet.collector (`XPlat Code Coverage`)..."
            )
            snap, xml_exists = _invoke(False)

        if not xml_exists:
            logger.warning(
                f"[COVERAGE] No Cobertura XML emitted (exit={snap.returncode}). "
                f"Summary: {_summarize_test_output(snap.raw_output)}"
            )
        else:
            logger.info(
                f"[COVERAGE] exit={snap.returncode} lines={snap.lines_covered}/{snap.lines_valid} "
                f"({snap.overall_line_rate*100:.2f}%) classes={len(snap.classes)}"
            )
        return snap
    except subprocess.TimeoutExpired as exc:
        logger.warning(f"[COVERAGE] `dotnet test` timed out after {timeout_sec:.0f}s.")
        return CoverageSnapshot(
            overall_line_rate=0.0,
            overall_branch_rate=0.0,
            lines_valid=0,
            lines_covered=0,
            branches_valid=0,
            branches_covered=0,
            xml_path=output_xml,
            command=f"dotnet test {test_csproj}",
            returncode=-1,
            raw_output=f"Timed out after {timeout_sec:.0f}s\n{exc.stdout or ''}\n{exc.stderr or ''}",
            timed_out=True,
        )


def run_baseline_coverage(
    test_csproj: Path,
    coverage_assemblies: Optional[List[str]] = None,
    excluded_assemblies: Optional[List[str]] = None,
    timeout_sec: float = 180.0,
) -> CoverageSnapshot:
    """Runs Task 3.2 scoped baseline Cobertura coverage across BL & API assemblies only."""
    inc, exc, attrs = build_coverlet_scope_filters(coverage_assemblies, excluded_assemblies)
    xml_out = Path(test_csproj).parent / "TestResults" / "baseline.cobertura.xml"
    allowed = set(coverage_assemblies) if coverage_assemblies else None
    return _run_coverlet_test(
        test_csproj=test_csproj,
        output_xml=xml_out,
        include_filter=inc,
        exclude_filter=exc,
        exclude_attrs=attrs,
        timeout_sec=timeout_sec,
        allowed_assemblies=allowed,
    )


def run_scoped_coverage(
    test_csproj: Path,
    target_assembly: str,
    target_full_class_name: str,
    existing_test_fqns: List[str],
    autogen_test_fqn: str,
    timeout_sec: float = 45.0,
    output_xml: Optional[Path] = None,
) -> CoverageSnapshot:
    """Runs Task 5.3 Step B cumulative scoped test & coverage run (45s deadlock timeout)."""
    # VSTest `FullyQualifiedName~<Namespace.Class>.` matches all [Fact]/[Theory] methods inside the class
    # without accidentally matching prefix-colliding class names (`Foo_AutoGenTests2`).
    filters = [f"FullyQualifiedName~{fqn}." for fqn in dict.fromkeys(existing_test_fqns + [autogen_test_fqn]) if fqn]
    test_filter = "|".join(filters)
    xml_out = output_xml or (Path(test_csproj).parent / "TestResults" / "iter.cobertura.xml")
    inc = f"[{target_assembly}]{target_full_class_name}"
    return _run_coverlet_test(
        test_csproj=test_csproj,
        output_xml=xml_out,
        include_filter=inc,
        exclude_filter=None,
        exclude_attrs="GeneratedCodeAttribute,CompilerGeneratedAttribute,ExcludeFromCodeCoverageAttribute",
        test_filter=test_filter,
        timeout_sec=timeout_sec,
        allowed_assemblies={target_assembly},
    )


def run_final_threshold_gate(
    test_csproj: Path,
    coverage_assemblies: Optional[List[str]] = None,
    excluded_assemblies: Optional[List[str]] = None,
    threshold: int = 90,
    timeout_sec: float = 300.0,
) -> CoverageSnapshot:
    """Runs Phase 6 Task 6.1 final scoped suite verification with `/p:Threshold=90` gracefully."""
    inc, exc, attrs = build_coverlet_scope_filters(coverage_assemblies, excluded_assemblies)
    xml_out = Path(test_csproj).parent / "TestResults" / "final.cobertura.xml"
    allowed = set(coverage_assemblies) if coverage_assemblies else None
    return _run_coverlet_test(
        test_csproj=test_csproj,
        output_xml=xml_out,
        include_filter=inc,
        exclude_filter=exc,
        exclude_attrs=attrs,
        timeout_sec=timeout_sec,
        threshold_line=threshold,
        allowed_assemblies=allowed,
    )


def get_class_coverage(snapshot: CoverageSnapshot, target_full_name: str) -> Optional[ClassCoverage]:
    """Looks up `ClassCoverage` for a target full class name (exact/normalized; no ambiguous short-name fallback)."""
    if target_full_name in snapshot.classes:
        return snapshot.classes[target_full_name]
    norm = re.sub(r"<[^>]+>", "", target_full_name).strip().lower()
    for k, cc in snapshot.classes.items():
        if k.lower() == target_full_name.lower() or k.lower() == norm:
            return cc
        if cc.full_name.replace("+", ".").lower() == norm:
            return cc
    return None


def compute_method_line_coverage(method: Dict[str, Any], cc: Optional[ClassCoverage]) -> Tuple[float, List[int], Dict[int, str]]:
    """Computes `(line_rate, uncovered_lines, partial_branch_lines)` for a single method span."""
    if cc is None or not cc.line_hits:
        return 0.0, [], {}
    s_ln = int(method.get("start_line", 0))
    e_ln = int(method.get("end_line", 0))
    span_hits = {ln: h for ln, h in cc.line_hits.items() if s_ln <= ln <= e_ln}
    if not span_hits:
        return 1.0, [], {}
    covered = sum(1 for h in span_hits.values() if h > 0)
    uncovered = sorted(ln for ln, h in span_hits.items() if h == 0)
    partials = {ln: cond for ln, cond in cc.partial_branch_lines.items() if s_ln <= ln <= e_ln}
    return covered / len(span_hits), uncovered, partials


def build_work_queue(
    index_data: Dict[str, Any],
    baseline_snapshot: CoverageSnapshot,
    coverage_target_rate: float = 0.90,
) -> Tuple[List[Dict[str, Any]], Dict[str, List[MethodWorkItem]]]:
    """
    Task 3.3: Maps `hits="0"` lines AND private-helper uncovered lines (via Roslyn
    intra-class call graph) to public/protected target methods.
    Skips classes whose baseline cumulative `line-rate` is already `> 0.90`.
    Sorts classes and methods by highest uncovered executable line count first.
    """
    class_queue: List[Dict[str, Any]] = []
    method_map: Dict[str, List[MethodWorkItem]] = {}

    for target in index_data.get("target_classes", []):
        full_name = target["full_name"]
        cc = get_class_coverage(baseline_snapshot, full_name)
        if cc is not None and cc.lines_valid > 0 and cc.line_rate > coverage_target_rate:
            continue

        helpers_by_name: Dict[str, Dict[str, Any]] = {
            h["name"]: h for h in (target.get("private_helpers") or [])
        }
        enriched_target = dict(target)
        enriched_target["_baseline_line_rate"] = cc.line_rate if cc is not None else 0.0
        if cc is not None and cc.lines_valid > 0:
            enriched_target["_uncovered_lines"] = list(cc.uncovered_lines)
        items: List[MethodWorkItem] = []

        for m in target.get("methods", []):
            if m.get("accessibility") == "private":
                continue
            m_rate, m_uncov, m_partials = compute_method_line_coverage(m, cc)

            # Attach called private helpers and include their uncovered lines
            attached_helpers: List[Dict[str, Any]] = []
            helper_uncov_count = 0
            for h_name in m.get("called_private_helpers") or []:
                h_info = helpers_by_name.get(h_name)
                if not h_info:
                    continue
                h_rate, h_uncov, h_partials = compute_method_line_coverage(h_info, cc)
                enriched = dict(h_info)
                enriched["uncovered_lines"] = h_uncov
                enriched["partial_branch_lines"] = h_partials
                enriched["line_rate"] = h_rate
                attached_helpers.append(enriched)
                helper_uncov_count += len(h_uncov)

            if cc is not None and cc.lines_valid > 0 and m_rate > coverage_target_rate and helper_uncov_count == 0:
                continue

            items.append(
                MethodWorkItem(
                    target_class=enriched_target,
                    method=m,
                    attached_private_helpers=attached_helpers,
                    uncovered_lines=m_uncov,
                    partial_branch_lines=m_partials,
                    baseline_line_rate=m_rate,
                )
            )

        if not items:
            continue

        # Sort methods by highest uncovered executable line count first
        items.sort(
            key=lambda it: (
                len(it.uncovered_lines) + sum(len(h.get("uncovered_lines", [])) for h in it.attached_private_helpers),
                len(it.method.get("branch_checklist") or []),
            ),
            reverse=True,
        )
        total_cls_uncov = len(cc.uncovered_lines) if cc is not None else sum(
            max(1, len(it.method.get("branch_checklist") or [])) for it in items
        )
        enriched_target["_uncovered_count"] = total_cls_uncov

        class_queue.append(enriched_target)
        method_map[full_name] = items

    class_queue.sort(key=lambda t: t.get("_uncovered_count", 0), reverse=True)
    return class_queue, method_map
