"""
Method Chunking, Prioritization, Local Helper Graph, and Test-Class Splicing
============================================================================
Extracts C# methods with accurate lexical bounds, identifies entry methods vs.
local private helpers, ranks methods for test coverage, compacts dependency
contracts, and deterministically builds/splices `#region` method test blocks.
"""

import bisect
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from testgen.csharp_lexer import (
    find_matching_brace,
    find_matching_paren,
    find_statement_end,
    mask_comments_and_strings,
)


@dataclass
class MethodChunk:
    name: str
    return_type: str
    modifiers: str
    params: str
    generics: Optional[str]
    start_line: int
    end_line: int
    start_char: int
    end_char: int
    body: str
    full_text: str
    branch_count: int
    has_async: bool
    has_try_catch: bool
    has_throw: bool
    is_public: bool
    complexity_level: str        # "HIGH", "MEDIUM", "LOW"
    base_priority_score: int     # 1 (lowest) to 4 (highest static)
    base_priority_label: str     # "HIGH", "NORMAL", "LOW", "TRIVIAL"
    priority_score: int          # 1 to 5 (may be promoted to 5 CRITICAL)
    priority_label: str          # "CRITICAL", "HIGH", "NORMAL", "LOW", "TRIVIAL"
    uncovered_lines: List[int] = field(default_factory=list)
    coverage_focus: str = ""
    region_key: str = ""


BRANCH_KEYWORDS_RE = re.compile(
    r"\b(if|else\s+if|switch|case|catch|throw|while|for|foreach)\b",
    re.MULTILINE,
)
LOGICAL_OPS_RE = re.compile(r"(\?\?|\?\.|&&|\|\|)")
TERNARY_RE = re.compile(r"\?[^:;\n]+\:")

METHOD_MODS = r"(?:public|protected|internal|private|static|virtual|override|abstract|async|extern|new|sealed|readonly|partial|unsafe)"
RETURN_TYPE_EXPR = (
    r"(?:"
    r"\([^)]+\)"
    r"|"
    r"[\w:\.\[\]\?]+(?:<(?:[^<>()]|\([^)]+\)|<[^<>()]*>)+>)?(?:\[\]|\?)*"
    r")"
)
METHOD_HEADER_RE = re.compile(
    rf"(?P<mods>(?:{METHOD_MODS}\s+)+)"
    rf"(?P<return>{RETURN_TYPE_EXPR})\s+"
    rf"(?P<name>\w+)"
    rf"(?P<generics><[^>{{}};()]+>)?\s*\(",
    re.MULTILINE,
)

FORBIDDEN_LIBRARY_PATTERNS = [
    ("NSubstitute", re.compile(r"\b(?:using\s+NSubstitute\b|Substitute\.For\s*<)")),
    ("FakeItEasy", re.compile(r"\b(?:using\s+FakeItEasy\b|A\.Fake\s*<)")),
    ("AutoFixture", re.compile(r"\b(?:using\s+AutoFixture\b|new\s+Fixture\s*\()")),
    ("Bogus", re.compile(r"\b(?:using\s+Bogus\b|new\s+Faker\s*<)")),
    ("Shouldly", re.compile(r"\busing\s+Shouldly\b|\.ShouldBe\s*\(")),
    ("NUnit", re.compile(r"\busing\s+NUnit\.Framework\b|\[TestFixture\]|\[Test\]")),
    ("MSTest", re.compile(r"\busing\s+Microsoft\.VisualStudio\.TestTools\.UnitTesting\b|\[TestClass\]|\[TestMethod\]")),
]


def count_branches(code: str) -> int:
    """Calculates branch and decision points in a C# code snippet."""
    cleaned = mask_comments_and_strings(code)
    keywords = len(BRANCH_KEYWORDS_RE.findall(cleaned))
    logical = len(LOGICAL_OPS_RE.findall(cleaned))
    ternaries = len(TERNARY_RE.findall(cleaned))
    return keywords + logical + ternaries


