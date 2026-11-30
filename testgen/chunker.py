"""
Method Chunking, Prioritization, and Dependency Skeletonization
===============================================================
Extracts C# methods with accurate lexical bounds, ranks methods for test coverage,
and compacts dependency contracts without losing constructors or required properties.
"""

import bisect
import re
from dataclasses import dataclass, field
from typing import List, Optional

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


BRANCH_KEYWORDS_RE = re.compile(
    r"\b(if|else\s+if|switch|case|catch|throw|while|for|foreach)\b",
    re.MULTILINE,
)
LOGICAL_OPS_RE = re.compile(r"(\?\?|\?\.|&&|\|\|)")
TERNARY_RE = re.compile(r"\?[^:;\n]+\:")

METHOD_MODS = r"(?:public|protected|internal|private|static|virtual|override|abstract|async|extern|new|sealed|readonly|partial|unsafe)"
METHOD_HEADER_RE = re.compile(
    rf"(?P<mods>(?:{METHOD_MODS}\s+)+)"
    rf"(?P<return>(?:\([^)]+\)|[\w<>\[\],\.\?\s]+?))\s+"
    rf"(?P<name>\w+)"
    rf"(?P<generics><[^>{{}};()]+>)?\s*\(",
    re.MULTILINE,
)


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
    """
    chunks: List[MethodChunk] = []
    line_offsets = [0]
    for m in re.finditer(r"\n", source_code):
        line_offsets.append(m.end())

    def get_line_num(char_idx: int) -> int:
        return bisect.bisect_right(line_offsets, char_idx)

    masked = mask_comments_and_strings(source_code)
    consumed_until = -1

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

        # Locate '{' or '=>' after optional 'where ...' constraint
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
        else:  # "=>"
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
        ))

    return chunks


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
        # Reset dynamic priority before recalculating for the current iteration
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

    # Keep short files or enum-only files intact
    if len(lines) <= 25 or re.search(r"^\s*(?:public|internal|private|protected)?\s*enum\s+", masked, re.MULTILINE):
        return raw_code.strip()

    usings = [l.strip() for l in lines if l.strip().startswith(("using ", "global using "))]
    ns = [l.strip() for l in lines if l.strip().startswith("namespace ")]

    # 1. DbContext: retain class header and DbSet<T> properties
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

    # 2. General Classes, Interfaces, Records, Structs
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

    # Bodyless record/interface (e.g. `public record OrderDto(int Id, string Name);`)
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
