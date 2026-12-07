"""
Prompt Context Builder (Multi-Project & Per-Method Dependency Slicing)
====================================================================
Locates source files in the scan manifest, resolves transitive C# dependencies
across referenced projects (interfaces, DTOs, models, enums, DbContexts), builds
deterministic class-structure metadata, and produces focused per-method context
slices sized for bounded LLM context windows.
"""

import os
import re
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from testgen.csharp_lexer import mask_comments_and_strings
from testgen.logger import get_logger
from testgen.model_client import parse_int_env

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


def format_class_structure_summary(file_info: Dict[str, Any]) -> str:
    """
    Produces a compact, deterministic structural summary of all classes/types,
    constructors, injected dependencies, and required/public properties in a file.
    """
    types = file_info.get("types", [])
    if not types:
        return "No types extracted."

    lines: List[str] = []
    for t in types:
        mods = f"{t.get('modifiers', '')} ".strip()
        kind = t.get("kind", "class")
        name = t.get("name", "Unknown")
        gens = t.get("generics") or ""
        bases = f" : {', '.join(t.get('bases', []))}" if t.get("bases") else ""
        header = f"{mods} {kind} {name}{gens}{bases}".strip()
        lines.append(f"- Type: `{header}`")

        ctors = t.get("constructors") or []
        if ctors:
            for c in ctors[:6]:
                c_mods = c.get("modifiers") or "public"
                c_style = c.get("style", "")
                style_tag = " [primary ctor]" if c_style == "primary" else ""
                lines.append(f"  - Ctor{style_tag}: `{c_mods} {name}({c.get('params', '')})`")
        else:
            lines.append(f"  - Ctor: default parameterless `new {name}()` (or verify static factory)")

        props = t.get("properties") or []
        req_props = [p for p in props if "required" in (p.get("modifiers") or "").split()]
        pub_props = [p for p in props if "public" in (p.get("modifiers") or "").split() and p not in req_props]
        if req_props:
            req_str = ", ".join(f"`{p['type']} {p['name']}`" for p in req_props[:15])
            lines.append(f"  - Required Properties (MUST initialize): {req_str}")
        if pub_props:
            pub_str = ", ".join(f"`{p['type']} {p['name']}`" for p in pub_props[:15])
            lines.append(f"  - Public Properties: {pub_str}")

        fields = t.get("fields") or []
        if fields:
            fld_str = ", ".join(f"`{f['type']} {f['name']}`" for f in fields[:12])
            lines.append(f"  - Fields: {fld_str}")

        methods = t.get("methods") or []
        if methods:
            m_str = ", ".join(f"`{m.get('modifiers', '')} {m.get('return_type', '')} {m.get('name', '')}({m.get('params', '')})`".strip() for m in methods[:25])
            lines.append(f"  - Methods ({len(methods)}): {m_str}")

    return "\n".join(lines)


