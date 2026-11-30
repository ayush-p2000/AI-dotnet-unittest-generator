"""
C# Lexical Utilities (C# 12 / C# 14, .NET 8 / .NET 10+)
=========================================================
Shared syntax-aware lexical scanner for C# source code.
Properly handles:
- Line comments (//) and block comments (/* ... */)
- Character literals ('a', '\\'', '\\\\')
- Standard strings ("...") and interpolated strings ($"...") with nested { ... } holes
- Verbatim strings (@"...", $@"...", @$"...") with "" escapes
- Raw string literals (\"\"\"...\"\"\", $\"\"\"...\"\"\", $$\"\"\"...\"\"\" etc.)
"""

from typing import List, Tuple


def _skip_raw_string(text: str, start: int) -> int:
    """
    If text[start:] starts a C# 11+ raw string literal (e.g. \"\"\"...\"\"\", $\"\"\"...\"\"\"),
    returns the index immediately after the closing quotes. Otherwise returns -1.
    """
    length = len(text)
    i = start
    while i < length and text[i] == "$":
        i += 1
    if i + 2 >= length or text[i : i + 3] != '"""':
        return -1

    quote_count = 0
    while i < length and text[i] == '"':
        quote_count += 1
        i += 1

    closing = '"' * quote_count
    close_idx = text.find(closing, i)
    if close_idx == -1:
        return length

    end_idx = close_idx + quote_count
    # Consume any extra trailing quotes if part of closing delimiter? No, C# closing is exact length
    # unless quotes inside content had fewer quotes; text.find finds first exact run,
    # ensure it isn't followed by another quote if content ended with quotes.
    while end_idx < length and text[end_idx] == '"':
        end_idx += 1
    return end_idx


def _scan_code_spans(text: str) -> List[Tuple[int, int]]:
    """
    Returns a list of (start, end) character spans in `text` that represent actual
    C# code (excluding comments, string literals, and char literals).
    For interpolated strings ($"...", $@"...", @$"..."), interpolation expressions
    inside `{...}` ARE included as code spans, while the string literal text is excluded.
    """
    code_spans: List[Tuple[int, int]] = []
    length = len(text)
    i = 0
    span_start = 0

    # Stack entries for interpolated strings: (is_verbatim, brace_depth_inside_hole)
    interp_stack: List[Tuple[bool, int]] = []

    def close_code_span(end_idx: int) -> None:
        nonlocal span_start
        if end_idx > span_start:
            code_spans.append((span_start, end_idx))

    while i < length:
        ch = text[i]
        next_ch = text[i + 1] if i + 1 < length else ""

        # Line comment
        if ch == "/" and next_ch == "/":
            close_code_span(i)
            nl = text.find("\n", i + 2)
            i = nl + 1 if nl != -1 else length
            span_start = i
            continue

        # Block comment
        if ch == "/" and next_ch == "*":
            close_code_span(i)
            end_c = text.find("*/", i + 2)
            i = end_c + 2 if end_c != -1 else length
            span_start = i
            continue

        # Raw string literal: """, $""", $$""", etc.
        if ch == "$" or (ch == '"' and text[i : i + 3] == '"""'):
            raw_end = _skip_raw_string(text, i)
            if raw_end != -1:
                close_code_span(i)
                i = raw_end
                span_start = i
                continue

        # Verbatim or interpolated verbatim string: @"...", $@"...", @$"..."
        is_interp_verbatim = (
            (ch == "$" and next_ch == "@" and i + 2 < length and text[i + 2] == '"')
            or (ch == "@" and next_ch == "$" and i + 2 < length and text[i + 2] == '"')
        )
        if is_interp_verbatim:
            close_code_span(i)
            i = _consume_string_content(text, i + 3, verbatim=True, interpolated=True, interp_stack=interp_stack, code_spans=code_spans)
            span_start = i
            continue

        if ch == "@" and next_ch == '"':
            close_code_span(i)
            i = _consume_string_content(text, i + 2, verbatim=True, interpolated=False, interp_stack=interp_stack, code_spans=code_spans)
            span_start = i
            continue

        # Interpolated string: $"..."
        if ch == "$" and next_ch == '"':
            close_code_span(i)
            i = _consume_string_content(text, i + 2, verbatim=False, interpolated=True, interp_stack=interp_stack, code_spans=code_spans)
            span_start = i
            continue

        # Standard string: "..."
        if ch == '"':
            close_code_span(i)
            i = _consume_string_content(text, i + 1, verbatim=False, interpolated=False, interp_stack=interp_stack, code_spans=code_spans)
            span_start = i
            continue

        # Char literal: '...'
        if ch == "'":
            close_code_span(i)
            i += 1
            while i < length:
                if text[i] == "\\" and i + 1 < length:
                    i += 2
                    continue
                if text[i] == "'":
                    i += 1
                    break
                if text[i] == "\n":
                    break
                i += 1
            span_start = i
            continue

        # Track braces inside an active interpolation hole
        if interp_stack:
            is_verb, hole_depth = interp_stack[-1]
            if ch == "{":
                interp_stack[-1] = (is_verb, hole_depth + 1)
            elif ch == "}":
                if hole_depth == 0:
                    # End of interpolation hole; resume scanning the enclosing string
                    close_code_span(i)
                    interp_stack.pop()
                    i = _consume_string_content(
                        text, i + 1, verbatim=is_verb, interpolated=True,
                        interp_stack=interp_stack, code_spans=code_spans,
                    )
                    span_start = i
                    continue
                else:
                    interp_stack[-1] = (is_verb, hole_depth - 1)

        i += 1

    close_code_span(length)
    return code_spans


