"""
C# Project & Solution Scanner (Roslyn + Built-in Regex Fallback)
=================================================================
Scans .NET 8 and .NET 10+ projects/solutions and emits a structured manifest
including projects, dependencies, files, declared types, and a symbol table.
"""

import json
import os
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from testgen.csharp_lexer import (
    find_matching_brace,
    find_matching_paren,
    find_statement_end,
    mask_comments_and_strings,
)
from testgen.dotnet import find_dotnet, get_nuget_source_cli_args, is_supported_tfm, select_supported_tfm
from testgen.logger import get_logger

EXCLUDE_DIRS = {
    "bin", "obj", ".venv", ".git", ".github", ".vs", "node_modules", "packages",
    "tests", "test", "samples", "sample", "benchmarks", "benchmark", "demos", "demo", "docs",
}
EXCLUDE_DIRS_LOWER = {d.lower() for d in EXCLUDE_DIRS}
EXCLUDE_FILE_SUFFIXES = (".Designer.cs", ".g.cs", ".g.i.cs", "AssemblyInfo.cs")

TEST_PACKAGE_NAMES = {
    "microsoft.net.test.sdk",
    "xunit",
    "xunit.v3",
    "nunit",
    "mstest.testframework",
    "mstest.testadapter",
    "tunit",
}

NAMESPACE_RE = re.compile(r"(?:^|\s)namespace\s+([\w\.]+)", re.MULTILINE)
USING_RE = re.compile(r"(?:^|\s)(?:global\s+)?using\s+(?:static\s+)?(?:[\w\.]+\s*=\s*)?([\w\.]+)\s*;", re.MULTILINE)

TYPE_MODS = r"(?:public|internal|private|protected|static|sealed|abstract|partial|readonly|ref|file|new|unsafe)"
TYPE_DECL_HEADER_RE = re.compile(
    rf"(?P<mods>(?:{TYPE_MODS}\s+)*)"
    rf"(?P<kind>class|interface|struct|record(?:\s+class|\s+struct)?|enum)\s+"
    rf"(?P<name>\w+)"
    rf"(?P<generics><[^>{{;]+>)?"
    rf"\s*(?P<after>\(|:|\{{|;|where\b)",
    re.MULTILINE,
)

MEMBER_MODS = r"(?:public|protected|internal|private|static|virtual|override|abstract|async|extern|new|sealed|readonly|partial|unsafe|required|volatile|const)"
RETURN_TYPE_EXPR = (
    r"(?:"
    r"\([^)]+\)"
    r"|"
    r"[\w:\.\[\]\?]+(?:<(?:[^<>()]|\([^)]+\)|<[^<>()]*>)+>)?(?:\[\]|\?)*"
    r")"
)

METHOD_HEADER_RE = re.compile(
    rf"(?P<mods>(?:{MEMBER_MODS}\s+)+)"
    rf"(?P<return>{RETURN_TYPE_EXPR})\s+"
    rf"(?P<name>\w+)"
    rf"(?P<generics><[^>{{}};()]+>)?\s*\(",
    re.MULTILINE,
)

INTERFACE_METHOD_HEADER_RE = re.compile(
    rf"^[ \t]*(?P<return>{RETURN_TYPE_EXPR})\s+"
    r"(?P<name>\w+)"
    r"(?P<generics><[^>\{;()]+>)?\s*\(",
    re.MULTILINE,
)

CONSTRUCTOR_HEADER_RE = re.compile(
    r"(?P<mods>(?:public|protected|internal|private|static)\s+)+"
    r"(?P<name>\w+)\s*\(",
    re.MULTILINE,
)

PROPERTY_HEADER_RE = re.compile(
    rf"^[ \t]*(?P<mods>(?:{MEMBER_MODS}\s+)+)"
    rf"(?P<type>(?:\([^)]+\)|[\w<>\[\],\.\?\s]+?))\s+"
    rf"(?P<name>\w+)\s*"
    rf"(?P<opener>\{{|=>|=)",
    re.MULTILINE,
)

FIELD_RE = re.compile(
    rf"^[ \t]*(?P<mods>(?:{MEMBER_MODS}\s+)+)"
    rf"(?P<type>(?:\([^)]+\)|[\w<>\[\],\.\?\s]+?))\s+"
    rf"(?P<name>\w+)\s*"
    rf"(?:=\s*(?P<val>[^;]+))?\s*;",
    re.MULTILINE,
)


def clean_type_name(t: str) -> str:
    """Strip unnecessary whitespace while keeping generics and tuples intact."""
    return re.sub(r"\s+", " ", t).strip()


