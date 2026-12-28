"""
Existing Failing Test Auto-Fixer (Weak-Model-Optimized, Atomic Rollback)
========================================================================
Discovers pre-existing failing xUnit tests (strictly `--no-restore --no-build`)
and attempts surgical, single-method fixes using the unmodified `CustomModelClient`.

Design rules for weaker LLMs:
- Prompts are ultra-concise (~400–900 tokens) with ONLY the failing method,
  the exact error message/stack frame, test-class field header, and (when found)
  a tiny snippet around the throwing production line.
- Anti-cheat guards reject outputs that drop assertions, emit `Assert.True(true)`,
  rename the test, or introduce FluentAssertions (`.Should()`).
- Atomic rollback restores the exact original `.cs` file bytes if a fix fails
  to compile or still fails its filtered `dotnet test` run.
- Never modifies production source code and never executes `dotnet restore`.
"""

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from testgen.author import extract_csharp_code
from testgen.dotnet import get_dotnet_cmd, run_subprocess_safe, write_text_resilient
from testgen.logger import get_logger, log_model_interaction
from testgen.model_client import CustomModelClient, ModelRateLimitError
from testgen.roslyn_pipeline.indexer import parse_test_methods_roslyn

MAX_FIX_PROMPT_CHARS = 7500
MAX_HEADER_CHARS = 1800
MAX_PROD_SNIPPET_CHARS = 1800
MAX_TARGET_LOGIC_CHARS = 2800
MAX_FIX_RETRIES = 3

FIXER_SYSTEM_PROMPT = (
    "/no_think\n"
    "CRITICAL: Start your VERY FIRST character with ```csharp followed immediately by `[Fact]` or `[Theory]`. "
    "Output ZERO planning, reasoning, analysis, or commentary before or after the code block.\n"
    "Fix ONE failing C# xUnit test method.\n"
    "Output ONLY the fixed [Fact] or [Theory] method inside ONE ```csharp ... ``` block.\n"
    "Rules:\n"
    "- Keep the EXACT same method name and ALL `[Fact]`/`[Theory]`/`[InlineData]` attributes.\n"
    "- NO namespace, using, class, fields, or constructor.\n"
    "- Use xUnit Assert.* ONLY (no FluentAssertions / .Should()).\n"
    "- NEVER remove assertions or use Assert.True(true).\n"
    "- NEVER dodge a runtime crash by wrapping the call in `Assert.Throws<ArgumentOutOfRangeException>`, `Assert.Throws<NullReferenceException>`, or `Assert.Throws<IndexOutOfRangeException>`! Fix the Arrange input so execution passes `<ProductionCode>`.\n"
    "- NEVER call `_sut()` — `_sut` is a FIELD (`_sut.Method(...)`).\n"
    "- NEVER call `_configData.Add(k, v)` — ALWAYS use `_configData[k] = v;` to avoid duplicate-key ArgumentException.\n"
    "- AVOID `ArgumentOutOfRangeException` / `length ('-1')`: when production code uses `IndexOf`/`Substring`/`Split`/`Remove`, match the EXACT delimiter, separator, and minimum length shown in `<ProductionCode>` or `<TargetMethodLogic>`.\n"
    "- AVOID `Assert.Single()` / empty collection mismatches: trace `<TargetMethodLogic>` to populate the exact Arrange properties/mocks that add items (or assert `Assert.Empty` if that branch genuinely yields empty).\n"
    "- NEVER invent status/code strings (e.g. \"Passed\", \"Error\", \"Success\", \"0000\") unless that exact literal appears in production code.\n"
    "- Initialize nested DTOs/collections and mock non-null returns to avoid `NullReferenceException`.\n"
    "- NEVER assert exact equality against `DateTime.Now`/`DateTime.UtcNow`.\n"
    "- Use `global::` fully qualified types whenever ambiguous or required (e.g., `global::Microsoft.Extensions.Logging.Abstractions.NullLoggerFactory.Instance`).\n"
    "- Fix the test to match the actual code behavior and existing class fields/mocks."
)

# Failures that are unreachable infrastructure/OS errors rather than fixable C# test code.
# NOTE: AutoMapper v15+ `LicenseAccessor` NullReferenceException IS fixable in code
# (pass `global::Microsoft.Extensions.Logging.Abstractions.NullLoggerFactory.Instance`) and is NOT skipped!
_ENV_BLOCKER_PATTERNS = (
    re.compile(r"No connection could be made|SqlException|ORA-\d+|Access is denied", re.IGNORECASE),
    re.compile(r"Could not load file or assembly", re.IGNORECASE),
)

_STACK_FILE_LINE_RE = re.compile(r"\bin\s+((?:[A-Za-z]:\\|/)[^:\r\n]+\.cs):line\s+(\d+)")
_CONSOLE_FAIL_RE = re.compile(r"^\s*([A-Za-z_][\w.]+)\.([A-Za-z_][\w`]+)(?:\([^)]*\))?\s+\[FAIL\]\s*$")
_TESTERROR_RE = re.compile(
    r"error\s+TESTERROR:\s*([A-Za-z_][\w.]+)\.([A-Za-z_][\w`]+)(?:\([^)]*\))?\s*(?:\([^)]*\))?:\s*(.*)"
)