def _consume_string_content(
    text: str,
    start: int,
    *,
    verbatim: bool,
    interpolated: bool,
    interp_stack: List[Tuple[bool, int]],
    code_spans: List[Tuple[int, int]],
) -> int:
    """
    Consumes string literal characters starting at `start` until either:
    - The closing quote `"` is consumed (returns index after `"`), or
    - An unescaped `{` begins an interpolation hole (pushes onto `interp_stack`
      and returns the index immediately after `{` so the main loop scans the C# expression).
    """
    length = len(text)
    i = start
    while i < length:
        ch = text[i]
        next_ch = text[i + 1] if i + 1 < length else ""

        if verbatim:
            if ch == '"':
                if next_ch == '"':
                    i += 2
                    continue
                return i + 1
        else:
            if ch == "\\" and i + 1 < length:
                i += 2
                continue
            if ch == '"':
                return i + 1
            if ch == "\n":
                # Unclosed single-line string; bail safely
                return i + 1

        if interpolated:
            if ch == "{":
                if next_ch == "{":
                    i += 2
                    continue
                interp_stack.append((verbatim, 0))
                return i + 1
            if ch == "}" and next_ch == "}":
                i += 2
                continue

        i += 1
    return length


def mask_comments_and_strings(text: str) -> str:
    """
    Returns a copy of `text` with all comments, string literals, and char literals
    replaced by spaces (preserving newlines and exact string length / character offsets).
    Interpolation expressions inside $"...{expr}..." are preserved.
    """
    if not text:
        return ""

    spans = _scan_code_spans(text)
    if not spans:
        return "".join("\n" if c == "\n" else " " for c in text)

    out: List[str] = []
    cursor = 0
    for s, e in spans:
        if s > cursor:
            gap = text[cursor:s]
            out.append("".join("\n" if c == "\n" else " " for c in gap))
        out.append(text[s:e])
        cursor = e
    if cursor < len(text):
        tail = text[cursor:]
        out.append("".join("\n" if c == "\n" else " " for c in tail))
    return "".join(out)


def find_matching_delimiter(text: str, open_index: int, open_ch: str, close_ch: str) -> int:
    """
    Finds the index of the matching `close_ch` for `open_ch` at `open_index`,
    ignoring delimiters inside comments, strings, verbatim strings, raw strings, and chars.
    Returns -1 if no matching delimiter is found.
    """
    if open_index < 0 or open_index >= len(text) or text[open_index] != open_ch:
        return -1

    masked = mask_comments_and_strings(text)
    depth = 0
    for i in range(open_index, len(masked)):
        ch = masked[i]
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i
    return -1


def find_matching_brace(text: str, open_index: int) -> int:
    """Finds matching '}' for '{' at `open_index`, or -1 if unclosed."""
    return find_matching_delimiter(text, open_index, "{", "}")


def find_matching_paren(text: str, open_index: int) -> int:
    """Finds matching ')' for '(' at `open_index`, or -1 if unclosed."""
    return find_matching_delimiter(text, open_index, "(", ")")


def find_statement_end(text: str, start_index: int) -> int:
    """
    Finds the terminating ';' for an expression-bodied member or statement starting at `start_index`,
    skipping comments, strings, and nested `{...}`, `(...)`, `[...]`.
    Returns -1 if not found.
    """
    masked = mask_comments_and_strings(text)
    brace_depth = 0
    paren_depth = 0
    bracket_depth = 0

    for i in range(start_index, len(masked)):
        ch = masked[i]
        if ch == "{":
            brace_depth += 1
        elif ch == "}":
            if brace_depth > 0:
                brace_depth -= 1
        elif ch == "(":
            paren_depth += 1
        elif ch == ")":
            if paren_depth > 0:
                paren_depth -= 1
        elif ch == "[":
            bracket_depth += 1
        elif ch == "]":
            if bracket_depth > 0:
                bracket_depth -= 1
        elif ch == ";" and brace_depth == 0 and paren_depth == 0 and bracket_depth == 0:
            return i
    return -1


def count_braces(text: str) -> Tuple[int, int]:
    """Counts actual code '{' and '}' occurrences (excluding comments, strings, and chars)."""
    masked = mask_comments_and_strings(text)
    return masked.count("{"), masked.count("}")