def _strip_nested_type_spans(body: str) -> str:
    """
    Replaces nested type bodies inside a type body with spaces (preserving newlines/indices)
    so member extraction for an outer type never leaks members of nested types.
    """
    masked = mask_comments_and_strings(body)
    spans_to_blank: List[Tuple[int, int]] = []

    for m in TYPE_DECL_HEADER_RE.finditer(masked):
        start_idx = m.start()
        after = m.group("after")
        cursor = m.end() - len(after)

        if after == "(":
            close_p = find_matching_paren(body, cursor)
            if close_p == -1:
                continue
            cursor = close_p + 1

        # Scan forward to '{' or ';'
        end_idx = -1
        for i in range(cursor, len(masked)):
            if masked[i] == "{":
                close_b = find_matching_brace(body, i)
                if close_b != -1:
                    end_idx = close_b + 1
                break
            elif masked[i] == ";":
                end_idx = i + 1
                break
        if end_idx != -1:
            spans_to_blank.append((start_idx, end_idx))

    if not spans_to_blank:
        return body

    chars = list(body)
    for s, e in spans_to_blank:
        for i in range(s, min(e, len(chars))):
            if chars[i] != "\n":
                chars[i] = " "
    return "".join(chars)


def _blank_method_and_property_bodies(text: str) -> str:
    """
    Replaces brace bodies `{ ... }` at depth > 0 inside a type body with spaces
    so top-level property/field/method regexes don't match local code inside methods.
    """
    masked = mask_comments_and_strings(text)
    chars = list(text)
    depth = 0
    in_inner = False
    for i, ch in enumerate(masked):
        if ch == "{":
            depth += 1
            if depth == 1:
                in_inner = True
        elif ch == "}":
            if depth > 0:
                depth -= 1
            if depth == 0:
                in_inner = False
        elif in_inner and depth >= 1 and chars[i] != "\n":
            chars[i] = " "
    return "".join(chars)


def extract_enum_members(body: str) -> List[Dict[str, Any]]:
    """Extracts enum members even when multiple members share one line or have inline comments."""
    cleaned = mask_comments_and_strings(body)
    members: List[Dict[str, Any]] = []

    # Split on commas outside parentheses/brackets
    parts: List[Tuple[int, int]] = []
    start = 0
    depth = 0
    for i, ch in enumerate(cleaned):
        if ch in "([":
            depth += 1
        elif ch in ")]" and depth > 0:
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append((start, i))
            start = i + 1
    if start < len(cleaned):
        parts.append((start, len(cleaned)))

    for s, e in parts:
        chunk_masked = cleaned[s:e].strip()
        chunk_raw = body[s:e].strip()
        if not chunk_masked:
            continue
        # Strip leading attribute blocks like [Description("...")]
        chunk_masked_no_attr = re.sub(r"^\s*(?:\[[^\]]*\]\s*)+", "", chunk_masked).strip()
        m = re.match(r"^(?P<name>[A-Za-z_]\w*)(?:\s*=\s*(?P<val>.+))?$", chunk_masked_no_attr, re.DOTALL)
        if m:
            name = m.group("name")
            val_raw = None
            if m.group("val") is not None:
                # Retrieve original value text from raw slice
                eq_idx = chunk_raw.find("=")
                if eq_idx != -1:
                    val_raw = chunk_raw[eq_idx + 1 :].strip() or None
            members.append({"name": name, "value": val_raw})
    return members


def extract_properties(body: str) -> List[Dict[str, Any]]:
    top_level = _blank_method_and_property_bodies(_strip_nested_type_spans(body))
    masked = mask_comments_and_strings(top_level)
    props: List[Dict[str, Any]] = []
    seen_names = set()

    for m in PROPERTY_HEADER_RE.finditer(masked):
        mods = clean_type_name(m.group("mods") or "")
        prop_type = clean_type_name(m.group("type"))
        name = m.group("name")
        opener = m.group("opener")

        # Skip keywords mistaken as types/names
        if prop_type in ("return", "throw", "yield", "await", "new", "var") or name in ("if", "for", "while", "switch"):
            continue
        if "(" in name or ")" in name or name in seen_names:
            continue

        opener_idx = m.end() - 1
        has_getter = False
        has_setter = False
        is_expr = False
        init_val: Optional[str] = None

        if opener == "{":
            close_idx = find_matching_brace(body, opener_idx)
            if close_idx == -1:
                continue
            accessors_text = mask_comments_and_strings(body[opener_idx + 1 : close_idx])
            has_getter = bool(re.search(r"\bget\b", accessors_text))
            has_setter = bool(re.search(r"\b(?:set|init)\b", accessors_text))
            # Check trailing '= initializer;'
            after = masked[close_idx + 1 :].lstrip()
            if after.startswith("="):
                semi = find_statement_end(body, close_idx + 1)
                if semi != -1:
                    eq_pos = body.find("=", close_idx + 1)
                    if eq_pos != -1 and eq_pos < semi:
                        init_val = body[eq_pos + 1 : semi].strip() or None
        elif opener == "=":
            # Could be `=>` (Wait: opener matched `=>` or `=`)
            if masked[opener_idx : opener_idx + 2] == "=>":
                is_expr = True
                has_getter = True
                semi = find_statement_end(body, opener_idx + 2)
                if semi != -1:
                    init_val = body[opener_idx + 2 : semi].strip() or None
            else:
                # Field, not a property
                continue

        seen_names.add(name)
        props.append({
            "modifiers": mods,
            "type": prop_type,
            "name": name,
            "has_getter": has_getter,
            "has_setter": has_setter,
            "is_expression_bodied": is_expr,
            "initial_value": init_val,
        })
    return props


