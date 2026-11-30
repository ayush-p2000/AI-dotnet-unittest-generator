"""
Prompt Context Builder
======================
Locates source files in the scan manifest, resolves transitive C# dependencies
(interfaces, DTOs, enums, DbContexts), and builds a token-budgeted prompt context.
"""

import os
import re
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from testgen.csharp_lexer import mask_comments_and_strings
from testgen.logger import get_logger

SYSTEM_TYPES = {
    "Task", "ValueTask", "ActionResult", "IActionResult", "List", "Dictionary",
    "IEnumerable", "ICollection", "IList", "IReadOnlyList", "IReadOnlyCollection",
    "IReadOnlyDictionary", "Nullable", "String", "Int32", "Int64", "Boolean",
    "Decimal", "Double", "Single", "Byte", "DateTime", "DateTimeOffset",
    "DateOnly", "TimeOnly", "TimeSpan", "Guid", "Uri", "Object",
    "CancellationToken", "HttpContext", "ClaimsPrincipal", "TimeProvider",
    "Fact", "Theory", "InlineData", "Mock", "Assert", "Should", "Action", "Func",
    "Exception", "ArgumentException", "ArgumentNullException", "InvalidOperationException",
}


def extract_type_tokens(signature_or_text: str) -> Set[str]:
    """Extracts potential custom C# type identifiers from parameters, return types, or base types."""
    cleaned = mask_comments_and_strings(signature_or_text)
    tokens = re.findall(r"\b[A-Z][a-zA-Z0-9_]*\b", cleaned)
    return {t for t in tokens if t not in SYSTEM_TYPES}


def _sanitize_namespace_part(part: str) -> str:
    """Converts a folder name segment into a valid C# namespace identifier."""
    sanitized = re.sub(r"[^A-Za-z0-9_]", "_", part)
    if sanitized and sanitized[0].isdigit():
        sanitized = f"_{sanitized}"
    return sanitized or "_"


def _close_open_markdown_fence(text: str) -> str:
    """Ensures a truncated markdown snippet does not leave an unclosed ```csharp fence."""
    if text.count("```") % 2 == 1:
        return text + "\n```"
    return text