@dataclass
class FailingTestCase:
    full_test_name: str
    class_fqn: str
    method_name: str
    error_message: str
    stack_trace: str = ""
    test_file: Optional[Path] = None
    test_line: int = 0
    prod_file: Optional[Path] = None
    prod_line: int = 0


@dataclass
class TestFixResult:
    test: FailingTestCase
    status: str  # FIXED | SKIPPED | FAILED
    reason: str = ""
    attempts: int = 0


_NOISY_BANNER_PREFIXES = (
    "test run for ",
    "vstest version ",
    "starting test execution",
    "a total of ",
    "microsoft (r) test execution",
    "copyright (c)",
    "determine projects to restore",
)


def _compact_error(text: str, max_chars: int = 400) -> str:
    """Extracts the actual exception/assertion message, skipping VSTest header banners."""
    raw_lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    useful = [
        ln for ln in raw_lines
        if not ln.lower().startswith(_NOISY_BANNER_PREFIXES)
    ]
    if not useful:
        useful = raw_lines

    # Prefer lines carrying the actual error/assertion/stack info
    key_idx = next(
        (
            i for i, ln in enumerate(useful)
            if any(k in ln for k in ("Error Message:", "Assert.", "Exception", "Expected:", "Actual:", "[FAIL]", "error TESTERROR"))
        ),
        None,
    )
    picked = useful[key_idx : key_idx + 6] if key_idx is not None else useful[:4]
    return " | ".join(picked)[:max_chars]


def _compact_stack(text: str, max_frames: int = 6, max_chars: int = 500) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    # Prefer frames with `.cs:line` (user/repo frames) over framework reflection noise
    app_frames = [ln for ln in lines if ".cs:line" in ln or not ln.startswith("at System.Reflection")]
    picked = (app_frames or lines)[:max_frames]
    return "\n".join(picked)[:max_chars]


def _is_env_blocker(error_text: str, stack_text: str) -> Optional[str]:
    blob = f"{error_text}\n{stack_text}"
    for pat in _ENV_BLOCKER_PATTERNS:
        m = pat.search(blob)
        if m:
            return f"environment/external blocker ({m.group(0)})"
    return None


def _extract_locations(
    stack_trace: str,
    test_project_dir: Path,
) -> Tuple[Optional[Path], int, Optional[Path], int]:
    """Extracts `(test_file, test_line, prod_file, prod_line)` from a .NET stack trace."""
    test_file: Optional[Path] = None
    test_line = 0
    prod_file: Optional[Path] = None
    prod_line = 0
    test_dir_resolved = test_project_dir.resolve()

    for m in _STACK_FILE_LINE_RE.finditer(stack_trace or ""):
        fpath = Path(m.group(1))
        lno = int(m.group(2))
        if not fpath.is_file():
            continue
        f_resolved = fpath.resolve()
        try:
            in_test_dir = f_resolved.is_relative_to(test_dir_resolved)
        except ValueError:
            in_test_dir = False
        if in_test_dir:
            if test_file is None:
                test_file, test_line = f_resolved, lno
        else:
            if prod_file is None:
                prod_file, prod_line = f_resolved, lno
    return test_file, test_line, prod_file, prod_line


def _find_test_file_fallback(test_project_dir: Path, class_fqn: str, method_name: str) -> Optional[Path]:
    """Finds the `.cs` file containing `class_fqn`/`method_name` when stack trace has no line info."""
    short_cls = class_fqn.rsplit(".", 1)[-1]
    candidates = list(test_project_dir.rglob(f"{short_cls}.cs"))
    for cand in candidates:
        try:
            text = cand.read_text(encoding="utf-8-sig", errors="ignore")
        except OSError:
            continue
        if method_name in text:
            return cand.resolve()
    return candidates[0].resolve() if candidates else None


def _parse_trx_failures(trx_path: Path, test_project_dir: Path) -> List[FailingTestCase]:
    """Parses failing `UnitTestResult` entries from a VSTest TRX file."""
    failures: List[FailingTestCase] = []
    seen = set()
    try:
        root = ET.parse(trx_path).getroot()
    except ET.ParseError:
        return failures

    for elem in root.iter():
        if not elem.tag.endswith("UnitTestResult"):
            continue
        outcome = (elem.attrib.get("outcome") or "").lower()
        if outcome not in ("failed", "timeout", "error"):
            continue
        raw_name = (elem.attrib.get("testName") or "").strip()
        if not raw_name:
            continue
        base_name = raw_name.split("(", 1)[0]
        if "." not in base_name or base_name in seen:
            continue
        seen.add(base_name)
        cls_fqn, m_name = base_name.rsplit(".", 1)

        msg_text = ""
        stack_text = ""
        for child in elem.iter():
            if child.tag.endswith("Message") and child.text and not msg_text:
                msg_text = child.text.strip()
            elif child.tag.endswith("StackTrace") and child.text and not stack_text:
                stack_text = child.text.strip()

        t_file, t_line, p_file, p_line = _extract_locations(stack_text, test_project_dir)
        if t_file is None:
            t_file = _find_test_file_fallback(test_project_dir, cls_fqn, m_name)

        failures.append(
            FailingTestCase(
                full_test_name=base_name,
                class_fqn=cls_fqn,
                method_name=m_name,
                error_message=_compact_error(msg_text),
                stack_trace=_compact_stack(stack_text),
                test_file=t_file,
                test_line=t_line,
                prod_file=p_file,
                prod_line=p_line,
            )
        )
    return failures