def extract_method_chunks(source_code: str, class_name: Optional[str] = None) -> List[MethodChunk]:
    """
    Extracts all methods from C# source code with exact line numbers, character spans,
    bodies, and branch counts, ignoring comments and string literals.
    Assigns unique `region_key` names so overloaded methods never collide.
    """
    chunks: List[MethodChunk] = []
    line_offsets = [0]
    for m in re.finditer(r"\n", source_code):
        line_offsets.append(m.end())

    def get_line_num(char_idx: int) -> int:
        return bisect.bisect_right(line_offsets, char_idx)

    masked = mask_comments_and_strings(source_code)
    consumed_until = -1
    name_counts: Dict[str, int] = {}

    for m in METHOD_HEADER_RE.finditer(masked):
        if m.start() < consumed_until:
            continue

        name = m.group("name")
        if class_name and name == class_name:
            continue

        mods = re.sub(r"\s+", " ", (m.group("mods") or "")).strip()
        ret_type = re.sub(r"\s+", " ", (m.group("return") or "")).strip()
        if ret_type in ("return", "throw", "new", "await", "yield") or name in ("if", "for", "while", "switch", "catch", "using", "lock"):
            continue

        open_paren_idx = m.end() - 1
        close_paren_idx = find_matching_paren(source_code, open_paren_idx)
        if close_paren_idx == -1:
            continue

        params = re.sub(r"\s+", " ", source_code[open_paren_idx + 1 : close_paren_idx]).strip()
        generics = m.group("generics")

        tail_masked = masked[close_paren_idx + 1 :]
        opener_m = re.match(r"^\s*(?:where\b[\s\S]*?)?(?P<opener>\{|=>)", tail_masked)
        if not opener_m:
            continue

        opener = opener_m.group("opener")
        opener_idx = close_paren_idx + 1 + opener_m.start("opener")
        start_char = m.start()
        start_line = get_line_num(start_char)

        if opener == "{":
            close_idx = find_matching_brace(source_code, opener_idx)
            if close_idx == -1:
                continue
            end_char = close_idx + 1
            body = source_code[opener_idx + 1 : close_idx]
        else:
            semi_idx = find_statement_end(source_code, opener_idx + 2)
            if semi_idx == -1:
                continue
            end_char = semi_idx + 1
            body = source_code[opener_idx + 2 : semi_idx]

        full_text = source_code[start_char:end_char]
        end_line = get_line_num(max(start_char, end_char - 1))
        consumed_until = end_char

        masked_body = mask_comments_and_strings(body)
        branch_cnt = count_branches(body)
        mod_tokens = set(mods.split())
        is_async = "async" in mod_tokens or "Task" in ret_type or "ValueTask" in ret_type
        has_try = bool(re.search(r"\btry\b", masked_body) and re.search(r"\bcatch\b", masked_body))
        has_throw = bool(re.search(r"\bthrow\b", masked_body))
        is_pub = "public" in mod_tokens or "internal" in mod_tokens

        if branch_cnt >= 4 or (has_try and branch_cnt >= 2) or (has_throw and branch_cnt >= 3):
            comp_level = "HIGH"
            base_score = 4
            base_label = "HIGH"
        elif branch_cnt >= 2 or is_async or has_throw:
            comp_level = "MEDIUM"
            base_score = 3
            base_label = "NORMAL"
        elif branch_cnt == 1:
            comp_level = "LOW"
            base_score = 2
            base_label = "LOW"
        else:
            comp_level = "LOW"
            base_score = 1
            base_label = "TRIVIAL"

        name_counts[name] = name_counts.get(name, 0) + 1
        rkey = name if name_counts[name] == 1 else f"{name}_Overload{name_counts[name]}"

        chunks.append(MethodChunk(
            name=name,
            return_type=ret_type,
            modifiers=mods,
            params=params,
            generics=generics,
            start_line=start_line,
            end_line=end_line,
            start_char=start_char,
            end_char=end_char,
            body=body,
            full_text=full_text,
            branch_count=branch_cnt,
            has_async=is_async,
            has_try_catch=has_try,
            has_throw=has_throw,
            is_public=is_pub,
            complexity_level=comp_level,
            base_priority_score=base_score,
            base_priority_label=base_label,
            priority_score=base_score,
            priority_label=base_label,
            region_key=rkey,
        ))

    return chunks