class ContextBuilder:
    def __init__(self, manifest: Dict[str, Any]):
        self.manifest = manifest
        self.symbol_table = manifest.get("symbol_table", {})
        self.projects = manifest.get("projects", [])
        self.root = manifest.get("root", "")
        self.logger = get_logger()

    def find_file_and_project(
        self, file_path_or_name: str, project_name: Optional[str] = None
    ) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """
        Finds a file entry and its parent project in the manifest.
        Priority:
        1. Exact resolved path match.
        2. Relative path or filename match scoped to `project_name`.
        3. Filename match across all projects.
        """
        target = Path(file_path_or_name).resolve()
        target_name = target.name.lower()
        norm_input = file_path_or_name.replace("\\", "/").lower()

        for project in self.projects:
            for f in project.get("files", []):
                if Path(f["path"]).resolve() == target:
                    return f, project

        if project_name:
            for project in self.projects:
                if project["project_name"] == project_name:
                    for f in project.get("files", []):
                        rel = (f.get("relative_path") or "").replace("\\", "/").lower()
                        if rel and rel == norm_input:
                            return f, project
                    for f in project.get("files", []):
                        if Path(f["path"]).name.lower() == target_name:
                            return f, project

        for project in self.projects:
            for f in project.get("files", []):
                if Path(f["path"]).name.lower() == target_name:
                    return f, project

        return None, None

    def find_file_info(
        self, file_path_or_name: str, project_name: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        f, _ = self.find_file_and_project(file_path_or_name, project_name=project_name)
        return f

    def _lookup_symbol(
        self,
        type_name: str,
        source_namespace: Optional[str] = None,
        usings: Optional[List[str]] = None,
    ) -> Optional[Tuple[str, Dict[str, Any]]]:
        """
        Resolves `type_name` from `symbol_table`, preferring the same namespace or
        imported `usings` before falling back to the unqualified short name.
        """
        if source_namespace:
            fq = f"{source_namespace}.{type_name}"
            if fq in self.symbol_table:
                return type_name, self.symbol_table[fq]

        for u in usings or []:
            fq = f"{u}.{type_name}"
            if fq in self.symbol_table:
                return type_name, self.symbol_table[fq]

        if type_name in self.symbol_table:
            return type_name, self.symbol_table[type_name]

        return None

    def resolve_dependencies(
        self, file_info: Dict[str, Any], source_code: str = "", max_depth: int = 3, max_types: int = 40
    ) -> Dict[str, Any]:
        """
        Performs bounded BFS over bases, constructors, properties, fields, methods,
        and method-body identifiers to resolve dependent DTOs, interfaces, enums, and DbContexts.
        """
        source_ns = file_info.get("namespace")
        usings = file_info.get("usings", [])
        target_type_names = {t["name"] for t in file_info.get("types", [])}

        seed_tokens: Set[str] = set()
        for t in file_info.get("types", []):
            for base in t.get("bases", []):
                seed_tokens.update(extract_type_tokens(base))
            for ctor in t.get("constructors", []):
                seed_tokens.update(extract_type_tokens(ctor.get("params", "")))
            for m in t.get("methods", []):
                seed_tokens.update(extract_type_tokens(m.get("return_type", "")))
                seed_tokens.update(extract_type_tokens(m.get("params", "")))
            for p in t.get("properties", []):
                seed_tokens.update(extract_type_tokens(p.get("type", "")))
            for fld in t.get("fields", []):
                seed_tokens.update(extract_type_tokens(fld.get("type", "")))

        if source_code:
            masked_code = mask_comments_and_strings(source_code)
            for word in set(re.findall(r"\b[A-Za-z_][A-Za-z0-9_]*\b", masked_code)):
                if word in self.symbol_table:
                    seed_tokens.add(word)

        resolved_symbols: Dict[str, Any] = {}
        queue = deque((tok, 0) for tok in sorted(seed_tokens))
        visited: Set[str] = set(target_type_names)

        while queue and len(resolved_symbols) < max_types:
            t_name, depth = queue.popleft()
            if t_name in visited:
                continue
            visited.add(t_name)

            match = self._lookup_symbol(t_name, source_namespace=source_ns, usings=usings)
            if not match:
                continue

            sym_key, sym = match
            resolved_symbols[sym_key] = sym

            if depth + 1 < max_depth:
                next_tokens: Set[str] = set()
                for base in sym.get("bases", []):
                    next_tokens.update(extract_type_tokens(base))
                for ctor in sym.get("constructors", []):
                    next_tokens.update(extract_type_tokens(ctor.get("params", "")))
                for prop in sym.get("properties", []):
                    next_tokens.update(extract_type_tokens(prop.get("type", "")))
                for fld in sym.get("fields", []):
                    next_tokens.update(extract_type_tokens(fld.get("type", "")))
                for meth in sym.get("methods", []):
                    next_tokens.update(extract_type_tokens(meth.get("params", "")))
                    next_tokens.update(extract_type_tokens(meth.get("return_type", "")))

                for nt in sorted(next_tokens):
                    if nt not in visited:
                        queue.append((nt, depth + 1))

        return resolved_symbols

    def build_prompt_context(
        self, file_path_or_name: str, project_name: Optional[str] = None
    ) -> Dict[str, Any]:
        from testgen.chunker import (
            build_priority_blueprint,
            extract_method_chunks,
            prioritize_methods,
            skeletonize_dependency,
        )

        file_info, project_info = self.find_file_and_project(file_path_or_name, project_name=project_name)
        if not file_info:
            raise FileNotFoundError(f"File '{file_path_or_name}' not found in scan manifest.")

        raw_path = Path(file_info["path"]).resolve()
        try:
            source_code = raw_path.read_text(encoding="utf-8-sig", errors="ignore")
        except Exception as e:
            self.logger.warning(f"Could not read source file from disk '{raw_path}': {e}")
            source_code = f"// Source file {raw_path.name} could not be read directly from disk."

        dependencies = self.resolve_dependencies(file_info, source_code=source_code)

        sub_folder = ""
        if project_info and project_info.get("csproj"):
            proj_dir = Path(project_info["csproj"]).parent.resolve()
            try:
                rel_dir = raw_path.parent.relative_to(proj_dir)
                sub_folder = "" if str(rel_dir) == "." else rel_dir.as_posix()
            except Exception:
                sub_folder = ""

        try:
            root_path = Path(self.root).resolve()
            rel_path = raw_path.relative_to(root_path).as_posix()
        except Exception:
            rel_path = raw_path.name

        resolved_proj_name = project_info["project_name"] if project_info else "Tests"
        if sub_folder:
            sub_ns = ".".join(_sanitize_namespace_part(seg) for seg in sub_folder.split("/") if seg)
            test_namespace = f"{resolved_proj_name}.Tests.{sub_ns}" if sub_ns else f"{resolved_proj_name}.Tests"
        else:
            test_namespace = f"{resolved_proj_name}.Tests"

        formatted_deps: List[str] = []
        for name, info in dependencies.items():
            kind = info.get("kind", "type")
            ns = info.get("namespace") or "global"
            file_p = info.get("file_path")

            dep_block = [f"### {kind.capitalize()}: `{name}` (Namespace: `{ns}`)"]
            added_code = False
            if file_p and Path(file_p).exists():
                try:
                    dep_code = Path(file_p).read_text(encoding="utf-8-sig", errors="ignore")
                    skeleton_code = skeletonize_dependency(dep_code, kind, name)
                    dep_block.append(f"```csharp\n{skeleton_code.strip()}\n```")
                    added_code = True
                except Exception:
                    pass

            if not added_code:
                if info.get("properties"):
                    prop_strs = [f"{p['modifiers']} {p['type']} {p['name']}" for p in info["properties"][:15]]
                    dep_block.append("Properties:\n  - " + "\n  - ".join(prop_strs))
                if info.get("methods"):
                    method_strs = [f"{m['modifiers']} {m['return_type']} {m['name']}({m['params']})" for m in info["methods"]]
                    dep_block.append("Methods:\n  - " + "\n  - ".join(method_strs))

            formatted_deps.append("\n".join(dep_block))

        formatted_context_str = "\n\n".join(formatted_deps) if formatted_deps else "No internal dependencies needed."

        main_type_name = file_info["types"][0]["name"] if file_info.get("types") else None
        method_chunks = extract_method_chunks(source_code, class_name=main_type_name)
        prioritized_chunks = prioritize_methods(method_chunks)
        priority_blueprint = build_priority_blueprint(prioritized_chunks)

        context_limit_str = (
            os.environ.get("CONTEXT_LIMIT")
            or os.environ.get("MAX_CONTEXT_TOKENS")
        )
        if context_limit_str:
            try:
                allowed_chars = int(int(context_limit_str) * 3.5)
                allowed_dep_chars = max(2000, allowed_chars - len(source_code) - 3000)
                if len(formatted_context_str) > allowed_dep_chars:
                    trimmed = _close_open_markdown_fence(formatted_context_str[:allowed_dep_chars])
                    formatted_context_str = trimmed + "\n\n// ... [Dependencies trimmed to fit CONTEXT_LIMIT]"
            except ValueError:
                pass

        max_chars_str = os.environ.get("MAX_CONTEXT_CHARS")
        if max_chars_str:
            try:
                max_chars = int(max_chars_str)
                if max_chars > 0 and len(formatted_context_str) > max_chars:
                    trimmed = _close_open_markdown_fence(formatted_context_str[:max_chars])
                    formatted_context_str = trimmed + "\n\n// ... [Context truncated to MAX_CONTEXT_CHARS limit]"
            except ValueError:
                pass

        return {
            "file_name": file_info["file_name"],
            "full_path": str(raw_path),
            "relative_path": rel_path,
            "sub_folder": sub_folder,
            "namespace": file_info["namespace"],
            "test_namespace": test_namespace,
            "usings": file_info["usings"],
            "types": file_info["types"],
            "source_code": source_code,
            "method_chunks": method_chunks,
            "priority_blueprint": priority_blueprint,
            "resolved_dependencies": dependencies,
            "formatted_dependencies_context": formatted_context_str,
        }