def _parse_console_failures(combined_output: str, test_project_dir: Path) -> List[FailingTestCase]:
    """Fallback parser for xUnit / .NET 10 console output when no TRX file was produced."""
    failures: List[FailingTestCase] = []
    seen = set()
    lines = (combined_output or "").splitlines()
    for i, ln in enumerate(lines):
        m = _CONSOLE_FAIL_RE.match(ln)
        msg_override = ""
        if not m:
            te = _TESTERROR_RE.search(ln)
            if te:
                m = te
                msg_override = te.group(3).strip()
        if not m:
            continue
        cls_fqn, m_name = m.group(1), m.group(2)
        base_name = f"{cls_fqn}.{m_name}"
        if base_name in seen:
            continue
        seen.add(base_name)
        tail = "\n".join(lines[i + 1 : i + 12])
        msg_line = msg_override or (lines[i + 1].strip() if i + 1 < len(lines) else "")
        t_file, t_line, p_file, p_line = _extract_locations(tail, test_project_dir)
        if t_file is None:
            t_file = _find_test_file_fallback(test_project_dir, cls_fqn, m_name)
        failures.append(
            FailingTestCase(
                full_test_name=base_name,
                class_fqn=cls_fqn,
                method_name=m_name,
                error_message=_compact_error(msg_line),
                stack_trace=_compact_stack(tail),
                test_file=t_file,
                test_line=t_line,
                prod_file=p_file,
                prod_line=p_line,
            )
        )
    return failures


def discover_failing_tests(test_csproj: Path, timeout_sec: float = 180.0) -> List[FailingTestCase]:
    """Runs `dotnet test --no-restore --no-build` and returns all failing test cases."""
    logger = get_logger()
    test_csproj = Path(test_csproj).resolve()
    results_dir = test_csproj.parent / "TestResults" / "_existing_failures"
    results_dir.mkdir(parents=True, exist_ok=True)
    trx_file = results_dir / "existing_failures.trx"
    if trx_file.exists():
        try:
            trx_file.unlink(missing_ok=True)
        except OSError:
            pass

    cmd = [
        get_dotnet_cmd(),
        "test",
        str(test_csproj),
        "--no-restore",
        "--no-build",
        "--logger",
        "trx;LogFileName=existing_failures.trx",
        "--results-directory",
        str(results_dir),
    ]
    logger.info(f"[FIXER] Scanning failing tests: {' '.join(cmd)}")
    proc = run_subprocess_safe(cmd, timeout=timeout_sec)
    combined = f"{proc.stdout}\n{proc.stderr}".strip()

    if trx_file.is_file():
        failures = _parse_trx_failures(trx_file, test_csproj.parent)
    else:
        failures = _parse_console_failures(combined, test_csproj.parent)

    logger.info(f"[FIXER] Discovered {len(failures)} failing test(s) (exit={proc.returncode}).")
    return failures


def _extract_class_header(file_text: str, first_method_line: int) -> str:
    """Returns compact class fields + constructor snippet before the first test method."""
    lines = file_text.splitlines()
    cutoff = max(1, min(len(lines), first_method_line - 1))
    header = "\n".join(lines[:cutoff]).strip()
    if len(header) > MAX_HEADER_CHARS:
        header = header[-MAX_HEADER_CHARS:]
    return header


def _read_code_window(path: Optional[Path], center_line: int, radius: int = 18) -> str:
    if not path or not path.is_file() or center_line <= 0:
        return ""
    try:
        lines = path.read_text(encoding="utf-8-sig", errors="ignore").splitlines()
    except OSError:
        return ""
    start = max(0, center_line - radius - 1)
    end = min(len(lines), center_line + radius)
    out = []
    for idx in range(start, end):
        if (idx + 1) == center_line:
            out.append(f">>> {idx + 1}: {lines[idx]}  // <--- EXCEPTION THROWN HERE")
        else:
            out.append(f"    {idx + 1}: {lines[idx]}")
    return "\n".join(out)[:MAX_PROD_SNIPPET_CHARS]