def select_helper_methods(
    entry_chunk: MethodChunk,
    all_chunks: List[MethodChunk],
    max_total_methods: int = 7,
    max_source_chars: int = 10000,
) -> List[MethodChunk]:
    """
    Collects local helper methods (`private` / `protected`) in the same class that are
    transitively invoked by `entry_chunk`, bounded by `max_total_methods` and `max_source_chars`.
    """
    helpers = [c for c in all_chunks if c is not entry_chunk and not c.is_public]
    if not helpers or max_total_methods <= 1:
        return []

    helper_by_name: Dict[str, List[MethodChunk]] = {}
    for h in helpers:
        helper_by_name.setdefault(h.name, []).append(h)

    selected: List[MethodChunk] = []
    seen_ids: Set[int] = {id(entry_chunk)}
    used_chars = len(entry_chunk.full_text)
    queue: List[MethodChunk] = [entry_chunk]

    while queue and (1 + len(selected)) < max_total_methods:
        cur = queue.pop(0)
        masked_body = mask_comments_and_strings(cur.body)
        called_names = set(re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(", masked_body))
        for h_name in sorted(called_names):
            for cand in helper_by_name.get(h_name, []):
                if id(cand) in seen_ids:
                    continue
                if (1 + len(selected)) >= max_total_methods:
                    break
                if max_source_chars > 0 and (used_chars + len(cand.full_text)) > max_source_chars:
                    continue
                seen_ids.add(id(cand))
                selected.append(cand)
                used_chars += len(cand.full_text)
                queue.append(cand)

    return selected


def prioritize_methods(
    chunks: List[MethodChunk],
    uncovered_lines: Optional[List[int]] = None,
    failing_tests: Optional[List[str]] = None,
) -> List[MethodChunk]:
    """
    Ranks methods by priority. Resets dynamic priority from static base score first
    so methods whose lines become covered are not stuck at CRITICAL on later iterations.
    """
    uncovered_set = set(uncovered_lines or [])
    failing_str = " ".join(failing_tests or []).lower()

    for chunk in chunks:
        chunk.priority_score = chunk.base_priority_score
        chunk.priority_label = chunk.base_priority_label

        method_uncovered = [
            line_num for line_num in sorted(uncovered_set)
            if chunk.start_line <= line_num <= chunk.end_line
        ]
        chunk.uncovered_lines = method_uncovered

        method_failed = bool(failing_str) and bool(re.search(rf"\b{re.escape(chunk.name.lower())}", failing_str))

        focus_items: List[str] = []
        if method_uncovered:
            chunk.priority_score = 5
            chunk.priority_label = "CRITICAL"
            focus_items.append(f"UNCOVERED LINES: {', '.join(map(str, method_uncovered[:10]))}")

        if method_failed:
            chunk.priority_score = 5
            chunk.priority_label = "CRITICAL"
            focus_items.append("Failing in test suite - fix logic/assertion")

        if chunk.has_try_catch:
            focus_items.append("Test try/catch blocks (both success & exception handling)")
        elif chunk.has_throw:
            focus_items.append("Test exception throw path (Assert.ThrowsAsync / .Should().ThrowAsync)")

        if chunk.branch_count >= 3:
            focus_items.append(f"Cover all {chunk.branch_count} branches & conditional paths")

        if not focus_items:
            if chunk.is_public:
                focus_items.append("Standard happy path & null/edge argument validation")
            else:
                focus_items.append("Verify indirect execution through public caller")

        chunk.coverage_focus = "; ".join(focus_items)

    return sorted(chunks, key=lambda c: (c.priority_score, c.branch_count), reverse=True)


def build_priority_blueprint(chunks: List[MethodChunk]) -> str:
    """Produces a concise priority blueprint to guide the AI Author Agent."""
    if not chunks:
        return ""

    lines = [
        "### Targeted Method Priority & Coverage Blueprint:",
        "Prioritize writing test methods in this order to maximize coverage and catch edge cases:",
    ]
    for c in chunks:
        gen_part = c.generics or ""
        sig = f"{c.name}{gen_part}({c.params})"
        lines.append(
            f"- [{c.priority_label}] `{sig}` "
            f"(Lines {c.start_line}-{c.end_line} | {c.branch_count} branch(es))\n"
            f"  -> Focus: {c.coverage_focus}"
        )
    return "\n".join(lines)


def build_optimized_target_code(
    source_code: str,
    chunks: List[MethodChunk],
    focus_mode: bool = False,
    max_chars: int = 40000,
) -> str:
    """
    Builds the target source code block for the LLM.
    - When focus_mode=True and there are priority >= 4 methods, condenses already-covered
      low-priority method bodies using exact character spans (in reverse order).
    - Enforces `max_chars` cleanly.
    """
    optimized_code = source_code

    if focus_mode and chunks:
        critical_chunks = [c for c in chunks if c.priority_score >= 4]
        if critical_chunks:
            sorted_for_replace = sorted(chunks, key=lambda c: c.start_char, reverse=True)
            for c in sorted_for_replace:
                if c.priority_score < 4 and len(c.full_text) > 80:
                    if 0 <= c.start_char < c.end_char <= len(optimized_code):
                        gen_part = c.generics or ""
                        compact_stub = (
                            f"{c.modifiers} {c.return_type} {c.name}{gen_part}({c.params})\n"
                            f"    {{\n        // [ALREADY COVERED / PASSING - Body omitted to optimize context]\n    }}"
                        )
                        optimized_code = (
                            optimized_code[: c.start_char]
                            + compact_stub
                            + optimized_code[c.end_char :]
                        )

    if max_chars > 0 and len(optimized_code) > max_chars:
        optimized_code = optimized_code[:max_chars] + "\n// ... [Target source truncated at max_chars]"

    return optimized_code


def _is_dbcontext_class(raw_code: str, name: str) -> bool:
    """Returns True only if the type itself inherits from DbContext / IdentityDbContext."""
    masked = mask_comments_and_strings(raw_code)
    pattern = rf"\bclass\s+{re.escape(name)}\b[^\{{\n]*:\s*[^\{{\n]*\b(?:Identity)?DbContext\b"
    return bool(re.search(pattern, masked))


def skeletonize_dependency(raw_code: str, kind: str, name: str) -> str:
    """
    Transforms a dependency C# file into a clean, compact API contract skeleton
    preserving constructors, required/public properties, and public method signatures.
    """
    lines = raw_code.splitlines()
    masked = mask_comments_and_strings(raw_code)

    if len(lines) <= 25 or re.search(r"^\s*(?:public|internal|private|protected)?\s*enum\s+", masked, re.MULTILINE):
        return raw_code.strip()

    usings = [l.strip() for l in lines if l.strip().startswith(("using ", "global using "))]
    ns = [l.strip() for l in lines if l.strip().startswith("namespace ")]

    if _is_dbcontext_class(raw_code, name):
        db_lines = []
        db_lines.extend(usings[:6])
        if ns:
            db_lines.append("\n" + ns[0] + "\n")

        for l in lines:
            st = l.strip()
            if "class " in st and name in st:
                db_lines.append(st if "{" in st else st + " {")
            elif "DbSet<" in st:
                db_lines.append("    " + st)

        db_lines.append("    // [Model configuration omitted for brevity]")
        db_lines.append("}")
        return "\n".join(db_lines)

    from testgen.scanner import (
        extract_constructors_from_body,
        extract_fields_and_constants,
        extract_properties,
        extract_types_with_bodies,
    )

    parsed_types = extract_types_with_bodies(raw_code)
    target_type = next((t for t in parsed_types if t["name"] == name), parsed_types[0] if parsed_types else None)

    if not target_type:
        return raw_code.strip()

    if not target_type["body"].strip() and target_type["primary_ctor_params"]:
        parts = []
        if usings:
            parts.append("\n".join(usings[:8]))
        if ns:
            parts.append(ns[0])
        mods = f"{target_type['modifiers']} " if target_type["modifiers"] else ""
        gens = target_type["generics"] or ""
        bases = f" : {', '.join(target_type['bases'])}" if target_type["bases"] else ""
        parts.append(f"{mods}{target_type['kind']} {target_type['name']}{gens}({target_type['primary_ctor_params']}){bases};")
        return "\n\n".join(parts)

    mods = f"{target_type['modifiers']} " if target_type["modifiers"] else ""
    gens = target_type["generics"] or ""
    p_ctor = f"({target_type['primary_ctor_params']})" if target_type["primary_ctor_params"] else ""
    bases = f" : {', '.join(target_type['bases'])}" if target_type["bases"] else ""
    header = f"{mods}{target_type['kind']} {target_type['name']}{gens}{p_ctor}{bases}\n{{"

    body = target_type["body"]
    ctors = [
        c for c in extract_constructors_from_body(target_type["name"], "", body)
        if "private" not in c["modifiers"].split()
    ]
    props = [
        p for p in extract_properties(body)
        if target_type["kind"] == "interface" or "public" in p["modifiers"].split() or "internal" in p["modifiers"].split() or "required" in p["modifiers"].split()
    ]
    consts = [
        f for f in extract_fields_and_constants(body)
        if f.get("is_const") or ("public" in f["modifiers"].split() and f.get("is_static"))
    ]
    methods = extract_method_chunks(body, class_name=target_type["name"])
    pub_methods = [m for m in methods if m.is_public or target_type["kind"] == "interface"]

    body_items: List[str] = []
    if consts:
        body_items.append("    // Constants / Static Fields")
        for f in consts[:15]:
            val_part = f" = {f['value']}" if f.get("value") else ""
            body_items.append(f"    {f['modifiers']} {f['type']} {f['name']}{val_part};")

    if ctors:
        body_items.append("    // Constructors")
        for c in ctors[:8]:
            c_mods = f"{c['modifiers']} " if c["modifiers"] else ""
            body_items.append(f"    {c_mods}{target_type['name']}({c['params']});")

    if props:
        body_items.append("    // Properties")
        for p in props[:30]:
            acc = []
            if p["has_getter"]:
                acc.append("get;")
            if p["has_setter"]:
                acc.append("set;")
            acc_str = f"{{ {' '.join(acc)} }}" if acc else "{ get; set; }"
            p_mods = f"{p['modifiers']} " if p["modifiers"] else ""
            body_items.append(f"    {p_mods}{p['type']} {p['name']} {acc_str}")

    if pub_methods:
        body_items.append("    // Method Signatures")
        for m in pub_methods:
            gen_part = m.generics or ""
            m_mods = f"{m.modifiers} " if m.modifiers else ""
            body_items.append(f"    {m_mods}{m.return_type} {m.name}{gen_part}({m.params});")

    if not body_items:
        return raw_code.strip()

    skeleton_parts = []
    if usings:
        skeleton_parts.append("\n".join(usings[:8]))
    if ns:
        skeleton_parts.append(ns[0])
    skeleton_parts.append(header)
    skeleton_parts.append("\n".join(body_items))
    skeleton_parts.append("}")
    return "\n\n".join(skeleton_parts)


# ─────────────────────────────────────────────────────────────────────────────
# Deterministic Test Class Skeleton & Method-Region Assembly
# ─────────────────────────────────────────────────────────────────────────────

def _split_params(params_str: str) -> List[str]:
    """Splits a C# parameter list by top-level commas (outside `<...>` or `(...)`)."""
    if not params_str or not params_str.strip():
        return []
    parts: List[str] = []
    start = 0
    angle = 0
    paren = 0
    bracket = 0
    for i, ch in enumerate(params_str):
        if ch == "<":
            angle += 1
        elif ch == ">" and angle > 0:
            angle -= 1
        elif ch == "(":
            paren += 1
        elif ch == ")" and paren > 0:
            paren -= 1
        elif ch == "[":
            bracket += 1
        elif ch == "]" and bracket > 0:
            bracket -= 1
        elif ch == "," and angle == 0 and paren == 0 and bracket == 0:
            parts.append(params_str[start:i].strip())
            start = i + 1
    tail = params_str[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_param_type_and_name(param_decl: str) -> Optional[Tuple[str, str]]:
    """Parses a single C# parameter declaration into `(type, name)`."""
    cleaned = re.sub(r"\[[^\]]+\]\s*", "", param_decl).strip()
    if "=" in cleaned:
        cleaned = cleaned.split("=", 1)[0].strip()
    cleaned = re.sub(r"^(?:this|in|out|ref|params|scoped)\s+", "", cleaned).strip()
    m = re.match(r"^(?P<ptype>.+?)\s+(?P<pname>@?[A-Za-z_]\w*)$", cleaned)
    if not m:
        return None
    return m.group("ptype").strip(), m.group("pname").lstrip("@")


_COLLECTION_IFACES = {
    "IEnumerable", "IReadOnlyList", "IReadOnlyCollection", "ICollection", "IList",
}
_DICT_IFACES = {"IDictionary", "IReadOnlyDictionary"}


def _is_interface_type(type_str: str) -> bool:
    core = type_str.strip().rstrip("?")
    base = core.split("<", 1)[0].rsplit(".", 1)[-1]
    return len(base) >= 2 and base[0] == "I" and base[1].isupper()


def _extract_collection_ctor_default(type_str: str) -> Optional[str]:
    """
    If `type_str` is `IEnumerable<T>`, `IReadOnlyList<T>`, `IDictionary<K, V>`, etc.,
    returns a concrete initialization type (`List<T>` / `Dictionary<K, V>`) so
    `CreateSut()` never supplies a `Mock<IEnumerable<T>>` whose GetEnumerator() returns null.
    """
    core = type_str.strip().rstrip("?")
    if "<" not in core or not core.endswith(">"):
        return None
    outer, inner = core.split("<", 1)
    base = outer.rsplit(".", 1)[-1]
    inner_args = inner[:-1].strip()
    if base in _COLLECTION_IFACES:
        return f"List<{inner_args}>"
    if base in _DICT_IFACES:
        return f"Dictionary<{inner_args}>"
    return None


def build_test_class_skeleton(file_context: Dict[str, Any], stem: str) -> str:
    """
    Deterministically builds an empty, valid C# xUnit test class shell with verified
    `using` directives, exact `namespace`, and optional interface `Mock<T>` fields + `CreateSut()`.
    """
    source_ns = file_context.get("namespace")
    test_ns = file_context.get("test_namespace") or (f"{source_ns}.Tests" if source_ns else f"{stem}.Tests")

    raw_usings = [
        "System",
        "System.Collections.Generic",
        "System.Linq",
        "System.Threading",
        "System.Threading.Tasks",
        "FluentAssertions",
        "Moq",
        "Xunit",
    ]
    if source_ns:
        raw_usings.append(source_ns)
    for ns in file_context.get("dependency_namespaces", []):
        if ns:
            raw_usings.append(ns)
    for u in file_context.get("usings", []):
        if u and not any(u.startswith(bad) for bad in ("NSubstitute", "FakeItEasy", "AutoFixture", "Bogus", "Shouldly", "NUnit", "Microsoft.VisualStudio.TestTools")):
            raw_usings.append(u)
    for gu in file_context.get("global_usings", []):
        if gu:
            raw_usings.append(gu)

    seen_u: Set[str] = set()
    ordered_usings: List[str] = []
    for u in raw_usings:
        u_clean = u.strip().rstrip(";")
        if u_clean and u_clean not in seen_u:
            seen_u.add(u_clean)
            ordered_usings.append(f"using {u_clean};")

    lines: List[str] = []
    lines.extend(ordered_usings)
    lines.append("")
    lines.append(f"namespace {test_ns};")
    lines.append("")
    lines.append(f"public class {stem}Test")
    lines.append("{")

    # Add deterministic mock fields + CreateSut helper ONLY when primary/public constructor parameters are clean interfaces
    types = file_context.get("types") or []
    target_type = next((t for t in types if t.get("name") == stem), types[0] if types else None)
    if target_type and target_type.get("kind") in ("class", "record", "record class"):
        mods = set((target_type.get("modifiers") or "").split())
        ctors = [c for c in (target_type.get("constructors") or []) if "private" not in (c.get("modifiers") or "").split()]
        if "static" not in mods and "abstract" not in mods and ctors and not target_type.get("generics"):
            chosen_ctor = max(ctors, key=lambda c: len(_split_params(c.get("params", ""))))
            parsed_params = [_parse_param_type_and_name(p) for p in _split_params(chosen_ctor.get("params", ""))]
            if parsed_params and all(pp is not None and _is_interface_type(pp[0]) for pp in parsed_params):
                field_lines = []
                arg_exprs = []
                for ptype, pname in parsed_params:  # type: ignore[misc]
                    clean_t = ptype.rstrip("?")
                    concrete_coll = _extract_collection_ctor_default(clean_t)
                    if concrete_coll:
                        field_name = f"_{pname[0].lower()}{pname[1:]}"
                        field_lines.append(f"    private readonly {concrete_coll} {field_name} = new();")
                        arg_exprs.append(field_name)
                    else:
                        field_name = f"_{pname[0].lower()}{pname[1:]}Mock"
                        field_lines.append(f"    private readonly Mock<{clean_t}> {field_name} = new();")
                        arg_exprs.append(f"{field_name}.Object")
                lines.extend(field_lines)
                lines.append("")
                lines.append(f"    private {target_type['name']} CreateSut()")
                lines.append(f"        => new({', '.join(arg_exprs)});")
                lines.append("")

    lines.append("}")
    return "\n".join(lines) + "\n"


def detect_forbidden_libraries(csharp_code: str) -> List[str]:
    """Detects unreferenced mocking/assertion packages hallucinated by the LLM."""
    found: List[str] = []
    for lib_name, pat in FORBIDDEN_LIBRARY_PATTERNS:
        if pat.search(csharp_code):
            found.append(lib_name)
    return found


def extract_usings_from_code(csharp_code: str) -> List[str]:
    return re.findall(r"^\s*(using\s+(?:static\s+)?[A-Za-z0-9_.= ]+;)", csharp_code, flags=re.MULTILINE)


def ensure_usings_in_test_file(test_code: str, required_namespaces: List[str]) -> str:
    """Safely adds missing `using <Namespace>;` directives to the top of a test file without duplicating."""
    existing = set(re.findall(r"^\s*using\s+([A-Za-z0-9_.]+)\s*;", test_code, flags=re.MULTILINE))
    to_add = [f"using {ns};" for ns in required_namespaces if ns and ns not in existing]
    if not to_add:
        return test_code

    lines = test_code.splitlines()
    last_using_idx = -1
    for i, line in enumerate(lines):
        if line.strip().startswith("using ") and line.strip().endswith(";"):
            last_using_idx = i
        elif line.strip().startswith("namespace "):
            break

    if last_using_idx != -1:
        new_lines = lines[: last_using_idx + 1] + to_add + lines[last_using_idx + 1 :]
    else:
        new_lines = to_add + [""] + lines
    return "\n".join(new_lines) + ("\n" if test_code.endswith("\n") else "")


def extract_test_methods_body(ai_code: str, test_class_name: Optional[str] = None) -> Tuple[List[str], str]:
    """
    Normalizes Author output into `(extra_usings, inner_members_text)`.
    Handles BOTH:
    - Raw `[Fact]`/`[Theory]` methods (or a `#region ... #endregion` fragment)
    - A full C# file (`using ...; namespace ...; public class FooTest { ... }`) wrapped by the LLM
    """
    extra_usings = extract_usings_from_code(ai_code)
    cleaned = ai_code.strip()

    # Check if LLM returned a full class definition; if so, extract the inner body of that class
    class_m = re.search(
        r"\bclass\s+[A-Za-z_]\w*(?:<[^>]+>)?(?:\s*:[^{]+)?\s*\{",
        mask_comments_and_strings(cleaned),
    )
    if class_m:
        open_b = class_m.end() - 1
        close_b = find_matching_brace(cleaned, open_b)
        if close_b != -1:
            inner = cleaned[open_b + 1 : close_b].strip()
        else:
            inner = cleaned[open_b + 1 :].strip()
    else:
        # Strip leading usings / namespace if LLM emitted partial top-level headers
        inner = re.sub(r"^\s*using\s+[^;]+;\s*", "", cleaned, flags=re.MULTILINE)
        inner = re.sub(r"^\s*namespace\s+[^;{\r\n]+[;{]?\s*", "", inner, flags=re.MULTILINE).strip()

    # Unwrap outer #region / #endregion tags so splicer writes a clean single canonical region
    inner = re.sub(r"^\s*#region\b[^\r\n]*\r?\n?", "", inner, flags=re.MULTILINE)
    inner = re.sub(r"^\s*#endregion\b[^\r\n]*\r?\n?", "", inner, flags=re.MULTILINE).strip()

    # Strip boilerplate constructor/mock/CreateSut duplicates if LLM copied skeleton preamble
    if test_class_name:
        masked_inner = mask_comments_and_strings(inner)
        ctor_pat = re.compile(rf"^\s*public\s+{re.escape(test_class_name)}\s*\(", re.MULTILINE)
        m_ctor = ctor_pat.search(masked_inner)
        if m_ctor:
            open_p = m_ctor.end() - 1
            close_p = find_matching_paren(inner, open_p)
            if close_p != -1:
                brace_idx = inner.find("{", close_p)
                if brace_idx != -1:
                    end_b = find_matching_brace(inner, brace_idx)
                    if end_b != -1:
                        inner = (inner[: m_ctor.start()] + inner[end_b + 1 :]).strip()

    # Normalize indentation to 4 spaces inside class body
    norm_lines: List[str] = []
    raw_lines = inner.splitlines()
    non_empty = [ln for ln in raw_lines if ln.strip()]
    min_indent = min((len(ln) - len(ln.lstrip(" \t")) for ln in non_empty), default=0)
    for ln in raw_lines:
        if not ln.strip():
            norm_lines.append("")
        else:
            stripped_rel = ln[min_indent:] if len(ln) >= min_indent else ln.lstrip()
            norm_lines.append("    " + stripped_rel)

    return extra_usings, "\n".join(norm_lines).strip("\n")


def _extract_declared_member_names(code: str) -> Set[str]:
    masked = mask_comments_and_strings(code)
    return set(
        re.findall(
            r"^\s*(?:public|private|internal|protected)\s+(?:async\s+)?[\w<>\[\],\.\?]+\s+([A-Za-z_]\w*)\s*\(",
            masked,
            flags=re.MULTILINE,
        )
    )


def _deduplicate_region_method_names(region_body: str, existing_outside_code: str, region_key: str) -> str:
    """Renames any test/helper methods inside `region_body` that collide with methods already in other regions."""
    existing_names = _extract_declared_member_names(existing_outside_code)
    new_names = _extract_declared_member_names(region_body)
    collisions = existing_names & new_names
    result = region_body
    for name in collisions:
        suffix = re.sub(r"[^A-Za-z0-9_]", "_", region_key)
        candidate = f"{name}_{suffix}"
        counter = 2
        while candidate in existing_names or candidate in new_names:
            candidate = f"{name}_{suffix}_{counter}"
            counter += 1
        result = re.sub(rf"\b{re.escape(name)}\s*\(", f"{candidate}(", result)
    return result


def get_region_block(test_file_code: str, region_key: str) -> str:
    """Returns the inner code of `#region <region_key> Tests` if present."""
    pattern = re.compile(
        rf"^[ \t]*#region\s+{re.escape(region_key)}\s+Tests\b[^\r\n]*\r?\n([\s\S]*?)^[ \t]*#endregion\b[^\r\n]*",
        re.MULTILINE,
    )
    m = pattern.search(test_file_code)
    return m.group(1).strip("\n") if m else ""


def splice_method_region(
    base_test_file_code: str,
    region_key: str,
    ai_code: str,
    test_class_name: Optional[str] = None,
) -> str:
    """
    Deterministically inserts or replaces `#region <region_key> Tests ... #endregion`
    inside the test class while keeping all other verified regions intact.
    Also merges any newly needed `using` directives cleanly at the top.
    """
    extra_usings, inner_body = extract_test_methods_body(ai_code, test_class_name=test_class_name)
    if not inner_body.strip():
        return base_test_file_code

    extra_ns = [
        m.group(1)
        for u in extra_usings
        for m in [re.match(r"using\s+([A-Za-z0-9_.]+)\s*;", u)]
        if m
    ]
    updated = ensure_usings_in_test_file(base_test_file_code, extra_ns)

    region_pattern = re.compile(
        rf"^[ \t]*#region\s+{re.escape(region_key)}\s+Tests\b[^\r\n]*\r?\n[\s\S]*?^[ \t]*#endregion\b[^\r\n]*\r?\n?",
        re.MULTILINE,
    )
    outside_code = region_pattern.sub("", updated)
    inner_body = _deduplicate_region_method_names(inner_body, outside_code, region_key)

    region_block = (
        f"    #region {region_key} Tests\n"
        f"{inner_body}\n"
        f"    #endregion\n"
    )

    if region_pattern.search(updated):
        return region_pattern.sub(lambda _m: region_block + "\n", updated, count=1)

    # Insert right before the outer test class closing brace
    class_m = re.search(r"\bclass\s+[A-Za-z_]\w*[^{]*\{", mask_comments_and_strings(updated))
    if class_m:
        close_b = find_matching_brace(updated, class_m.end() - 1)
        if close_b != -1:
            prefix = updated[:close_b].rstrip()
            suffix = updated[close_b:]
            return f"{prefix}\n\n{region_block}{suffix}"

    return updated


def split_csharp_test_methods(region_code: str) -> Tuple[List[str], List[Tuple[str, str]]]:
    """
    Splits a `#region` body into `(preamble_lines, [(method_name, method_block), ...])`
    so failing `[Fact]` / `[Theory]` methods can be individually pruned during salvage fallback.
    """
    masked = mask_comments_and_strings(region_code)
    attr_method_re = re.compile(
        r"(?P<attrs>(?:^[ \t]*\[(?:Fact|Theory|InlineData|MemberData|ClassData|Trait)[^\]]*\]\s*\r?\n)+)"
        r"^[ \t]*public\s+(?:async\s+)?(?:Task|void)\s+(?P<name>[A-Za-z_]\w*)\s*\(",
        re.MULTILINE,
    )
    matches = list(attr_method_re.finditer(masked))
    if not matches:
        return ([region_code] if region_code.strip() else []), []

    preamble = region_code[: matches[0].start()].strip()
    preamble_parts = [preamble] if preamble else []
    methods: List[Tuple[str, str]] = []

    for m in matches:
        open_p = m.end() - 1
        close_p = find_matching_paren(region_code, open_p)
        if close_p == -1:
            continue
        tail = masked[close_p + 1 :]
        brace_m = re.match(r"\s*\{", tail)
        if not brace_m:
            continue
        open_b = close_p + 1 + tail.index("{")
        close_b = find_matching_brace(region_code, open_b)
        if close_b == -1:
            continue
        methods.append((m.group("name"), region_code[m.start() : close_b + 1].rstrip()))

    return preamble_parts, methods


def salvage_region_without_failing_tests(
    test_file_code: str,
    region_key: str,
    failing_test_names: List[str],
) -> Optional[str]:
    """
    Removes only the named failing test method(s) from `#region <region_key> Tests`.
    Returns the updated file text if at least one passing test remains, otherwise None.
    """
    region_inner = get_region_block(test_file_code, region_key)
    if not region_inner:
        return None

    preamble, methods = split_csharp_test_methods(region_inner)
    if not methods:
        return None

    fail_tokens = [f.lower() for f in failing_test_names if f]
    kept: List[str] = []
    for m_name, m_block in methods:
        m_low = m_name.lower()
        if any(m_low in ft or ft.endswith(f".{m_low}") or ft == m_low for ft in fail_tokens):
            continue
        kept.append(m_block)

    if not kept or len(kept) == len(methods):
        return None

    new_inner = "\n\n".join(preamble + kept)
    return splice_method_region(test_file_code, region_key, new_inner)
