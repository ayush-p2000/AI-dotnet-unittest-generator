"""
Phase 5: Context-Window-Safe Two-Agent Loop (Qwen 122B-A10B)
============================================================
Reuses the existing UNMODIFIED `CustomModelClient` from `testgen.model_client`.

- Task 5.1: Minimal branch-annotated context slicer (~2,500–4,000 tokens max)
- Task 5.2: Agent 1 — `TestGeneratorAgent` (pure xUnit + Moq 4.20.72 + EF InMemory,
  STRICTLY forbidding FluentAssertions, wrappers, and DbContext mocks)
- Task 5.3: Agent 2 — `BuildAndCoverageAgent` with fast `dotnet build --no-restore`
  compile check, cumulative scoped `dotnet test --no-restore --no-build` (45s timeout),
  and per-`[Fact]` pass locking & salvaging via Roslyn AST
- Task 5.4: Up-to-3-iterations repair & coverage delta loop + atomic rollback guard
- Task 5.5: Class-level >90% verification & top-up pass
"""

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from testgen.author import extract_csharp_code
from testgen.dotnet import get_dotnet_cmd, run_subprocess_safe, write_text_resilient
from testgen.logger import get_logger
from testgen.model_client import CustomModelClient, ModelNotConfiguredError, ModelRateLimitError, parse_float_env
from testgen.roslyn_pipeline.coverage import (
    CoverageSnapshot,
    MethodWorkItem,
    compute_method_line_coverage,
    get_class_coverage,
    run_scoped_coverage,
)
from testgen.roslyn_pipeline.indexer import parse_test_methods_roslyn, remove_test_methods_roslyn
from testgen.roslyn_pipeline.scaffolder import inject_methods_at_anchor

MAX_HELPER_LINES = 180
MAX_PROMPT_CHARS = 30000  # ~7,500 tokens (well under 24K env budget & 262K Qwen hard limit)
MAX_DEP_TYPES = 48
MAX_METHOD_ITERATIONS = 3
MAX_FIX_SUB_ITERATIONS = 2
MAX_SUB_REPAIRS_PER_ITER = 4
COVERAGE_TARGET_RATE = 0.90

SINGLE_REPAIR_SYSTEM_PROMPT = (
    "Fix ONE failing C# xUnit test method.\n"
    "Output ONLY the single fixed [Fact] or [Theory] method inside ONE ```csharp ... ``` block.\n"
    "Rules:\n"
    "- Keep the EXACT same method name and test attribute.\n"
    "- NO namespace, using, class declarations, fields, or constructors.\n"
    "- Pure xUnit Assert.* ONLY (no FluentAssertions/.Should()).\n"
    "- NEVER remove assertions or write Assert.True(true).\n"
    "- NEVER call `_sut()` — `_sut` is a FIELD (`_sut.Method(...)`).\n"
    "- Initialize nested DTOs/collections and mock non-null returns so the exception/assertion is fixed.\n"
    "- On Assert.Equal Expected vs Actual mismatches, check <TargetMethodLogic> and either fix the Arrange input to enter the intended branch OR match the actual returned value."
)

TEST_GENERATOR_SYSTEM_PROMPT = (
    "You are an expert C# .NET 10 unit test engineer (Agent 1: TestGeneratorAgent).\n"
    "Output ONLY valid C# xUnit [Fact] or [Theory] ([InlineData]) test methods inside ONE ```csharp ... ``` code block.\n"
    "\n"
    "STRICTLY FORBIDDEN:\n"
    "- NEVER emit `namespace`, `using`, `class` declarations, fields, constructors, or `IDisposable`.\n"
    "- NEVER use `FluentAssertions` or `.Should()`.\n"
    "- NEVER call `_sut()` — `_sut` is a FIELD! Use `_sut.MethodName(...)` (or `CreateSut().MethodName(...)`).\n"
    "- NEVER invent property, method, constructor, or type names not shown in `<DependencySignatures>` or `<TargetMethod>`.\n"
    "- NEVER mock `DbContext`, `DbSet<T>`, extension methods (`ILogger.Log*`, `IMemoryCache.GetOrCreate*`), or non-virtual concrete methods.\n"
    "\n"
    "MANDATORY RULES:\n"
    "1. CONCISE HIGH-ACCURACY BATCH: Emit 2–4 focused test methods per call covering the marked uncovered lines (`hits=0`) and branches in `<BranchChecklist>`.\n"
    "2. ASSERTIONS: Use PURE xUnit `Assert.*` ONLY (`Assert.Equal`, `Assert.Equivalent(expected, actual)`, `Assert.NotNull`, `Assert.Null`, `Assert.Single`, `Assert.Empty`, `Assert.True`, `Assert.False`, `Assert.IsType<OkObjectResult>(...)`, `await Assert.ThrowsAsync<T>(...)`).\n"
    "3. INITIALIZE NESTED OBJECTS & LISTS: Populate nested request/header/detail DTO properties and collections (never leave them `null` unless specifically testing a null-guard branch) to avoid `NullReferenceException`.\n"
    "4. MATCH STRING FORMATS & DELIMITERS: When code uses `IndexOf`, `Substring`, `Split`, or `DateTime.Parse`, match the exact format/delimiter shown in `<TargetMethod>`, helpers, or `<ExistingTestExample>` so `Substring` never gets `-1`.\n"
    "5. MOCK NON-NULL RETURNS: When the method dereferences a mocked dependency's return value (`res.Foo`), configure `.Returns(...)`/`.ReturnsAsync(...)` with an initialized object — never rely on Moq's default `null`.\n"
    "6. DATES & TIMES: NEVER assert exact equality against `DateTime.Now`/`DateTime.UtcNow`; use fixed `new DateTime(2025, 1, 1)` or compare `.Date` / `Assert.InRange(...)`.\n"
    "7. COLLISIONS: Always use `global::Full.Namespace.TypeName` for every type marked `[COLLISION: use global::]`.\n"
    "8. MOQ (4.20.72): `.Setup(...)`, `.Returns(...)`, `.ReturnsAsync(...)`, `.ThrowsAsync(...)`, `It.IsAny<T>()`, `It.Is<T>(...)`.\n"
    "9. EF CORE INMEMORY: Seed `_dbContext` directly using `_dbContext.Add(...)` and `await _dbContext.SaveChangesAsync()`.\n"
    "10. NULLABLE: Respect `<Nullable>enable</Nullable>` (initialize `required` properties; pass `null!` only for intentional null-guard tests).\n"
    "11. Reuse the exact scaffolded fields (`_sut`, `CreateSut`, `_configData`, `_dbContext`, `_*Mock`) from `<ScaffoldHeader>`."
)


_STACK_FRAME_FILE_RE = re.compile(r"\bin\s+([A-Za-z]:\\[^:\r\n]+\.cs):line\s+(\d+)")