def _build_common_trap_hints(error_text: str, stack_text: str) -> str:
    """Adds crisp, targeted coaching hints for the most frequent weak-model C# test failures."""
    blob_l = f"{error_text}\n{stack_text}".lower()
    tips: List[str] = []
    if "automapper" in blob_l or "licenseaccessor" in blob_l:
        tips.append(
            "- AutoMapper v15+ `LicenseAccessor..ctor`: pass `global::Microsoft.Extensions.Logging.Abstractions.NullLoggerFactory.Instance` as the 2nd argument to `new MapperConfiguration(cfg => { ... }, global::Microsoft.Extensions.Logging.Abstractions.NullLoggerFactory.Instance)`."
        )
    if "length ('-1')" in blob_l or "argumentoutofrangeexception" in blob_l or "substring" in blob_l:
        tips.append(
            "- `length ('-1')` / `ArgumentOutOfRangeException`: ensure string inputs contain the EXACT delimiter, separator, prefix, and minimum length expected by `IndexOf`/`Substring`/`Split` so length is never `-1`."
        )
    if "same key has already been added" in blob_l:
        tips.append("- Duplicate dictionary key: use `_configData[\"key\"] = val;`, NEVER `_configData.Add(...)`.")
    if "assert.single" in blob_l or "collection was empty" in blob_l:
        tips.append(
            "- `Assert.Single` / empty collection: trace `<TargetMethodLogic>` to verify which Arrange inputs or mocked returns cause an item to be added (or assert `Assert.Empty` if this branch genuinely yields empty)."
        )
    if "nullreferenceexception" in blob_l:
        tips.append("- `NullReferenceException`: initialize nested DTOs/collections and mock non-null return objects for every dereferenced dependency call.")
    if any(k in blob_l for k in ("assert.equal", "assert.null", "assert.notnull", "expected:", "actual:")):
        tips.append("- Assertion mismatch: trace the exact `return` statement(s) in `<TargetMethodLogic>` before editing the assertion or Arrange input — never invent literals not in the code.")
    if "can not instantiate proxy of class" in blob_l:
        tips.append("- Moq cannot proxy a class without an accessible parameterless constructor — pass a concrete instance or `default!` instead of `new Mock<T>()`.")
    return "\n".join(tips)


def _count_call_args(text: str, open_paren_idx: int) -> Optional[int]:
    """Counts top-level comma-separated arguments starting at `(` (balanced parens/brackets/strings)."""
    n = len(text)
    if open_paren_idx < 0 or open_paren_idx >= n or text[open_paren_idx] != "(":
        return None
    depth = 1
    in_str: Optional[str] = None
    has_token = False
    commas = 0
    i = open_paren_idx + 1
    while i < n and depth > 0:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if in_str == '@"':
            if ch == '"':
                if nxt == '"':
                    i += 2
                    continue
                in_str = None
            i += 1
            continue
        if in_str is not None:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == in_str:
                in_str = None
        else:
            if ch == "@" and nxt == '"':
                in_str = '@"'
                has_token = True
                i += 2
                continue
            if ch in ('"', "'"):
                in_str = ch
                has_token = True
            elif ch in ("(", "[", "{"):
                depth += 1
                has_token = True
            elif ch in (")", "]", "}"):
                depth -= 1
                if depth == 0:
                    return (commas + 1) if has_token else 0
            elif ch == "," and depth == 1:
                commas += 1
            elif not ch.isspace():
                has_token = True
        i += 1
    return None


def _count_signature_params(method_full_text: str, method_name: str) -> Optional[int]:
    """Counts formal parameters of a parsed C# method declaration."""
    m = re.search(rf"\b{re.escape(method_name)}\s*(?:<[^>]+>)?\s*\(", method_full_text or "")
    if not m:
        return None
    return _count_call_args(method_full_text, m.end() - 1)


def _find_target_method_source(
    test_csproj: Optional[Path],
    class_fqn: str,
    method_text: str,
    method_name: str,
) -> str:
    """
    Finds the production method source code called via `_sut.<Method>(...)` (or static call),
    following transitive `<ProjectReference>` links and matching overload arity when possible.
    """
    if not test_csproj:
        return ""
    m_call = re.search(r"_sut\s*\.\s*([A-Z][A-Za-z0-9_]*)\s*(?:<[^>]+>)?\s*\(", method_text or "")
    called_name = m_call.group(1) if m_call else ""
    call_arity: Optional[int] = _count_call_args(method_text or "", m_call.end() - 1) if m_call else None

    short_cls = class_fqn.rsplit(".", 1)[-1]
    target_cls_name = re.sub(r"(?:_AutoGenTests|AdditionalTests|Tests?)$", "", short_cls)
    if not called_name and target_cls_name:
        m_static = re.search(rf"\b{re.escape(target_cls_name)}\s*\.\s*([A-Z][A-Za-z0-9_]*)\s*(?:<[^>]+>)?\s*\(", method_text or "")
        if m_static:
            called_name = m_static.group(1)
            call_arity = _count_call_args(method_text or "", m_static.end() - 1)
    if not called_name and "_" in method_name:
        called_name = method_name.split("_", 1)[0]
    if not called_name or not target_cls_name:
        return ""

    # Follow transitive `<ProjectReference>` links so projects #7+ in multi-project solutions are included
    proj_dir = Path(test_csproj).resolve().parent
    search_roots: List[Path] = []
    try:
        from testgen.roslyn_pipeline.preflight import (
            _read_csproj_project_references,
            collect_transitive_project_references,
        )
        direct_refs = _read_csproj_project_references(Path(test_csproj).resolve())
        for ref_csproj in collect_transitive_project_references(direct_refs):
            cand_dir = ref_csproj.parent
            if cand_dir.is_dir() and cand_dir not in search_roots:
                search_roots.append(cand_dir)
    except Exception:
        pass
    if not search_roots and proj_dir.parent.is_dir():
        search_roots.append(proj_dir.parent)

    for root_dir in search_roots[:25]:
        for src_file in root_dir.rglob(f"{target_cls_name}.cs"):
            try:
                src_text = src_file.read_text(encoding="utf-8-sig", errors="ignore")
            except OSError:
                continue
            parsed = parse_test_methods_roslyn(src_text)
            matches = [m for m in (parsed.get("methods") or []) if m.get("name") == called_name]
            if matches:
                picked = matches[0]
                if call_arity is not None and len(matches) > 1:
                    exact_match = next(
                        (m for m in matches if _count_signature_params(m.get("full_text") or "", called_name) == call_arity),
                        None,
                    )
                    if exact_match is not None:
                        picked = exact_match
                return f"// {src_file.name}: {called_name}\n" + (picked.get("full_text") or "").strip()[:MAX_TARGET_LOGIC_CHARS]
    return ""