def extract_fields_and_constants(body: str) -> List[Dict[str, Any]]:
    top_level = _blank_method_and_property_bodies(_strip_nested_type_spans(body))
    masked = mask_comments_and_strings(top_level)
    fields: List[Dict[str, Any]] = []

    for m in FIELD_RE.finditer(masked):
        mods = clean_type_name(m.group("mods") or "")
        field_type = clean_type_name(m.group("type"))
        name = m.group("name")

        if "event" in mods.split() or "(" in name or "{" in name:
            continue
        if field_type in ("return", "throw", "yield", "await"):
            continue

        val = None
        if m.group("val") is not None:
            raw_slice = top_level[m.start("val") : m.end("val")].strip()
            val = raw_slice or None

        mod_tokens = set(mods.split())
        fields.append({
            "modifiers": mods,
            "type": field_type,
            "name": name,
            "is_const": "const" in mod_tokens,
            "is_static": "static" in mod_tokens,
            "is_readonly": "readonly" in mod_tokens,
            "value": val,
        })
    return fields


def _extract_after_params(raw_text: str, masked_text: str, close_paren_idx: int) -> Optional[Tuple[str, str]]:
    """
    Given the index of ')' closing a parameter list, scans past optional `where ...` constraints
    to find `{`, `=>`, or `;`. Returns (opener, remainder_masked) or None if not a method signature.
    """
    tail_masked = masked_text[close_paren_idx + 1 :]
    m = re.match(r"^\s*(?:where\b[\s\S]*?)?(?P<opener>\{|=>|;)", tail_masked)
    if not m:
        return None
    return m.group("opener"), tail_masked[: m.end()]


def extract_methods_from_body(kind: str, type_name: str, body: str) -> List[Dict[str, Any]]:
    if "enum" in kind:
        return []

    clean_body = _blank_method_and_property_bodies(_strip_nested_type_spans(body))
    masked = mask_comments_and_strings(clean_body)
    methods: List[Dict[str, Any]] = []
    seen = set()

    if kind == "interface":
        for m in INTERFACE_METHOD_HEADER_RE.finditer(masked):
            name = m.group("name")
            ret = clean_type_name(m.group("return"))
            if ret in ("new", "return", "throw") or name in ("if", "for", "while", "switch", "using", "lock"):
                continue
            open_p = m.end() - 1
            close_p = find_matching_paren(clean_body, open_p)
            if close_p == -1:
                continue
            after = _extract_after_params(clean_body, masked, close_p)
            if not after or after[0] not in (";", "{", "=>"):
                continue
            params = clean_type_name(clean_body[open_p + 1 : close_p])
            sig_key = (name, params)
            if sig_key in seen:
                continue
            seen.add(sig_key)
            methods.append({
                "modifiers": "public",
                "return_type": ret,
                "name": name,
                "generics": m.group("generics") or None,
                "params": params,
            })
    else:
        for m in METHOD_HEADER_RE.finditer(masked):
            name = m.group("name")
            if name == type_name:
                continue
            ret = clean_type_name(m.group("return"))
            if ret in ("new", "return", "throw", "await", "yield") or name in ("if", "for", "while", "switch", "catch", "using", "lock"):
                continue
            open_p = m.end() - 1
            close_p = find_matching_paren(clean_body, open_p)
            if close_p == -1:
                continue
            after = _extract_after_params(clean_body, masked, close_p)
            if not after or after[0] not in ("{", "=>"):
                continue
            params = clean_type_name(clean_body[open_p + 1 : close_p])
            sig_key = (name, params)
            if sig_key in seen:
                continue
            seen.add(sig_key)
            methods.append({
                "modifiers": clean_type_name(m.group("mods") or ""),
                "return_type": ret,
                "name": name,
                "generics": m.group("generics") or None,
                "params": params,
            })

    return methods


def extract_constructors_from_body(type_name: str, primary_ctor_params: str, body: str) -> List[Dict[str, Any]]:
    ctors: List[Dict[str, Any]] = []
    if primary_ctor_params:
        ctors.append({
            "modifiers": "public",
            "params": clean_type_name(primary_ctor_params),
            "style": "primary",
        })

    clean_body = _blank_method_and_property_bodies(_strip_nested_type_spans(body))
    masked = mask_comments_and_strings(clean_body)

    for m in CONSTRUCTOR_HEADER_RE.finditer(masked):
        if m.group("name") != type_name:
            continue
        open_p = m.end() - 1
        close_p = find_matching_paren(clean_body, open_p)
        if close_p == -1:
            continue
        tail = masked[close_p + 1 :]
        if re.match(r"^\s*(?::\s*(?:this|base)\s*\([\s\S]*?\)\s*)?(?:\{|=>)", tail):
            ctors.append({
                "modifiers": clean_type_name(m.group("mods") or ""),
                "params": clean_type_name(clean_body[open_p + 1 : close_p]),
                "style": "traditional",
            })
    return ctors