def _extract_throwing_source_snippets(
    fail_msgs: Dict[str, str],
    test_file: Path,
    radius: int = 10,
) -> Tuple[str, Dict[str, str]]:
    """
    Reads `±radius` lines around each throwing production `*.cs:line N` frame so Qwen sees the
    EXACT null dereference or `Substring(..., -1)` line directly instead of guessing.
    Returns `(combined_snippet_block, {method_name: short_loc_label})`.
    """
    test_name_l = test_file.name.lower()
    seen_frames: Set[Tuple[str, int]] = set()
    snippet_blocks: List[str] = []
    loc_by_method: Dict[str, str] = {}

    for fn, msg in fail_msgs.items():
        picked_prod: Optional[Tuple[Path, int]] = None
        for m in _STACK_FRAME_FILE_RE.finditer(msg or ""):
            fpath = Path(m.group(1))
            lno = int(m.group(2))
            if fpath.name.lower() == test_name_l or "autogentests" in fpath.name.lower():
                continue
            if fpath.is_file():
                picked_prod = (fpath, lno)
                break
        if picked_prod is None:
            continue
        fp, ln = picked_prod
        loc_by_method[fn] = f"{fp.name}:{ln}"
        key = (str(fp).lower(), ln)
        if key in seen_frames or len(seen_frames) >= 2:
            continue
        seen_frames.add(key)
        try:
            lines = fp.read_text(encoding="utf-8-sig", errors="ignore").splitlines()
        except OSError:
            continue
        start = max(0, ln - radius - 1)
        end = min(len(lines), ln + radius)
        window = []
        for idx in range(start, end):
            marker = "  // <--- EXCEPTION THROWN HERE" if (idx + 1) == ln else ""
            prefix = ">>> " if (idx + 1) == ln else "    "
            window.append(f"{prefix}{idx + 1}: {lines[idx]}{marker}")
        snippet_blocks.append(f"// {fp.name} around line {ln}\n" + "\n".join(window))

    return "\n\n".join(snippet_blocks)[:2400], loc_by_method


def _extract_one_shot_existing_test(target_cls: Dict[str, Any], method_name: str, max_chars: int = 1400) -> str:
    """Picks 1 real passing `[Fact]`/`[Theory]` example from matched existing tests for grounding."""
    matches = target_cls.get("existing_test_matches") or []
    if not matches:
        return ""
    m_low = (method_name or "").lower()
    # Prefer a test file that already tests this exact method name
    ordered_files: List[Tuple[int, Path, List[str]]] = []
    for em in matches:
        fp_raw = em.get("file_path") or ""
        if not fp_raw:
            continue
        fp = Path(fp_raw)
        if not fp.is_file():
            continue
        tmethods = list(em.get("test_methods") or [])
        priority = 0 if any(m_low and m_low in tm.lower() for tm in tmethods) else 1
        ordered_files.append((priority, fp, tmethods))

    ordered_files.sort(key=lambda x: x[0])
    for _prio, fp, tmethods in ordered_files[:2]:
        try:
            text = fp.read_text(encoding="utf-8-sig", errors="ignore")
        except OSError:
            continue
        parsed = parse_test_methods_roslyn(text)
        candidates = [m for m in (parsed.get("methods") or []) if m.get("has_test_attr")]
        # Prefer one matching method_name, compact (<= 35 lines), pure xUnit
        candidates.sort(
            key=lambda m: (
                0 if (m_low and m_low in (m.get("name") or "").lower()) else 1,
                len((m.get("full_text") or "").splitlines()),
            )
        )
        for c in candidates:
            body = (c.get("full_text") or "").strip()
            line_cnt = len(body.splitlines())
            if body and 3 <= line_cnt <= 38 and len(body) <= max_chars and ".Should(" not in body:
                return f"// Example from existing repo test `{fp.name}`:\n{body}"
    return ""


def _auto_fix_common_syntax_slips(method: Dict[str, Any]) -> Dict[str, Any]:
    """Deterministically repairs trivial weak-model slips (`_sut().` -> `_sut.`) before compiling."""
    txt = method.get("full_text") or ""
    if not txt:
        return method
    fixed = re.sub(r"(?<!\w)_sut\s*\(\s*\)\s*\.", "_sut.", txt)
    if fixed != txt:
        updated = dict(method)
        updated["full_text"] = fixed
        return updated
    return method


def _resolve_missing_usings_from_code(
    methods: List[Dict[str, Any]],
    base_ref_types: List[str],
    symbol_table: Dict[str, Dict[str, Any]],
    collisions: Dict[str, List[str]],
) -> List[str]:
    """Resolves unique, non-colliding namespaces from target refs AND generated test code."""
    extra_usings: List[str] = []
    seen = set()

    def _add_ns(ns: str) -> None:
        clean = (ns or "").strip()
        if clean and "<" not in clean and ">" not in clean and " " not in clean and clean not in seen:
            seen.add(clean)
            extra_usings.append(clean)

    for rt in base_ref_types or []:
        sym_info = symbol_table.get(rt)
        if sym_info and sym_info.get("namespace") and sym_info.get("name") not in collisions:
            _add_ns(sym_info["namespace"])

    # Also scan identifiers appearing inside generated test methods for unique symbol matches
    short_to_ns: Dict[str, str] = {}
    for sym_info in symbol_table.values():
        nm = sym_info.get("name") or ""
        ns = sym_info.get("namespace") or ""
        if nm and ns and nm not in collisions and nm not in short_to_ns:
            short_to_ns[nm] = ns

    code_blob = "\n".join(m.get("full_text") or "" for m in methods)
    if code_blob:
        for ident in set(re.findall(r"\b[A-Z][A-Za-z0-9_]{2,}\b", code_blob)):
            ns = short_to_ns.get(ident)
            if ns:
                _add_ns(ns)
    return extra_usings


def _format_symbol_block(gn: str, info: Dict[str, Any], collisions: Dict[str, List[str]]) -> str:
    collision_note = " [COLLISION: use global::]" if info.get("name") in collisions else ""
    lines = [f"// {info.get('kind', 'type')} {gn}{collision_note}"]
    if info.get("enum_members"):
        lines.append("  values: " + ", ".join(info["enum_members"][:35]))
    if info.get("fields"):
        lines.append("  fields/consts: " + "; ".join(info["fields"][:30]))
    if info.get("constructors"):
        lines.append("  ctors: " + " | ".join(info["constructors"][:5]))
    if info.get("properties"):
        lines.append("  props: " + "; ".join(info["properties"][:40]))
    if info.get("methods"):
        lines.append("  methods: " + "; ".join(info["methods"][:18]))
    return "\n".join(lines)


def _expand_nested_types_bfs(
    seed_types: Set[str],
    symbol_table: Dict[str, Dict[str, Any]],
    max_depth: int = 3,
    max_types: int = MAX_DEP_TYPES,
) -> List[str]:
    """Expands nested DTO/Request/Header/Enum/Constant types recursively via Roslyn `referenced_types`."""
    visited: Set[str] = set()
    ordered: List[str] = []
    queue: List[Tuple[str, int]] = [(gn, 0) for gn in sorted(seed_types)]
    while queue and len(ordered) < max_types:
        raw_gn, depth = queue.pop(0)
        gn = (raw_gn or "").rstrip("?")
        if gn in visited:
            continue
        visited.add(gn)
        info = symbol_table.get(gn)
        if not info:
            continue
        ordered.append(gn)
        if depth >= max_depth:
            continue
        for child_gn in info.get("referenced_types") or []:
            clean_child = (child_gn or "").rstrip("?")
            if clean_child not in visited and clean_child in symbol_table:
                queue.append((clean_child, depth + 1))
    return ordered