def _restore_missing_test_attrs(original_method_text: str, candidate: Dict) -> Dict:
    """
    If a weak model omits `[Fact]` / `[Theory]` / `[InlineData]` on a valid fixed method body,
    deterministically restores the exact original attribute block so we never waste retries.
    """
    if candidate.get("has_test_attr"):
        return candidate
    from testgen.roslyn_pipeline.agents import _strip_csharp_strings_and_comments

    orig_attrs: List[str] = []
    bracket_depth = 0
    attr_buf: List[str] = []
    for raw_ln in (original_method_text or "").splitlines():
        st = raw_ln.strip()
        if not st or st.startswith("//"):
            continue
        clean = _strip_csharp_strings_and_comments(st)
        if bracket_depth > 0:
            attr_buf.append(st)
            bracket_depth += clean.count("[") - clean.count("]")
            if bracket_depth <= 0:
                orig_attrs.append("\n".join(attr_buf))
                attr_buf = []
                bracket_depth = 0
        elif st.startswith("["):
            bracket_depth = clean.count("[") - clean.count("]")
            if bracket_depth <= 0:
                orig_attrs.append(st)
                bracket_depth = 0
            else:
                attr_buf = [st]
        elif orig_attrs:
            break
    if not orig_attrs:
        return candidate
    updated = dict(candidate)
    updated["full_text"] = "\n".join(orig_attrs) + "\n" + (candidate.get("full_text") or "").lstrip()
    updated["has_test_attr"] = True
    return updated


def build_fix_prompt(
    case: FailingTestCase,
    method_source: str,
    class_header: str,
    retry_error: Optional[str] = None,
    target_method_logic: str = "",
) -> Tuple[str, str]:
    """Builds a concise, high-signal prompt giving weak models ALL metadata needed to fix the test."""
    sections: List[str] = [
        f"<FailingTest file=\"{case.test_file.name if case.test_file else ''}\">\n{method_source.strip()}\n</FailingTest>",
        f"<Failure>\nTest: {case.full_test_name}\nError: {case.error_message}\n{case.stack_trace}\n</Failure>",
    ]
    trap_hints = _build_common_trap_hints(case.error_message, case.stack_trace)
    if trap_hints:
        sections.append(f"<CommonTrapHints>\n{trap_hints}\n</CommonTrapHints>")
    prod_snippet = _read_code_window(case.prod_file, case.prod_line)
    if prod_snippet:
        sections.append(f"<ProductionCode file=\"{case.prod_file.name}\">\n{prod_snippet}\n</ProductionCode>")
    if target_method_logic:
        sections.append(f"<TargetMethodLogic>\n{target_method_logic[:MAX_TARGET_LOGIC_CHARS]}\n</TargetMethodLogic>")
    if class_header:
        sections.append(f"<TestClassHeader>\n{class_header}\n</TestClassHeader>")
    if retry_error:
        sections.append(f"<RetryError>\n{retry_error.strip()[:900]}\n</RetryError>")

    output_now_tail = (
        "\n\n<OutputNow>\n"
        "Start IMMEDIATELY with ```csharp on character 1 (NO planning, reasoning, or prose before the code block).\n"
        "</OutputNow>"
    )
    budget = MAX_FIX_PROMPT_CHARS - len(output_now_tail)
    user_prompt = "\n\n".join(sections)
    if len(user_prompt) > budget:
        user_prompt = user_prompt[:budget]
    user_prompt += output_now_tail
    return FIXER_SYSTEM_PROMPT, user_prompt


def _validate_fixed_method(original_name: str, candidate: Dict, original_source: str = "") -> Optional[str]:
    """Anti-cheat & quality validation so weak models can't weaken tests."""
    if not candidate.get("has_test_attr"):
        return "missing [Fact]/[Theory] attribute"
    if candidate.get("name") != original_name:
        return f"method renamed from `{original_name}` to `{candidate.get('name')}`"
    if candidate.get("uses_fluent_assertions"):
        return "forbidden FluentAssertions/.Should() usage"
    from testgen.roslyn_pipeline.agents import _TRIVIAL_ASSERT_RE, _detect_crash_dodge
    body = candidate.get("full_text") or ""
    if _TRIVIAL_ASSERT_RE.search(body):
        return "trivial placeholder assertion rejected"
    if not re.search(r"\b(?:Assert\.|Verify\s*\(|Throws(?:Any)?(?:Async)?\s*<)", body):
        return "assertions removed"
    if original_source:
        dodge_hit = _detect_crash_dodge(body, original_test_source=original_source)
        if dodge_hit:
            return f"crash-dodging `{dodge_hit}` rejected — fix the Arrange input instead"
    return None