def extract_types_with_bodies(text: str) -> List[Dict[str, Any]]:
    masked = mask_comments_and_strings(text)
    results: List[Dict[str, Any]] = []

    for m in TYPE_DECL_HEADER_RE.finditer(masked):
        mods = clean_type_name(m.group("mods") or "")
        kind = clean_type_name(m.group("kind"))
        name = m.group("name")
        generics = m.group("generics") or None
        after = m.group("after")
        cursor = m.end() - len(after)

        primary_ctor_params = ""
        if after == "(":
            close_p = find_matching_paren(text, cursor)
            if close_p == -1:
                continue
            primary_ctor_params = text[cursor + 1 : close_p].strip()
            cursor = close_p + 1

        # Scan from cursor until '{' or ';'
        body_open_idx = -1
        semi_idx = -1
        for i in range(cursor, len(masked)):
            if masked[i] == "{":
                body_open_idx = i
                break
            elif masked[i] == ";":
                semi_idx = i
                break

        bases: List[str] = []
        header_end = body_open_idx if body_open_idx != -1 else semi_idx
        if header_end == -1:
            continue

        header_between = text[cursor:header_end].strip()
        if header_between.startswith(":"):
            bases_raw = header_between[1:].strip()
            bases_cleaned = re.sub(r"\s+where\s+.*", "", bases_raw, flags=re.DOTALL)
            bases = [clean_type_name(b) for b in _split_top_level_commas(bases_cleaned) if b.strip()]

        if semi_idx != -1 and body_open_idx == -1:
            body = ""
        else:
            close_b = find_matching_brace(text, body_open_idx)
            if close_b == -1:
                continue
            body = text[body_open_idx + 1 : close_b]

        results.append({
            "modifiers": mods,
            "kind": kind,
            "name": name,
            "generics": generics,
            "bases": bases,
            "primary_ctor_params": primary_ctor_params,
            "body": body,
        })

    return results


def _split_top_level_commas(text: str) -> List[str]:
    """Splits comma-separated base/generic lists without splitting inside `<...>` or `(...)`."""
    parts: List[str] = []
    start = 0
    angle = 0
    paren = 0
    for i, ch in enumerate(text):
        if ch == "<":
            angle += 1
        elif ch == ">" and angle > 0:
            angle -= 1
        elif ch == "(":
            paren += 1
        elif ch == ")" and paren > 0:
            paren -= 1
        elif ch == "," and angle == 0 and paren == 0:
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return parts


def extract_file_info(path: Path, project_dir: Optional[Path] = None) -> Dict[str, Any]:
    text = path.read_text(encoding="utf-8-sig", errors="ignore")
    masked = mask_comments_and_strings(text)

    namespace_match = NAMESPACE_RE.search(masked)
    usings = list(dict.fromkeys(USING_RE.findall(masked)))

    types = []
    for t in extract_types_with_bodies(text):
        kind = t["kind"]
        type_name = t["name"]
        body = t["body"]

        type_info = {
            "modifiers": t["modifiers"],
            "kind": kind,
            "name": type_name,
            "generics": t["generics"],
            "bases": t["bases"],
            "constructors": extract_constructors_from_body(
                type_name, t["primary_ctor_params"], body
            ),
            "properties": extract_properties(body) if "enum" not in kind else [],
            "fields": extract_fields_and_constants(body) if "enum" not in kind else [],
            "methods": extract_methods_from_body(kind, type_name, body),
            "enum_members": extract_enum_members(body) if "enum" in kind else [],
        }
        types.append(type_info)

    rel_path = path.name
    if project_dir is not None:
        try:
            rel_path = path.resolve().relative_to(project_dir.resolve()).as_posix()
        except Exception:
            rel_path = path.name

    return {
        "file_name": path.name,
        "relative_path": rel_path,
        "path": str(path),
        "namespace": namespace_match.group(1) if namespace_match else None,
        "usings": usings,
        "types": types,
    }


