"""
Phase 5: Context-Window-Safe Two-Agent Loop
===========================================
Reuses the existing UNMODIFIED `CustomModelClient` from `testgen.model_client`.

- Task 5.1: Minimal branch-annotated context slicer (~2,500–4,000 tokens max)
- Task 5.2: Agent 1 — `TestGeneratorAgent` (pure xUnit + Moq + EF InMemory,
  STRICTLY forbidding FluentAssertions, wrappers, and DbContext mocks)
- Task 5.3: Agent 2 — `BuildAndCoverageAgent` with fast `dotnet build --no-restore`
  compile check, cumulative scoped `dotnet test --no-restore --no-build`,
  and per-`[Fact]` pass locking & salvaging via Roslyn AST
- Task 5.4: Iterative repair, coverage-gain gate & atomic rollback guard
- Task 5.5: Class-level target verification & top-up pass
"""

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from testgen.author import extract_csharp_code
from testgen.dotnet import get_dotnet_cmd, run_subprocess_safe, write_text_resilient
from testgen.logger import get_logger, log_model_interaction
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

MAX_HELPER_LINES = 80
MAX_MAIN_METHOD_FULL_LINES = 90
MAX_PROMPT_CHARS = 18000  # ~4,500 tokens: keeps prompts lean even for 100+ line methods & many deps
MAX_DEP_TYPES = 40
MAX_DEP_CHARS = 8000
MAX_METHOD_ITERATIONS = 6
MAX_CONSECUTIVE_NO_GAIN = 2
MAX_CONSECUTIVE_EMPTY = 2
MAX_FIX_SUB_ITERATIONS = 2
MAX_SUB_REPAIRS_PER_ITER = 2
COVERAGE_TARGET_RATE = 0.90

SINGLE_REPAIR_SYSTEM_PROMPT = (
    "/no_think\n"
    "CRITICAL: Start your VERY FIRST character with ```csharp followed immediately by `[Fact]` or `[Theory]`. "
    "Output ZERO planning, reasoning, analysis, or commentary before or after the code block.\n"
    "Fix ONE failing C# xUnit test method.\n"
    "Output ONLY the single fixed [Fact] or [Theory] method inside ONE ```csharp ... ``` block.\n"
    "Rules:\n"
    "- Keep the EXACT same method name and ALL `[Fact]`/`[Theory]`/`[InlineData]` attributes.\n"
    "- NO namespace, using, class declarations, fields, or constructors.\n"
    "- Pure xUnit Assert.* ONLY (no FluentAssertions/.Should()).\n"
    "- NEVER remove assertions or write Assert.True(true).\n"
    "- NEVER dodge a runtime crash by wrapping the call in `Assert.Throws<ArgumentOutOfRangeException>`, `Assert.Throws<NullReferenceException>`, or `Assert.Throws<IndexOutOfRangeException>`, or by switching inputs to `null`/empty early returns! Fix the Arrange input using `<ProductionCodeWhereThrown>` so execution PASSES that line and enters the intended branch.\n"
    "- NEVER call `_sut()` — `_sut` is a FIELD (`_sut.Method(...)`).\n"
    "- NEVER call `_configData.Add(k, v)` — always use `_configData[k] = v;` to avoid duplicate-key ArgumentException.\n"
    "- AVOID `ArgumentOutOfRangeException` / `length ('-1')`: when production code calls `IndexOf`/`Substring`/`Split`/`Remove`, format string inputs with the EXACT delimiter, prefix, and minimum length shown in production code.\n"
    "- AVOID `Assert.Single()` / `collection was empty`: verify which Arrange inputs or mocked returns cause items to be added in `<TargetMethodLogic>`.\n"
    "- NEVER invent status/code strings (e.g. \"Passed\", \"Error\", \"Success\", \"0000\") not present in `<TargetMethodLogic>`.\n"
    "- Initialize nested DTOs/collections and mock non-null returns so `NullReferenceException` never occurs.\n"
    "- NEVER assert exact equality against `DateTime.Now`/`DateTime.UtcNow`.\n"
    "- On Assert.Equal/Assert.Null/Assert.NotNull mismatches, trace the actual `return` statements in <TargetMethodLogic> and either fix the Arrange input to enter the intended branch OR match the exact returned value.\n"
    "- Match exact CLR types in `<RoslynSignatures>` (including JSON `true`/`false` for `bool`/`bool?`, `[...]` for lists, and `Options.Create(...)` for `IOptions<T>`)."
)

TEST_GENERATOR_SYSTEM_PROMPT = (
    "/no_think\n"
    "CRITICAL: Start your VERY FIRST character with ```csharp followed immediately by `[Fact]` or `[Theory]`. "
    "Output ZERO planning, reasoning, analysis, or prose before or after the code block.\n"
    "Write EXACTLY ONE focused C# .NET 10 xUnit `[Fact]` (or `[Theory]`) test method targeting `<TargetBlock>` ONLY.\n"
    "\n"
    "RULES:\n"
    "- NO `namespace`, `using`, `class`, fields, constructors, `IDisposable`, or `FluentAssertions`/`.Should()`.\n"
    "- Pure xUnit `Assert.*` ONLY (`Assert.Equal`, `Assert.Equivalent`, `Assert.NotNull`, `Assert.Null`, `Assert.Single`, `Assert.Empty`, `Assert.True`, `Assert.False`, `Assert.IsType<T>`, `await Assert.ThrowsAsync<T>`).\n"
    "- `_sut` is a FIELD (`_sut.Method(...)`, NEVER `_sut()`). Use `_configData[k] = v;` (NEVER `_configData.Add`).\n"
    "- Use ONLY types/members/literals shown in the prompt; use `global::Full.Name` for `[COLLISION: use global::]` types.\n"
    "- Match exact CLR types from `<DependencySignatures>` (and JSON `true`/`false` for `bool`/`bool?`, `[...]` for arrays/lists, `{...}` for objects; never invent `\"Y\"`/`\"N\"`).\n"
    "- Populate nested DTOs/collections and mock non-null returns (`.Setup(...).Returns(...)`/`.ReturnsAsync(...)`) to avoid `NullReferenceException`.\n"
    "- Match exact delimiters/prefixes/lengths for `IndexOf`/`Substring`/`Split`/`Remove` (never trigger `length ('-1')`).\n"
    "- NEVER dodge crashes with `Assert.Throws<ArgumentOutOfRangeException|NullReferenceException|IndexOutOfRangeException>` (unless target explicitly throws it), `try/catch` swallowing them, `Record.Exception`, or `Assert.True(true)`.\n"
    "- Never assert exact equality to `DateTime.Now`/`DateTime.UtcNow`; use fixed `new DateTime(2025, 1, 1)` or `.Date`.\n"
    "- Seed EF InMemory via `_dbContext.Add(...)` + `SaveChangesAsync()` (never mock `DbContext`/`DbSet`/extension methods/non-virtual concrete methods).\n"
    "- Reuse exact scaffolded fields (`_sut`, `CreateSut`, `_configData`, `_dbContext`, `_*Mock`); skip unreachable concrete HTTP/network branches.\n"
    "- NEVER reassign `readonly` fields, and NEVER pass `T` directly where `CreateSut(...)` expects `IOptions<T>` (use `Options.Create(...)` or set `_*Value`). For `bool?`, write `Assert.True(x == true)` / `Assert.False(x == false)`.\n"
    "- Assert the concrete state/return/property changes executed by `<TargetBlock>` (not only `Assert.NotNull(result)`)."
)


_STACK_FRAME_FILE_RE = re.compile(r"\bin\s+((?:[A-Za-z]:\\|/)[^:\r\n]+\.cs):line\s+(\d+)")
_CRASH_EXC_NAMES = r"(?:ArgumentOutOfRangeException|NullReferenceException|IndexOutOfRangeException)"
_CRASH_DODGE_THROWS_RE = re.compile(
    rf"Assert\.Throws(?:Any)?(?:Async)?<\s*(?:global::)?(?:System\.)?({_CRASH_EXC_NAMES}|Exception)\b"
)
_CRASH_DODGE_CATCH_RE = re.compile(
    rf"\bcatch\s*\(\s*(?:global::)?(?:System\.)?({_CRASH_EXC_NAMES})\b"
)
_CRASH_DODGE_RECORD_RE = re.compile(
    rf"\bRecord\.Exception(?:Async)?\b[\s\S]{{0,300}}?\bAssert\.IsType<\s*(?:global::)?(?:System\.)?({_CRASH_EXC_NAMES}|Exception)\b"
)
_TRIVIAL_ASSERT_RE = re.compile(
    r"Assert\.True\s*\(\s*(?:true|(\d+)\s*==\s*\1)\s*\)"
)
_REDACTED_GLOBAL_RE = re.compile(r"\bglobal\s*<IP_ADDRESS>\s*(?=[A-Za-z_])", re.IGNORECASE)


def _detect_crash_dodge(body: str, target_source: str = "", original_test_source: str = "") -> Optional[str]:
    """
    Detects crash-dodging wrappers (`Assert.Throws`/`ThrowsAny`, `try/catch`, or
    `Record.Exception` + `Assert.IsType`) for runtime crashes unless already tested
    in `original_test_source` or explicitly thrown in `target_source`.
    """
    if original_test_source and any(
        k in original_test_source for k in ("Assert.Throws", "Record.Exception", "catch (", "catch(")
    ):
        return None
    for pat, label in (
        (_CRASH_DODGE_THROWS_RE, "Assert.Throws"),
        (_CRASH_DODGE_CATCH_RE, "try/catch"),
        (_CRASH_DODGE_RECORD_RE, "Record.Exception"),
    ):
        m = pat.search(body or "")
        if not m:
            continue
        exc_name = m.group(1)
        if target_source and exc_name != "Exception":
            if re.search(rf"\bthrow\s+new\s+(?:global::)?(?:System\.)?{re.escape(exc_name)}\b", target_source):
                continue
        return f"{label}<{exc_name}>"
    return None


def _restore_redacted_csharp_tokens(code: str) -> str:
    """Restores C# `global::` alias qualifiers rewritten to `<IP_ADDRESS>` by IPv6/DLP-scrubbing gateways."""
    if not code or "<ip_address>" not in code.lower():
        return code
    return _REDACTED_GLOBAL_RE.sub("global::", code)