def _replace_method_lines(file_text: str, start_line: int, end_line: int, new_method_text: str) -> str:
    """Replaces lines `[start_line, end_line]` (1-indexed inclusive) matching exact original indentation & EOL."""
    import textwrap

    normalized = file_text.replace("\r\r\n", "\r\n")
    eol = "\r\n" if "\r\n" in normalized else "\n"
    lines = normalized.splitlines(keepends=False)
    indent_match = re.match(r"^(\s*)", lines[start_line - 1]) if 0 < start_line <= len(lines) else None
    indent = indent_match.group(1) if indent_match else "    "

    dedented = textwrap.dedent(new_method_text.replace("\r\r\n", "\r\n").strip("\r\n"))
    indented_new = [indent + ln if ln.strip() else "" for ln in dedented.splitlines()]

    updated = lines[: start_line - 1] + indented_new + lines[end_line:]
    trailing = eol if normalized.endswith(("\n", "\r\n")) else ""
    return eol.join(updated) + trailing


def _build_and_test_single(
    test_csproj: Path,
    class_fqn: str,
    method_name: str,
    build_timeout: float = 180.0,
    test_timeout: float = 45.0,
) -> Tuple[bool, str]:
    """Runs `dotnet build --no-restore` then filtered `dotnet test --no-restore --no-build`."""
    dotnet = get_dotnet_cmd()
    build_proc = run_subprocess_safe(
        [dotnet, "build", str(test_csproj), "--no-restore"],
        timeout=build_timeout,
    )
    if build_proc.returncode != 0:
        b_out = f"{build_proc.stdout}\n{build_proc.stderr}"
        errs = [ln.strip() for ln in b_out.splitlines() if ": error " in ln]
        return False, "BUILD ERROR: " + (" | ".join(errs[:5]) or b_out[-400:])

    # Match exact [Fact] FQN OR [Theory] display cases (`Method(...)`) without prefix-colliding `Method_2` / `Method_Extra`
    test_filter = f"FullyQualifiedName={class_fqn}.{method_name}|FullyQualifiedName~{class_fqn}.{method_name}\\("
    test_proc = run_subprocess_safe(
        [dotnet, "test", str(test_csproj), "--no-restore", "--no-build", "--filter", test_filter],
        timeout=test_timeout,
    )
    if test_proc.returncode != 0:
        t_out = f"{test_proc.stdout}\n{test_proc.stderr}"
        return False, "TEST ERROR: " + _compact_error(t_out, 500)
    return True, "PASS"


def _apply_automapper_null_logger_fix(method_text: str) -> Optional[str]:
    """
    Deterministic fast-path for AutoMapper v15+ `LicenseAccessor..ctor` NullReferenceException:
    uses balanced-paren scanning (supports nested braces/parens/multiline lambdas) to upgrade
    an explicit `null` 2nd arg in `MapperConfiguration(cfg => { ... }, null)` to
    `global::Microsoft.Extensions.Logging.Abstractions.NullLoggerFactory.Instance`.
    """
    if "MapperConfiguration" not in method_text:
        return None
    replacement = "global::Microsoft.Extensions.Logging.Abstractions.NullLoggerFactory.Instance"
    out: List[str] = []
    pos = 0
    n = len(method_text)
    changed = False

    for m in re.finditer(r"\bMapperConfiguration\s*\(", method_text):
        if m.start() < pos:
            continue
        open_idx = m.end() - 1
        depth = 1
        brace_depth = 0
        bracket_depth = 0
        commas: List[int] = []
        i = open_idx + 1
        while i < n and depth > 0:
            ch = method_text[i]
            nxt = method_text[i + 1] if i + 1 < n else ""
            if ch == "/" and nxt == "/":
                nl = method_text.find("\n", i + 2)
                i = n if nl < 0 else nl
                continue
            if ch == "/" and nxt == "*":
                end = method_text.find("*/", i + 2)
                i = n if end < 0 else end + 2
                continue
            if ch == "@" and nxt == '"':
                i += 2
                while i < n:
                    if method_text[i] == '"':
                        if i + 1 < n and method_text[i + 1] == '"':
                            i += 2
                            continue
                        i += 1
                        break
                    i += 1
                continue
            if ch in ('"', "'"):
                quote = ch
                i += 1
                while i < n:
                    if method_text[i] == "\\" and i + 1 < n:
                        i += 2
                        continue
                    if method_text[i] == quote:
                        i += 1
                        break
                    i += 1
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    break
            elif ch == "{":
                brace_depth += 1
            elif ch == "}" and brace_depth > 0:
                brace_depth -= 1
            elif ch == "[":
                bracket_depth += 1
            elif ch == "]" and bracket_depth > 0:
                bracket_depth -= 1
            elif ch == "," and depth == 1 and brace_depth == 0 and bracket_depth == 0:
                commas.append(i)
            i += 1

        if depth == 0 and commas:
            last_comma = commas[-1]
            raw_arg2 = method_text[last_comma + 1 : i]
            if raw_arg2.strip() == "null":
                lead_ws = raw_arg2[: len(raw_arg2) - len(raw_arg2.lstrip())]
                trail_ws = raw_arg2[len(raw_arg2.rstrip()) :]
                out.append(method_text[pos : last_comma + 1])
                out.append(f"{lead_ws}{replacement}{trail_ws}")
                pos = i
                changed = True

    if not changed:
        return None
    out.append(method_text[pos:])
    return "".join(out)