class ContextBuilder:
    def __init__(self, manifest: Dict[str, Any]):
        from testgen.scanner import build_project_dependency_graph, build_symbol_index

        self.manifest = manifest
        self.symbol_table: Dict[str, Any] = manifest.get("symbol_table", {})
        self.symbol_index: Dict[str, List[str]] = manifest.get("symbol_index") or build_symbol_index(self.symbol_table)
        self.projects: List[Dict[str, Any]] = manifest.get("projects", [])
        self.project_deps: Dict[str, List[str]] = (
            manifest.get("project_dependencies") or build_project_dependency_graph(self.projects)
        )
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

    def get_reachable_projects(self, project_name: Optional[str]) -> Set[str]:
        if not project_name:
            return set()
        return {project_name} | set(self.project_deps.get(project_name, []))

    def _score_candidate(
        self,
        key: str,
        entry: Dict[str, Any],
        source_namespace: Optional[str],
        usings: List[str],
        source_project: Optional[str],
        reachable_projects: Set[str],
    ) -> int:
        """
        Score a candidate symbol match for `type_name`. Higher = better match.

        Priority order:
          1. Same project as the source file (most likely correct for internal types)
          2. Same namespace as source file
          3. Namespace present in source file's `using` directives
          4. Reachable via transitive `<ProjectReference>`
          5. Qualified name (contains a dot)
          6. Short-name only match (least preferred — may be ambiguous)
        """
        score = 0
        ns = entry.get("namespace") or ""
        proj = entry.get("project") or ""

        # Same project wins outright for user-defined types
        if source_project and proj == source_project:
            score += 1000
        # Reachable referenced projects (cross-project deps)
        elif proj and proj in reachable_projects:
            score += 700
        # Same namespace as source
        if source_namespace and ns == source_namespace:
            score += 500
        # Namespace imported via `using`
        elif ns and ns in usings:
            score += 300
        # Fully qualified key (Namespace.Type) preferred over short name
        if "." in key:
            score += 50
        # Prefer entries that have actual member detail (not just a stub)
        if entry.get("methods") or entry.get("properties") or entry.get("constructors"):
            score += 10
        return score

    def _lookup_symbol(
        self,
        type_name: str,
        source_namespace: Optional[str] = None,
        usings: Optional[List[str]] = None,
        source_project: Optional[str] = None,
        reachable_projects: Optional[Set[str]] = None,
    ) -> Optional[Tuple[str, Dict[str, Any]]]:
        """
        Resolves `type_name` from `symbol_table` + `symbol_index`, preferring:

          1. Same project as source file
          2. Same namespace / imported `using`
          3. Transitively referenced `<ProjectReference>` projects
          4. Any matching symbol across the entire solution

        Also tries common namespace prefixes (source_namespace + sub-namespaces)
        so that `OrderDto` in `MyApp.Models` is found even when the using directive
        is `using MyApp;` but the symbol lives under `MyApp.Models.OrderDto`.
        """
        effective_usings = list(usings or [])
        reachable = reachable_projects or self.get_reachable_projects(source_project)

        # Build candidate qualified keys to try
        candidate_keys: List[str] = []

        # 1. Same-namespace qualified: Namespace.TypeName
        if source_namespace:
            candidate_keys.append(f"{source_namespace}.{type_name}")

        # 2. Using-qualified: UsingNamespace.TypeName
        for u in effective_usings:
            candidate_keys.append(f"{u}.{type_name}")

        # 3. Namespace-prefix expansion: for nested namespaces like
        #    source_namespace = "Company.App", also try "Company.App.Services.TypeName"
        if source_namespace:
            parts = source_namespace.split(".")
            for i in range(len(parts)):
                prefix = ".".join(parts[: i + 1])
                candidate_keys.append(f"{prefix}.{type_name}")

        # 4. All symbol_index entries for the short name
        for idx_key in self.symbol_index.get(type_name, []):
            if idx_key not in candidate_keys:
                candidate_keys.append(idx_key)

        # 5. Short-name entry in symbol_table (ambiguous fallback)
        if type_name in self.symbol_table and type_name not in candidate_keys:
            candidate_keys.append(type_name)

        best_match: Optional[Tuple[int, str, Dict[str, Any]]] = None
        for k in candidate_keys:
            entry = self.symbol_table.get(k)
            if not entry:
                continue
            score = self._score_candidate(
                k, entry, source_namespace, effective_usings, source_project, reachable
            )
            if best_match is None or score > best_match[0]:
                best_match = (score, k, entry)

        if best_match is not None:
            return best_match[1], best_match[2]
        return None

    def resolve_namespaces_for_identifiers(
        self,
        identifiers: Set[str],
        source_namespace: Optional[str] = None,
        usings: Optional[List[str]] = None,
        source_project: Optional[str] = None,
    ) -> List[str]:
        """Resolves C# namespaces for a set of missing type identifiers (used for CS0246/CS0103 auto-healing)."""
        reachable = self.get_reachable_projects(source_project)
        namespaces: List[str] = []
        for ident in sorted(identifiers):
            match = self._lookup_symbol(
                ident,
                source_namespace=source_namespace,
                usings=usings,
                source_project=source_project,
                reachable_projects=reachable,
            )
            if match:
                ns = match[1].get("namespace")
                if ns and ns not in namespaces:
                    namespaces.append(ns)
        return namespaces

    def resolve_projects_for_identifiers(self, identifiers: Set[str]) -> List[str]:
        """
        Resolves the projects that declare a set of missing type/namespace identifiers.

        Used to heal CS0246/CS0234 errors by adding the owning `<ProjectReference>`
        to the test project. Falls back to root-namespace matching so missing
        namespaces (e.g. `SqlServerTypes`, `RIMS`) can still be traced to projects.
        """
        projects: List[str] = []
        seen_projects: Set[str] = set()
        unresolved: Set[str] = set()

        for ident in sorted(identifiers):
            keys: List[str] = list(self.symbol_index.get(ident) or [])
            if ident in self.symbol_table and ident not in keys:
                keys.append(ident)

            matched = False
            for key in keys:
                entry = self.symbol_table.get(key) or {}
                project = entry.get("project")
                if project and project not in seen_projects:
                    seen_projects.add(project)
                    projects.append(project)
                    matched = True
            if not matched:
                unresolved.add(ident)

        if unresolved:
            for project in self.projects:
                project_name = project.get("project_name")
                if not project_name or project_name in seen_projects:
                    continue
                for file_info in project.get("files", []):
                    namespace = (file_info.get("namespace") or "").strip()
                    if not namespace:
                        continue
                    ns_root = namespace.split(".", 1)[0]
                    if namespace in unresolved or ns_root in unresolved:
                        seen_projects.add(project_name)
                        projects.append(project_name)
                        break

        return projects

    def _collect_symbol_seed_tokens(self, sym: Dict[str, Any]) -> Set[str]:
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
        return next_tokens

    def resolve_dependencies(
        self,
        file_info: Dict[str, Any],
        source_code: str = "",
        max_depth: int = 5,
        max_types: int = 80,
        source_project: Optional[str] = None,
        global_usings: Optional[List[str]] = None,
        extra_seed_tokens: Optional[Set[str]] = None,
        override_seed_tokens: Optional[Set[str]] = None,
    ) -> Dict[str, Any]:
        """
        Performs bounded BFS over bases, constructors, properties, fields, methods,
        and source identifiers to resolve dependent DTOs, interfaces, enums, and DbContexts.
        Supports cross-project resolution via `source_project` and `project_dependencies`.

        Defaults are raised (depth=5, types=80) so solutions with many transitive
        project references get their full dependency surface injected into the prompt.
        """
        source_ns = file_info.get("namespace")
        usings = list(dict.fromkeys([*(file_info.get("usings") or []), *(global_usings or [])]))
        target_type_names = {t.get("name", "") for t in file_info.get("types", []) if t.get("name")}
        reachable = self.get_reachable_projects(source_project)

        seed_tokens: Set[str] = set()
        if override_seed_tokens is not None:
            seed_tokens.update(override_seed_tokens)
        else:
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
                # Collect every identifier that exists in our symbol table or index.
                for word in set(re.findall(r"\b[A-Za-z_][A-Za-z0-9_]*\b", masked_code)):
                    if word in self.symbol_table or word in self.symbol_index:
                        seed_tokens.add(word)

                # Also try to resolve PascalCase identifiers that look like types
                # but may not yet be indexed (e.g. nested namespace types).
                for word in set(re.findall(r"\b[A-Z][a-zA-Z0-9_]*\b", masked_code)):
                    if word not in SYSTEM_TYPES and len(word) > 1:
                        seed_tokens.add(word)

        if extra_seed_tokens:
            seed_tokens.update(extra_seed_tokens)

        resolved_symbols: Dict[str, Any] = {}
        queue = deque((tok, 0) for tok in sorted(seed_tokens))
        visited: Set[str] = set(target_type_names)

        while queue and len(resolved_symbols) < max_types:
            t_name, depth = queue.popleft()
            if t_name in visited:
                continue
            visited.add(t_name)

            match = self._lookup_symbol(
                t_name,
                source_namespace=source_ns,
                usings=usings,
                source_project=source_project,
                reachable_projects=reachable,
            )
            if not match:
                continue

            sym_key, sym = match
            resolved_symbols[sym_key] = sym

            # Also register a short-name key so downstream code and tests can
            # look up by short type name (e.g. deps["OrderItem"]). Only add when
            # there is no existing short-name entry, to avoid ambiguity.
            if "." in sym_key:
                short_name = sym_key.rsplit(".", 1)[-1]
                if short_name not in resolved_symbols:
                    resolved_symbols[short_name] = dict(sym)

            if depth + 1 < max_depth:
                for nt in sorted(self._collect_symbol_seed_tokens(sym)):
                    if nt not in visited:
                        queue.append((nt, depth + 1))

        return resolved_symbols

    def resolve_method_dependencies(
        self,
        file_context: Dict[str, Any],
        entry_chunk: Any,
        helper_chunks: Optional[List[Any]] = None,
        max_depth: int = 5,
        max_types: int = 80,
    ) -> Dict[str, Any]:
        """
        Resolves ONLY the contracts needed to instantiate the class under test
        and exercise `entry_chunk` (+ optional `helper_chunks`).

        This is a tighter, method-scoped dependency slice used for per-method
        generation prompts. It seeds from:
          - The target class's constructors / bases / properties
          - The entry method's return type, params, generics, and body identifiers
          - Each helper method's return type, params, generics, and body identifiers

        Returns a dict suitable for `build_method_prompt_context`:
            {
                "resolved_dependencies": {...},
                "formatted_dependencies_context": "...",
                "dependency_namespaces": [...],
                "namespace_map": "...",
            }
        """
        file_info = file_context.get("_file_info") or {
            "namespace": file_context.get("namespace"),
            "usings": file_context.get("usings", []),
            "types": file_context.get("types", []),
        }
        source_project = file_context.get("project_name")
        global_usings = file_context.get("global_usings", [])
        source_ns = file_info.get("namespace")

        seed_tokens: Set[str] = set()

        # Seed from the target class structure
        for t in file_info.get("types", []):
            for base in t.get("bases", []):
                seed_tokens.update(extract_type_tokens(base))
            for ctor in t.get("constructors", []):
                seed_tokens.update(extract_type_tokens(ctor.get("params", "")))
            for fld in t.get("fields", []):
                seed_tokens.update(extract_type_tokens(fld.get("type", "")))
            for prop in t.get("properties", []):
                if "required" in (prop.get("modifiers") or "").split():
                    seed_tokens.update(extract_type_tokens(prop.get("type", "")))

        # Seed from entry chunk + helper chunks
        for chunk in [entry_chunk, *(helper_chunks or [])]:
            if chunk is None:
                continue
            seed_tokens.update(extract_type_tokens(chunk.return_type or ""))
            seed_tokens.update(extract_type_tokens(chunk.params or ""))
            seed_tokens.update(extract_type_tokens(chunk.generics or ""))
            masked_body = mask_comments_and_strings(chunk.body or "")
            for word in set(re.findall(r"\b[A-Za-z_][A-Za-z0-9_]*\b", masked_body)):
                if word in self.symbol_table or word in self.symbol_index:
                    seed_tokens.add(word)
            # Also add PascalCase type-looking tokens from the body
            for word in set(re.findall(r"\b[A-Z][a-zA-Z0-9_]*\b", masked_body)):
                if word not in SYSTEM_TYPES and len(word) > 1:
                    seed_tokens.add(word)

        method_deps = self.resolve_dependencies(
            file_info=file_info,
            source_code="",
            max_depth=max_depth,
            max_types=max_types,
            source_project=source_project,
            global_usings=global_usings,
            override_seed_tokens=seed_tokens,
        )

        dep_limit = parse_int_env(["MAX_CONTEXT_CHARS"], 13500)
        formatted_str, dep_namespaces, ns_map = self._format_dependencies(method_deps, max_chars=dep_limit)

        return {
            "resolved_dependencies": method_deps,
            "formatted_dependencies_context": formatted_str,
            "dependency_namespaces": dep_namespaces,
            "namespace_map": ns_map,
        }

    def _format_dependencies(
        self,
        dependencies: Dict[str, Any],
        max_chars: Optional[int] = None,
    ) -> Tuple[str, List[str], str]:
        """Formats resolved dependency contracts, namespace list, and bounded namespace map."""
        from testgen.chunker import skeletonize_dependency

        formatted_deps: List[str] = []
        ns_entries: List[str] = []
        unique_namespaces: List[str] = []

        for name, info in dependencies.items():
            kind = info.get("kind", "type")
            ns = info.get("namespace") or ""
            proj = info.get("project") or ""
            if ns and ns not in unique_namespaces:
                unique_namespaces.append(ns)
            ns_label = ns or "global"
            proj_suffix = f", Project: `{proj}`" if proj else ""
            ns_entries.append(f"- `{name}` ({kind}) -> `using {ns_label};`{proj_suffix}" if ns else f"- `{name}` ({kind}) -> global namespace{proj_suffix}")

            file_p = info.get("file_path")
            dep_block = [f"### {kind.capitalize()}: `{name}` (Namespace: `{ns_label}`{proj_suffix})"]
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
                if info.get("enum_members"):
                    em_str = ", ".join(
                        f"{em['name']} = {em['value']}" if em.get("value") is not None else em["name"]
                        for em in info["enum_members"][:30]
                    )
                    dep_block.append(f"Enum values: {em_str}")
                if info.get("constructors"):
                    c_str = [f"{name}({c.get('params', '')})" for c in info["constructors"][:6]]
                    dep_block.append("Constructors:\n  - " + "\n  - ".join(c_str))
                if info.get("properties"):
                    prop_strs = [f"{p.get('modifiers', '')} {p['type']} {p['name']}".strip() for p in info["properties"][:20]]
                    dep_block.append("Properties:\n  - " + "\n  - ".join(prop_strs))
                if info.get("methods"):
                    method_strs = [f"{m.get('modifiers', '')} {m['return_type']} {m['name']}({m['params']})".strip() for m in info["methods"][:20]]
                    dep_block.append("Methods:\n  - " + "\n  - ".join(method_strs))

            formatted_deps.append("\n".join(dep_block))

        max_ns_entries = parse_int_env(["MAX_NAMESPACE_ENTRIES"], 35)
        if len(ns_entries) > max_ns_entries:
            ns_entries = ns_entries[:max_ns_entries] + [f"- ... ({len(ns_entries) - max_ns_entries} more omitted)"]
        namespace_map = "\n".join(ns_entries) if ns_entries else "No external project types required."

        formatted_context_str = "\n\n".join(formatted_deps) if formatted_deps else "No internal dependencies needed."
        if max_chars and max_chars > 0 and len(formatted_context_str) > max_chars:
            trimmed = _close_open_markdown_fence(formatted_context_str[:max_chars])
            formatted_context_str = trimmed + "\n\n// ... [Dependencies trimmed to MAX_CONTEXT_CHARS limit]"

        return formatted_context_str, unique_namespaces, namespace_map

    def build_method_prompt_context(
        self,
        file_context: Dict[str, Any],
        entry_chunk: Any,
        helper_chunks: Optional[List[Any]] = None,
        max_dep_chars: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Builds a tight dependency + namespace slice containing ONLY the contracts needed
        to instantiate the class under test and exercise `entry_chunk` (+ `helper_chunks`).

        Uses `resolve_method_dependencies` (deeper BFS, default depth=5/types=80) so
        solutions with many transitive project references get their full dependency
        surface injected into the per-method prompt.
        """
        return self.resolve_method_dependencies(
            file_context=file_context,
            entry_chunk=entry_chunk,
            helper_chunks=helper_chunks,
        )

    def build_prompt_context(
        self, file_path_or_name: str, project_name: Optional[str] = None
    ) -> Dict[str, Any]:
        from testgen.chunker import (
            build_priority_blueprint,
            extract_method_chunks,
            prioritize_methods,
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

        resolved_proj_name = project_info["project_name"] if project_info else "Tests"
        global_usings = list(project_info.get("global_usings", [])) if project_info else []

        dependencies = self.resolve_dependencies(
            file_info,
            source_code=source_code,
            source_project=resolved_proj_name if project_info else None,
            global_usings=global_usings,
        )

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

        if sub_folder:
            sub_ns = ".".join(_sanitize_namespace_part(seg) for seg in sub_folder.split("/") if seg)
            test_namespace = f"{resolved_proj_name}.Tests.{sub_ns}" if sub_ns else f"{resolved_proj_name}.Tests"
        else:
            test_namespace = f"{resolved_proj_name}.Tests"

        max_chars = parse_int_env(["MAX_CONTEXT_CHARS"], 13500)
        formatted_context_str, dep_namespaces, namespace_map = self._format_dependencies(
            dependencies,
            max_chars=max_chars,
        )

        context_limit_str = os.environ.get("CONTEXT_LIMIT") or os.environ.get("MAX_CONTEXT_TOKENS")
        if context_limit_str:
            try:
                allowed_chars = int(int(context_limit_str) * 3.5)
                allowed_dep_chars = max(2000, allowed_chars - len(source_code) - 3000)
                if len(formatted_context_str) > allowed_dep_chars:
                    trimmed = _close_open_markdown_fence(formatted_context_str[:allowed_dep_chars])
                    formatted_context_str = trimmed + "\n\n// ... [Dependencies trimmed to fit CONTEXT_LIMIT]"
            except ValueError:
                pass

        main_type_name = file_info["types"][0]["name"] if file_info.get("types") else None
        method_chunks = extract_method_chunks(source_code, class_name=main_type_name)
        prioritized_chunks = prioritize_methods(method_chunks)
        priority_blueprint = build_priority_blueprint(prioritized_chunks)

        return {
            "file_name": file_info["file_name"],
            "full_path": str(raw_path),
            "relative_path": rel_path,
            "sub_folder": sub_folder,
            "project_name": resolved_proj_name,
            "csproj": project_info.get("csproj") if project_info else None,
            "reachable_projects": sorted(self.get_reachable_projects(resolved_proj_name)),
            "namespace": file_info.get("namespace"),
            "test_namespace": test_namespace,
            "usings": file_info.get("usings", []),
            "global_usings": global_usings,
            "types": file_info.get("types", []),
            "class_structure_summary": format_class_structure_summary(file_info),
            "source_code": source_code,
            "method_chunks": method_chunks,
            "priority_blueprint": priority_blueprint,
            "resolved_dependencies": dependencies,
            "dependency_namespaces": dep_namespaces,
            "namespace_map": namespace_map,
            "formatted_dependencies_context": formatted_context_str,
            "_file_info": file_info,
            "_context_builder": self,
        }