def _build_diagnostic_symbol_hints(
    cs_errors: List[str],
    symbol_table: Dict[str, Dict[str, Any]],
    collisions: Dict[str, List[str]],
    broken_snippets: Optional[List[str]] = None,
) -> str:
    """
    Extracts exact Roslyn signatures for types/members mentioned in CS errors AND
    `new TypeName` / `TypeName.Member` tokens inside the broken method code (critical for CS0029!).
    """
    wanted_names: Set[str] = set()
    for err in cs_errors:
        for m in re.finditer(r"'([A-Za-z_][A-Za-z0-9_.]*)'", err):
            token = m.group(1).rsplit(".", 1)[-1]
            if len(token) >= 2:
                wanted_names.add(token)

    for snip in broken_snippets or []:
        for m in re.finditer(r"\bnew\s+(?:global::[\w.]+\.)?([A-Z][A-Za-z0-9_]*)\b", snip):
            wanted_names.add(m.group(1))
        for m in re.finditer(r"\b([A-Z][A-Za-z0-9_]{2,})\.[A-Z][A-Za-z0-9_]*\b", snip):
            wanted_names.add(m.group(1))

    hints: List[str] = []
    seen_gn: Set[str] = set()
    for name in sorted(wanted_names):
        if name in collisions:
            hints.append(
                f"COLLISION `{name}` — must use full `global::` name: "
                + " OR ".join(collisions[name][:4])
            )
            continue
        for gn, info in symbol_table.items():
            if info.get("name") == name and gn not in seen_gn:
                seen_gn.add(gn)
                hints.append(_format_symbol_block(gn, info, collisions))
                break
        if len(hints) >= 16:
            break
    return "\n".join(hints)


def _summarize_cs_errors(cs_errors: List[str]) -> str:
    """Returns a compact 1-line error summary like `CS0246x3 ('Foo'), CS1061x2`."""
    counts: Dict[str, int] = {}
    samples: List[str] = []
    for ln in cs_errors:
        m = re.search(r"error\s+(CS\d+|MSB\d+|NU\d+):\s*(.*)", ln)
        if not m:
            continue
        code, msg = m.group(1), m.group(2).strip()
        counts[code] = counts.get(code, 0) + 1
        if len(samples) < 3:
            tok = re.search(r"'([^']+)'", msg)
            label = f"{code}('{tok.group(1)}')" if tok else code
            if label not in samples:
                samples.append(label)
    if not samples:
        return "compile error"
    return ", ".join(samples)


def _annotate_source_with_coverage(
    source_code: str,
    start_line: int,
    uncovered_lines: List[int],
    partial_branch_lines: Dict[int, str],
) -> str:
    """Marks uncovered lines and partial branches inline inside `<TargetMethod>`."""
    uncov_set = set(uncovered_lines)
    out_lines: List[str] = []
    for offset, raw_ln in enumerate(source_code.splitlines()):
        ln_no = start_line + offset
        marker = ""
        if ln_no in uncov_set:
            marker = f" // <--- UNCOVERED LINE #{ln_no} (hits=0) [MUST HIT]"
        elif ln_no in partial_branch_lines:
            marker = f" // <--- PARTIAL BRANCH #{ln_no} ({partial_branch_lines[ln_no]}; UNCOVERED branch)"
        out_lines.append(raw_ln + marker)
    return "\n".join(out_lines)


def _format_dependency_signatures(
    method: Dict[str, Any],
    helpers: List[Dict[str, Any]],
    symbol_table: Dict[str, Dict[str, Any]],
    collisions: Dict[str, List[str]],
) -> str:
    """Includes ONLY invoked interface methods and touched DTO/ViewModel/entity/enum/exception signatures."""
    invoked: Set[str] = set(method.get("invoked_dependency_methods") or [])
    ref_types: Set[str] = set(method.get("referenced_types") or [])
    for h in helpers:
        invoked.update(h.get("invoked_dependency_methods") or [])
        ref_types.update(h.get("referenced_types") or [])

    parts: List[str] = []
    if invoked:
        parts.append("Invoked Dependency Methods:")
        for sig in sorted(invoked)[:20]:
            parts.append(f"  - {sig}")

    if ref_types:
        parts.append("\nTouched & Nested Types (exact Roslyn metadata — DO NOT guess property types!):")
        expanded = _expand_nested_types_bfs(ref_types, symbol_table, max_depth=3, max_types=MAX_DEP_TYPES)
        # Prioritize collision types first while preserving BFS relevance
        prioritized = sorted(
            expanded,
            key=lambda gn: (0 if (symbol_table.get(gn) or {}).get("name") in collisions else 1),
        )
        for gn in prioritized:
            info = symbol_table.get(gn)
            if not info:
                continue
            parts.append(_format_symbol_block(gn, info, collisions))

    return "\n".join(parts) if parts else "None required."


def build_method_prompt(
    scaffold_header: str,
    work_item: MethodWorkItem,
    symbol_table: Dict[str, Dict[str, Any]],
    collisions: Dict[str, List[str]],
    repair_feedback: Optional[str] = None,
    delta_only_lines: Optional[List[int]] = None,
    locked_passing_methods: Optional[List[str]] = None,
    learned_lessons: Optional[List[str]] = None,
    verified_passing_example: str = "",
) -> Tuple[str, str]:
    """
    Task 5.1: Builds a minimal branch-annotated prompt (~2,500–4,000 tokens max)
    targeting ONE method at a time.
    """
    target_cls = work_item.target_class
    method = work_item.method
    uncov = delta_only_lines if delta_only_lines is not None else work_item.uncovered_lines

    annotated_main = _annotate_source_with_coverage(
        method.get("source_code", ""),
        int(method.get("start_line", 1)),
        uncov,
        work_item.partial_branch_lines,
    )

    helper_blocks: List[str] = []
    remaining_helper_budget = MAX_HELPER_LINES
    for h in work_item.attached_private_helpers:
        if remaining_helper_budget <= 0:
            break
        h_src = h.get("source_code", "")
        h_lines = h_src.splitlines()
        if len(h_lines) > remaining_helper_budget:
            h_src = "\n".join(h_lines[:remaining_helper_budget]) + f"\n// ... [helper truncated at {MAX_HELPER_LINES}-line cap]"
        remaining_helper_budget -= min(len(h_lines), remaining_helper_budget)
        helper_blocks.append(
            _annotate_source_with_coverage(
                h_src,
                int(h.get("start_line", 1)),
                h.get("uncovered_lines") or [],
                h.get("partial_branch_lines") or {},
            )
        )

    target_block = annotated_main
    if helper_blocks:
        target_block += "\n\n// --- Called Private Helper(s) ---\n" + "\n\n".join(helper_blocks)

    # Branch checklist
    checklist_items = method.get("branch_checklist") or []
    checklist_lines = [
        f"- Line {b['line']} [{b['kind']}]: {b['description']}" for b in checklist_items[:25]
    ]
    checklist_str = "\n".join(checklist_lines) if checklist_lines else "- Cover standard happy path and edge inputs."

    dep_sigs = _format_dependency_signatures(
        method, work_item.attached_private_helpers, symbol_table, collisions
    )

    existing_names: List[str] = []
    for em in target_cls.get("existing_test_matches") or []:
        existing_names.extend(em.get("test_methods") or [])
    if locked_passing_methods:
        existing_names.extend(locked_passing_methods)
    existing_str = (
        "Already covered/passing (do NOT duplicate these names or scenarios):\n- "
        + "\n- ".join(dict.fromkeys(existing_names[:25]))
        if existing_names
        else "No existing tests matched for this method yet."
    )

    sections = [
        f"<ScaffoldHeader>\n{scaffold_header}\n</ScaffoldHeader>",
        f"<TargetMethod name=\"{method['name']}\" class=\"{target_cls['global_name']}\">\n```csharp\n{target_block}\n```\n</TargetMethod>",
        f"<BranchChecklist>\n{checklist_str}\n</BranchChecklist>",
        f"<DependencySignatures>\n{dep_sigs}\n</DependencySignatures>",
        f"<ExistingTestsSummary>\n{existing_str}\n</ExistingTestsSummary>",
    ]

    one_shot = _extract_one_shot_existing_test(target_cls, method.get("name", ""))
    if one_shot:
        sections.append(
            f"<ExistingTestExample>\nMatch the real repo string formats, DTO setup, and mock style shown below:\n"
            f"```csharp\n{one_shot}\n```\n</ExistingTestExample>"
        )

    if learned_lessons or verified_passing_example:
        lp_parts: List[str] = []
        if learned_lessons:
            lp_parts.append(
                "Avoid repeating these ALREADY-SOLVED errors (fixed in a previous sub-iteration):\n- "
                + "\n- ".join(dict.fromkeys(learned_lessons[-4:]))
            )
        if verified_passing_example:
            lp_parts.append(
                "USE this verified passing test pattern (copy its exact input formats/DTO setup/mocks):\n"
                f"```csharp\n{verified_passing_example.strip()[:1600]}\n```"
            )
        sections.append("<VerifiedWorkingPattern>\n" + "\n\n".join(lp_parts) + "\n</VerifiedWorkingPattern>")

    if repair_feedback:
        sections.append(
            f"<RepairFeedback>\n{repair_feedback}\n"
            "Fix ONLY the broken/failing test method(s) above. Do NOT repeat already-passing tests.\n</RepairFeedback>"
        )
    elif delta_only_lines:
        sections.append(
            f"<CoverageDelta>\nRemaining uncovered lines (hits=0): {', '.join(map(str, delta_only_lines[:30]))}\n"
            "Write ONLY additional `[Fact]`/`[Theory]` methods that execute these remaining unhit lines.\n</CoverageDelta>"
        )

    user_prompt = "\n\n".join(sections)
    if len(user_prompt) > MAX_PROMPT_CHARS:
        # Trim dependency signatures first to preserve target method & scaffold header
        trimmed_deps = dep_sigs[: max(800, len(dep_sigs) - (len(user_prompt) - MAX_PROMPT_CHARS) - 200)]
        sections[3] = f"<DependencySignatures>\n{trimmed_deps}\n// ... [trimmed for prompt budget]\n</DependencySignatures>"
        user_prompt = "\n\n".join(sections)
    if len(user_prompt) > MAX_PROMPT_CHARS:
        user_prompt = user_prompt[:MAX_PROMPT_CHARS] + "\n// ... [prompt capped]"

    return TEST_GENERATOR_SYSTEM_PROMPT, user_prompt