def _extract_throwing_source_snippets(
    fail_msgs: Dict[str, str],
    test_file: Path,
    radius: int = 10,
) -> Tuple[str, Dict[str, str]]:
    """
    Reads `±radius` lines around each throwing production `*.cs:line N` frame so the LLM sees the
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


def _rewrite_config_data_add(code: str) -> str:
    """Rewrites standalone `_configData.Add(key, value)` -> `_configData[key] = value` safely (skips strings/comments/other objects)."""
    marker = "_configData.Add("
    if marker not in code:
        return code
    out: List[str] = []
    i = 0
    n = len(code)

    def _consume_string_or_comment(idx: int) -> Optional[int]:
        ch = code[idx]
        nxt = code[idx + 1] if idx + 1 < n else ""
        if ch == "/" and nxt == "/":
            nl = code.find("\n", idx + 2)
            return n if nl < 0 else nl
        if ch == "/" and nxt == "*":
            end = code.find("*/", idx + 2)
            return n if end < 0 else end + 2
        if ch == "@" and nxt == '"':
            j = idx + 2
            while j < n:
                if code[j] == '"':
                    if j + 1 < n and code[j + 1] == '"':
                        j += 2
                        continue
                    return j + 1
                j += 1
            return n
        if ch in ('"', "'"):
            j = idx + 1
            while j < n:
                if code[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if code[j] == ch:
                    return j + 1
                j += 1
            return n
        return None

    while i < n:
        skipped = _consume_string_or_comment(i)
        if skipped is not None:
            out.append(code[i:skipped])
            i = skipped
            continue
        prev = code[i - 1] if i > 0 else ""
        if (
            code.startswith(marker, i)
            and not (prev.isalnum() or prev in ("_", "."))
        ):
            arg_start = i + len(marker)
            depth = 1
            comma_idx = -1
            j = arg_start
            while j < n and depth > 0:
                inner_skip = _consume_string_or_comment(j)
                if inner_skip is not None:
                    j = inner_skip
                    continue
                c = code[j]
                if c == "(":
                    depth += 1
                elif c == ")":
                    depth -= 1
                    if depth == 0:
                        break
                elif c == "," and depth == 1 and comma_idx < 0:
                    comma_idx = j
                j += 1
            if depth == 0 and comma_idx > arg_start:
                key_expr = code[arg_start:comma_idx].strip()
                val_expr = code[comma_idx + 1 : j].strip()
                out.append(f"_configData[{key_expr}] = {val_expr}")
                i = j + 1
                continue
        out.append(code[i])
        i += 1
    return "".join(out)


def _rewrite_sut_reassignment(code: str) -> str:
    """
    Rewrites `_sut = <expr>;` (which triggers CS0191 on already-scaffolded `readonly _sut` fields)
    to `var _localSut = <expr>;` and updates subsequent `_sut` references in that method, ignoring
    string literals and comments.
    """
    m = re.search(r"(?m)^([ \t]*)_sut\s*=(?!=)", code)
    if not m:
        return code
    start = m.start()
    prefix = code[:start]
    tail = code[start:]
    # Replace leading assignment only once, then update `_sut` identifier references in `tail`
    tail = re.sub(r"^([ \t]*)_sut\s*=(?!=)", r"\1var _localSut =", tail, count=1)
    out: List[str] = []
    i = 0
    n = len(tail)
    while i < n:
        ch = tail[i]
        nxt = tail[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            end = tail.find("\n", i + 2)
            j = n if end < 0 else end
            out.append(tail[i:j])
            i = j
            continue
        if ch == "/" and nxt == "*":
            end = tail.find("*/", i + 2)
            j = n if end < 0 else end + 2
            out.append(tail[i:j])
            i = j
            continue
        if ch == "@" and nxt == '"':
            j = i + 2
            while j < n:
                if tail[j] == '"':
                    if j + 1 < n and tail[j + 1] == '"':
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            out.append(tail[i:j])
            i = j
            continue
        if ch in ('"', "'"):
            j = i + 1
            while j < n:
                if tail[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if tail[j] == ch:
                    j += 1
                    break
                j += 1
            out.append(tail[i:j])
            i = j
            continue
        if tail.startswith("_sut", i):
            prev = tail[i - 1] if i > 0 else ""
            after = tail[i + 4] if i + 4 < n else ""
            if not (prev.isalnum() or prev in ("_", ".")) and not (after.isalnum() or after == "_"):
                out.append("_localSut")
                i += 4
                continue
        out.append(ch)
        i += 1
    return prefix + "".join(out)


def _auto_fix_common_syntax_slips(method: Dict[str, Any]) -> Dict[str, Any]:
    """Deterministically repairs trivial weak-model slips (`_sut().`, `_sut = ...`, `_configData.Add`)."""
    txt = method.get("full_text") or ""
    if not txt:
        return method
    fixed = re.sub(r"(?<!\w)_sut\s*\(\s*\)\s*\.", "_sut.", txt)
    fixed = _rewrite_config_data_add(fixed)
    fixed = _rewrite_sut_reassignment(fixed)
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
        if re.search(r"\bJsonConvert\b", code_blob):
            has_newtonsoft = (
                any((s.get("namespace") or "").startswith("Newtonsoft.Json") for s in symbol_table.values())
                or any(rt.startswith("global::Newtonsoft.Json.") for rt in (base_ref_types or []))
            )
            if has_newtonsoft:
                _add_ns("Newtonsoft.Json")
    return extra_usings


_JSON_ATTR_RE = re.compile(r"\[(?:JsonProperty|JsonPropertyName|JsonConverter|Required)\b")


def _has_json_attrs(info: Dict[str, Any]) -> bool:
    return any(_JSON_ATTR_RE.search(p) for p in (info.get("properties") or []))


def _format_symbol_block(
    gn: str,
    info: Dict[str, Any],
    collisions: Dict[str, List[str]],
    focus_idents: Optional[Set[str]] = None,
    is_focus_type: bool = False,
) -> str:
    collision_note = " [COLLISION: use global::]" if info.get("name") in collisions else ""
    has_json = _has_json_attrs(info)
    lines = [f"// {info.get('kind', 'type')} {gn}{collision_note}"]
    if info.get("enum_members"):
        lines.append("  values: " + ", ".join(info["enum_members"][:20]))
    if info.get("fields"):
        f_list = list(info["fields"])
        if focus_idents:
            f_list.sort(key=lambda s: 0 if any(tok in s for tok in focus_idents if len(tok) >= 3) else 1)
        lines.append("  fields: " + "; ".join(f_list[: (18 if is_focus_type else 8)]))
    if info.get("constructors"):
        lines.append("  ctors: " + " | ".join(info["constructors"][:3]))
    if info.get("properties"):
        p_list = list(info["properties"])
        is_db_ctx = bool(info.get("is_db_context")) or (info.get("name") or "").endswith("DbContext")
        if is_db_ctx and focus_idents:
            # Keep only DbSet<T> properties referenced by name or entity type so 80-table contexts never starve DTOs!
            matched_db = [
                ps for ps in p_list
                if any(tok in ps for tok in focus_idents if len(tok) >= 3)
            ]
            p_list = matched_db if matched_db else p_list[:4]
        def _prop_rank(prop_sig: str) -> Tuple[int, int]:
            m_p = re.search(r"\b(\w+)\s*\{", prop_sig)
            in_foc = 0 if (focus_idents and m_p and m_p.group(1) in focus_idents) else 1
            is_j = 0 if _JSON_ATTR_RE.search(prop_sig) else 1
            return (in_foc, is_j)
        p_list.sort(key=_prop_rank)
        cap = 50 if (is_focus_type or has_json) else 25
        lines.append("  props: " + "; ".join(p_list[:cap]))
    if info.get("methods"):
        m_list = list(info["methods"])
        if focus_idents:
            matched = [m for m in m_list if any(tok in m for tok in focus_idents if len(tok) >= 3)]
            if matched:
                m_list = matched + [m for m in m_list if m not in matched]
                lines.append("  methods: " + "; ".join(m_list[: (8 if is_focus_type else 4)]))
            elif not info.get("properties") or info.get("kind") == "interface":
                lines.append("  methods: " + "; ".join(m_list[: (8 if is_focus_type else 4)]))
        else:
            lines.append("  methods: " + "; ".join(m_list[: (8 if is_focus_type else 4)]))
    return "\n".join(lines)


def _expand_nested_types_bfs(
    seed_types: List[str],
    symbol_table: Dict[str, Dict[str, Any]],
    max_depth: int = 3,
    max_types: int = MAX_DEP_TYPES,
    focus_idents: Optional[Set[str]] = None,
) -> List[str]:
    """
    Expands nested DTO/Request/Header/Enum/Constant types in **priority order** (never
    alphabetically) and avoids blindly expanding all 80 DbSet<Entity> tables of a DbContext.
    """
    visited: Set[str] = set()
    ordered: List[str] = []
    queue: List[Tuple[str, int]] = [(gn, 0) for gn in seed_types]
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
        is_db_ctx = bool(info.get("is_db_context")) or info.get("name", "").endswith("DbContext")
        for child_gn in info.get("referenced_types") or []:
            clean_child = (child_gn or "").rstrip("?")
            if clean_child in visited or clean_child not in symbol_table:
                continue
            if is_db_ctx:
                c_name = symbol_table[clean_child].get("name") or clean_child.rsplit(".", 1)[-1]
                matched_entity = bool(focus_idents and c_name in focus_idents)
                if not matched_entity and focus_idents:
                    # Also match `_dbContext.<DbSetProp>` accesses (e.g. `DbSet<OrderItem> Items` -> `Items`)
                    for p_sig in info.get("properties") or []:
                        if f"<{c_name}>" in p_sig or f".{c_name}>" in p_sig:
                            m_dp = re.search(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\{", p_sig)
                            if m_dp and m_dp.group(1) in focus_idents:
                                matched_entity = True
                                break
                if not matched_entity:
                    continue
            queue.append((clean_child, depth + 1))
    return ordered


def _build_diagnostic_symbol_hints(
    cs_errors: List[str],
    symbol_table: Dict[str, Dict[str, Any]],
    collisions: Dict[str, List[str]],
    broken_snippets: Optional[List[str]] = None,
) -> str:
    """
    Extracts exact Roslyn signatures for types/members mentioned in CS errors,
    generic args, JSON `Path 'Prop'` errors, and `new TypeName` / `TypeName.Member`
    tokens inside broken method code (supports exact, case-insensitive, prefix, and
    DTO property-owner matching so `CS0234`/`CS0246`/`CS1061`/`CS1503`/JSON errors resolve).
    """
    wanted_names: Set[str] = set()
    json_paths: Set[str] = set()
    for err in cs_errors:
        for m in re.finditer(r"Path\s+'([A-Za-z_][A-Za-z0-9_.\[\]]*)'", err):
            prop_tok = re.sub(r"\[\d+\]", "", m.group(1)).rsplit(".", 1)[-1]
            if len(prop_tok) >= 2:
                json_paths.add(prop_tok)
        for m in re.finditer(r"'([A-Za-z_][A-Za-z0-9_.<>,\s]*)'", err):
            raw_tok = m.group(1)
            for sub in re.split(r"[<>,\s]+", raw_tok):
                token = sub.rsplit(".", 1)[-1].strip("?")
                if len(token) >= 2:
                    wanted_names.add(token)

    for snip in broken_snippets or []:
        for m in re.finditer(r"\bnew\s+(?:global::[\w.]+\.)?([A-Z][A-Za-z0-9_]*)\b", snip):
            wanted_names.add(m.group(1))
        for m in re.finditer(r"\b([A-Z][A-Za-z0-9_]{2,})\.[A-Z][A-Za-z0-9_]*\b", snip):
            wanted_names.add(m.group(1))

    # Index symbol names lowercase for fast case-insensitive & fuzzy recovery
    lower_index: Dict[str, List[Tuple[str, Dict[str, Any]]]] = {}
    for gn, info in symbol_table.items():
        nm = (info.get("name") or "").lower()
        if nm:
            lower_index.setdefault(nm, []).append((gn, info))

    hints: List[str] = []
    seen_gn: Set[str] = set()

    def _add_hint(gn: str, info: Dict[str, Any]) -> None:
        if gn not in seen_gn and len(hints) < 16:
            seen_gn.add(gn)
            hints.append(_format_symbol_block(gn, info, collisions))

    for name in sorted(wanted_names):
        if len(hints) >= 16:
            break
        if name in collisions:
            hints.append(
                f"COLLISION `{name}` — must use full `global::` name: "
                + " OR ".join(collisions[name][:4])
            )
            continue
        exact_hits = [pair for pair in lower_index.get(name.lower(), []) if pair[1].get("name") == name]
        if exact_hits:
            for gn, info in exact_hits[:2]:
                _add_hint(gn, info)
            continue
        ci_hits = lower_index.get(name.lower(), [])
        if ci_hits:
            for gn, info in ci_hits[:2]:
                _add_hint(gn, info)
            continue
        # Fuzzy prefix, namespace-segment, or acronym fallback for shortened CS0234/CS0246 tokens
        if len(name) >= 3:
            nl = name.lower()
            def _is_fuzzy_match(info_d: Dict[str, Any]) -> bool:
                nm_raw = info_d.get("name") or ""
                nm_l = nm_raw.lower()
                if nm_l.startswith(nl) or (len(nl) >= 5 and nl in nm_l):
                    return True
                ns_parts = [pt.lower() for pt in (info_d.get("namespace") or "").split(".") if pt]
                if nl in ns_parts:
                    return True
                # Ordered-prefix token match for abbreviated type names (e.g. `OrdP` -> `OrderProfile`)
                if len(nl) >= 4:
                    pos = 0
                    for ch in nm_l:
                        if pos < len(nl) and ch == nl[pos]:
                            pos += 1
                    if pos == len(nl) and nm_raw[:1].lower() == nl[:1]:
                        return True
                return False

            prefix_hits = [
                (gn, info)
                for _nm_l, pairs in lower_index.items()
                for gn, info in pairs
                if _is_fuzzy_match(info)
            ]
            if prefix_hits:
                prefix_hits.sort(key=lambda pair: (0 if (pair[1].get("name") or "").lower().startswith(nl) else 1, len(pair[1].get("name") or ""), pair[0]))
                for gn, info in prefix_hits[:2]:
                    _add_hint(gn, info)

    # For Newtonsoft/System.Text.Json Path 'PropName' errors, include DTOs owning that property
    for prop_tok in sorted(json_paths):
        if len(hints) >= 16:
            break
        pat = re.compile(rf"\b{re.escape(prop_tok)}\b\s*\{{")
        owners = [
            (gn, info)
            for gn, info in symbol_table.items()
            if gn not in seen_gn and any(pat.search(p) for p in (info.get("properties") or []))
        ]
        for gn, info in owners[:2]:
            _add_hint(gn, info)

    return "\n".join(hints)


def _build_compile_error_coaching(cs_errors: List[str]) -> str:
    """Returns concise, universal C# compiler-error coaching hints for weak LLMs."""
    joined = "\n".join(cs_errors or [])
    tips: List[str] = []
    if "CS8175" in joined:
        tips.append(
            "- CS8175: `ref struct` (e.g. `Utf8JsonReader`, `ReadOnlySpan<T>`) cannot be used inside a lambda like `Assert.Throws<T>(() => ...)`. "
            "Use `try { _sut.Read(ref reader, ...); Assert.Fail(\"Expected exception\"); } catch (JsonException) { }` instead."
        )
    if "CS0103" in joined:
        tips.append(
            "- CS0103: Undeclared identifier — check `<ScaffoldHeader>`! ONLY listed fields exist (no `_writer`, `_options`, `_reader`). "
            "Declare them as local variables inside the test method, and use `System.Text.Encoding` / `System.IO.MemoryStream` with full namespaces."
        )
    if "CS0191" in joined:
        tips.append(
            "- CS0191: Cannot assign to a `readonly` field — declare a local variable instead of reassigning a scaffold field."
        )
    if "CS0234" in joined or "CS0246" in joined:
        tips.append(
            "- CS0234/CS0246: Missing namespace/type — fully qualify BCL types (`System.Text.Encoding`, `System.IO.MemoryStream`, `System.Text.Json.JsonSerializer`) or copy EXACT `global::Full.Namespace.TypeName` from `<DependencySignatures>` / Roslyn hints below (never invent or shorten namespace segments)."
        )
    if "CS0029" in joined:
        tips.append(
            "- CS0029: Type conversion mismatch — copy the EXACT property/return CLR type from `<DependencySignatures>` or Roslyn hints below (e.g. `string` vs `DateTime`, `bool` vs `string`, `List<T>` vs `T[]`, `int` vs `decimal`)."
        )
    if "CS1503" in joined:
        if any(k in joined for k in ("IOptions", "IOptionsSnapshot", "IOptionsMonitor")):
            tips.append(
                "- CS1503 on `IOptions<T>`: NEVER pass `T` directly into `CreateSut(...)`! Mutate/set the `_*Value` field then call `CreateSut()`, OR pass `global::Microsoft.Extensions.Options.Options.Create(cfg)`."
            )
        if "bool" in joined.lower():
            tips.append(
                "- CS1503 on `bool`/`bool?`: `Assert.True(...)`/`Assert.False(...)` require non-nullable `bool` (`Assert.True(val == true)` / `Assert.False(val == false)` for `bool?`), and `Assert.Equal(\"Y\", boolVal)` / `\"N\"` MUST be `Assert.True(boolVal)` / `Assert.False(boolVal)` (or `Assert.Equal(true, boolVal)`)."
            )
        tips.append(
            "- CS1503: Argument type mismatch — match exact parameter types in `<ScaffoldHeader>` `CreateSut(...)` and `<DependencySignatures>` (e.g. `bool` vs `string` vs `int` vs `IOptions<T>`)."
        )
    if "JsonConvert" in joined and ("CS0103" in joined or "CS0246" in joined):
        tips.append(
            "- `JsonConvert` not in scope: use `global::Newtonsoft.Json.JsonConvert` (or `global::System.Text.Json.JsonSerializer`)."
        )
    if "CS1061" in joined:
        tips.append(
            "- CS1061: Member does not exist on that type — use ONLY exact `DbSet<T>` / property / method names & casing shown in `<DependencySignatures>` or Roslyn hints below."
        )
    if "ReadOnlySpan<char>" in joined:
        tips.append(
            "- `ReadOnlySpan<char>` error: `new Utf8JsonReader(...)` requires `byte[]` (`System.Text.Encoding.UTF8.GetBytes(json)`), NOT a `string`."
        )
    if "Utf8JsonWriter" in joined and "CS1061" in joined:
        tips.append(
            "- `Utf8JsonWriter`: construct with `using var ms = new System.IO.MemoryStream(); using var writer = new System.Text.Json.Utf8JsonWriter(ms);`, call `writer.Flush();`, and read `System.Text.Encoding.UTF8.GetString(ms.ToArray())`."
        )
    return "\n".join(tips)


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