def _strip_xml_ns(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def parse_csproj_metadata(csproj_path: Path) -> Dict[str, Any]:
    """Parse .csproj file to extract target framework, package references, and project references."""
    packages: List[Dict[str, str]] = []
    project_references: List[str] = []
    target_framework = "net8.0"

    try:
        tree = ET.parse(csproj_path)
        root = tree.getroot()

        tf_val: Optional[str] = None
        tfs_val: Optional[str] = None

        for elem in root.iter():
            local = _strip_xml_ns(elem.tag)
            if local == "TargetFramework" and elem.text and elem.text.strip():
                tf_val = elem.text.strip()
            elif local == "TargetFrameworks" and elem.text and elem.text.strip():
                tfs_val = elem.text.strip()
            elif local == "PackageReference":
                inc = elem.get("Include") or elem.get("Update")
                ver = elem.get("Version") or ""
                if not ver:
                    for child in elem:
                        if _strip_xml_ns(child.tag) == "Version" and child.text:
                            ver = child.text.strip()
                            break
                if inc:
                    packages.append({"name": inc.strip(), "version": ver.strip()})
            elif local == "ProjectReference":
                inc = elem.get("Include")
                if inc:
                    project_references.append(inc.strip())

        raw_tf = tf_val or tfs_val
        if raw_tf:
            # If concrete TFMs are listed, pick best supported .NET 8 / .NET 10+ TFM if available,
            # otherwise preserve raw value for downstream validation.
            if "$" not in raw_tf:
                candidates = [t.strip() for t in raw_tf.split(";") if t.strip()]
                chosen = select_supported_tfm(candidates)
                target_framework = chosen if chosen else raw_tf
            else:
                target_framework = raw_tf

    except Exception:
        text = csproj_path.read_text(encoding="utf-8-sig", errors="ignore")
        tf_match = re.search(r"<TargetFrameworks?>\s*([^<\s]+)\s*</TargetFrameworks?>", text, re.IGNORECASE)
        if tf_match:
            target_framework = tf_match.group(1).strip()

    return {
        "target_framework": target_framework,
        "packages": packages,
        "project_references": project_references,
    }


def is_test_project(csproj_path: Path) -> bool:
    name_lower = csproj_path.stem.lower()
    if name_lower.endswith((".tests", ".test", ".unittests", ".unittest", ".integrationtests")):
        return True

    try:
        tree = ET.parse(csproj_path)
        root = tree.getroot()
        sdk = (root.get("Sdk") or "").lower()
        if sdk in (
            "microsoft.net.sdk.web",
            "microsoft.net.sdk.worker",
            "microsoft.net.sdk.blazorwebassembly",
        ):
            return False

        for elem in root.iter():
            local = _strip_xml_ns(elem.tag).lower()
            if local == "istestproject" and elem.text and elem.text.strip().lower() == "true":
                return True
            if local == "packagereference":
                inc = (elem.get("Include") or elem.get("Update") or "").strip().lower()
                if inc in TEST_PACKAGE_NAMES:
                    return True
    except Exception:
        text = csproj_path.read_text(encoding="utf-8-sig", errors="ignore").lower()
        if 'sdk="microsoft.net.sdk.web"' in text or 'sdk="microsoft.net.sdk.worker"' in text:
            return False
        if "<istestproject>true</istestproject>" in text or "microsoft.net.test.sdk" in text:
            return True

    return False


def find_csproj_files(root: Path) -> List[Path]:
    """Finds all .csproj files under root, pruning excluded directories during traversal."""
    if root.is_file():
        if root.suffix.lower() == ".csproj":
            return [root]
        root = root.parent

    if not root.is_dir():
        return []

    results: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d.lower() not in EXCLUDE_DIRS_LOWER)
        for fname in sorted(filenames):
            if fname.lower().endswith(".csproj"):
                results.append(Path(dirpath) / fname)
    return results


def find_cs_files_for_project(csproj_path: Path) -> List[Path]:
    """Finds all non-generated .cs files in a project directory, pruning excluded dirs."""
    project_dir = csproj_path.parent
    if not project_dir.is_dir():
        return []

    files: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(project_dir):
        dirnames[:] = sorted(d for d in dirnames if d.lower() not in EXCLUDE_DIRS_LOWER)
        for fname in sorted(filenames):
            if fname.lower().endswith(".cs") and not fname.endswith(EXCLUDE_FILE_SUFFIXES):
                files.append(Path(dirpath) / fname)
    return files


def _merge_symbol_entry(existing: Dict[str, Any], incoming: Dict[str, Any]) -> Dict[str, Any]:
    """Merges partial type members without duplicating identical entries."""
    for key in ("bases", "constructors", "properties", "fields", "methods", "enum_members"):
        existing_items = existing.get(key, [])
        for item in incoming.get(key, []):
            if item not in existing_items:
                existing_items.append(item)
        existing[key] = existing_items
    return existing