class TestGeneratorAgent:
    """
    Agent 1: Uses the EXISTING unmodified `CustomModelClient` (Qwen 122B-A10B config)
    to generate pure xUnit `[Fact]`/`[Theory]` methods only.
    """

    def __init__(self, model_client: Optional[CustomModelClient] = None):
        self.model_client = model_client or CustomModelClient()
        self.logger = get_logger()

    def generate_methods(
        self,
        scaffold_header: str,
        work_item: MethodWorkItem,
        symbol_table: Dict[str, Dict[str, Any]],
        collisions: Dict[str, List[str]],
        repair_feedback: Optional[str] = None,
        delta_only_lines: Optional[List[int]] = None,
        locked_passing_methods: Optional[List[str]] = None,
        learned_lessons: Optional[List[str]] = None,
        verified_passing_example: str = "",
    ) -> List[Dict[str, Any]]:
        """Calls `CustomModelClient.generate` and parses individual methods via Roslyn AST."""
        sys_prompt, user_prompt = build_method_prompt(
            scaffold_header=scaffold_header,
            work_item=work_item,
            symbol_table=symbol_table,
            collisions=collisions,
            repair_feedback=repair_feedback,
            delta_only_lines=delta_only_lines,
            locked_passing_methods=locked_passing_methods,
            learned_lessons=learned_lessons,
            verified_passing_example=verified_passing_example,
        )

        resp = self.model_client.generate(
            system_prompt=sys_prompt,
            user_prompt=user_prompt,
            response_contract="method_tests",
        )
        raw_code = extract_csharp_code(resp.content)
        if not raw_code.strip():
            return []

        parsed = parse_test_methods_roslyn(raw_code)
        valid_methods: List[Dict[str, Any]] = []
        for m in parsed.get("methods") or []:
            if not m.get("has_test_attr"):
                continue
            if m.get("uses_fluent_assertions"):
                self.logger.warning(f"[AGENT 1] Rejected `{m['name']}` (forbidden FluentAssertions/.Should() usage).")
                continue
            if m.get("uses_dbcontext_mock"):
                self.logger.warning(f"[AGENT 1] Rejected `{m['name']}` (forbidden DbContext/DbSet Moq setup).")
                continue
            valid_methods.append(_auto_fix_common_syntax_slips(m))
        return valid_methods

    def repair_single_test(
        self,
        scaffold_header: str,
        method_name: str,
        broken_code: str,
        error_detail: str,
        throwing_snippet: str = "",
        symbol_hints: str = "",
        target_method_source: str = "",
    ) -> Optional[Dict[str, Any]]:
        """Runs a tiny, surgical LLM repair call targeting ONE failing/broken `[Fact]`/`[Theory]` method."""
        parts = [
            f"<ScaffoldHeader>\n{scaffold_header}\n</ScaffoldHeader>",
            f"<FailingTest name=\"{method_name}\">\n```csharp\n{broken_code.strip()}\n```\n</FailingTest>",
            f"<Error>\n{error_detail.strip()[:1200]}\n</Error>",
        ]
        if throwing_snippet:
            parts.append(
                f"<ProductionCodeWhereThrown>\n```csharp\n{throwing_snippet[:2000]}\n```\n</ProductionCodeWhereThrown>"
            )
        elif target_method_source:
            parts.append(
                f"<TargetMethodLogic>\n```csharp\n{target_method_source.strip()[:2800]}\n```\n</TargetMethodLogic>"
            )
        if symbol_hints:
            parts.append(f"<RoslynSignatures>\n{symbol_hints[:2500]}\n</RoslynSignatures>")

        resp = self.model_client.generate(
            system_prompt=SINGLE_REPAIR_SYSTEM_PROMPT,
            user_prompt="\n\n".join(parts),
            response_contract="method_tests",
        )
        raw_code = extract_csharp_code(resp.content)
        if not raw_code.strip():
            return None
        parsed = parse_test_methods_roslyn(raw_code)
        cands = [
            m for m in (parsed.get("methods") or [])
            if m.get("has_test_attr") and not m.get("uses_fluent_assertions") and not m.get("uses_dbcontext_mock")
        ]
        if not cands:
            return None
        picked = next((m for m in cands if m.get("name") == method_name), cands[0])
        body = picked.get("full_text") or ""
        if re.search(r"Assert\.True\s*\(\s*true\s*\)", body):
            return None
        if not re.search(r"\b(?:Assert\.|Verify\s*\(|Throws(?:Async)?\s*<)", body):
            return None
        return _auto_fix_common_syntax_slips(picked)


def _parse_cs_errors_with_lines(build_output: str, test_file: Path) -> Tuple[List[str], List[int]]:
    """Extracts `(error_lines, offending_line_numbers_in_test_file)` from `dotnet build` output."""
    errors: List[str] = []
    line_nos: List[int] = []
    fname = test_file.name.lower()
    for ln in (build_output or "").splitlines():
        if ": error CS" in ln or ": error MSB" in ln or ": error NU" in ln:
            errors.append(ln.strip())
            if fname in ln.lower():
                m = re.search(r"\((\d+),\d+\)", ln)
                if m:
                    line_nos.append(int(m.group(1)))
    return errors, sorted(set(line_nos))