def fix_failing_tests(
    test_csproj: Path,
    model_client: Optional[CustomModelClient] = None,
    max_fixes: int = 0,
    cases: Optional[List[FailingTestCase]] = None,
) -> List[TestFixResult]:
    """
    Attempts surgical, atomically rolled-back fixes for existing failing tests.
    - Respects `max_fixes` as max *attempted* fixes (0 = all discovered failing tests).
    - Skipped unreachable env blockers do NOT consume `max_fixes`.
    - Preserves original `.cs` file content on any compile or test failure.
    """
    logger = get_logger()
    test_csproj = Path(test_csproj).resolve()
    failing = cases if cases is not None else discover_failing_tests(test_csproj)
    if not failing:
        logger.info("[FIXER] No existing failing tests to fix.")
        return []

    client = model_client or CustomModelClient()
    results: List[TestFixResult] = []
    attempted_count = 0

    for idx, case in enumerate(failing, 1):
        if max_fixes > 0 and attempted_count >= max_fixes:
            logger.info(f"[FIXER] Reached --max-fixes={max_fixes} attempted fix limit; stopping.")
            break

        blocker = _is_env_blocker(case.error_message, case.stack_trace)
        if blocker:
            logger.info(f"[FIXER] [{idx}/{len(failing)}] SKIP `{case.method_name}` — {blocker}")
            results.append(TestFixResult(test=case, status="SKIPPED", reason=blocker))
            continue

        if not case.test_file or not case.test_file.is_file():
            logger.info(f"[FIXER] [{idx}/{len(failing)}] SKIP `{case.method_name}` — test source file not located")
            results.append(TestFixResult(test=case, status="SKIPPED", reason="test source file not located"))
            continue

        original_bytes = case.test_file.read_bytes()
        has_bom = original_bytes.startswith(b"\xef\xbb\xbf")
        encoding = "utf-8-sig" if has_bom else "utf-8"
        original_text = original_bytes.decode(encoding, errors="ignore")

        parsed = parse_test_methods_roslyn(original_text)
        target_m = next((m for m in (parsed.get("methods") or []) if m.get("name") == case.method_name), None)
        if not target_m:
            logger.info(f"[FIXER] [{idx}/{len(failing)}] SKIP `{case.method_name}` — method not found via Roslyn")
            results.append(TestFixResult(test=case, status="SKIPPED", reason="method not found via Roslyn"))
            continue

        attempted_count += 1
        # Fast deterministic pass if AutoMapper explicitly passed `null` loggerFactory
        if "licenseaccessor" in f"{case.error_message}\n{case.stack_trace}".lower():
            quick_fix = _apply_automapper_null_logger_fix(target_m["full_text"])
            if quick_fix:
                patched = _replace_method_lines(
                    original_text,
                    int(target_m["start_line"]),
                    int(target_m["end_line"]),
                    quick_fix,
                )
                write_text_resilient(case.test_file, patched, encoding=encoding)
                ok, _msg = _build_and_test_single(test_csproj, case.class_fqn, case.method_name)
                if ok:
                    logger.info(f"[FIXER] [{idx}/{len(failing)}] FIXED `{case.method_name}` (AutoMapper NullLoggerFactory fast-path)")
                    results.append(TestFixResult(test=case, status="FIXED", attempts=0))
                    continue
                write_text_resilient(case.test_file, original_text, encoding=encoding)

        # Header ends just before the FIRST test method so fields/ctor context is accurate
        first_m_line = min(int(m["start_line"]) for m in (parsed.get("methods") or [target_m]))
        header = _extract_class_header(original_text, first_m_line)
        target_logic = _find_target_method_source(
            test_csproj=test_csproj,
            class_fqn=case.class_fqn,
            method_text=target_m.get("full_text") or "",
            method_name=case.method_name,
        )
        from dataclasses import replace as _dc_replace
        from testgen.roslyn_pipeline.agents import _auto_fix_common_syntax_slips, _restore_redacted_csharp_tokens

        cur_case = case
        cur_method_source = target_m["full_text"]
        retry_err: Optional[str] = None
        fixed = False
        attempts = 0
        last_reason = ""

        for attempt in range(1, MAX_FIX_RETRIES + 1):
            attempts = attempt
            sys_p, user_p = build_fix_prompt(
                case=cur_case,
                method_source=cur_method_source,
                class_header=header,
                retry_error=retry_err,
                target_method_logic=target_logic,
            )
            target_label = f"{case.class_fqn.rsplit('.', 1)[-1]}.{case.method_name}"
            attempt_label = f"{attempt}/{MAX_FIX_RETRIES}"
            try:
                resp = client.generate(system_prompt=sys_p, user_prompt=user_p, response_contract="method_tests")
            except ModelRateLimitError:
                log_model_interaction(
                    agent="FIXER",
                    target=target_label,
                    system_prompt=sys_p,
                    user_prompt=user_p,
                    raw_response="",
                    outcome="error:rate_limit",
                    attempt=attempt_label,
                    error="ModelRateLimitError",
                )
                write_text_resilient(case.test_file, original_text, encoding=encoding)
                raise
            except Exception as exc:
                log_model_interaction(
                    agent="FIXER",
                    target=target_label,
                    system_prompt=sys_p,
                    user_prompt=user_p,
                    raw_response="",
                    outcome="error:exception",
                    attempt=attempt_label,
                    error=str(exc),
                )
                last_reason = f"LLM error: {exc}"
                break

            raw_content = resp.content or ""
            code = _restore_redacted_csharp_tokens(extract_csharp_code(raw_content))
            cand_parsed = parse_test_methods_roslyn(code) if code.strip() else {"methods": []}
            cands = cand_parsed.get("methods") or []
            if not cands:
                outcome_f = "empty:blank_content" if not raw_content.strip() else ("empty:no_code_block" if not code.strip() else "empty:roslyn_0_methods")
                log_model_interaction(
                    agent="FIXER",
                    target=target_label,
                    system_prompt=sys_p,
                    user_prompt=user_p,
                    raw_response=raw_content,
                    outcome=outcome_f,
                    model=resp.model,
                    elapsed_sec=resp.elapsed_sec,
                    finish_reason=resp.finish_reason,
                    usage=resp.usage,
                    attempt=attempt_label,
                )
                retry_err = f"Expected 1 method named `{case.method_name}`, got 0 valid C# methods."
                last_reason = retry_err
                continue

            # If multiple methods returned (e.g. helper + test), prefer matching name, then test-attributed method
            picked = next((m for m in cands if m.get("name") == case.method_name), None) or next(
                (m for m in cands if m.get("has_test_attr")), cands[0]
            )
            # Auto-restore omitted [Fact]/[Theory]/[InlineData] attributes from original method
            picked = _restore_missing_test_attrs(target_m["full_text"], picked)
            # Auto-heal trivial weak-model slips (`_sut().`, `_configData.Add(k, v)`)
            picked = _auto_fix_common_syntax_slips(picked)
            # If the model returned 1 method and slightly altered its name, restore original declaration name safely
            if len(cands) == 1 and picked.get("name") and picked.get("name") != case.method_name:
                old_nm = picked["name"]
                decl_pat = re.compile(rf"(\b(?:void|Task(?:<[^>]+>)?|ValueTask(?:<[^>]+>)?)\s+){re.escape(old_nm)}(\s*\()")
                updated_txt, count = decl_pat.subn(rf"\1{case.method_name}\2", picked["full_text"], count=1)
                if count == 1:
                    picked = dict(picked)
                    picked["full_text"] = updated_txt
                    picked["name"] = case.method_name

            val_err = _validate_fixed_method(case.method_name, picked, original_source=target_m["full_text"])
            if val_err:
                log_model_interaction(
                    agent="FIXER",
                    target=target_label,
                    system_prompt=sys_p,
                    user_prompt=user_p,
                    raw_response=raw_content,
                    outcome=f"rejected:{val_err}",
                    model=resp.model,
                    elapsed_sec=resp.elapsed_sec,
                    finish_reason=resp.finish_reason,
                    usage=resp.usage,
                    attempt=attempt_label,
                )
                retry_err = f"Validation rejected output: {val_err}. Keep `{case.method_name}`, its attributes, and real assertions."
                last_reason = val_err
                continue

            patched = _replace_method_lines(
                original_text,
                int(target_m["start_line"]),
                int(target_m["end_line"]),
                picked["full_text"],
            )
            write_text_resilient(case.test_file, patched, encoding=encoding)
            ok, msg = _build_and_test_single(test_csproj, case.class_fqn, case.method_name)
            log_model_interaction(
                agent="FIXER",
                target=target_label,
                system_prompt=sys_p,
                user_prompt=user_p,
                raw_response=raw_content,
                outcome="ok:fixed" if ok else f"failed_verify:{msg[:160]}",
                model=resp.model,
                elapsed_sec=resp.elapsed_sec,
                finish_reason=resp.finish_reason,
                usage=resp.usage,
                attempt=attempt_label,
            )
            if ok:
                logger.info(f"[FIXER] [{idx}/{len(failing)}] FIXED `{case.method_name}` (attempt {attempt}/{MAX_FIX_RETRIES})")
                fixed = True
                break

            # Roll back file on disk, but advance prompt state to the latest attempt + its actual error
            # so multi-step fixes (e.g. Assert.Single fixed -> Assert.Null vs "0000") finish cleanly!
            write_text_resilient(case.test_file, original_text, encoding=encoding)
            cur_method_source = picked["full_text"]
            cur_case = _dc_replace(case, error_message=msg, stack_trace="")
            retry_err = None
            last_reason = msg

        if fixed:
            results.append(TestFixResult(test=case, status="FIXED", attempts=attempts))
        else:
            write_text_resilient(case.test_file, original_text, encoding=encoding)
            logger.warning(f"[FIXER] [{idx}/{len(failing)}] ROLLBACK `{case.method_name}` — {last_reason[:160]}")
            results.append(TestFixResult(test=case, status="FAILED", reason=last_reason, attempts=attempts))

    fixed_cnt = sum(1 for r in results if r.status == "FIXED")
    skip_cnt = sum(1 for r in results if r.status == "SKIPPED")
    fail_cnt = sum(1 for r in results if r.status == "FAILED")
    logger.info(f"[FIXER] Summary: fixed={fixed_cnt} skipped={skip_cnt} rolled_back={fail_cnt}")
    return results