_CF_HEADER_RE = re.compile(
    r"^(?:if\s*\(|else\s+if\s*\(|else\b|switch\s*\(|case\b|default\s*:|catch\b|finally\b|for\s*\(|foreach\s*\(|while\s*\()"
)


def _strip_csharp_strings_and_comments(line: str) -> str:
    """Strips string/char literals and inline comments so brace/header scanning ignores fake braces."""
    out: List[str] = []
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        nxt = line[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            break
        if ch == "/" and nxt == "*":
            end = line.find("*/", i + 2)
            i = n if end < 0 else end + 2
            continue
        if ch == "@" and nxt == '"':
            i += 2
            while i < n:
                if line[i] == '"':
                    if i + 1 < n and line[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch in ('"', "'"):
            q = ch
            i += 1
            while i < n:
                if line[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if line[i] == q:
                    i += 1
                    break
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _split_leading_closes(code_line: str) -> Tuple[int, str]:
    """Counts leading `}` tokens (e.g. `} else if (...) {`) and returns `(count, remainder)`."""
    s = code_line.strip()
    closes = 0
    while s.startswith("}"):
        closes += 1
        s = s[1:].lstrip()
    return closes, s


def _extract_uncovered_block_specs(
    source_code: str,
    start_line: int,
    uncovered_lines: List[int],
    max_blocks: int = 12,
    is_helper: bool = False,
    helper_name: str = "",
) -> List[Dict[str, Any]]:
    """
    Groups `hits=0` lines into contiguous blocks and extracts enclosing control-flow
    predicates guarding each block (handling `} else {`, strings/comments, and nested
    braceless headers), sorted largest-first for max coverage per single test.
    """
    if not source_code or not uncovered_lines:
        return []
    src_lines = source_code.splitlines()
    end_line = start_line + len(src_lines) - 1
    in_span = sorted({ln for ln in uncovered_lines if start_line <= ln <= end_line})
    if not in_span:
        return []

    blocks: List[List[int]] = []
    for ln in in_span:
        if not blocks:
            blocks.append([ln])
            continue
        prev = blocks[-1][-1]
        if ln == prev + 1:
            blocks[-1].append(ln)
            continue
        between = [src_lines[k - start_line].strip() for k in range(prev + 1, ln)]
        if len(between) <= 2 and all(b in ("", "{", "}", "break;") for b in between):
            blocks[-1].append(ln)
        else:
            blocks.append([ln])

    enclosing_at: Dict[int, List[str]] = {}
    scope_stack: List[Tuple[int, str]] = []
    depth = 0
    pending_headers: List[str] = []
    for offset, raw in enumerate(src_lines):
        ln_no = start_line + offset
        clean = _strip_csharp_strings_and_comments(raw)
        lead_closes, rest = _split_leading_closes(clean)
        # Close preceding blocks BEFORE matching/pushing `} else if (...) {` or `} catch {`
        for _ in range(lead_closes):
            if scope_stack:
                scope_stack.pop()
            depth = max(0, depth - 1)
            pending_headers.clear()

        is_cf = bool(_CF_HEADER_RE.match(rest))
        if is_cf:
            hdr_text = raw.strip().lstrip("}").strip()[:220]
            if hdr_text:
                pending_headers.append(hdr_text)

        active = [h for _, h in scope_stack if h]
        for ph in pending_headers:
            if not active or active[-1] != ph:
                active.append(ph)
        enclosing_at[ln_no] = list(active[-4:])

        opens = rest.count("{")
        trail_closes = rest.count("}")
        for idx_o in range(opens):
            depth += 1
            attached = pending_headers.pop(0) if (idx_o == 0 and pending_headers) else ""
            if idx_o == 0 and pending_headers:
                attached = " -> ".join([attached] + pending_headers) if attached else " -> ".join(pending_headers)
                pending_headers.clear()
            scope_stack.append((depth, attached))
        for _ in range(trail_closes):
            if scope_stack:
                scope_stack.pop()
            depth = max(0, depth - 1)
        if opens == 0 and rest.endswith(";") and not is_cf:
            pending_headers.clear()

    blocks.sort(key=len, reverse=True)
    specs: List[Dict[str, Any]] = []
    prefix = f"Helper `{helper_name}` " if is_helper and helper_name else ""
    for idx, blk in enumerate(blocks[:max_blocks], 1):
        b_start, b_end = blk[0], blk[-1]
        label = f"line {b_start}" if b_start == b_end else f"lines {b_start}-{b_end}"
        guards = enclosing_at.get(b_start, [])
        if not guards and b_start > start_line:
            prev_clean = _strip_csharp_strings_and_comments(src_lines[b_start - start_line - 1])
            _pc, prev_rest = _split_leading_closes(prev_clean)
            if _CF_HEADER_RE.match(prev_rest):
                guards = [src_lines[b_start - start_line - 1].strip().lstrip("}").strip()[:220]]
        guard_str = " -> ".join(guards) if guards else "(method entry / unconditional block)"
        key_prefix = f"helper:{helper_name}" if is_helper and helper_name else "main"
        specs.append({
            "key": f"{key_prefix}:{b_start}-{b_end}",
            "lines": blk,
            "start_line": b_start,
            "end_line": b_end,
            "label": label,
            "guards": guards,
            "guard_str": guard_str,
            "is_helper": is_helper,
            "helper_name": helper_name,
            "summary": f"- {prefix}Block {idx} ({label}, {len(blk)} unhit): Guarded by: {guard_str}",
        })
    return specs


def _extract_uncovered_blocks_with_predicates(
    source_code: str,
    start_line: int,
    uncovered_lines: List[int],
    max_blocks: int = 8,
) -> List[str]:
    """Formats contiguous uncovered blocks with enclosing control-flow guards."""
    return [
        b["summary"]
        for b in _extract_uncovered_block_specs(source_code, start_line, uncovered_lines, max_blocks=max_blocks)
    ]


def _compact_scaffold_header(scaffold_header: str) -> str:
    """Strips verbose `Active Usings:` list (already present on disk & auto-added by Roslyn)."""
    lines = [
        ln for ln in (scaffold_header or "").splitlines()
        if not ln.lstrip().startswith("Active Usings:")
    ]
    return "\n".join(lines).strip()


def _annotate_source_with_coverage(
    source_code: str,
    start_line: int,
    uncovered_lines: List[int],
    partial_branch_lines: Dict[int, str],
    target_block_lines: Optional[Set[int]] = None,
) -> str:
    """Marks target/uncovered lines concisely inside `<TargetMethod>`."""
    uncov_set = set(uncovered_lines)
    out_lines: List[str] = []
    for offset, raw_ln in enumerate(source_code.splitlines()):
        ln_no = start_line + offset
        marker = ""
        if target_block_lines:
            if ln_no in target_block_lines:
                marker = f" // <--- UNCOVERED LINE #{ln_no} [TARGET]"
            elif ln_no in partial_branch_lines:
                marker = f" // [partial #{ln_no}]"
        elif ln_no in uncov_set:
            marker = f" // <--- UNCOVERED LINE #{ln_no}"
        elif ln_no in partial_branch_lines:
            marker = f" // [partial #{ln_no}: {partial_branch_lines[ln_no]}]"
        out_lines.append(raw_ln + marker)
    return "\n".join(out_lines)


def _slice_large_method_for_target_block(
    source_code: str,
    start_line: int,
    target_block_lines: Optional[List[int]],
    uncovered_lines: List[int],
    partial_branch_lines: Dict[int, str],
    max_full_lines: int = MAX_MAIN_METHOD_FULL_LINES,
) -> str:
    """
    For methods <= `max_full_lines`, returns the full annotated method.
    For large (100+ line) methods, preserves signature, local setup preamble, exact enclosing
    control-flow guard chain to the target block, context window around the target block,
    and closing return lines — omitting unrelated sibling branches cleanly so the prompt
    never truncates the primary method.
    """
    src_lines = source_code.splitlines()
    tset = set(target_block_lines or [])
    if len(src_lines) <= max_full_lines or not tset:
        return _annotate_source_with_coverage(
            source_code,
            start_line,
            uncovered_lines,
            partial_branch_lines,
            target_block_lines=tset if tset else None,
        )

    b_start = min(tset)
    b_end = max(tset)
    keep: Set[int] = set()

    # 1. Method signature + opening brace + local variable setup preamble
    for off in range(min(14, len(src_lines))):
        keep.add(off)
        if off >= 4 and _CF_HEADER_RE.match(src_lines[off].strip()):
            break

    # 2. Exact enclosing control-flow header spans leading to `b_start`
    #    (handles `} else {`, strings/comments, multi-line `if (...)`, and nested braceless `if`s)
    scope_stack: List[Tuple[int, List[int]]] = []  # (brace_depth, header_offsets)
    depth = 0
    pending_spans: List[List[int]] = []
    in_header_paren = 0
    for off, raw in enumerate(src_lines):
        ln_no = start_line + off
        clean = _strip_csharp_strings_and_comments(raw)
        lead_closes, rest = _split_leading_closes(clean)
        for _ in range(lead_closes):
            if scope_stack:
                scope_stack.pop()
            depth = max(0, depth - 1)
            pending_spans.clear()
            in_header_paren = 0

        is_cf = bool(_CF_HEADER_RE.match(rest))
        if is_cf:
            pending_spans.append([off])
            in_header_paren = rest.count("(") - rest.count(")")
        elif in_header_paren > 0 and pending_spans and len(pending_spans[-1]) < 6:
            pending_spans[-1].append(off)
            in_header_paren = max(0, in_header_paren + rest.count("(") - rest.count(")"))

        if ln_no >= b_start:
            for _d, h_offs in scope_stack:
                keep.update(h_offs)
            for span in pending_spans:
                keep.update(span)
            break

        opens = rest.count("{")
        trail_closes = rest.count("}")
        for idx_o in range(opens):
            depth += 1
            attached_offs: List[int] = []
            if idx_o == 0 and pending_spans:
                for span in pending_spans:
                    attached_offs.extend(span)
                pending_spans.clear()
                in_header_paren = 0
            scope_stack.append((depth, attached_offs))
        for _ in range(trail_closes):
            if scope_stack:
                scope_stack.pop()
            depth = max(0, depth - 1)
        if opens == 0 and in_header_paren <= 0 and rest.endswith(";") and not is_cf:
            pending_spans.clear()

    # 3. Context window around the target block
    ctx_lo = max(0, (b_start - start_line) - 10)
    ctx_hi = min(len(src_lines) - 1, (b_end - start_line) + 8)
    for off in range(ctx_lo, ctx_hi + 1):
        keep.add(off)

    # 4. Closing return / brace
    for off in range(max(0, len(src_lines) - 3), len(src_lines)):
        keep.add(off)

    sorted_keep = sorted(keep)
    out: List[str] = []
    prev_off = -1
    for off in sorted_keep:
        if prev_off >= 0 and off > prev_off + 1:
            om_start = start_line + prev_off + 1
            om_end = start_line + off - 1
            out.append(f"    // ... [lines {om_start}-{om_end} omitted]")
        ln_no = start_line + off
        marker = ""
        if ln_no in tset:
            marker = f" // <--- UNCOVERED LINE #{ln_no} [TARGET]"
        elif ln_no in partial_branch_lines:
            marker = f" // [partial #{ln_no}]"
        out.append(src_lines[off] + marker)
        prev_off = off
    return "\n".join(out)


def _format_dependency_signatures(
    method: Dict[str, Any],
    helpers: List[Dict[str, Any]],
    symbol_table: Dict[str, Dict[str, Any]],
    collisions: Dict[str, List[str]],
    focus_text: str = "",
    max_chars: int = MAX_DEP_CHARS,
    target_cls: Optional[Dict[str, Any]] = None,
) -> str:
    """
    Formats ONLY invoked dependency methods and touched DTO/interface/enum signatures
    (plus constructor `DbContext` / `IOptions<T>` / concrete dependency types so field
    usages like `_dbContext.MySet` or `_options.Value` never lose metadata), ranked by
    actual usage in `focus_text`, stopping cleanly at whole-symbol boundaries.
    """
    invoked: Set[str] = set(method.get("invoked_dependency_methods") or [])
    direct_ref_types: Set[str] = set(method.get("referenced_types") or [])
    for h in helpers:
        invoked.update(h.get("invoked_dependency_methods") or [])
        direct_ref_types.update(h.get("referenced_types") or [])
    ctor_ref_types: Set[str] = set()
    if target_cls:
        for cp in ((target_cls.get("selected_constructor") or {}).get("parameters") or []):
            if cp.get("di_kind") in ("db_context", "options", "options_snapshot", "options_monitor", "concrete"):
                if cp.get("type_global"):
                    ctor_ref_types.add(cp["type_global"])
                if cp.get("inner_type_global"):
                    ctor_ref_types.add(cp["inner_type_global"])
    ref_types = direct_ref_types | ctor_ref_types

    scan_text = "\n".join(filter(None, [focus_text, method.get("source_code") or ""]))
    focus_idents = set(re.findall(r"\b[A-Za-z_][A-Za-z0-9_]{2,}\b", scan_text))
    # Also capture dotted property accesses & quoted JSON property names inside method/target block
    focus_props = set(re.findall(r"\.([A-Za-z_][A-Za-z0-9_]{2,})\b", scan_text))
    focus_idents.update(focus_props)
    uses_json_deser = bool(re.search(r"Deserialize(?:Object)?\s*<|JsonConvert|JsonSerializer", scan_text))

    def _inv_rank(sig: str) -> Tuple[int, str]:
        hit = any(tok in sig for tok in focus_idents if len(tok) >= 3) if focus_idents else False
        return (0 if hit else 1, sig)

    parts: List[str] = []
    used = 0
    if invoked:
        header = "Invoked Dependencies:"
        parts.append(header)
        used += len(header) + 1
        for sig in sorted(invoked, key=_inv_rank)[:14]:
            ln = f"  - {sig}"
            if used + len(ln) + 1 > max_chars:
                break
            parts.append(ln)
            used += len(ln) + 1

    if ref_types and used < max_chars - 120:
        def _owns_focus_prop(info_d: Dict[str, Any]) -> bool:
            if not focus_props:
                return False
            for p_sig in info_d.get("properties") or []:
                m_p = re.search(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\{", p_sig)
                if m_p and m_p.group(1) in focus_props:
                    return True
            return False

        # Relevance tiers:
        # 0 = type name or accessed property directly used in focus_text
        # 1 = DTO carrying JSON attributes used with deserialization OR direct method ref
        # 2 = constructor DbContext / IOptions<T> / concrete dep
        # 3 = nested child type
        def _type_rank(gn: str) -> Tuple[int, int, int, str]:
            info = symbol_table.get(gn) or symbol_table.get(gn.rstrip("?")) or {}
            nm = info.get("name") or gn.rsplit(".", 1)[-1].rstrip("?")
            in_focus = bool(focus_idents and nm in focus_idents)
            owns_prop = _owns_focus_prop(info)
            is_json_dto = _has_json_attrs(info)
            is_direct = gn in direct_ref_types or gn.rstrip("?") in direct_ref_types
            if in_focus or owns_prop:
                tier = 0
            elif (uses_json_deser and is_json_dto) or is_direct:
                tier = 1
            elif gn in ctor_ref_types or gn.rstrip("?") in ctor_ref_types:
                tier = 2
            else:
                tier = 3
            json_pri = 0 if is_json_dto else 1
            is_col = 0 if nm in collisions else 1
            return (tier, json_pri, is_col, gn)

        ranked_seeds = sorted(ref_types, key=_type_rank)
        expanded = _expand_nested_types_bfs(
            ranked_seeds[:MAX_DEP_TYPES],
            symbol_table,
            max_depth=3,
            max_types=MAX_DEP_TYPES,
            focus_idents=focus_idents,
        )
        expanded.sort(key=_type_rank)

        any_json_shown = any(_has_json_attrs(symbol_table.get(gn, {})) for gn in expanded[:20])
        if uses_json_deser or any_json_shown:
            j_note = "JSON Contract: match exact CLR property types (bool/bool? => true/false, NEVER \"Y\"/\"N\"; List<T> => [...]; object => {...})."
            if used + len(j_note) + 1 < max_chars:
                parts.append(j_note)
                used += len(j_note) + 1

        header = "Types (exact Roslyn metadata):"
        parts.append(header)
        used += len(header) + 1
        added_types = 0
        for gn in expanded:
            info = symbol_table.get(gn)
            if not info:
                continue
            rank_tier = _type_rank(gn)[0]
            blk = _format_symbol_block(
                gn,
                info,
                collisions,
                focus_idents=focus_idents,
                is_focus_type=(rank_tier == 0),
            )
            if used + len(blk) + 2 > max_chars:
                if added_types == 0:
                    parts.append(blk[: max(120, max_chars - used - 2)])
                    break
                if max_chars - used < 140:
                    break
                continue
            parts.append(blk)
            used += len(blk) + 2
            added_types += 1

    return "\n".join(parts) if parts else "None required."


_CONTRACT_TRAP_RE = re.compile(
    r"\b(?:IndexOf|LastIndexOf|Substring|Split|Remove|ThrowIf\w*)\s*\("
    r"|\bthrow\s+new\b"
    r"|\b(?:ExecuteAPI|HttpClient|WebClient|RestClient|GetValue|GetSection)\b"
    r"|Configuration\s*\["
)


def _summarize_method_contract(method_info: Dict[str, Any], max_trap_lines: int = 4) -> str:
    """
    Returns a compact contract for a called helper/sibling method:
    1-line signature (exact name, param types, return type) + only key runtime
    precondition / throw / config / external-call lines (no bulky body boilerplate).
    """
    src = (method_info.get("source_code") or "").strip()
    sig = (method_info.get("signature") or "").strip()
    src_lines = [ln.strip() for ln in src.splitlines() if ln.strip()]
    if not sig:
        for ln in src_lines:
            if ln.startswith("[") or ln.startswith("//"):
                continue
            sig = ln
            break
    if not sig:
        return ""
    sig = sig.rstrip("{").strip()
    out = [sig]
    seen = {sig}
    traps = 0
    for ln in src_lines:
        if traps >= max_trap_lines:
            break
        if ln.startswith("//") or ln in seen:
            continue
        if _CONTRACT_TRAP_RE.search(ln):
            compact_ln = ln[:160] + ("..." if len(ln) > 160 else "")
            if compact_ln not in seen:
                out.append(f"  // precondition: {compact_ln}")
                seen.add(compact_ln)
                traps += 1
    return "\n".join(out)


def _extract_called_same_class_methods(
    target_cls: Dict[str, Any],
    method: Dict[str, Any],
    already_attached_names: Set[str],
    focus_text: str = "",
    max_methods: int = 3,
    max_total_chars: int = 650,
) -> str:
    """Attaches compact signature + precondition contracts for non-private same-class methods called by `method`."""
    src = method.get("source_code") or ""
    cur_name = method.get("name") or ""
    if not src:
        return ""
    candidates: List[Tuple[int, Dict[str, Any]]] = []
    seen: Set[str] = set()
    for other in target_cls.get("methods") or []:
        oname = other.get("name") or ""
        if not oname or oname == cur_name or oname in already_attached_names or oname in seen:
            continue
        pat = rf"(?:(?<![\w.])|\bthis\.){re.escape(oname)}\s*(?:<[^>]+>)?\s*\("
        if not re.search(pat, src):
            continue
        if not (other.get("source_code") or other.get("signature")):
            continue
        in_focus = 0 if (focus_text and re.search(pat, focus_text)) else 1
        candidates.append((in_focus, other))
        seen.add(oname)

    candidates.sort(key=lambda item: item[0])
    blocks: List[str] = []
    used = 0
    for _prio, other in candidates:
        contract = _summarize_method_contract(other, max_trap_lines=3)
        if not contract:
            continue
        if used + len(contract) > max_total_chars:
            break
        blocks.append(contract)
        used += len(contract) + 2
        if len(blocks) >= max_methods:
            break
    return "\n\n".join(blocks)


def _select_relevant_helpers(
    work_item: MethodWorkItem,
    target_block: Optional[Dict[str, Any]],
    focus_text: str,
    max_lines: int = MAX_HELPER_LINES,
) -> List[Dict[str, Any]]:
    """Selects only private helpers relevant to the target block so prompts stay lean."""
    helpers = work_item.attached_private_helpers or []
    if not helpers:
        return []
    if target_block is None:
        return helpers

    target_helper_name = (target_block.get("helper_name") or "") if target_block.get("is_helper") else ""
    scored: List[Tuple[int, Dict[str, Any]]] = []
    for h in helpers:
        hn = h.get("name") or ""
        if target_helper_name and hn == target_helper_name:
            scored.append((0, h))
        elif hn and re.search(rf"\b{re.escape(hn)}\s*\(", focus_text or ""):
            scored.append((1, h))
        elif h.get("uncovered_lines"):
            scored.append((2, h))
    scored.sort(key=lambda x: x[0])

    picked: List[Dict[str, Any]] = []
    used_lines = 0
    picked_text = focus_text or ""
    # First pick prio 0/1 helpers directly tied to the target block
    for prio, h in scored:
        if prio == 2:
            continue
        h_lines = len((h.get("source_code") or "").splitlines())
        if used_lines >= max_lines and picked:
            break
        picked.append(h)
        used_lines += min(h_lines, max_lines)
        picked_text += "\n" + (h.get("source_code") or "")
    # Then allow 1-hop transitive private helpers called by an already-picked helper (if budget remains)
    picked_names = {h.get("name") for h in picked}
    for prio, h in scored:
        if prio != 2 or h.get("name") in picked_names:
            continue
        hn = h.get("name") or ""
        called_by_picked = bool(hn and re.search(rf"\b{re.escape(hn)}\s*\(", picked_text))
        if picked and not called_by_picked:
            continue
        h_lines = len((h.get("source_code") or "").splitlines())
        if used_lines >= max_lines and picked:
            break
        picked.append(h)
        picked_names.add(hn)
        used_lines += min(h_lines, max_lines)
    return picked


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
    blocker_code_snippets: str = "",
    target_block: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str]:
    """
    Builds a compact, versatile single-test prompt that fits 100+ line methods and
    many dependencies cleanly without truncating the primary method or `<TargetBlock>`.
    """
    target_cls = work_item.target_class
    method = work_item.method
    uncov = delta_only_lines if delta_only_lines is not None else work_item.uncovered_lines

    main_target_lines: Optional[List[int]] = None
    if target_block is not None and not target_block.get("is_helper"):
        main_target_lines = list(target_block.get("lines") or [])

    annotated_main = _slice_large_method_for_target_block(
        source_code=method.get("source_code", ""),
        start_line=int(method.get("start_line", 1)),
        target_block_lines=main_target_lines,
        uncovered_lines=uncov,
        partial_branch_lines=work_item.partial_branch_lines,
    )

    selected_helpers = _select_relevant_helpers(work_item, target_block, annotated_main)
    target_helper_name = (
        (target_block.get("helper_name") or "")
        if (target_block is not None and target_block.get("is_helper"))
        else ""
    )
    targeted_helper_blocks: List[str] = []
    helper_contracts: List[str] = []
    remaining_helper_budget = MAX_HELPER_LINES
    for h in selected_helpers:
        h_name = h.get("name") or ""
        if target_helper_name and h_name == target_helper_name:
            # Target block IS inside this private helper — slice only this helper's branch body
            h_annotated = _slice_large_method_for_target_block(
                source_code=h.get("source_code", ""),
                start_line=int(h.get("start_line", 1)),
                target_block_lines=list(target_block.get("lines") or []),
                uncovered_lines=h.get("uncovered_lines") or [],
                partial_branch_lines=h.get("partial_branch_lines") or {},
                max_full_lines=min(remaining_helper_budget, 60),
            )
            h_lines = h_annotated.splitlines()
            if len(h_lines) > remaining_helper_budget:
                h_annotated = "\n".join(h_lines[:remaining_helper_budget]) + f"\n// ... [helper capped at {MAX_HELPER_LINES} lines]"
            remaining_helper_budget -= min(len(h_lines), remaining_helper_budget)
            targeted_helper_blocks.append(h_annotated)
        else:
            # Non-targeted private helper: compact signature + precondition lines only (no bulky body!)
            contract = _summarize_method_contract(h, max_trap_lines=3)
            if contract:
                helper_contracts.append(contract)

    target_block_code = annotated_main
    if targeted_helper_blocks:
        target_block_code += "\n\n// --- Targeted Private Helper ---\n" + "\n\n".join(targeted_helper_blocks)

    # Pick explicit `<TargetBlock>` summary (never dump 8 redundant blocks when targeting 1!)
    block_summary = ""
    if target_block is not None:
        block_summary = (
            f"Target: {target_block['label']} ({len(target_block['lines'])} unhit line(s))"
            + (f" in private helper `{target_block['helper_name']}`" if target_block.get("is_helper") else "")
            + f"\nGuarded by: {target_block['guard_str']}"
        )
    else:
        auto_specs = _extract_uncovered_block_specs(
            method.get("source_code", ""),
            int(method.get("start_line", 1)),
            uncov,
            max_blocks=1,
        )
        if auto_specs:
            b0 = auto_specs[0]
            block_summary = f"Target: {b0['label']} ({len(b0['lines'])} unhit line(s))\nGuarded by: {b0['guard_str']}"
        elif uncov:
            block_summary = f"Target unhit lines: {', '.join(map(str, uncov[:15]))}"

    compact_header = _compact_scaffold_header(scaffold_header)
    core_sections = [
        f"<ScaffoldHeader>\n{compact_header}\n</ScaffoldHeader>",
        f"<TargetMethod name=\"{method['name']}\" class=\"{target_cls['global_name']}\">\n```csharp\n{target_block_code}\n```\n</TargetMethod>",
    ]
    if block_summary:
        core_sections.append(
            "<TargetBlock>\n"
            f"{block_summary}\n"
            "Write EXACTLY ONE `[Fact]` (or `[Theory]`) method that executes this block.\n"
            "</TargetBlock>"
        )

    output_now_tail = (
        "\n\n<OutputNow>\n"
        "Start IMMEDIATELY with ```csharp on character 1 — output EXACTLY ONE test method, ZERO prose.\n"
        "</OutputNow>"
    )

    # Hard invariant: even for 300-line contiguous uncovered blocks or huge ctors,
    # keep `core_text + output_now_tail <= MAX_PROMPT_CHARS` cleanly (head + tail of block).
    core_text = "\n\n".join(core_sections)
    max_core = max(1200, MAX_PROMPT_CHARS - len(output_now_tail))
    if len(core_text) > max_core:
        if len(compact_header) > 3500:
            hdr_lines = compact_header.splitlines()
            kept_hdr: List[str] = []
            h_used = 0
            for hl in hdr_lines:
                if h_used + len(hl) + 1 > 3400:
                    kept_hdr.append("// ... [additional scaffold fields omitted]")
                    break
                kept_hdr.append(hl)
                h_used += len(hl) + 1
            compact_header = "\n".join(kept_hdr)
            core_sections[0] = f"<ScaffoldHeader>\n{compact_header}\n</ScaffoldHeader>"
        overhead = sum(len(s) for i, s in enumerate(core_sections) if i != 1) + 2 * (len(core_sections) - 1)
        code_cap = max(600, max_core - overhead - 120)
        if len(target_block_code) > code_cap:
            head_len = int(code_cap * 0.65)
            tail_len = max(180, code_cap - head_len - 50)
            target_block_code = (
                target_block_code[:head_len].rstrip()
                + "\n// ... [middle trimmed to fit prompt budget]\n"
                + target_block_code[-tail_len:].lstrip()
            )
            core_sections[1] = f"<TargetMethod name=\"{method['name']}\" class=\"{target_cls['global_name']}\">\n```csharp\n{target_block_code}\n```\n</TargetMethod>"
        core_text = "\n\n".join(core_sections)

    remaining = max(0, MAX_PROMPT_CHARS - len(core_text) - len(output_now_tail))
    optional_sections: List[str] = []

    def _try_add(section_text: str) -> None:
        nonlocal remaining
        if not section_text:
            return
        needed = len(section_text) + 2
        if needed <= remaining:
            optional_sections.append(section_text)
            remaining -= needed

    focus_text = "\n".join(filter(None, [block_summary, annotated_main]))

    # Priority 1: Exact Roslyn names, constructors, and property types (NEVER crowded out by helpers/examples!)
    dep_budget = min(MAX_DEP_CHARS, max(0, remaining - 200))
    if dep_budget >= 250:
        dep_sigs = _format_dependency_signatures(
            method,
            selected_helpers,
            symbol_table,
            collisions,
            focus_text=focus_text,
            max_chars=dep_budget,
            target_cls=target_cls,
        )
        if dep_sigs and dep_sigs != "None required.":
            _try_add(f"<DependencySignatures>\n{dep_sigs}\n</DependencySignatures>")

    # Priority 2: Repair feedback from previous attempt
    if repair_feedback:
        rf = (
            f"<RepairFeedback>\n{repair_feedback[:2400]}\n"
            "Fix ONLY this failing test method.\n</RepairFeedback>"
        )
        _try_add(rf)

    # Priority 3: Known runtime pitfalls (prevents repeating throwing helper bugs)
    if blocker_code_snippets:
        pitfall = (
            "<KnownRuntimePitfalls>\n"
            "Previous runs threw here — satisfy exact input preconditions (do NOT dodge with Assert.Throws/null):\n"
            f"```csharp\n{blocker_code_snippets.strip()[:1200]}\n```\n"
            "</KnownRuntimePitfalls>"
        )
        _try_add(pitfall)

    # Priority 4: JSON converter hint (only when applicable)
    m_sig = method.get("signature") or ""
    if "Utf8JsonReader" in m_sig or "Utf8JsonWriter" in m_sig:
        _try_add(
            "<TestingHint>\n"
            "Prefer `JsonSerializerOptions { Converters = { _sut } }` with `Deserialize<T>`/`Serialize`. "
            "Direct `Utf8JsonReader`: pass `Encoding.UTF8.GetBytes(json)`, ALWAYS call `reader.Read();` first, "
            "and use `try { ...; Assert.Fail(\"Expected\"); } catch (JsonException) { }` (no lambda, avoids CS8175). "
            "Direct `Utf8JsonWriter`: `using var ms = new MemoryStream(); using var writer = new Utf8JsonWriter(ms);` then `writer.Flush();`.\n"
            "</TestingHint>"
        )

    # Priority 5: Compact contracts for called private helpers & non-private same-class methods (signatures + traps only)
    if helper_contracts:
        _try_add(
            "<CalledHelperContracts>\n"
            "Private helper signature(s)/precondition(s) (exact types already in `<DependencySignatures>`):\n"
            + "\n".join(helper_contracts)[:900]
            + "\n</CalledHelperContracts>"
        )
    attached_names = {h.get("name") or "" for h in selected_helpers}
    same_cls_called = _extract_called_same_class_methods(
        target_cls, method, attached_names, focus_text=focus_text
    )
    if same_cls_called:
        _try_add(
            "<SameClassCalledMethods>\n"
            "Non-private same-class method signature(s)/precondition(s) called by `<TargetMethod>` (do NOT assume mockable):\n"
            f"```csharp\n{same_cls_called}\n```\n"
            "</SameClassCalledMethods>"
        )

    # Priority 6: Learned lessons / verified passing pattern
    if learned_lessons or verified_passing_example:
        lp_parts: List[str] = []
        if learned_lessons:
            lp_parts.append(
                "Avoid repeating:\n- " + "\n- ".join(dict.fromkeys(learned_lessons[-3:]))
            )
        if verified_passing_example:
            lp_parts.append(
                "Working pattern:\n```csharp\n" + verified_passing_example.strip()[:1000] + "\n```"
            )
        _try_add("<VerifiedWorkingPattern>\n" + "\n\n".join(lp_parts) + "\n</VerifiedWorkingPattern>")

    # Priority 7: Existing test example (compact)
    one_shot = _extract_one_shot_existing_test(target_cls, method.get("name", ""), max_chars=900)
    if one_shot:
        _try_add(f"<ExistingTestExample>\n```csharp\n{one_shot}\n```\n</ExistingTestExample>")

    # Priority 8: ONLY method-matching existing test names + locked names (never dump 25 unrelated tests!)
    m_low = (method.get("name") or "").lower()
    matched_existing: List[str] = []
    for em in target_cls.get("existing_test_matches") or []:
        for tn in em.get("test_methods") or []:
            if m_low and m_low in tn.lower():
                matched_existing.append(tn)
    if locked_passing_methods:
        matched_existing.extend(locked_passing_methods[-6:])
    matched_dedup = list(dict.fromkeys(matched_existing))[:8]
    if matched_dedup:
        _try_add(
            "<ExistingTestsForMethod>\nDo NOT duplicate:\n- "
            + "\n- ".join(matched_dedup)
            + "\n</ExistingTestsForMethod>"
        )

    user_prompt = core_text
    if optional_sections:
        user_prompt += "\n\n" + "\n\n".join(optional_sections)
    user_prompt += output_now_tail

    return TEST_GENERATOR_SYSTEM_PROMPT, user_prompt


class TestGeneratorAgent:
    """
    Agent 1: Uses the EXISTING unmodified `CustomModelClient`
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
        blocker_code_snippets: str = "",
        iteration_label: str = "",
        target_block: Optional[Dict[str, Any]] = None,
        single_method_only: bool = True,
    ) -> List[Dict[str, Any]]:
        """Calls `CustomModelClient.generate` and parses `[Fact]`/`[Theory]` method(s) via Roslyn AST."""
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
            blocker_code_snippets=blocker_code_snippets,
            target_block=target_block,
        )
        cls_name = work_item.target_class.get("name") or ""
        m_name = work_item.method.get("name") or ""
        target_label = f"{cls_name}.{m_name}" if cls_name else m_name

        try:
            resp = self.model_client.generate(
                system_prompt=sys_prompt,
                user_prompt=user_prompt,
                response_contract="method_tests",
            )
        except Exception as exc:
            log_model_interaction(
                agent="AGENT_1",
                target=target_label,
                system_prompt=sys_prompt,
                user_prompt=user_prompt,
                raw_response="",
                outcome="error:exception",
                attempt=iteration_label,
                error=str(exc),
            )
            raise

        raw_content = resp.content or ""
        raw_code = _restore_redacted_csharp_tokens(extract_csharp_code(raw_content))
        if not raw_code.strip():
            outcome = "empty:blank_content" if not raw_content.strip() else "empty:no_code_block"
            log_model_interaction(
                agent="AGENT_1",
                target=target_label,
                system_prompt=sys_prompt,
                user_prompt=user_prompt,
                raw_response=raw_content,
                outcome=outcome,
                model=resp.model,
                elapsed_sec=resp.elapsed_sec,
                finish_reason=resp.finish_reason,
                usage=resp.usage,
                attempt=iteration_label,
            )
            preview = re.sub(r"\s+", " ", raw_content.strip())[:160]
            self.logger.warning(
                f"[AGENT 1] `{target_label}` returned 0 valid methods "
                f"({outcome} | elapsed={resp.elapsed_sec:.1f}s | finish={resp.finish_reason} | "
                f"usage={resp.usage} | chars={len(raw_content)} | preview={preview!r})"
            )
            return []

        method_src = work_item.method.get("source_code") or ""
        parsed = parse_test_methods_roslyn(raw_code)
        parsed_methods = parsed.get("methods") or []
        valid_methods: List[Dict[str, Any]] = []
        reject_tags: List[str] = []
        for m in parsed_methods:
            if not m.get("has_test_attr"):
                reject_tags.append("no_test_attr")
                continue
            if m.get("uses_fluent_assertions"):
                reject_tags.append("fluent")
                self.logger.warning(f"[AGENT 1] Rejected `{m['name']}` (forbidden FluentAssertions/.Should() usage).")
                continue
            if m.get("uses_dbcontext_mock"):
                reject_tags.append("dbcontext")
                self.logger.warning(f"[AGENT 1] Rejected `{m['name']}` (forbidden DbContext/DbSet Moq setup).")
                continue
            m_text = m.get("full_text") or ""
            if _TRIVIAL_ASSERT_RE.search(m_text):
                reject_tags.append("trivial_assert")
                self.logger.warning(f"[AGENT 1] Rejected `{m['name']}` (trivial placeholder assertion).")
                continue
            dodge_hit = _detect_crash_dodge(m_text, target_source=method_src)
            if dodge_hit:
                reject_tags.append(f"crash_dodge:{dodge_hit}")
                self.logger.warning(
                    f"[AGENT 1] Rejected `{m['name']}` (crash-dodging {dodge_hit})."
                )
                continue
            valid_methods.append(_auto_fix_common_syntax_slips(m))

        dropped_extra = 0
        if single_method_only and len(valid_methods) > 1:
            dropped_extra = len(valid_methods) - 1
            valid_methods = valid_methods[:1]
            self.logger.info(
                f"[AGENT 1] `{target_label}` single-test mode: keeping `{valid_methods[0]['name']}` (dropped {dropped_extra} extra)."
            )

        if not parsed_methods:
            outcome = "empty:roslyn_0_methods"
        elif not valid_methods:
            outcome = f"empty:all_rejected({','.join(dict.fromkeys(reject_tags))})"
        else:
            notes: List[str] = []
            if reject_tags:
                notes.append(f"rejected:{len(reject_tags)}")
            if dropped_extra:
                notes.append(f"dropped_extra:{dropped_extra}")
            outcome = f"ok:{len(valid_methods)}" + (f"({','.join(notes)})" if notes else "")

        log_model_interaction(
            agent="AGENT_1",
            target=target_label,
            system_prompt=sys_prompt,
            user_prompt=user_prompt,
            raw_response=raw_content,
            outcome=outcome,
            model=resp.model,
            elapsed_sec=resp.elapsed_sec,
            finish_reason=resp.finish_reason,
            usage=resp.usage,
            attempt=iteration_label,
        )
        if not valid_methods:
            preview = re.sub(r"\s+", " ", raw_content.strip())[:160]
            self.logger.warning(
                f"[AGENT 1] `{target_label}` returned 0 valid methods "
                f"({outcome} | elapsed={resp.elapsed_sec:.1f}s | finish={resp.finish_reason} | "
                f"usage={resp.usage} | chars={len(raw_content)} | preview={preview!r})"
            )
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
        reject_reason_out: Optional[List[str]] = None,
        prior_failures: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Runs a tiny, surgical LLM repair call targeting ONE failing/broken `[Fact]`/`[Theory]` method."""
        parts = [
            f"<ScaffoldHeader>\n{scaffold_header}\n</ScaffoldHeader>",
            f"<FailingTest name=\"{method_name}\">\n```csharp\n{broken_code.strip()}\n```\n</FailingTest>",
            f"<Error>\n{error_detail.strip()[:1800]}\n</Error>",
        ]
        if prior_failures:
            pf_lines = [f"- {ln[:220]}" for ln in dict.fromkeys(prior_failures[-4:]) if ln.strip()]
            if pf_lines:
                parts.append(
                    "<PreviousFailedAttempts>\n"
                    "Do NOT repeat any failed value, assertion, or pattern below:\n"
                    + "\n".join(pf_lines)
                    + "\n</PreviousFailedAttempts>"
                )
        combined_err = "\n".join(list(prior_failures or []) + [error_detail or ""])
        err_l = combined_err.lower()
        trap_tips: List[str] = []
        if "length ('-1')" in err_l or "argumentoutofrangeexception" in err_l or "substring" in err_l:
            trap_tips.append(
                "- `length ('-1')` / `ArgumentOutOfRangeException`: your input string is missing the delimiter/separator or minimum length expected by `IndexOf`/`Substring`/`Split`. Match the exact format in production code."
            )
        if "same key has already been added" in err_l:
            trap_tips.append("- Duplicate key: use `_configData[\"key\"] = val;`, NEVER `_configData.Add(...)`.")
        if "assert.single" in err_l or "collection was empty" in err_l:
            trap_tips.append(
                "- `Assert.Single` / empty collection: check `<TargetMethodLogic>` to see which Arrange input/mock return adds an item to the list (or assert `Assert.Empty` if this branch returns empty)."
            )
        if "nullreferenceexception" in err_l:
            trap_tips.append("- `NullReferenceException`: initialize nested DTOs/collections and mock non-null returns for dereferenced calls.")
        if "assert.notnull" in err_l or "value is null" in err_l or "assert.null" in err_l:
            trap_tips.append(
                "- `Assert.NotNull`/`Assert.Null` mismatch: trace `<TargetMethodLogic>` to find why that exact value is null/non-null — either fix the Arrange input/mock return that populates it OR change the assertion to match the actual branch return (do NOT repeat the same failing assertion)."
            )
        if "jsonreaderexception" in err_l or "jsonserializationexception" in err_l or "could not convert string to boolean" in err_l or "unexpected character encountered while parsing value" in err_l:
            bad_vals = re.findall(
                r"(?:convert string to boolean:\s*|parsing value:\s*)([^\.\r\n]+)",
                combined_err,
                re.IGNORECASE,
            )
            bad_note = ""
            if bad_vals:
                uniq_bad = list(dict.fromkeys(v.strip() for v in bad_vals if v.strip()))[:5]
                bad_note = f" Already failed value(s): {', '.join(repr(v) for v in uniq_bad)} — do NOT reuse them!"
            trap_tips.append(
                "- JSON deserialization mismatch: check the exact CLR property types in `<RoslynSignatures>`! For `bool`/`bool?` properties use unquoted JSON `true`/`false` (NEVER `\"Y\"`/`\"N\"` or `[...]`), for `List<T>` use `[...]`, for objects use `{...}`, and for numbers use unquoted digits."
                + bad_note
            )
        if trap_tips:
            parts.append("<CommonTrapHints>\n" + "\n".join(trap_tips) + "\n</CommonTrapHints>")

        is_assert_mismatch = any(k in (error_detail or "") for k in ("Assert.", "Expected:", "Actual:"))
        if throwing_snippet:
            parts.append(
                f"<ProductionCodeWhereThrown>\n```csharp\n{throwing_snippet[:2000]}\n```\n</ProductionCodeWhereThrown>"
            )
        if target_method_source and (not throwing_snippet or is_assert_mismatch):
            t_src = target_method_source.strip()
            if len(t_src) > 2800:
                t_src = t_src[:1600].rstrip() + "\n// ... [middle omitted]\n" + t_src[-1100:].lstrip()
            parts.append(
                f"<TargetMethodLogic>\n```csharp\n{t_src}\n```\n</TargetMethodLogic>"
            )
        if symbol_hints:
            parts.append(f"<RoslynSignatures>\n{symbol_hints[:2500]}\n</RoslynSignatures>")
        parts.append(
            "<OutputNow>\n"
            "Start IMMEDIATELY with ```csharp on character 1 (NO planning, reasoning, or prose before the code block).\n"
            "</OutputNow>"
        )

        user_prompt_str = "\n\n".join(parts)
        try:
            resp = self.model_client.generate(
                system_prompt=SINGLE_REPAIR_SYSTEM_PROMPT,
                user_prompt=user_prompt_str,
                response_contract="method_tests",
            )
        except Exception as exc:
            log_model_interaction(
                agent="SUB_FIX",
                target=method_name,
                system_prompt=SINGLE_REPAIR_SYSTEM_PROMPT,
                user_prompt=user_prompt_str,
                raw_response="",
                outcome="error:exception",
                error=str(exc),
            )
            raise

        raw_content = resp.content or ""
        raw_code = _restore_redacted_csharp_tokens(extract_csharp_code(raw_content))

        def _record_sub_fix(outcome_str: str) -> None:
            log_model_interaction(
                agent="SUB_FIX",
                target=method_name,
                system_prompt=SINGLE_REPAIR_SYSTEM_PROMPT,
                user_prompt=user_prompt_str,
                raw_response=raw_content,
                outcome=outcome_str,
                model=resp.model,
                elapsed_sec=resp.elapsed_sec,
                finish_reason=resp.finish_reason,
                usage=resp.usage,
            )

        if not raw_code.strip():
            outcome_s = "empty:blank_content" if not raw_content.strip() else "empty:no_code_block"
            _record_sub_fix(outcome_s)
            self.logger.warning(f"[SUB-FIX] `{method_name}` returned empty response ({outcome_s} | elapsed={resp.elapsed_sec:.1f}s | finish={resp.finish_reason}).")
            return None
        parsed = parse_test_methods_roslyn(raw_code)
        cands = [
            m for m in (parsed.get("methods") or [])
            if not m.get("uses_fluent_assertions") and not m.get("uses_dbcontext_mock")
        ]
        if not cands:
            _record_sub_fix("empty:roslyn_0_methods")
            self.logger.warning(f"[SUB-FIX] `{method_name}` returned 0 parseable methods (elapsed={resp.elapsed_sec:.1f}s | finish={resp.finish_reason}).")
            return None
        picked = next((m for m in cands if m.get("name") == method_name), None) or next(
            (m for m in cands if m.get("has_test_attr")), cands[0]
        )
        # Auto-restore missing [Fact]/[Theory] attributes from original broken_code if omitted by weak model
        if not picked.get("has_test_attr"):
            orig_attrs = [
                ln.strip() for ln in (broken_code or "").splitlines()
                if ln.strip().startswith("[") and ln.strip().endswith("]")
            ]
            if orig_attrs:
                picked = dict(picked)
                picked["full_text"] = "\n".join(orig_attrs) + "\n" + (picked.get("full_text") or "").lstrip()
                picked["has_test_attr"] = True
            else:
                _record_sub_fix("rejected:missing_test_attr")
                return None
        body = picked.get("full_text") or ""
        if _TRIVIAL_ASSERT_RE.search(body):
            _record_sub_fix("rejected:trivial_assert")
            if reject_reason_out is not None:
                reject_reason_out.append("Placeholder assertions like `Assert.True(true)` or `Assert.True(1 == 1)` are forbidden; keep real assertions.")
            return None
        if not re.search(r"\b(?:Assert\.|Verify\s*\(|Throws(?:Any)?(?:Async)?\s*<)", body):
            _record_sub_fix("rejected:assertions_removed")
            if reject_reason_out is not None:
                reject_reason_out.append("Assertions were removed; keep real xUnit `Assert.*` checks.")
            return None
        dodge_hit = _detect_crash_dodge(body, target_source=target_method_source, original_test_source=broken_code or "")
        if dodge_hit:
            _record_sub_fix(f"rejected:crash_dodge({dodge_hit})")
            if reject_reason_out is not None:
                reject_reason_out.append(
                    f"Do NOT dodge the crash with `{dodge_hit}`! "
                    "Fix the Arrange input using `<ProductionCodeWhereThrown>` so execution passes that line into the intended branch."
                )
            return None
        if picked.get("name") != method_name:
            old_nm = picked["name"]
            decl_pat = re.compile(rf"(\b(?:void|Task(?:<[^>]+>)?|ValueTask(?:<[^>]+>)?)\s+){re.escape(old_nm)}(\s*\()")
            updated_txt, count = decl_pat.subn(rf"\1{method_name}\2", picked["full_text"], count=1)
            if count == 1:
                picked = dict(picked)
                picked["full_text"] = updated_txt
                picked["name"] = method_name
            else:
                _record_sub_fix(f"rejected:renamed_to_{old_nm}")
                return None
        _record_sub_fix(f"ok:{picked['name']}")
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


def _extract_focused_test_error(test_out: str, max_chars: int = 1400) -> str:
    """Extracts the assertion/exception window from `dotnet test` output instead of blindly slicing the tail."""
    lines = [ln.strip() for ln in (test_out or "").splitlines() if ln.strip()]
    if not lines:
        return "assertion/runtime failure"
    markers = ("Failed ", "Error Message:", "Assert.", "Expected:", "Actual:", "Exception", "Stack Trace:")
    first_idx = next((i for i, ln in enumerate(lines) if any(m in ln for m in markers)), None)
    if first_idx is None:
        return " | ".join(lines)[-max_chars:]
    snippet = " | ".join(lines[max(0, first_idx - 1) : first_idx + 18])
    return snippet[:max_chars]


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

    def __init__(
        self,
        test_csproj: Path,
        generator: TestGeneratorAgent,
        coverage_target_rate: float = COVERAGE_TARGET_RATE,
    ):
        self.test_csproj = Path(test_csproj).resolve()
        self.generator = generator
        self.coverage_target_rate = float(coverage_target_rate)
        self.logger = get_logger()
        # Cross-method & cross-class memory so solved bugs (like delimiter/mock/null traps) never repeat
        self.repo_lessons: List[str] = []
        self.class_lessons: Dict[str, List[str]] = {}
        self.class_verified_examples: Dict[str, str] = {}
        self.class_blocker_snippets: Dict[str, str] = {}
        self.class_uncovered_lines: Dict[str, Set[int]] = {}
        self.class_line_rates: Dict[str, float] = {}

    def _fast_build_no_restore(self, timeout_sec: float = 120.0) -> Tuple[bool, str]:
        cmd = [get_dotnet_cmd(), "build", str(self.test_csproj), "--no-restore"]
        proc = run_subprocess_safe(cmd, timeout=timeout_sec)
        combined = f"{proc.stdout}\n{proc.stderr}".strip()
        return proc.returncode == 0, combined

    def _fast_test_single_no_build(self, test_fqn: str, method_name: str, timeout_sec: float = 30.0) -> Tuple[bool, str]:
        """Runs ONE test method without Coverlet overhead for fast sub-iteration verification."""
        # Match exact [Fact] FQN OR [Theory] display cases (`Method(...)`) without prefix-colliding `Method_2`
        flt = f"FullyQualifiedName={test_fqn}.{method_name}|FullyQualifiedName~{test_fqn}.{method_name}\\("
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
        prior_failures: List[str] = []

        for sub_iter in range(1, max_sub_iterations + 1):
            self.logger.info(f"[SUB-FIX] `{method_name}` — sub-attempt {sub_iter}/{max_sub_iterations}")
            pre_bytes = test_file.read_bytes() if test_file.is_file() else b""
            pre_enc = "utf-8-sig" if pre_bytes.startswith(b"\xef\xbb\xbf") else "utf-8"
            pre_text = pre_bytes.decode(pre_enc, errors="ignore")

            all_err_text = "\n".join(prior_failures + [cur_err])
            cs_hint_lines = [ln for ln in all_err_text.splitlines() if "CS" in ln or "error " in ln or "Path '" in ln or "Exception" in ln]
            sym_hints = _build_diagnostic_symbol_hints(
                cs_hint_lines or [all_err_text], symbol_table, collisions, broken_snippets=[cur_code]
            )
            reject_reasons: List[str] = []
            try:
                candidate = self.generator.repair_single_test(
                    scaffold_header=scaffold_header,
                    method_name=method_name,
                    broken_code=cur_code,
                    error_detail=cur_err,
                    throwing_snippet=cur_throw,
                    symbol_hints=sym_hints,
                    target_method_source=target_method_source,
                    reject_reason_out=reject_reasons,
                    prior_failures=prior_failures,
                )
            except (ModelNotConfiguredError, ModelRateLimitError):
                raise
            except Exception as exc:
                self.logger.warning(f"[SUB-FIX] `{method_name}` LLM error: {exc}")
                return False, None, ""

            if not candidate:
                prior_failures.append(re.sub(r"\s+", " ", cur_err.strip())[:200])
                cur_err = (
                    reject_reasons[0]
                    if reject_reasons
                    else "Previous reply had no valid pure-xUnit [Fact]/[Theory] method with real assertions."
                )
                continue

            cand_usings = list(dict.fromkeys(
                list(extra_usings)
                + _resolve_missing_usings_from_code([candidate], [], symbol_table, collisions)
            ))
            inj_errs: List[str] = []
            inserted = inject_methods_at_anchor(
                test_file,
                [candidate],
                extra_usings=cand_usings,
                syntax_errors_out=inj_errs,
            )
            if not inserted:
                if pre_text.strip():
                    write_text_resilient(test_file, pre_text, encoding=pre_enc)
                cur_code = candidate.get("full_text") or cur_code
                if inj_errs:
                    cur_err = (
                        "C# syntax errors prevented insertion:\n"
                        + "\n".join(inj_errs[:6])
                        + "\nFix every syntax error above (every `new Type` requires `()`, `[]`, or `{ ... }`; end statements with `;`; balance braces)."
                    )
                else:
                    cur_err = "Previous reply could not be inserted as a valid C# test method. Return clean, complete syntax."
                continue
            ins_name = inserted[0]

            build_ok, build_out = self._fast_build_no_restore()
            if not build_ok:
                prior_failures.append(re.sub(r"\s+", " ", cur_err.strip())[:200])
                cs_errs, _ = _parse_cs_errors_with_lines(build_out, test_file)
                if pre_text.strip():
                    write_text_resilient(test_file, pre_text, encoding=pre_enc)
                cur_code = candidate.get("full_text") or cur_code
                cur_err = "Compile errors:\n" + "\n".join(cs_errs[:10])
                self.logger.warning(f"[SUB-FIX] sub-attempt {sub_iter}/{max_sub_iterations} compile failed ({_summarize_cs_errors(cs_errs)})")
                continue

            test_ok, test_out = self._fast_test_single_no_build(test_fqn, ins_name)
            if test_ok:
                self.logger.info(f"[SUB-FIX] FIXED & LOCKED `{ins_name}` on sub-attempt {sub_iter}/{max_sub_iterations}.")
                return True, ins_name, (candidate.get("full_text") or "")

            if pre_text.strip():
                write_text_resilient(test_file, pre_text, encoding=pre_enc)
            prior_failures.append(re.sub(r"\s+", " ", cur_err.strip())[:200])
            cur_code = candidate.get("full_text") or cur_code
            cur_err = "Runtime failure:\n" + _extract_focused_test_error(test_out)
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
        if cls_key and cls_key not in self.class_uncovered_lines and target_cls.get("_uncovered_lines") is not None:
            self.class_uncovered_lines[cls_key] = set(target_cls["_uncovered_lines"])
        if cls_key and cls_key not in self.class_line_rates and "_baseline_line_rate" in target_cls:
            self.class_line_rates[cls_key] = float(target_cls["_baseline_line_rate"])
        repair_feedback: Optional[str] = None
        delta_lines: Optional[List[int]] = list(work_item.uncovered_lines) if work_item.uncovered_lines else None
        locked_passing: List[str] = []
        consecutive_no_gain = 0
        consecutive_empty = 0
        last_compile_sig = ""
        consecutive_same_compile = 0
        prior_compile_briefs: List[str] = []
        last_runtime_fail_sig = ""
        consecutive_same_runtime_fail = 0
        attempted_block_keys: Set[str] = set()
        current_block: Optional[Dict[str, Any]] = None

        def _pick_next_block(cur_uncov: List[int]) -> Optional[Dict[str, Any]]:
            specs = _extract_uncovered_block_specs(
                method_info.get("source_code", ""),
                int(method_info.get("start_line", 1)),
                cur_uncov,
                max_blocks=12,
            )
            for h in work_item.attached_private_helpers:
                specs.extend(
                    _extract_uncovered_block_specs(
                        h.get("source_code", ""),
                        int(h.get("start_line", 1)),
                        h.get("uncovered_lines") or [],
                        max_blocks=4,
                        is_helper=True,
                        helper_name=h.get("name") or "",
                    )
                )
            specs.sort(key=lambda b: len(b["lines"]), reverse=True)
            for b in specs:
                if b["key"] not in attempted_block_keys:
                    return b
            return None
        # Seed with repo-wide & class-wide lessons learned from earlier methods/files!
        learned_lessons: List[str] = list(
            dict.fromkeys(self.repo_lessons[-3:] + self.class_lessons.get(cls_key, [])[-4:])
        )
        verified_passing_example: str = self.class_verified_examples.get(cls_key, "")
        blocker_snippets: str = self.class_blocker_snippets.get(cls_key, "")

        def _remember_blocker_snippet(snippet_text: str) -> None:
            nonlocal blocker_snippets
            clean = (snippet_text or "").strip()
            if not clean:
                return
            header = clean.splitlines()[0].strip()
            if header and header in blocker_snippets:
                return
            combined = f"{blocker_snippets}\n\n{clean}".strip() if blocker_snippets else clean
            blocker_snippets = combined[-1600:]
            if cls_key:
                self.class_blocker_snippets[cls_key] = blocker_snippets

        def _commit_lesson(lesson_text: str, example_code: str = "") -> None:
            nonlocal verified_passing_example
            if lesson_text:
                if lesson_text not in learned_lessons:
                    learned_lessons.append(lesson_text)
                cls_list = self.class_lessons.setdefault(cls_key, [])
                if lesson_text not in cls_list:
                    cls_list.append(lesson_text)
                    del cls_list[:-8]
                if lesson_text not in self.repo_lessons:
                    self.repo_lessons.append(lesson_text)
                    del self.repo_lessons[:-8]
            if example_code and not verified_passing_example:
                verified_passing_example = example_code
            if example_code and cls_key and cls_key not in self.class_verified_examples:
                self.class_verified_examples[cls_key] = example_code

        # Track exact file snapshot from the start / last verified clean build so rollback
        # NEVER deletes `CreateSut`, `Dispose`, or earlier methods' passing tests.
        init_bytes = test_file.read_bytes() if test_file.is_file() else b""
        init_enc = "utf-8-sig" if init_bytes.startswith(b"\xef\xbb\xbf") else "utf-8"
        last_clean_enc = init_enc
        last_clean_text = init_bytes.decode(init_enc, errors="ignore")

        for iteration in range(1, max_iterations + 1):
            result.iterations_used = iteration
            pre_rate = result.final_line_rate
            pre_uncov_set = set(result.uncovered_lines)
            pre_helper_uncov: Dict[str, Set[int]] = {
                (h.get("name") or ""): set(h.get("uncovered_lines") or [])
                for h in work_item.attached_private_helpers
                if h.get("name")
            }
            pre_batch_locked = list(locked_passing)
            pre_class_uncov: Optional[Set[int]] = (
                set(self.class_uncovered_lines[cls_key]) if cls_key in self.class_uncovered_lines else None
            )
            pre_class_rate: float = self.class_line_rates.get(cls_key, 0.0)

            def _refresh_helpers_from_cc(cov_cls: Any) -> Tuple[int, int, Set[int]]:
                gained_lines_h: Set[int] = set()
                left_h = 0
                for h in work_item.attached_private_helpers:
                    hn = h.get("name") or ""
                    if not hn:
                        continue
                    if cov_cls is not None and cov_cls.lines_valid > 0:
                        h_rate, h_uncov, h_partials = compute_method_line_coverage(h, cov_cls)
                        h["uncovered_lines"] = h_uncov
                        h["partial_branch_lines"] = h_partials
                        h["line_rate"] = h_rate
                    cur_h = set(h.get("uncovered_lines") or [])
                    h_prev = pre_helper_uncov.get(hn, set())
                    if h_prev:
                        gained_lines_h.update(h_prev - cur_h)
                    left_h += len(cur_h)
                return len(gained_lines_h), left_h, gained_lines_h

            def _compute_gain(
                cov_cls: Any,
                m_uncov_list: List[int],
                m_rate_val: float,
                h_gained_cnt: int,
                h_gained_set: Set[int],
            ) -> Tuple[int, int, bool, bool]:
                m_new = (pre_uncov_set - set(m_uncov_list)) if pre_uncov_set else set()
                cls_extra = 0
                if cov_cls is not None and cov_cls.lines_valid > 0:
                    cur_cls_uncov = set(cov_cls.uncovered_lines)
                    if pre_class_uncov is not None:
                        cls_new = pre_class_uncov - cur_cls_uncov
                        cls_extra = len(cls_new - m_new - h_gained_set)
                    elif (
                        not pre_uncov_set
                        and not any(pre_helper_uncov.values())
                        and pre_class_rate == 0.0
                        and cov_cls.lines_covered > 0
                    ):
                        cls_extra = cov_cls.lines_covered
                tot_new = len(m_new) + h_gained_cnt + cls_extra
                has_pre = bool(pre_uncov_set) or any(pre_helper_uncov.values()) or bool(pre_class_uncov)
                gained = (tot_new > 0) or (not has_pre and m_rate_val > pre_rate)
                return tot_new, cls_extra, has_pre, gained

            def _commit_class_cov(cov_cls: Any) -> None:
                if cls_key and cov_cls is not None and cov_cls.lines_valid > 0:
                    self.class_uncovered_lines[cls_key] = set(cov_cls.uncovered_lines)
                    self.class_line_rates[cls_key] = float(cov_cls.line_rate)

            def _restore_helper_uncov() -> None:
                for h in work_item.attached_private_helpers:
                    hn = h.get("name") or ""
                    if hn in pre_helper_uncov:
                        h["uncovered_lines"] = sorted(pre_helper_uncov[hn])

            # Pick ONE uncovered block per LLM call (keep current block only while retrying a specific repair)
            if repair_feedback is None or current_block is None:
                cur_uncov_list = sorted(delta_lines) if delta_lines is not None else sorted(result.uncovered_lines)
                next_blk = _pick_next_block(cur_uncov_list)
                if next_blk is not None:
                    current_block = next_blk
                elif (
                    current_block is not None
                    and attempted_block_keys
                    and (cur_uncov_list or any(h.get("uncovered_lines") for h in work_item.attached_private_helpers))
                ):
                    # Only stop if every block was already attempted at least once AND we already saw a 0-gain batch
                    if consecutive_no_gain >= 1:
                        self.logger.info(
                            f"[SKIP ] `{target_cls['name']}.{method_info['name']}` — all uncovered blocks attempted; moving to next method."
                        )
                        result.iterations_used = iteration - 1
                        break
                    attempted_block_keys.clear()
                    current_block = _pick_next_block(cur_uncov_list)

            blk_desc = f" -> {current_block['label']} ({len(current_block['lines'])} unhit)" if current_block else ""
            self.logger.info(
                f"[AGENT 2] `{target_cls['name']}.{method_info['name']}` — Iter {iteration}/{max_iterations}{blk_desc}"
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
                    blocker_code_snippets=blocker_snippets,
                    iteration_label=f"{iteration}/{max_iterations}",
                    target_block=current_block,
                    single_method_only=True,
                )
            except (ModelNotConfiguredError, ModelRateLimitError):
                raise
            except Exception as exc:
                exc_msg = str(exc) or type(exc).__name__
                self.logger.warning(f"[AGENT 1 ERROR] `{method_info['name']}` iter {iteration}: {exc_msg}")
                repair_feedback = f"Previous generation failed: {exc_msg}"
                continue

            if not generated_methods:
                consecutive_empty += 1
                if current_block is not None:
                    attempted_block_keys.add(current_block["key"])
                if consecutive_empty >= MAX_CONSECUTIVE_EMPTY:
                    self.logger.warning(
                        f"[SKIP ] `{target_cls['name']}.{method_info['name']}` — "
                        f"{consecutive_empty} consecutive empty/unparseable Agent 1 responses; moving to next method."
                    )
                    break
                repair_feedback = "Return EXACTLY ONE valid pure-xUnit `[Fact]`/`[Theory]` method inside ONE ```csharp ... ``` block (no prose, FluentAssertions, DbContext mocks, or `...`)."
                continue
            consecutive_empty = 0

            # Resolve exact non-colliding namespaces from method refs AND generated test code
            all_ref_types = list(method_info.get("referenced_types") or [])
            if any("Newtonsoft.Json" in s for s in (method_info.get("invoked_dependency_methods") or [])) or "JsonConvert" in (method_info.get("source_code") or ""):
                all_ref_types.append("global::Newtonsoft.Json.JsonConvert")
            extra_usings = _resolve_missing_usings_from_code(
                methods=generated_methods,
                base_ref_types=all_ref_types,
                symbol_table=symbol_table,
                collisions=collisions,
            )

            # Snapshot exact pre-inject file bytes for atomic rollback if Roslyn removal cannot recover syntax
            pre_inject_bytes = test_file.read_bytes() if test_file.is_file() else b""
            pre_inject_bom = pre_inject_bytes.startswith(b"\xef\xbb\xbf")
            pre_inject_enc = "utf-8-sig" if pre_inject_bom else "utf-8"
            pre_inject_text = pre_inject_bytes.decode(pre_inject_enc, errors="ignore")

            valid_for_inject = [m for m in generated_methods if m.get("full_text")]
            inj_errs: List[str] = []
            injected_names = inject_methods_at_anchor(
                test_file,
                valid_for_inject,
                extra_usings=extra_usings,
                syntax_errors_out=inj_errs,
            )
            if not injected_names:
                self.logger.warning(f"[SALVAGE] Roslyn rejected injected batch for `{method_info['name']}` (syntax error); retrying.")
                err_detail = ("\n" + "\n".join(inj_errs[:6])) if inj_errs else ""
                repair_feedback = (
                    "Previous C# methods had syntax errors and could not be inserted:"
                    f"{err_detail}\nReturn clean, complete [Fact]/[Theory] methods (every `new Type` requires `()`, `[]`, or `{{ ... }}`; end statements with `;`)."
                )
                continue
            # Zip against `valid_for_inject` so deduplicated names (e.g. `Foo_2`) keep their exact source code!
            injected_src_by_name = {
                ins_name: (m.get("full_text") or "")
                for ins_name, m in zip(injected_names, valid_for_inject)
            }

            # Step A: Fast Compile Check (`dotnet build --no-restore`)
            build_ok, build_out = self._fast_build_no_restore()
            if not build_ok:
                cs_errors, err_lines = _parse_cs_errors_with_lines(build_out, test_file)
                offending = _map_lines_to_injected_methods(test_file, injected_names, err_lines)
                if not offending:
                    # Unknown or structural compile error — restore exact pre-inject snapshot atomically
                    if pre_inject_text.strip():
                        write_text_resilient(test_file, pre_inject_text, encoding=pre_inject_enc)
                    offending = set(injected_names)
                else:
                    removed_cnt = remove_test_methods_roslyn(test_file, offending)
                    if removed_cnt == 0:
                        if pre_inject_text.strip():
                            write_text_resilient(test_file, pre_inject_text, encoding=pre_inject_enc)
                        offending = set(injected_names)

                result.removed_failed.extend(sorted(offending))
                kept = [n for n in injected_names if n not in offending]
                err_brief = _summarize_cs_errors(cs_errors)
                salvage_verified = False
                if kept:
                    # Verify kept error-free methods actually compile cleanly, then IMMEDIATELY test & measure them
                    # (never leave unverified salvaged methods sitting in the file across iterations!).
                    salvage_ok, _ = self._fast_build_no_restore()
                    if salvage_ok:
                        salvage_verified = True
                        injected_names = kept
                        consecutive_same_compile = 0
                        last_compile_sig = ""
                        self.logger.info(
                            f"[SALVAGE] Kept {len(kept)} error-free method(s) (removed {len(offending)} broken: {err_brief}); verifying kept tests now..."
                        )
                    else:
                        if pre_inject_text.strip():
                            write_text_resilient(test_file, pre_inject_text, encoding=pre_inject_enc)
                        offending = set(injected_names)
                        kept = []

                if not salvage_verified:
                    self.logger.info(
                        f"[REPAIR] Repairing {len(offending)} broken method(s) ({err_brief})."
                    )
                    if err_brief == last_compile_sig:
                        consecutive_same_compile += 1
                    else:
                        last_compile_sig = err_brief
                        consecutive_same_compile = 1
                    if err_brief and err_brief not in prior_compile_briefs:
                        prior_compile_briefs.append(err_brief)
                        del prior_compile_briefs[:-5]

                    # Feed back exact CS errors + coaching + Roslyn symbol hints + CreateSut sig + broken method source
                    broken_snippets = [
                        injected_src_by_name[n] for n in sorted(offending)[:3] if injected_src_by_name.get(n)
                    ]
                    symbol_hints = _build_diagnostic_symbol_hints(
                        cs_errors, symbol_table, collisions, broken_snippets=broken_snippets
                    )
                    coaching = _build_compile_error_coaching(cs_errors)
                    fb_parts = [
                        f"Compile errors in {', '.join(sorted(offending))}:\n" + "\n".join(cs_errors[:12])
                    ]
                    if len(prior_compile_briefs) > 1:
                        fb_parts.append("EARLIER COMPILE ERRORS ON THIS METHOD (do NOT repeat): " + " | ".join(prior_compile_briefs))
                    if any("CS1503" in e for e in cs_errors):
                        create_sut_line = next((ln for ln in scaffold_header.splitlines() if "Helper Method: `CreateSut(" in ln), "")
                        if create_sut_line:
                            fb_parts.append("EXACT `CreateSut` SIGNATURE:\n" + create_sut_line)
                    if coaching:
                        fb_parts.append("HOW TO FIX THESE COMPILER ERRORS:\n" + coaching)
                    if consecutive_same_compile >= 2:
                        fb_parts.append(
                            f"IMPORTANT: The same error ({err_brief}) repeated {consecutive_same_compile} times! "
                            "Do NOT reuse the same broken pattern — rewrite using a simpler, direct approach."
                        )
                    if symbol_hints:
                        fb_parts.append("EXACT Roslyn Signatures for Error Types:\n" + symbol_hints)
                    if broken_snippets:
                        fb_parts.append(
                            "BROKEN Method Code to FIX directly (keep exact logic/scenario, fix ONLY the errors above):\n"
                            + "\n\n".join(broken_snippets)[:2800]
                        )
                    repair_feedback = "\n\n".join(fb_parts)
                    delta_lines = None
                    if consecutive_same_compile >= 3:
                        self.logger.warning(
                            f"[STALL] Same compile error ({err_brief}) repeated 3x; moving to next method."
                        )
                        break
                    continue
            else:
                consecutive_same_compile = 0
                last_compile_sig = ""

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

            # If runner succeeded with zero failed tests, lock all injected methods (pending gain check)
            if snap.returncode == 0 and not failed_now:
                passed_now = set(injected_names)

            batch_newly_locked: List[str] = []
            if passed_now:
                for p in sorted(passed_now):
                    if p not in locked_passing:
                        locked_passing.append(p)
                        batch_newly_locked.append(p)
                result.locked_passed = list(locked_passing)

            if failed_now:
                remove_test_methods_roslyn(test_file, failed_now)
                result.removed_failed.extend(sorted(failed_now))

            # Evaluate coverage ONLY as validated state when zero tests failed!
            # (When `failed_now` is non-empty, keep pre-run coverage untouched until tests pass cleanly.)
            cc = get_class_coverage(snap, target_cls["full_name"])
            if not failed_now:
                m_rate, m_uncov, m_partials = compute_method_line_coverage(method_info, cc)
                helper_gained, helper_left, helper_gained_set = _refresh_helpers_from_cc(cc)
                total_new_lines, extra_cls_gained, has_pre_uncov, made_gain = _compute_gain(
                    cc, m_uncov, m_rate, helper_gained, helper_gained_set
                )
                work_item.uncovered_lines = m_uncov
                work_item.partial_branch_lines = m_partials
                result.final_line_rate = m_rate
                result.uncovered_lines = m_uncov
            else:
                m_rate = pre_rate
                m_uncov = sorted(pre_uncov_set)
                m_partials = dict(work_item.partial_branch_lines)
                helper_gained, helper_left, helper_gained_set = 0, sum(len(v) for v in pre_helper_uncov.values()), set()
                total_new_lines, extra_cls_gained = 0, 0
                has_pre_uncov = bool(pre_uncov_set) or any(pre_helper_uncov.values()) or bool(pre_class_uncov)
                made_gain = False

            # Immediate Success Exit: build ok, tests pass, method line-rate > target AND no helper lines left unhit
            if not failed_now and m_rate > self.coverage_target_rate and helper_left == 0:
                _commit_class_cov(cc)
                result.status = "PASS"
                self.logger.info(
                    f"[PASS] `{target_cls['name']}.{method_info['name']}` reached {m_rate*100:.1f}% line coverage "
                    f"(+{total_new_lines} line(s))."
                )
                return result

            if failed_now:
                # Detect deterministic scaffold/constructor crash (e.g. Moq cannot proxy a class without a parameterless ctor)
                # so we never burn [SUB-FIX] LLM calls trying to fix an uneditable test constructor!
                scaffold_crash = next(
                    (
                        msg for msg in fail_msgs.values()
                        if msg and (
                            "Can not instantiate proxy of class:" in msg
                            or "Castle.DynamicProxy.InvalidProxyConstructorArgumentsException" in msg
                        )
                    ),
                    None,
                )
                if scaffold_crash:
                    brief_crash = " | ".join(ln.strip() for ln in scaffold_crash.splitlines() if ln.strip())[:140]
                    self.logger.warning(f"[SCAFFOLD BLOCKER] Skipping sub-fix retries (test constructor cannot run): {brief_crash}")
                    result.status = "BLOCKED"
                    return result

                throwing_snippets, loc_by_method = _extract_throwing_source_snippets(fail_msgs, test_file)
                if throwing_snippets:
                    # Persist throwing helper/production lines across retries, [NO-GAIN] reverts, AND later methods in the class!
                    _remember_blocker_snippet(throwing_snippets)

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
                pending_lessons: List[Tuple[str, str]] = []
                rescued_names: List[str] = []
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
                                batch_newly_locked.append(fixed_name)
                            rescued_names.append(fixed_name)
                            if fn in result.removed_failed:
                                result.removed_failed.remove(fn)
                            result.locked_passed = list(locked_passing)
                            loc_str = f" @ {loc_by_method[fn]}" if fn in loc_by_method else ""
                            short_err = " | ".join(ln.strip() for ln in err_msg.splitlines() if ln.strip())[:110]
                            lesson = f"Avoided `{short_err}`{loc_str} by matching the rescued test pattern."
                            pending_lessons.append((lesson, fixed_code))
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
                    # Every failing test was rescued! Re-measure coverage immediately so we exit if >90% OR revert if 0-gain.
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
                        post_h_gained, post_h_left, post_h_set = _refresh_helpers_from_cc(post_cc)
                        post_total_new, post_cls_extra, post_has_pre, post_made_gain = _compute_gain(
                            post_cc, post_uncov, post_rate, post_h_gained, post_h_set
                        )

                        if post_rate > self.coverage_target_rate and post_h_left == 0:
                            _commit_class_cov(post_cc)
                            for l_txt, ex_code in pending_lessons:
                                _commit_lesson(l_txt, ex_code)
                            m_rate, m_uncov, m_partials = post_rate, post_uncov, post_partials
                            work_item.uncovered_lines = m_uncov
                            work_item.partial_branch_lines = m_partials
                            result.final_line_rate = m_rate
                            result.uncovered_lines = m_uncov
                            result.status = "PASS"
                            self.logger.info(
                                f"[PASS] `{target_cls['name']}.{method_info['name']}` reached {m_rate*100:.1f}% "
                                f"after sub-iteration (+{post_total_new} line(s))."
                            )
                            return result

                        if post_has_pre and not post_made_gain and batch_newly_locked:
                            # Revert redundant rescued batch so 0-gain tests never bloat the file or poison examples!
                            if pre_inject_text.strip():
                                write_text_resilient(test_file, pre_inject_text, encoding=pre_inject_enc)
                            locked_passing = list(pre_batch_locked)
                            result.locked_passed = list(pre_batch_locked)
                            work_item.uncovered_lines = sorted(pre_uncov_set)
                            _restore_helper_uncov()
                            result.uncovered_lines = sorted(pre_uncov_set)
                            result.final_line_rate = pre_rate
                            consecutive_no_gain += 1
                            if current_block is not None:
                                attempted_block_keys.add(current_block["key"])
                            self.logger.info(
                                f"[NO-GAIN] Reverted {len(batch_newly_locked)} rescued test(s) "
                                f"(0 new lines covered; {consecutive_no_gain}/{MAX_CONSECUTIVE_NO_GAIN})."
                            )
                            stall_note = (
                                f"Previous batch passed with ZERO new lines covered — do NOT repeat that "
                                f"early-return/error branch! Target unhit lines: {', '.join(map(str, sorted(pre_uncov_set)[:15]))}."
                            )
                            if stall_note not in learned_lessons:
                                learned_lessons.append(stall_note)
                            if consecutive_no_gain >= MAX_CONSECUTIVE_NO_GAIN:
                                break
                            repair_feedback = None
                            delta_lines = sorted(pre_uncov_set)
                            continue

                        consecutive_no_gain = 0
                        _commit_class_cov(post_cc)
                        for l_txt, ex_code in pending_lessons:
                            _commit_lesson(l_txt, ex_code)
                        m_rate, m_uncov, m_partials = post_rate, post_uncov, post_partials
                        helper_left = post_h_left
                        work_item.uncovered_lines = m_uncov
                        work_item.partial_branch_lines = m_partials
                        result.final_line_rate = m_rate
                        result.uncovered_lines = m_uncov
                        cur_bytes = test_file.read_bytes() if test_file.is_file() else b""
                        last_clean_enc = "utf-8-sig" if cur_bytes.startswith(b"\xef\xbb\xbf") else "utf-8"
                        last_clean_text = cur_bytes.decode(last_clean_enc, errors="ignore")
                        extra_note = f", +{post_cls_extra} in sibling method(s)" if post_cls_extra > 0 else ""
                        self.logger.info(
                            f"[GAIN ] +{post_total_new} new line(s) covered after sub-fix "
                            f"(method cov={pre_rate*100:.1f}% -> {m_rate*100:.1f}%, {len(m_uncov) + helper_left} unhit left{extra_note})."
                        )
                    else:
                        for l_txt, ex_code in pending_lessons:
                            _commit_lesson(l_txt, ex_code)

                    if not m_uncov and helper_left == 0:
                        result.status = "PASS" if m_rate > self.coverage_target_rate else "BELOW_TARGET"
                        return result
                    repair_feedback = None
                    delta_lines = m_uncov
                    continue

                # Some failures remain unrescued; ONLY commit coverage/lessons from validated passing/rescued tests!
                # Do NOT drop `passed_now` as "0-gain" here because coverage was deferred until the run passes cleanly.
                if (passed_now and made_gain) or rescued_names:
                    consecutive_no_gain = 0
                    if not failed_now:
                        _commit_class_cov(cc)
                    for l_txt, ex_code in pending_lessons:
                        _commit_lesson(l_txt, ex_code if (passed_now and made_gain) else "")

                detail = "\n".join(f"- {fn}: {fail_msgs.get(fn, 'assertion failure')}" for fn in still_failed[:5])
                rt_sig = "|".join(sorted(still_failed[:3])) + ":" + "|".join(
                    (fail_msgs.get(fn, "")[:60]) for fn in sorted(still_failed[:3])
                )
                if not made_gain and rt_sig == last_runtime_fail_sig:
                    consecutive_same_runtime_fail += 1
                else:
                    last_runtime_fail_sig = rt_sig
                    consecutive_same_runtime_fail = 1
                if consecutive_same_runtime_fail >= 2 and not made_gain:
                    self.logger.warning(
                        f"[STALL] Same failing test(s) ({', '.join(still_failed[:2])}) repeated {consecutive_same_runtime_fail}x with 0 new lines; steering to next uncovered block."
                    )
                    if current_block is not None:
                        attempted_block_keys.add(current_block["key"])
                    consecutive_same_runtime_fail = 0
                    last_runtime_fail_sig = ""
                    repair_feedback = None
                    delta_lines = m_uncov if m_uncov else None
                    continue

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
                delta_lines = m_uncov if m_uncov else None
            else:
                # Coverage Delta Path (all tests passed, method line-rate <= 0.90 or helper still unhit)
                if has_pre_uncov and not made_gain and batch_newly_locked:
                    # Revert redundant 0-gain passing batch so test file stays lean and coverage-driven!
                    if pre_inject_text.strip():
                        write_text_resilient(test_file, pre_inject_text, encoding=pre_inject_enc)
                    locked_passing = list(pre_batch_locked)
                    result.locked_passed = list(pre_batch_locked)
                    work_item.uncovered_lines = sorted(pre_uncov_set)
                    _restore_helper_uncov()
                    result.uncovered_lines = sorted(pre_uncov_set)
                    result.final_line_rate = pre_rate
                    consecutive_no_gain += 1
                    if current_block is not None:
                        attempted_block_keys.add(current_block["key"])
                    self.logger.info(
                        f"[NO-GAIN] Reverted {len(batch_newly_locked)} redundant test(s) "
                        f"(0 new lines covered; {consecutive_no_gain}/{MAX_CONSECUTIVE_NO_GAIN})."
                    )
                    stall_note = (
                        f"Previous passing test(s) covered ZERO new lines — do NOT repeat already-covered branches! "
                        f"Choose inputs targeting unhit lines: {', '.join(map(str, sorted(pre_uncov_set)[:15]))}."
                    )
                    if stall_note not in learned_lessons:
                        learned_lessons.append(stall_note)
                    if consecutive_no_gain >= MAX_CONSECUTIVE_NO_GAIN:
                        break
                    repair_feedback = None
                    delta_lines = sorted(pre_uncov_set)
                    continue

                consecutive_no_gain = 0
                _commit_class_cov(cc)
                cur_bytes = test_file.read_bytes() if test_file.is_file() else b""
                last_clean_enc = "utf-8-sig" if cur_bytes.startswith(b"\xef\xbb\xbf") else "utf-8"
                last_clean_text = cur_bytes.decode(last_clean_enc, errors="ignore")
                repair_feedback = None
                delta_lines = m_uncov if m_uncov else ([] if helper_left > 0 else None)
                if total_new_lines > 0 or m_rate > pre_rate:
                    extra_note = f", +{extra_cls_gained} in sibling method(s)" if extra_cls_gained > 0 else ""
                    self.logger.info(
                        f"[GAIN ] +{total_new_lines} new line(s) covered "
                        f"(method cov={pre_rate*100:.1f}% -> {m_rate*100:.1f}%, {len(m_uncov) + helper_left} unhit left{extra_note})."
                    )
                elif delta_lines is not None:
                    self.logger.info(
                        f"[DELTA] All {len(passed_now)} new test(s) passed & locked "
                        f"(method cov={m_rate*100:.1f}%, {len(m_uncov) + helper_left} unhit line(s) left)."
                    )
                if not m_uncov and helper_left == 0:
                    result.status = "PASS" if m_rate > self.coverage_target_rate else "BELOW_TARGET"
                    return result

        # Atomic Rollback Guard: restore exact last verified clean snapshot (preserves CreateSut, Dispose, & earlier methods!)
        build_ok, _ = self._fast_build_no_restore()
        if not build_ok:
            self.logger.warning(f"[ROLLBACK] Final build broken after iterations on `{method_info['name']}`; restoring last clean file snapshot.")
            if last_clean_text.strip():
                write_text_resilient(test_file, last_clean_text, encoding=last_clean_enc)

        result.status = "PASS" if result.final_line_rate > self.coverage_target_rate else "BELOW_TARGET"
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
            if m_res.status == "BLOCKED":
                self.logger.warning(
                    f"[SCAFFOLD BLOCKER] Skipping remaining methods in `{target_class['name']}` (test constructor cannot run)."
                )
                cls_res.status = "BLOCKED"
                return cls_res

        # Task 5.5: Class-level target verification & top-up pass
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
            cls_key = target_class.get("full_name") or target_class.get("name") or ""
            if cls_key:
                self.class_uncovered_lines[cls_key] = set(cc.uncovered_lines)
                self.class_line_rates[cls_key] = float(cc.line_rate)

        if cls_res.final_line_rate <= self.coverage_target_rate and work_items:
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
                    f"({len(wi.uncovered_lines)} unhit lines left) toward >{self.coverage_target_rate*100:.0f}%..."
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
                cls_key = target_class.get("full_name") or target_class.get("name") or ""
                if cls_key:
                    self.class_uncovered_lines[cls_key] = set(cc2.uncovered_lines)
                    self.class_line_rates[cls_key] = float(cc2.line_rate)

        cls_res.status = "PASS" if cls_res.final_line_rate > self.coverage_target_rate else "BELOW_TARGET"
        return cls_res