def _map_lines_to_injected_methods(test_file: Path, injected_names: List[str], err_lines: List[int]) -> Set[str]:
    """Maps compiler error line numbers back to the exact offending `[Fact]`/`[Theory]` method(s)."""
    if not err_lines or not injected_names or not test_file.is_file():
        return set()
    parsed = parse_test_methods_roslyn(test_file.read_text(encoding="utf-8-sig", errors="ignore"))
    injected_set = set(injected_names)
    err_set = set(err_lines)
    offending: Set[str] = set()
    for m in parsed.get("methods") or []:
        if m["name"] not in injected_set:
            continue
        if any(m["start_line"] <= ln <= m["end_line"] for ln in err_set):
            offending.add(m["name"])
    return offending


def _parse_trx_pass_fail(
    test_output: str,
    trx_file: Optional[Path],
    injected_names: List[str],
) -> Tuple[Set[str], Set[str], Dict[str, str]]:
    """Returns `(passed_method_names, failed_method_names, failure_messages)` from exact TRX or console."""
    passed: Set[str] = set()
    failed: Set[str] = set()
    messages: Dict[str, str] = {}
    injected_set = set(injected_names)

    if trx_file is not None and trx_file.is_file():
        try:
            root = ET.parse(trx_file).getroot()
            for elem in root.iter():
                if not elem.tag.endswith("UnitTestResult"):
                    continue
                tname = elem.attrib.get("testName", "")
                outcome = elem.attrib.get("outcome", "")
                short = tname.split("(")[0].rsplit(".", 1)[-1]
                if short not in injected_set:
                    continue
                if outcome.lower() == "passed":
                    passed.add(short)
                elif outcome.lower() in ("failed", "timeout", "error"):
                    failed.add(short)
                    msg_parts = [
                        c.text.strip()
                        for c in elem.iter()
                        if (c.tag.endswith("Message") or c.tag.endswith("StackTrace")) and c.text and c.text.strip()
                    ]
                    messages[short] = "\n".join(msg_parts)[:1000]
        except Exception:
            pass

    # If a [Theory] had any failing case, classify it as failed (not locked as passed)
    passed -= failed

    if not passed and not failed and test_output:
        for name in injected_names:
            esc = re.escape(name)
            if (
                re.search(rf"\bFailed\b.*?\b{esc}\b", test_output)
                or re.search(rf"\b{esc}(?:\([^)]*\))?\s+\[FAIL\]", test_output)
                or re.search(rf"error\s+TESTERROR:.*?\b{esc}\b", test_output)
            ):
                failed.add(name)
                messages[name] = test_output[-800:]
            elif (
                re.search(rf"\bPassed\b.*?\b{esc}\b", test_output)
                or re.search(rf"\b{esc}(?:\([^)]*\))?\s+\[PASS\]", test_output)
            ):
                passed.add(name)
    return passed, failed, messages


@dataclass
class MethodRunResult:
    method_name: str
    iterations_used: int
    locked_passed: List[str] = field(default_factory=list)
    removed_failed: List[str] = field(default_factory=list)
    final_line_rate: float = 0.0
    uncovered_lines: List[int] = field(default_factory=list)
    status: str = "PENDING"


@dataclass
class ClassRunResult:
    target_class: Dict[str, Any]
    test_file: Path
    test_class_fqn: str
    baseline_line_rate: float
    final_line_rate: float
    final_branch_rate: float
    new_tests_added: int
    existing_tests_matched: int
    guard_tests_added: int
    uncovered_lines: List[int] = field(default_factory=list)
    method_results: List[MethodRunResult] = field(default_factory=list)
    top_up_executed: bool = False
    status: str = "BELOW_TARGET"