def build_symbol_table(projects: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Builds a global symbol lookup table across all scanned projects.
    Populates both short names (`TypeName`) and namespace-qualified names
    (`Namespace.TypeName`) and merges partial class definitions cleanly.
    """
    symbols: Dict[str, Any] = {}
    for proj in projects:
        proj_name = proj.get("project_name", "Unknown")
        for f in proj.get("files", []):
            file_path = f.get("path", "")
            namespace = f.get("namespace")
            for t in f.get("types", []):
                t_name = t.get("name", "Unknown")
                entry = {
                    "kind": t.get("kind", "class"),
                    "namespace": namespace,
                    "project": proj_name,
                    "file_path": file_path,
                    "bases": list(t.get("bases", [])),
                    "constructors": list(t.get("constructors", [])),
                    "properties": [
                        {
                            "name": p.get("name", ""),
                            "type": p.get("type", ""),
                            "modifiers": p.get("modifiers", ""),
                            "has_getter": p.get("has_getter", True),
                            "has_setter": p.get("has_setter", True),
                            "is_required": "required" in (p.get("modifiers") or "").split(),
                        }
                        for p in t.get("properties", [])
                    ],
                    "fields": [
                        {
                            "name": fld.get("name", ""),
                            "type": fld.get("type", ""),
                            "modifiers": fld.get("modifiers", ""),
                            "value": fld.get("value"),
                        }
                        for fld in t.get("fields", [])
                    ],
                    "methods": [
                        {
                            "name": m.get("name", ""),
                            "return_type": m.get("return_type", ""),
                            "generics": m.get("generics"),
                            "params": m.get("params", ""),
                            "modifiers": m.get("modifiers", ""),
                        }
                        for m in t.get("methods", [])
                    ],
                    "enum_members": list(t.get("enum_members", [])),
                }

                qualified_name = f"{namespace}.{t_name}" if namespace else t_name
                if qualified_name in symbols:
                    _merge_symbol_entry(symbols[qualified_name], entry)
                else:
                    symbols[qualified_name] = entry

                # Also keep short-name lookup (merging only if same namespace/project)
                if t_name not in symbols:
                    symbols[t_name] = {k: (list(v) if isinstance(v, list) else v) for k, v in entry.items()}
                elif symbols[t_name].get("namespace") == namespace and symbols[t_name].get("project") == proj_name:
                    _merge_symbol_entry(symbols[t_name], entry)

    return symbols


def build_symbol_index(symbol_table: Dict[str, Any]) -> Dict[str, List[str]]:
    """
    Maps each short type name (e.g. `OrderDto`) to all matching qualified keys
    in `symbol_table` (`["ProjA.Models.OrderDto", "ProjB.Contracts.OrderDto"]`).
    """
    index: Dict[str, List[str]] = {}
    for key in symbol_table:
        short = key.rsplit(".", 1)[-1]
        bucket = index.setdefault(short, [])
        if key not in bucket:
            bucket.append(key)
    return index


def build_project_dependency_graph(projects: List[Dict[str, Any]]) -> Dict[str, List[str]]:
    """
    Resolves `<ProjectReference>` entries to target `project_name`s (and transitive closure)
    so cross-project dependencies can be traced accurately across multi-project solutions.
    """
    by_csproj_path: Dict[str, str] = {}
    by_stem: Dict[str, str] = {}
    direct_edges: Dict[str, List[str]] = {}

    for p in projects:
        p_name = p.get("project_name", "Unknown")
        csproj_raw = p.get("csproj") or ""
        if csproj_raw:
            try:
                by_csproj_path[str(Path(csproj_raw).resolve()).lower()] = p_name
                by_stem[Path(csproj_raw).stem.lower()] = p_name
            except Exception:
                pass
        by_stem[p_name.lower()] = p_name

    for p in projects:
        p_name = p.get("project_name", "Unknown")
        csproj_raw = p.get("csproj") or ""
        proj_dir = Path(csproj_raw).parent if csproj_raw else None
        refs: List[str] = []
        for raw_ref in p.get("project_references", []):
            resolved_name: Optional[str] = None
            if proj_dir is not None:
                try:
                    ref_full = str((proj_dir / raw_ref).resolve()).lower()
                    resolved_name = by_csproj_path.get(ref_full)
                except Exception:
                    resolved_name = None
            if not resolved_name:
                ref_stem = Path(raw_ref.replace("\\", "/")).stem.lower()
                resolved_name = by_stem.get(ref_stem)
            if resolved_name and resolved_name != p_name and resolved_name not in refs:
                refs.append(resolved_name)
        direct_edges[p_name] = refs

    # Expand transitive closure (BFS per project)
    closure: Dict[str, List[str]] = {}
    for p_name in direct_edges:
        visited: List[str] = []
        queue = list(direct_edges.get(p_name, []))
        while queue:
            nxt = queue.pop(0)
            if nxt == p_name or nxt in visited:
                continue
            visited.append(nxt)
            for child in direct_edges.get(nxt, []):
                if child != p_name and child not in visited:
                    queue.append(child)
        closure[p_name] = visited
    return closure


def _annotate_project_compatibility(proj: Dict[str, Any]) -> None:
    """Adds normalized TFM compatibility status (.NET 8 and .NET 10+ only)."""
    raw_tf = proj.get("target_framework", "net8.0")
    candidates = [t.strip() for t in raw_tf.split(";") if t.strip()]
    selected = select_supported_tfm(candidates)
    proj["dotnet_supported"] = bool(selected) or ("$" in raw_tf)
    if selected:
        proj["resolved_target_framework"] = selected


def scan_project_regex(root: str) -> Dict[str, Any]:
    """Scan a C# solution or project directory using regex-based AST parsing."""
    logger = get_logger()
    raw_path = Path(root).resolve()
    manifest_root = raw_path.parent if raw_path.is_file() else raw_path
    csproj_files = find_csproj_files(raw_path)

    manifest: Dict[str, Any] = {
        "root": str(manifest_root),
        "scanner_engine": "regex",
        "projects": [],
        "symbol_table": {},
        "symbol_index": {},
        "project_dependencies": {},
    }

    for csproj in csproj_files:
        if is_test_project(csproj):
            logger.info(f"Skipping test project during scan: {csproj.name}")
            continue

        meta = parse_csproj_metadata(csproj)
        cs_files = find_cs_files_for_project(csproj)

        global_usings: List[str] = []
        parsed_files = [extract_file_info(p, project_dir=csproj.parent) for p in cs_files]
        for pf in parsed_files:
            if pf["file_name"].lower() == "globalusings.cs":
                for u in pf.get("usings", []):
                    if u not in global_usings:
                        global_usings.append(u)

        proj_entry: Dict[str, Any] = {
            "csproj": str(csproj),
            "project_name": csproj.stem,
            "target_framework": meta["target_framework"],
            "packages": meta["packages"],
            "project_references": meta["project_references"],
            "global_usings": global_usings,
            "files": parsed_files,
        }
        _annotate_project_compatibility(proj_entry)
        if not proj_entry["dotnet_supported"]:
            logger.warning(
                f"Project {csproj.name} targets '{meta['target_framework']}', which is outside the supported .NET 8 and .NET 10+ range."
            )
        manifest["projects"].append(proj_entry)

    manifest["symbol_table"] = build_symbol_table(manifest["projects"])
    manifest["symbol_index"] = build_symbol_index(manifest["symbol_table"])
    manifest["project_dependencies"] = build_project_dependency_graph(manifest["projects"])
    return manifest


def _find_roslyn_dll(roslyn_dir: Path) -> Optional[Path]:
    """Finds the compiled RoslynScanner.dll across supported Release target folders."""
    release_dir = roslyn_dir / "bin" / "Release"
    preferred = [
        release_dir / "net10.0" / "RoslynScanner.dll",
        release_dir / "net11.0" / "RoslynScanner.dll",
        release_dir / "net8.0" / "RoslynScanner.dll",
    ]
    for cand in preferred:
        if cand.exists():
            return cand
    if release_dir.is_dir():
        found = sorted(release_dir.glob("*/RoslynScanner.dll"), key=lambda p: p.stat().st_mtime, reverse=True)
        if found:
            return found[0]
    return None


def get_roslyn_status() -> Dict[str, Any]:
    """Check whether the Roslyn scanner helper is installed, compiled, and ready."""
    dotnet_bin = find_dotnet()
    roslyn_dir = Path(__file__).resolve().parent.parent / "tools" / "RoslynScanner"
    csproj_path = roslyn_dir / "RoslynScanner.csproj"
    dll_path = _find_roslyn_dll(roslyn_dir)

    setup_cmd = "dotnet build tools/RoslynScanner/RoslynScanner.csproj -c Release"

    has_dotnet = bool(dotnet_bin)
    has_csproj = csproj_path.exists()
    is_compiled = bool(dll_path and dll_path.exists())
    is_available = has_dotnet and (is_compiled or has_csproj)

    if not has_dotnet:
        msg = ".NET SDK ('dotnet') not found in PATH or standard directories."
    elif is_compiled:
        msg = "Roslyn scanner binary is built and ready."
    elif has_csproj:
        msg = "RoslynScanner source project is present and can be built."
    else:
        msg = f"RoslynScanner project file missing at: {csproj_path}"

    return {
        "available": is_available,
        "compiled": is_compiled,
        "has_csproj": has_csproj,
        "dotnet_installed": has_dotnet,
        "dotnet_path": dotnet_bin,
        "setup_command": setup_cmd,
        "message": msg,
    }


def scan_project_roslyn(root: str) -> Dict[str, Any]:
    """Scan a C# solution or project directory using the Roslyn (.NET CodeAnalysis) helper."""
    logger = get_logger()
    root_path = Path(root).resolve()

    dotnet_bin = find_dotnet()
    if not dotnet_bin:
        raise FileNotFoundError(
            ".NET SDK ('dotnet') is not installed or not in PATH.\n"
            "Please install .NET 8 or .NET 10+ SDK to use the Roslyn scanner, or use the built-in regex scanner."
        )

    roslyn_dir = Path(__file__).resolve().parent.parent / "tools" / "RoslynScanner"
    dll_path = _find_roslyn_dll(roslyn_dir)
    csproj_path = roslyn_dir / "RoslynScanner.csproj"

    if not csproj_path.exists():
        raise FileNotFoundError(f"RoslynScanner project not found at: {csproj_path}")

    if not dll_path or not dll_path.exists():
        logger.info(f"Roslyn binary not found. Building: dotnet build {csproj_path} -c Release")
        build_cmd = [dotnet_bin, "build", str(csproj_path), "-c", "Release"] + get_nuget_source_cli_args()
        build_res = subprocess.run(
            build_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
        if build_res.returncode != 0:
            err = build_res.stderr or build_res.stdout
            logger.error(f"Failed to build RoslynScanner helper:\n{err}")
            raise RuntimeError(
                "RoslynScanner build failed. Try running in terminal:\n"
                f"  dotnet build tools/RoslynScanner/RoslynScanner.csproj -c Release\n\nError: {err}"
            )
        dll_path = _find_roslyn_dll(roslyn_dir)
        if not dll_path:
            raise RuntimeError("RoslynScanner build succeeded, but RoslynScanner.dll was not found under bin/Release.")

    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tmp:
        tmp_output = Path(tmp.name)

    try:
        cmd = [dotnet_bin, "exec", "--roll-forward", "Major", str(dll_path), str(root_path), "--output", str(tmp_output)]
        logger.info(f"Executing Roslyn scanner: {' '.join(cmd)}")
        run_res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )

        if run_res.returncode != 0:
            logger.warning(f"dotnet exec returned {run_res.returncode}, attempting dotnet run fallback...")
            cmd_fallback = [
                dotnet_bin, "run", "--project", str(csproj_path), "-c", "Release",
                "--", str(root_path), "--output", str(tmp_output),
            ]
            run_res = subprocess.run(
                cmd_fallback,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
            )
            if run_res.returncode != 0:
                err = run_res.stderr or run_res.stdout
                logger.error(f"Roslyn scanner execution failed:\n{err}")
                raise RuntimeError(
                    "RoslynScanner execution failed. Try running in terminal:\n"
                    f"  dotnet run --project tools/RoslynScanner/RoslynScanner.csproj -c Release -- \"{root_path}\"\n\nError: {err}"
                )

        with open(tmp_output, "r", encoding="utf-8") as f:
            manifest = json.load(f)

        manifest_root = root_path.parent if root_path.is_file() else root_path
        manifest["root"] = str(manifest_root)
        manifest["scanner_engine"] = "roslyn"

        for proj in manifest.get("projects", []):
            if is_test_project(Path(proj["csproj"])):
                continue
            if "global_usings" not in proj:
                g_usings: List[str] = []
                for pf in proj.get("files", []):
                    if (pf.get("file_name") or "").lower() == "globalusings.cs":
                        for u in pf.get("usings", []):
                            if u not in g_usings:
                                g_usings.append(u)
                proj["global_usings"] = g_usings
            _annotate_project_compatibility(proj)

        manifest["projects"] = [
            p for p in manifest.get("projects", [])
            if not is_test_project(Path(p["csproj"]))
        ]
        manifest["symbol_table"] = build_symbol_table(manifest.get("projects", []))
        manifest["symbol_index"] = build_symbol_index(manifest["symbol_table"])
        manifest["project_dependencies"] = build_project_dependency_graph(manifest.get("projects", []))
        return manifest
    finally:
        if tmp_output.exists():
            try:
                tmp_output.unlink()
            except Exception:
                pass


def scan_project(root: str, engine: str = "auto", fallback_to_regex: bool = True) -> Dict[str, Any]:
    """
    Scan a .NET 8 or .NET 10+ project or solution directory.
    """
    logger = get_logger()
    engine_normalized = (engine or "auto").strip().lower()

    if engine_normalized == "regex":
        logger.info(f"Using built-in Regex scanner engine: {root}")
        return scan_project_regex(root)

    status = get_roslyn_status()

    if engine_normalized == "auto":
        if status["available"]:
            logger.info(f"Roslyn scanner detected and available ({status['message']}). Using Roslyn engine: {root}")
            try:
                return scan_project_roslyn(root)
            except Exception as ex:
                logger.warning(f"Roslyn scan encountered an issue: {ex}")
                logger.info(f"To compile or run Roslyn scanner manually in terminal, execute:\n  {status['setup_command']}")
                if fallback_to_regex:
                    logger.info("Falling back to built-in Regex scanner...")
                    return scan_project_regex(root)
                raise
        else:
            logger.info(f"Roslyn scanner is not ready ({status['message']}).")
            logger.info(f"To enable Roslyn scanner, run in terminal:\n  {status['setup_command']}")
            logger.info("Proceeding with built-in Regex scanner...")
            return scan_project_regex(root)

    elif engine_normalized == "roslyn":
        logger.info(f"Initiating project scan using Roslyn (.NET CodeAnalysis) engine: {root}")
        try:
            return scan_project_roslyn(root)
        except Exception as ex:
            logger.warning(f"Roslyn scanner error: {ex}")
            logger.info(f"To build or test the Roslyn scanner in terminal, run:\n  {status['setup_command']}")
            if fallback_to_regex:
                logger.info("Falling back to built-in Regex scanner...")
                return scan_project_regex(root)
            raise
    else:
        logger.warning(f"Unknown scanner engine '{engine}', defaulting to Regex.")
        return scan_project_regex(root)