class BuildAndCoverageAgent:
    """
    Agent 2: Validates generated `[Fact]`/`[Theory]` methods via fast `dotnet build --no-restore`,
    cumulative scoped `dotnet test --no-restore --no-build` (45s deadlock timeout),
    per-`[Fact]` pass locking, atomic Roslyn rollback, and class-level >90% top-up.
    """

    def __init__(self, test_csproj: Path, generator: TestGeneratorAgent):
        self.test_csproj = Path(test_csproj).resolve()
        self.generator = generator
        self.logger = get_logger()
        # Cross-method & cross-class memory so solved bugs (like delimiter/mock/null traps) never repeat
        self.repo_lessons: List[str] = []
        self.class_lessons: Dict[str, List[str]] = {}
        self.class_verified_examples: Dict[str, str] = {}

    def _fast_build_no_restore(self, timeout_sec: float = 120.0) -> Tuple[bool, str]:
        cmd = [get_dotnet_cmd(), "build", str(self.test_csproj), "--no-restore"]
        proc = run_subprocess_safe(cmd, timeout=timeout_sec)
        combined = f"{proc.stdout}\n{proc.stderr}".strip()
        return proc.returncode == 0, combined

    def _fast_test_single_no_build(self, test_fqn: str, method_name: str, timeout_sec: float = 30.0) -> Tuple[bool, str]:
        """Runs ONE test method without Coverlet overhead for fast sub-iteration verification."""
        flt = f"FullyQualifiedName~{test_fqn}.{method_name}"
        cmd = [get_dotnet_cmd(), "test", str(self.test_csproj), "--no-restore", "--no-build", "--filter", flt]
        proc = run_subprocess_safe(cmd, timeout=timeout_sec)
        combined = f"{proc.stdout}\n{proc.stderr}".strip()
        return proc.returncode == 0, combined

    def _repair_single_failing_method(
        self,
        test_file: Path,
        test_fqn: str,
        scaffold_header: str,
        method_name: str,
        broken_code: str,
        initial_error: str,
        initial_throwing_snippet: str,
        symbol_table: Dict[str, Dict[str, Any]],
        collisions: Dict[str, List[str]],
        extra_usings: List[str],
        target_method_source: str = "",
        max_sub_iterations: int = MAX_FIX_SUB_ITERATIONS,
    ) -> Tuple[bool, Optional[str], str]:
        """
        Attempts up to `max_sub_iterations` surgical repair calls on ONE failing/broken test method.
        Returns `(True, final_method_name, fixed_code)` if compiled & passed; `(False, None, "")` otherwise.
        """
        cur_code = broken_code
        cur_err = initial_error
        cur_throw = initial_throwing_snippet

        for sub_iter in range(1, max_sub_iterations + 1):
            self.logger.info(f"[SUB-FIX] `{method_name}` — sub-attempt {sub_iter}/{max_sub_iterations}")
            pre_bytes = test_file.read_bytes() if test_file.is_file() else b""
            pre_enc = "utf-8-sig" if pre_bytes.startswith(b"\xef\xbb\xbf") else "utf-8"
            pre_text = pre_bytes.decode(pre_enc, errors="ignore")

            cs_hint_lines = [ln for ln in cur_err.splitlines() if "CS" in ln or "error " in ln]
            sym_hints = _build_diagnostic_symbol_hints(
                cs_hint_lines or [cur_err], symbol_table, collisions, broken_snippets=[cur_code]
            )
            try:
                candidate = self.generator.repair_single_test(
                    scaffold_header=scaffold_header,
                    method_name=method_name,
                    broken_code=cur_code,
                    error_detail=cur_err,
                    throwing_snippet=cur_throw,
                    symbol_hints=sym_hints,
                    target_method_source=target_method_source,
                )
            except (ModelNotConfiguredError, ModelRateLimitError):
                raise
            except Exception as exc:
                self.logger.warning(f"[SUB-FIX] `{method_name}` LLM error: {exc}")
                return False, None, ""

            if not candidate:
                cur_err = "Previous reply had no valid pure-xUnit [Fact]/[Theory] method with real assertions."
                continue

            inserted = inject_methods_at_anchor(test_file, [candidate], extra_usings=extra_usings)
            if not inserted:
                write_text_resilient(test_file, pre_text, encoding=pre_enc)
                continue
            ins_name = inserted[0]

            build_ok, build_out = self._fast_build_no_restore()
            if not build_ok:
                cs_errs, _ = _parse_cs_errors_with_lines(build_out, test_file)
                write_text_resilient(test_file, pre_text, encoding=pre_enc)
                cur_code = candidate.get("full_text") or cur_code
                cur_err = "Compile errors:\n" + "\n".join(cs_errs[:10])
                self.logger.warning(f"[SUB-FIX] sub-attempt {sub_iter}/{max_sub_iterations} compile failed ({_summarize_cs_errors(cs_errs)})")
                continue

            test_ok, test_out = self._fast_test_single_no_build(test_fqn, ins_name)
            if test_ok:
                self.logger.info(f"[SUB-FIX] FIXED & LOCKED `{ins_name}` on sub-attempt {sub_iter}/{max_sub_iterations}.")
                return True, ins_name, (candidate.get("full_text") or "")

            write_text_resilient(test_file, pre_text, encoding=pre_enc)
            cur_code = candidate.get("full_text") or cur_code
            cur_err = "Runtime failure:\n" + " | ".join(
                ln.strip() for ln in test_out.splitlines() if ln.strip()
            )[-900:]
            brief_rt = next(
                (ln.strip()[:100] for ln in test_out.splitlines() if any(k in ln for k in ("Assert.", "Expected:", "Actual:", "Exception"))),
                "assertion/runtime failure",
            )
            self.logger.warning(f"[SUB-FIX] sub-attempt {sub_iter}/{max_sub_iterations} failed ({brief_rt})")
            snips, _ = _extract_throwing_source_snippets({ins_name: test_out}, test_file)
            if snips:
                cur_throw = snips

        return False, None, ""

    def process_method(
        self,
        work_item: MethodWorkItem,
        scaffold_info: Dict[str, Any],
        symbol_table: Dict[str, Dict[str, Any]],
        collisions: Dict[str, List[str]],
        max_iterations: int = MAX_METHOD_ITERATIONS,
        max_sub_iterations: int = MAX_FIX_SUB_ITERATIONS,
    ) -> MethodRunResult:
        """Runs Tasks 5.3 & 5.4 (up to 3 iterations + per-`[Fact]` pass locking + atomic rollback)."""
        test_file: Path = scaffold_info["file_path"]
        test_fqn: str = scaffold_info["test_class_fqn"]
        scaffold_header: str = scaffold_info["scaffold_header"]
        target_cls = work_item.target_class
        method_info = work_item.method
        existing_fqns = [m["test_class_fqn"] for m in (target_cls.get("existing_test_matches") or [])]

        result = MethodRunResult(
            method_name=method_info["name"],
            iterations_used=0,
            final_line_rate=work_item.baseline_line_rate,
            uncovered_lines=list(work_item.uncovered_lines),
        )

        cls_key = target_cls.get("full_name") or target_cls.get("name") or ""
        repair_feedback: Optional[str] = None
        delta_lines: Optional[List[int]] = None
        locked_passing: List[str] = []
        # Seed with repo-wide & class-wide lessons learned from earlier methods/files!
        learned_lessons: List[str] = list(
            dict.fromkeys(self.repo_lessons[-3:] + self.class_lessons.get(cls_key, [])[-4:])
        )
        verified_passing_example: str = self.class_verified_examples.get(cls_key, "")

        for iteration in range(1, max_iterations + 1):
            result.iterations_used = iteration
            self.logger.info(
                f"[AGENT 2] `{target_cls['name']}.{method_info['name']}` — Iteration {iteration}/{max_iterations}"
            )

            try:
                generated_methods = self.generator.generate_methods(
                    scaffold_header=scaffold_header,
                    work_item=work_item,
                    symbol_table=symbol_table,
                    collisions=collisions,
                    repair_feedback=repair_feedback,
                    delta_only_lines=delta_lines,
                    locked_passing_methods=locked_passing,
                    learned_lessons=learned_lessons,
                    verified_passing_example=verified_passing_example,
                )
            except (ModelNotConfiguredError, ModelRateLimitError):
                raise
            except Exception as exc:
                self.logger.warning(f"[AGENT 1 ERROR] `{method_info['name']}` iter {iteration}: {exc}")
                repair_feedback = f"Previous generation failed: {exc}"
                continue

            if not generated_methods:
                repair_feedback = "No valid pure-xUnit `[Fact]`/`[Theory]` methods were returned. Return ONLY valid methods without FluentAssertions or DbContext mocks."
                continue

            # Resolve exact non-colliding namespaces from method refs AND generated test code
            extra_usings = _resolve_missing_usings_from_code(
                methods=generated_methods,
                base_ref_types=method_info.get("referenced_types") or [],
                symbol_table=symbol_table,
                collisions=collisions,
            )

            # Snapshot exact pre-inject file bytes for atomic rollback if Roslyn removal cannot recover syntax
            pre_inject_bytes = test_file.read_bytes() if test_file.is_file() else b""
            pre_inject_bom = pre_inject_bytes.startswith(b"\xef\xbb\xbf")
            pre_inject_enc = "utf-8-sig" if pre_inject_bom else "utf-8"
            pre_inject_text = pre_inject_bytes.decode(pre_inject_enc, errors="ignore")

            injected_names = inject_methods_at_anchor(test_file, generated_methods, extra_usings=extra_usings)
            injected_src_by_name = {m["name"]: (m.get("full_text") or "") for m in generated_methods}

            # Step A: Fast Compile Check (`dotnet build --no-restore`)
            build_ok, build_out = self._fast_build_no_restore()
            if not build_ok:
                cs_errors, err_lines = _parse_cs_errors_with_lines(build_out, test_file)
                offending = _map_lines_to_injected_methods(test_file, injected_names, err_lines)
                if not offending:
                    # Unknown or structural compile error — restore exact pre-inject snapshot atomically
                    write_text_resilient(test_file, pre_inject_text, encoding=pre_inject_enc)
                    offending = set(injected_names)
                else:
                    removed_cnt = remove_test_methods_roslyn(test_file, offending)
                    if removed_cnt == 0:
                        write_text_resilient(test_file, pre_inject_text, encoding=pre_inject_enc)
                        offending = set(injected_names)

                result.removed_failed.extend(sorted(offending))
                kept = [n for n in injected_names if n not in offending]
                err_brief = _summarize_cs_errors(cs_errors)
                if kept:
                    self.logger.info(
                        f"[SALVAGE] Kept {len(kept)} error-free method(s), repairing {len(offending)} broken ({err_brief})."
                    )
                else:
                    self.logger.info(
                        f"[REPAIR] Repairing {len(offending)} broken method(s) ({err_brief})."
                    )

                # Feed back exact CS errors + exact Roslyn symbol hints (incl. nested DTOs from broken code!)
                # + broken method source so the model FIXES the offending methods instead of guessing from scratch!
                broken_snippets = [
                    injected_src_by_name[n] for n in sorted(offending)[:3] if injected_src_by_name.get(n)
                ]
                symbol_hints = _build_diagnostic_symbol_hints(
                    cs_errors, symbol_table, collisions, broken_snippets=broken_snippets
                )
                fb_parts = [
                    f"Compile errors in {', '.join(sorted(offending))}:\n" + "\n".join(cs_errors[:12])
                ]
                if symbol_hints:
                    fb_parts.append("EXACT Roslyn Signatures for Error Types:\n" + symbol_hints)
                if broken_snippets:
                    fb_parts.append(
                        "BROKEN Method Code to FIX directly (keep exact logic/scenario, fix ONLY the errors above):\n"
                        + "\n\n".join(broken_snippets)[:2800]
                    )
                repair_feedback = "\n\n".join(fb_parts)
                delta_lines = None
                continue

            # Step B: Cumulative Scoped Test & Coverage Run (configurable deadlock timeout, default 60s)
            scoped_timeout = parse_float_env(["DOTNET_SCOPED_TEST_TIMEOUT"], 60.0)
            iter_xml = self.test_csproj.parent / "TestResults" / "iter.cobertura.xml"
            snap: CoverageSnapshot = run_scoped_coverage(
                test_csproj=self.test_csproj,
                target_assembly=target_cls["assembly"],
                target_full_class_name=target_cls["full_name"],
                existing_test_fqns=existing_fqns,
                autogen_test_fqn=test_fqn,
                timeout_sec=scoped_timeout,
                output_xml=iter_xml,
            )

            # Step C: Per-`[Fact]` Pass Locking (uses exact per-run TRX, never stale TRX)
            passed_now, failed_now, fail_msgs = _parse_trx_pass_fail(
                snap.raw_output,
                snap.trx_path,
                injected_names,
            )
            if snap.timed_out:
                remove_test_methods_roslyn(test_file, set(injected_names))
                result.removed_failed.extend(injected_names)
                repair_feedback = "Test run timed out (>45s deadlock). Avoid blocking `.Result`/`.Wait()` or infinite loops."
                delta_lines = None
                continue

            # If runner succeeded with zero failed tests, lock all injected methods
            if snap.returncode == 0 and not failed_now:
                passed_now = set(injected_names)

            if passed_now:
                for p in sorted(passed_now):
                    if p not in locked_passing:
                        locked_passing.append(p)
                result.locked_passed = list(locked_passing)

            if failed_now:
                remove_test_methods_roslyn(test_file, failed_now)
                result.removed_failed.extend(sorted(failed_now))

            # Evaluate method coverage from cumulative Cobertura XML
            cc = get_class_coverage(snap, target_cls["full_name"])
            m_rate, m_uncov, m_partials = compute_method_line_coverage(method_info, cc)
            work_item.uncovered_lines = m_uncov
            work_item.partial_branch_lines = m_partials
            result.final_line_rate = m_rate
            result.uncovered_lines = m_uncov

            # Immediate Success Exit: build ok, tests pass, method line-rate > 0.90
            if not failed_now and m_rate > COVERAGE_TARGET_RATE:
                result.status = "PASS"
                self.logger.info(
                    f"[PASS] `{target_cls['name']}.{method_info['name']}` reached {m_rate*100:.1f}% line coverage."
                )
                return result

            if failed_now:
                throwing_snippets, loc_by_method = _extract_throwing_source_snippets(fail_msgs, test_file)

                # Minimal 1-line console summary per failure including exact `File.cs:line` when available
                for fn in sorted(failed_now)[:3]:
                    raw_msg = fail_msgs.get(fn, "assertion failure")
                    one_line = " | ".join(ln.strip() for ln in raw_msg.splitlines() if ln.strip())[:120]
                    loc_tag = f" @ {loc_by_method[fn]}" if fn in loc_by_method else ""
                    self.logger.warning(f"[FAIL ] `{fn}`{loc_tag}: {one_line}")
                if len(failed_now) > 3:
                    self.logger.warning(f"[FAIL ] ... and {len(failed_now) - 3} more failing test(s).")

                # Sub-iteration: surgically repair each failing method BEFORE giving up & deleting it!
                still_failed: List[str] = []
                if max_sub_iterations > 0:
                    for fn in sorted(failed_now)[:MAX_SUB_REPAIRS_PER_ITER]:
                        broken_src = injected_src_by_name.get(fn, "")
                        if not broken_src:
                            still_failed.append(fn)
                            continue
                        err_msg = fail_msgs.get(fn, "assertion failure")
                        fn_snip, _ = _extract_throwing_source_snippets({fn: err_msg}, test_file)
                        fixed_ok, fixed_name, fixed_code = self._repair_single_failing_method(
                            test_file=test_file,
                            test_fqn=test_fqn,
                            scaffold_header=scaffold_header,
                            method_name=fn,
                            broken_code=broken_src,
                            initial_error=err_msg,
                            initial_throwing_snippet=fn_snip or throwing_snippets,
                            symbol_table=symbol_table,
                            collisions=collisions,
                            extra_usings=extra_usings,
                            target_method_source=method_info.get("source_code", ""),
                            max_sub_iterations=max_sub_iterations,
                        )
                        if fixed_ok and fixed_name:
                            if fixed_name not in locked_passing:
                                locked_passing.append(fixed_name)
                            if fn in result.removed_failed:
                                result.removed_failed.remove(fn)
                            result.locked_passed = list(locked_passing)
                            # Carry forward the rescued working test & lesson across iterations, methods, AND other classes!
                            loc_str = f" @ {loc_by_method[fn]}" if fn in loc_by_method else ""
                            short_err = " | ".join(ln.strip() for ln in err_msg.splitlines() if ln.strip())[:110]
                            lesson = f"Avoided `{short_err}`{loc_str} by matching the rescued test pattern."
                            if lesson not in learned_lessons:
                                learned_lessons.append(lesson)
                            cls_list = self.class_lessons.setdefault(cls_key, [])
                            if lesson not in cls_list:
                                cls_list.append(lesson)
                                del cls_list[:-8]
                            if lesson not in self.repo_lessons:
                                self.repo_lessons.append(lesson)
                                del self.repo_lessons[:-8]
                            if fixed_code and not verified_passing_example:
                                verified_passing_example = fixed_code
                            if fixed_code and cls_key and cls_key not in self.class_verified_examples:
                                self.class_verified_examples[cls_key] = fixed_code
                        else:
                            still_failed.append(fn)
                    still_failed.extend(sorted(failed_now)[MAX_SUB_REPAIRS_PER_ITER:])
                else:
                    still_failed = sorted(failed_now)

                self.logger.info(
                    f"[LOCK ] Kept {len(locked_passing)} total passing, "
                    f"{len(still_failed)} still failing after sub-iteration."
                )

                if not still_failed:
                    # Every failing test was rescued! Re-measure coverage immediately so we exit if already >90%.
                    post_snap: CoverageSnapshot = run_scoped_coverage(
                        test_csproj=self.test_csproj,
                        target_assembly=target_cls["assembly"],
                        target_full_class_name=target_cls["full_name"],
                        existing_test_fqns=existing_fqns,
                        autogen_test_fqn=test_fqn,
                        timeout_sec=scoped_timeout,
                        output_xml=iter_xml,
                    )
                    post_cc = get_class_coverage(post_snap, target_cls["full_name"])
                    post_rate, post_uncov, post_partials = compute_method_line_coverage(method_info, post_cc)
                    if post_cc is not None and post_cc.lines_valid > 0:
                        prev_uncov_set = set(result.uncovered_lines)
                        m_rate, m_uncov, m_partials = post_rate, post_uncov, post_partials
                        work_item.uncovered_lines = m_uncov
                        work_item.partial_branch_lines = m_partials
                        result.final_line_rate = m_rate
                        result.uncovered_lines = m_uncov
                        if prev_uncov_set and set(m_uncov) == prev_uncov_set:
                            self.logger.info(
                                f"[NO-GAIN] Rescued test(s) passed with 0 new lines covered; steering next iteration to {len(m_uncov)} unhit line(s)."
                            )
                            stall_note = (
                                f"Previous rescued test(s) passed with ZERO new lines covered — do NOT repeat the same "
                                f"early-return/error branch! Choose inputs that execute lines: {', '.join(map(str, m_uncov[:15]))}."
                            )
                            if stall_note not in learned_lessons:
                                learned_lessons.append(stall_note)
                    if m_rate > COVERAGE_TARGET_RATE or not m_uncov:
                        result.status = "PASS" if m_rate > COVERAGE_TARGET_RATE else "BELOW_TARGET"
                        self.logger.info(
                            f"[PASS] `{target_cls['name']}.{method_info['name']}` reached {m_rate*100:.1f}% after sub-iteration."
                        )
                        return result
                    repair_feedback = None
                    delta_lines = m_uncov
                    continue

                detail = "\n".join(f"- {fn}: {fail_msgs.get(fn, 'assertion failure')}" for fn in still_failed[:5])
                fail_snippets = [
                    injected_src_by_name[fn] for fn in still_failed[:2] if injected_src_by_name.get(fn)
                ]
                repair_feedback = (
                    f"Locked {len(locked_passing)} passing test(s). Fix ONLY the failing test(s):\n{detail}"
                )
                if throwing_snippets:
                    repair_feedback += (
                        "\n\nEXACT Production Code Where Exception Was Thrown:\n"
                        f"```csharp\n{throwing_snippets}\n```"
                    )
                if fail_snippets:
                    repair_feedback += (
                        "\n\nFAILING Method Code to FIX directly:\n"
                        + "\n\n".join(fail_snippets)[:2000]
                    )
                delta_lines = None
            else:
                # Coverage Delta Path (all tests passed, method line-rate <= 0.90)
                repair_feedback = None
                delta_lines = m_uncov if m_uncov else None
                if delta_lines:
                    self.logger.info(
                        f"[DELTA] All {len(passed_now)} new test(s) passed & locked "
                        f"(method cov={m_rate*100:.1f}%, {len(delta_lines)} unhit line(s) left)."
                    )
                if not delta_lines:
                    result.status = "PASS" if m_rate > COVERAGE_TARGET_RATE else "BELOW_TARGET"
                    return result

        # Atomic Rollback Guard: confirm final file still compiles cleanly
        build_ok, _ = self._fast_build_no_restore()
        if not build_ok:
            self.logger.warning(f"[ROLLBACK] Final build broken after 3 iterations on `{method_info['name']}`; ensuring clean compile.")
            if result.locked_passed:
                # Keep only previously verified passing methods
                parsed = parse_test_methods_roslyn(test_file.read_text(encoding="utf-8-sig", errors="ignore"))
                keep_set = set(result.locked_passed)
                extra = {
                    m["name"] for m in (parsed.get("methods") or [])
                    if m["name"] not in keep_set and not m["name"].startswith("Constructor_When")
                }
                if extra:
                    remove_test_methods_roslyn(test_file, extra)

        result.status = "PASS" if result.final_line_rate > COVERAGE_TARGET_RATE else "BELOW_TARGET"
        return result

    def process_class(
        self,
        target_class: Dict[str, Any],
        work_items: List[MethodWorkItem],
        scaffold_info: Dict[str, Any],
        symbol_table: Dict[str, Dict[str, Any]],
        collisions: Dict[str, List[str]],
    ) -> ClassRunResult:
        """Runs all queued methods for a class + Task 5.5 class-level >90% top-up pass."""
        test_file: Path = scaffold_info["file_path"]
        test_fqn: str = scaffold_info["test_class_fqn"]
        existing_matches = target_class.get("existing_test_matches") or []
        existing_fqns = [m["test_class_fqn"] for m in existing_matches]
        baseline_rate = float(target_class.get("_baseline_line_rate", 0.0))

        cls_res = ClassRunResult(
            target_class=target_class,
            test_file=test_file,
            test_class_fqn=test_fqn,
            baseline_line_rate=baseline_rate,
            final_line_rate=baseline_rate,
            final_branch_rate=0.0,
            new_tests_added=int(scaffold_info.get("guard_tests_added", 0)),
            existing_tests_matched=sum(len(m.get("test_methods") or []) for m in existing_matches),
            guard_tests_added=int(scaffold_info.get("guard_tests_added", 0)),
        )

        for wi in work_items:
            m_res = self.process_method(
                work_item=wi,
                scaffold_info=scaffold_info,
                symbol_table=symbol_table,
                collisions=collisions,
            )
            cls_res.method_results.append(m_res)
            cls_res.new_tests_added += len(m_res.locked_passed)

        # Task 5.5: Class-level >90% verification & top-up pass
        scoped_timeout = parse_float_env(["DOTNET_SCOPED_TEST_TIMEOUT"], 60.0)
        cls_snap = run_scoped_coverage(
            test_csproj=self.test_csproj,
            target_assembly=target_class["assembly"],
            target_full_class_name=target_class["full_name"],
            existing_test_fqns=existing_fqns,
            autogen_test_fqn=test_fqn,
            timeout_sec=scoped_timeout,
        )
        cc = get_class_coverage(cls_snap, target_class["full_name"])
        if cc is not None and cc.lines_valid > 0:
            cls_res.final_line_rate = cc.line_rate
            cls_res.final_branch_rate = cls_snap.overall_branch_rate
            cls_res.uncovered_lines = cc.uncovered_lines

        if cls_res.final_line_rate <= COVERAGE_TARGET_RATE and work_items:
            # Select top 1-2 methods with most remaining unhit lines (skipping pure static blockers)
            top_candidates = [
                wi for wi in work_items
                if wi.uncovered_lines and not wi.method.get("static_blockers")
            ]
            top_candidates.sort(key=lambda w: len(w.uncovered_lines), reverse=True)
            for wi in top_candidates[:2]:
                cls_res.top_up_executed = True
                self.logger.info(
                    f"[TOP-UP] Pushing `{target_class['name']}.{wi.method['name']}` "
                    f"({len(wi.uncovered_lines)} unhit lines left) toward >90%..."
                )
                extra_res = self.process_method(
                    work_item=wi,
                    scaffold_info=scaffold_info,
                    symbol_table=symbol_table,
                    collisions=collisions,
                    max_iterations=1,
                )
                cls_res.new_tests_added += len(extra_res.locked_passed)

            # Re-measure cumulative class coverage after top-up
            cls_snap2 = run_scoped_coverage(
                test_csproj=self.test_csproj,
                target_assembly=target_class["assembly"],
                target_full_class_name=target_class["full_name"],
                existing_test_fqns=existing_fqns,
                autogen_test_fqn=test_fqn,
                timeout_sec=scoped_timeout,
            )
            cc2 = get_class_coverage(cls_snap2, target_class["full_name"])
            if cc2 is not None and cc2.lines_valid > 0:
                cls_res.final_line_rate = cc2.line_rate
                cls_res.final_branch_rate = cls_snap2.overall_branch_rate
                cls_res.uncovered_lines = cc2.uncovered_lines

        cls_res.status = "PASS" if cls_res.final_line_rate > COVERAGE_TARGET_RATE else "BELOW_TARGET"
        return cls_res
