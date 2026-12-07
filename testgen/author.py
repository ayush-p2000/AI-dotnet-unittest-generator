"""
Author Agent (Source-Grounded, Method-by-Method Unit Test Generator)
====================================================================
Builds generic, deterministic, token-budgeted C# xUnit prompts for both
single-method generation and whole-file fallback/resolve passes, with targeted
fallback prompts for compiler, namespace/type, NuGet, and runtime errors.
"""

import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from testgen.chunker import (
    MethodChunk,
    build_optimized_target_code,
    build_priority_blueprint,
    detect_forbidden_libraries,
    extract_method_chunks,
    prioritize_methods,
)
from testgen.critic import CriticAgent
from testgen.csharp_lexer import count_braces
from testgen.logger import get_logger, log_ai_result_details, log_prompt_details
from testgen.model_client import (
    CustomModelClient,
    ModelNotConfiguredError,
    ModelRateLimitError,
    get_token_budget,
    parse_bool_env,
    parse_int_env,
)


def extract_csharp_code(text: str) -> str:
    """
    Extracts raw C# code from markdown code fences or raw text.
    Handles multiple code blocks (picking the largest C# block), unclosed fences
    on truncated responses, conversational prose, and unbalanced braces using
    a syntax-aware C# lexer so braces inside strings/comments are never miscounted.
    """
    if not text or not text.strip():
        return ""

    closed_blocks = re.findall(
        r"```(?:csharp|cs)?[ \t]*\r?\n([\s\S]*?)\r?\n```(?=[ \t]*(?:\r?\n|$))",
        text,
        flags=re.IGNORECASE,
    )
    if closed_blocks:
        extracted = max(closed_blocks, key=lambda b: len(b.strip())).strip()
    else:
        open_fence = re.search(r"```(?:csharp|cs)?[ \t]*\r?\n?([\s\S]*?)(?:```|$)", text, re.IGNORECASE)
        extracted = open_fence.group(1).strip() if open_fence else text.strip()

    extracted = re.sub(r"^```(?:csharp|cs)?[ \t]*\r?\n?", "", extracted, flags=re.IGNORECASE)
    extracted = re.sub(r"\r?\n?```\s*$", "", extracted).strip()

    first_code = re.search(
        r"^(?=\s*(?:using\s+[A-Za-z0-9_.]+|global\s+using\s+|namespace\s+[A-Za-z0-9_.]+|\[\s*(?:Fact|Theory|InlineData|MemberData|Trait|assembly)|public\s+|private\s+|internal\s+|#region|//|/\*))",
        extracted,
        re.MULTILINE,
    )
    if first_code:
        extracted = extracted[first_code.start() :].strip()

    last_brace = extracted.rfind("}")
    if last_brace != -1:
        after_brace = extracted[last_brace + 1 :].strip()
        if after_brace and not any(
            kw in after_brace for kw in [";", "{", "}", "class ", "namespace ", "using ", "#endregion", "#endif"]
        ):
            extracted = extracted[: last_brace + 1].strip()

    open_braces, close_braces = count_braces(extracted)
    if open_braces > close_braces:
        lines = extracted.splitlines()
        while lines:
            tail = lines[-1].strip()
            if not tail or tail.endswith((";", "}", "{", "*/")) or tail.startswith(("//", "#")):
                break
            lines.pop()

        current_code = "\n".join(lines)
        open_braces, close_braces = count_braces(current_code)
        if open_braces > close_braces:
            missing = open_braces - close_braces
            lines.append("\n// [AUTO-REPAIR] Added closing braces for truncated output")
            lines.extend(["}"] * missing)
        extracted = "\n".join(lines)

    return extracted.strip()


def _truncate_block(text: str, max_chars: int, label: str = "trimmed") -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    trimmed = text[:max_chars]
    if trimmed.count("```") % 2 == 1:
        trimmed += "\n```"
    return trimmed + f"\n// ... [{label}]"


def _format_bounded_failures(critic_feedback: Dict[str, Any], is_method_mode: bool = False) -> str:
    """Extracts and bounds compile errors or runtime test failures for refinement prompts."""
    compile_errors = critic_feedback.get("compile_errors") or []
    test_failures = critic_feedback.get("test_failures") or []

    if is_method_mode:
        max_failures = parse_int_env(["METHOD_REFINEMENT_MAX_FAILURES", "MAX_RUNTIME_FAILURES_IN_PROMPT"], 3)
        max_trace_chars = parse_int_env(["METHOD_REFINEMENT_STACKTRACE_MAX_CHARS", "RUNTIME_FAILURE_MAX_CHARS"], 1200)
    else:
        max_failures = parse_int_env(["MAX_RUNTIME_FAILURES_IN_PROMPT", "METHOD_REFINEMENT_MAX_FAILURES"], 3)
        max_trace_chars = parse_int_env(["RUNTIME_FAILURE_MAX_CHARS", "METHOD_REFINEMENT_STACKTRACE_MAX_CHARS"], 1200)

    if compile_errors:
        lines = [f"- {err[:max_trace_chars]}" for err in compile_errors[:15]]
        return "Compiler Errors:\n" + "\n".join(lines)

    if test_failures:
        blocks = []
        for idx, tf in enumerate(test_failures[:max_failures], 1):
            clipped = tf[:max_trace_chars] + ("\n... [stack trace trimmed]" if len(tf) > max_trace_chars else "")
            blocks.append(f"--- [Failure #{idx}] ---\n{clipped}")
        return "\n\n".join(blocks)

    return _truncate_block(
        str(critic_feedback.get("feedback_message") or "Review failures and missing coverage."),
        max_trace_chars * max(1, max_failures),
        label="feedback trimmed",
    )


def _build_fallback_guidance(
    failure_info: Dict[str, Any],
    installed_packages: List[str],
    allow_delete: bool,
) -> str:
    """Produces a targeted fallback prompt block based on the exact Critic failure category."""
    category = failure_info.get("category", "")
    missing_syms = failure_info.get("missing_symbols") or []
    pkg_list = ", ".join(installed_packages) if installed_packages else "xunit, Moq, FluentAssertions"

    if category == "COMPILE_NUGET_PACKAGE":
        return (
            "### FALLBACK RECOVERY — INSTALLED PACKAGES ONLY (CRITICAL):\n"
            f"- Installed packages in `.Tests.csproj` / target project: `{pkg_list}`.\n"
            "- Remove ALL references to uninstalled packages (NSubstitute, FakeItEasy, AutoFixture, Bogus, Shouldly, NUnit, MSTest).\n"
            "- Rewrite mocks using ONLY `Moq` (`new Mock<IInterface>()`) and assertions using ONLY `FluentAssertions` or `Xunit.Assert`."
        )

    if category == "COMPILE_NAMESPACE_TYPE":
        sym_hint = f" Missing symbol(s) reported: `{', '.join(missing_syms)}`." if missing_syms else ""
        return (
            "### FALLBACK RECOVERY — NAMESPACE & TYPE RESOLUTION (CRITICAL):\n"
            f"- Compiler reported missing/ambiguous types (`CS0246`/`CS0103`/`CS0104`).{sym_hint}\n"
            "- ONLY reference types present in the Verified Namespace Map, `System.*`, or the dependency contracts below.\n"
            "- If a type name exists in multiple namespaces or is missing a `using`, use its exact fully qualified name (`Namespace.TypeName`) or include the exact `using Namespace;` at the top.\n"
            "- NEVER invent helper classes, DTOs, or extension methods that do not exist in the scanned metadata."
        )

    if category == "COMPILE_SIGNATURE_CONTRACT":
        return (
            "### FALLBACK RECOVERY — CONSTRUCTOR, SIGNATURE & REQUIRED MEMBERS (CRITICAL):\n"
            "- Compiler reported argument mismatch, missing member, or uninitialized `required` property (`CS1503`/`CS7036`/`CS1061`/`CS9035`).\n"
            "- Re-read every constructor parameter list, `required` property, and method overload in the scanned contracts character-for-character.\n"
            "- Pass the EXACT parameter types, counts, generics, and `CancellationToken` defaults.\n"
            "- Initialize ALL `required` / `init` members on DTOs and entities inside object initializers."
        )

    if category == "COMPILE_SYNTAX":
        return (
            "### FALLBACK RECOVERY — SYNTAX & UNIQUE MEMBER NAMES:\n"
            "- Ensure every `[Fact]` / `[Theory]` method has balanced `{}` braces, valid C# syntax, and a unique method name prefixed with the target method name."
        )

    if category == "RUNTIME_MOQ_ERROR":
        return (
            "### FALLBACK RECOVERY — MOQ SETUP & OVERLOAD ALIGNMENT:\n"
            "- A Moq `.Setup(...)` failed at runtime.\n"
            "- Never mock static extension methods, sealed types, DTOs, or non-virtual methods; mock the declared interface method called in source.\n"
            "- Ensure `.ReturnsAsync(...)` matches `Task<T>`/`ValueTask<T>`, and `.Returns(Task.CompletedTask)` matches `Task`.\n"
            "- Use Loose mocks (`new Mock<T>()`) unless strict verification is explicitly needed."
        )

    if category == "RUNTIME_NULL_OR_INIT":
        return (
            "### FALLBACK RECOVERY — NULL REFERENCE & FIXTURE INITIALIZATION:\n"
            "- A runtime `NullReferenceException` / `TypeInitializationException` / `ArgumentNullException` occurred.\n"
            "- Initialize all non-nullable properties, nested objects, collections, and mock return values BEFORE calling the method under test.\n"
            "- For `DbContext`, always use a unique `Guid.NewGuid().ToString()` InMemory database name per test."
        )

    if category == "RUNTIME_ASSERTION_OR_LOGIC":
        delete_rule = (
            "- If an existing failing test asserts behavior NOT supported by the actual production source code (speculative validation/exception), DELETE or rewrite it to match the real code."
            if allow_delete
            else "- Rewrite failing assertions so they match the actual behavior implemented in the source code."
        )
        return (
            "### FALLBACK RECOVERY — SOURCE-GROUNDED BEHAVIOR ALIGNMENT:\n"
            "- Your test expectation disagreed with the production method's actual behavior.\n"
            "- Trace the production method body line-by-line (conditions, return values, thrown exceptions).\n"
            f"{delete_rule}"
        )

    if category == "NO_TESTS":
        return (
            "### FALLBACK RECOVERY — XUNIT TEST DISCOVERY:\n"
            "- Zero tests were discovered. Ensure every test method is `public`, annotated with `[Fact]` or `[Theory]`, and lives directly inside the test class."
        )

    if category == "TIMEOUT":
        return (
            "### FALLBACK RECOVERY — TIMEOUT / DEADLOCK PREVENTION:\n"
            "- Never block synchronously with `.Result` or `.Wait()`; always `await` async calls and keep loops/tokens bounded."
        )

    if category == "MODEL_ERROR":
        return (
            "### FALLBACK RECOVERY — CONCISE DIRECT C# OUTPUT (CRITICAL):\n"
            "- The previous call failed or exhausted tokens in reasoning before emitting final C# code.\n"
            "- Do NOT think step-by-step or write long setup helpers.\n"
            "- Generate ONLY 2-3 short, direct `[Fact]` tests covering the primary happy path and main error/branch.\n"
            "- Output ONLY the ```csharp ... ``` block immediately."
        )

    return ""


class AuthorAgent:
    """
    Unit Test Author Agent.
    Builds generic, source-grounded C# prompts (method-by-method or whole-file fallback)
    within strict token budgets and delegates generation to `CustomModelClient`.
    """

    SYSTEM_PROMPT = (
        "You are a senior .NET 8 / .NET 10+ (C# 12 - C# 14) Unit Test Engineer using ONLY xUnit, Moq, and FluentAssertions.\n"
        "Your goal is zero compile errors and high source-grounded branch/line coverage.\n\n"
        "Non-Negotiable Rules:\n"
        "1. STRICTLY ALLOWED PACKAGES: Use ONLY `Xunit` ([Fact], [Theory], [InlineData]), `Moq` (Mock<T>, It.IsAny<T>(), Setup, Verify), `FluentAssertions` (.Should()...), and types explicitly shown in the prompt or `System.*`. NEVER use NSubstitute, FakeItEasy, AutoFixture, Bogus, Shouldly, NUnit, or MSTest.\n"
        "2. EXACT NAMESPACES & CONTRACTS: Never invent types, properties, constructors, or method overloads. Follow the Verified Namespace Map and dependency contracts character-for-character. Every type you reference MUST appear in the Verified Namespace Map, the dependency contracts, or `System.*`.\n"
        "3. CROSS-PROJECT TYPES: If a type lives in another project (shown as `Project: ...` in the dependency map), you MUST add the exact `using <Namespace>;` directive shown. If unsure, use the fully-qualified name `Namespace.TypeName` or `global::Namespace.TypeName`. Never guess a namespace.\n"
        "4. SOURCE-GROUNDED SCENARIOS ONLY: Write tests ONLY for execution paths, conditionals, null checks, and exceptions that actually exist in the provided source code. NEVER invent undocumented validation rules or exceptions.\n"
        "5. MODERN C# SUPPORT: Handle primary constructors, `required` / `init` members (initialize all `required` properties), collection expressions (`[]`), `TimeProvider` mocks, and `global::System...` disambiguation if a local type shadows a BCL type.\n"
        "6. MOCKING & EF CORE SAFETY:\n"
        "   - Mock ONLY interfaces or virtual/abstract methods (never static extension methods, sealed classes, DTOs, or records).\n"
        "   - Match exact overloads and async return types (`ReturnsAsync` for Task<T>, `Returns(Task.CompletedTask)` for Task, `It.IsAny<CancellationToken>()`).\n"
        "   - For `ILogger<T>`, use `Mock.Of<ILogger<T>>()` or `new Mock<ILogger<T>>()`.\n"
        "   - For `DbContext`, use `DbContextOptionsBuilder<TContext>().UseInMemoryDatabase(Guid.NewGuid().ToString())` per test.\n"
        "   - Never throw from finalizers / `Dispose(false)`.\n"
        "7. OUTPUT FORMAT: Return ONLY valid C# code inside ONE ```csharp ... ``` code block with balanced braces and zero commentary."
    )

    def __init__(
        self,
        model_name: Optional[str] = None,
        provider: Optional[str] = None,
        model_client: Optional[CustomModelClient] = None,
    ):
        self.logger = get_logger()
        self.model_client = model_client or CustomModelClient(model_name=model_name, provider=provider)
        self.provider = provider or self.model_client.provider_name
        self.model_name = model_name or self.model_client.model_name

    def _fit_prompt_to_token_budget(
        self,
        system_prompt: str,
        build_user_prompt_fn: Any,
        section_values: Dict[str, str],
        max_output_tokens: int,
    ) -> Dict[str, Any]:
        """
        Progressively trims lower-priority sections (`memory`, `dependencies`, `existing_test`, `failures`)
        so `system_prompt + user_prompt` fits cleanly within the `.env` token budget.
        """
        budget = get_token_budget(requested_output_tokens=max_output_tokens)
        max_input_tokens = budget["max_input_tokens"]

        user_prompt = build_user_prompt_fn(section_values)
        est_tokens = int((len(system_prompt) + len(user_prompt)) / 3.5)

        trim_order = [
            ("memory", 800, "Iteration memory trimmed for token budget"),
            ("dependencies", 2500, "Dependencies trimmed to fit CONTEXT_LIMIT"),
            ("existing_test", 4000, "Existing test trimmed for token budget"),
            ("dependencies", 200, "Dependencies trimmed to fit CONTEXT_LIMIT"),
            ("failures", 800, "Failure details trimmed for token budget"),
        ]

        for key, min_keep, note in trim_order:
            if est_tokens <= max_input_tokens:
                break
            cur_val = section_values.get(key, "")
            if not cur_val or len(cur_val) <= min_keep:
                continue
            excess_chars = int((est_tokens - max_input_tokens) * 3.5) + 400
            new_len = max(min_keep, len(cur_val) - excess_chars)
            if new_len < len(cur_val):
                section_values[key] = _truncate_block(cur_val, new_len, label=note)
                user_prompt = build_user_prompt_fn(section_values)
                est_tokens = int((len(system_prompt) + len(user_prompt)) / 3.5)
                self.logger.info(
                    f"   [CONTEXT LIMIT] Trimmed `{key}` section to fit budget ({est_tokens}/{max_input_tokens} input tokens)."
                )

        # Final hard safety cap so `system_prompt + user_prompt` NEVER exceeds `max_input_tokens`
        if est_tokens > max_input_tokens:
            max_user_chars = max(1500, int(max_input_tokens * 3.4) - len(system_prompt) - 200)
            if len(user_prompt) > max_user_chars:
                user_prompt = _truncate_block(
                    user_prompt,
                    max_user_chars,
                    label="Prompt trimmed to stay within model context window",
                )
                est_tokens = int((len(system_prompt) + len(user_prompt)) / 3.5)

        return {
            "system_prompt": system_prompt,
            "user_prompt": user_prompt,
            "est_tokens": est_tokens,
            "context_limit": budget["context_window"],
            "max_tokens": budget["max_output_tokens"],
        }

    def build_method_prompts(
        self,
        file_context: Dict[str, Any],
        entry_chunk: MethodChunk,
        helper_chunks: List[MethodChunk],
        method_dep_context: Dict[str, Any],
        fixture_preamble: str,
        current_region_code: str = "",
        critic_feedback: Optional[Dict[str, Any]] = None,
        memory_prompt: Optional[str] = None,
        installed_packages: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """
        Constructs a tightly scoped prompt targeting ONE entry method (`entry_chunk`),
        its required local helpers, and ONLY its relevant dependency/namespace contracts.
        """
        file_name = file_context.get("file_name", "")
        source_ns = file_context.get("namespace") or "Global"
        test_ns = file_context.get("test_namespace") or f"{source_ns}.Tests"
        stem = Path(file_name).stem
        class_summary = file_context.get("class_structure_summary", "")

        is_refinement = bool(critic_feedback and current_region_code.strip())
        dep_max_chars = (
            parse_int_env(["METHOD_REFINEMENT_DEPENDENCY_MAX_CHARS", "MAX_CONTEXT_CHARS"], 6000)
            if is_refinement
            else parse_int_env(["MAX_CONTEXT_CHARS"], 13500)
        )
        source_max_chars = (
            parse_int_env(["REFINEMENT_TARGET_SOURCE_MAX_CHARS", "METHOD_BATCH_MAX_SOURCE_CHARS"], 11000)
            if is_refinement
            else parse_int_env(["METHOD_BATCH_MAX_SOURCE_CHARS", "TARGET_SOURCE_MAX_CHARS"], 10000)
        )
        fixture_max_chars = parse_int_env(["METHOD_REFINEMENT_FIXTURE_MAX_CHARS", "EXISTING_TEST_MAX_CHARS"], 8000)
        existing_max_chars = parse_int_env(["EXISTING_TEST_MAX_CHARS"], 16000)

        max_tests = (
            parse_int_env(["METHOD_MAX_TESTS_REFINEMENT"], 6)
            if is_refinement
            else parse_int_env(["METHOD_MAX_TESTS_INITIAL"], 6)
        )
        pref_min = parse_int_env(["METHOD_PREFERRED_TESTS_MIN"], 3)
        pref_max = parse_int_env(["METHOD_PREFERRED_TESTS_MAX"], 5)
        grounded_only = parse_bool_env("METHOD_REQUIRE_SOURCE_GROUNDED_SCENARIOS", True)
        allow_delete = parse_bool_env("METHOD_REFINEMENT_ALLOW_DELETE", True)

        method_out_tokens = parse_int_env(["METHOD_BATCH_MAX_OUTPUT_TOKENS", "MAX_OUTPUT_TOKENS"], 8500)

        is_model_error_retry = bool(critic_feedback and critic_feedback.get("status") == "MODEL_ERROR")
        effective_helpers = [] if is_model_error_retry else helper_chunks

        # Method source + transitive local helpers
        source_parts = [
            f"// === TARGET ENTRY METHOD (Lines {entry_chunk.start_line}-{entry_chunk.end_line}) ===",
            entry_chunk.full_text.strip(),
        ]
        if effective_helpers:
            source_parts.append("\n// === TRANSITIVELY CALLED LOCAL HELPER METHODS IN SAME CLASS ===")
            for h in effective_helpers:
                source_parts.append(f"// Helper Lines {h.start_line}-{h.end_line}\n{h.full_text.strip()}")
        method_source_block = _truncate_block("\n\n".join(source_parts), source_max_chars, label="method source trimmed")

        # Namespace map + dependencies
        ns_map = method_dep_context.get("namespace_map") or "No external project types required."
        deps_raw = method_dep_context.get("formatted_dependencies_context") or "No internal dependencies needed."
        deps_block = _truncate_block(deps_raw, dep_max_chars, label="Dependencies trimmed")

        pkg_list = installed_packages or ["xunit", "Moq", "FluentAssertions"]
        fixture_block = _truncate_block(fixture_preamble.strip(), fixture_max_chars, label="fixture trimmed")

        failures_block = ""
        fallback_block = ""
        uncovered_note = ""
        if critic_feedback:
            failures_block = _format_bounded_failures(critic_feedback, is_method_mode=True)
            failure_info = CriticAgent.classify_failure(critic_feedback)
            fallback_block = _build_fallback_guidance(failure_info, pkg_list, allow_delete=allow_delete)
            m_uncov = critic_feedback.get("method_uncovered_lines") or critic_feedback.get("uncovered_lines") or []
            if m_uncov:
                method_span_uncov = [ln for ln in m_uncov if entry_chunk.start_line <= ln <= entry_chunk.end_line]
                if method_span_uncov:
                    uncovered_note = f"Uncovered line numbers inside `{entry_chunk.name}`: {', '.join(map(str, method_span_uncov[:20]))}"

        gen_part = entry_chunk.generics or ""
        entry_sig = f"{entry_chunk.modifiers} {entry_chunk.return_type} {entry_chunk.name}{gen_part}({entry_chunk.params})".strip()

        planning_rules = [
            f"- Target ONLY the single entry method: `{entry_sig}`.",
            f"- Aim for {pref_min}-{pref_max} focused tests when branches are simple (hard maximum: {max_tests} tests for this method).",
            f"- Name every test `{entry_chunk.name}_<Scenario>_<ExpectedOutcome>` so names never collide across methods.",
            "- Output ONLY the `[Fact]` / `[Theory]` test methods (plus any extra `using ...;` lines at the top if genuinely missing) — Python will automatically insert them into `#region` inside `" + f"{stem}Test`.",
            f"- Use ONLY installed packages: `{', '.join(pkg_list)}`.",
        ]
        if grounded_only:
            planning_rules.append(
                "- SOURCE-GROUNDED REQUIREMENT: Test ONLY branches, null checks, and `throw` statements actually visible in the method code below. Do NOT invent unimplemented ArgumentNullException/validation checks."
            )

        static_header = "\n".join([
            f"## Single-Method Test Task: `{file_name}` -> `{entry_chunk.name}`",
            f"Source Namespace: `{source_ns}` | Test Namespace: `{test_ns}` | Test Class: `public class {stem}Test`",
            f"Method Complexity: {entry_chunk.branch_count} branch(es) | Async: {entry_chunk.has_async} | Try/Catch: {entry_chunk.has_try_catch} | Throws: {entry_chunk.has_throw}",
            "",
            "### Target Class Structure (Constructors, Fields & Properties from Scan):",
            class_summary or f"- Class: `{stem}`",
            "",
            "### Verified Namespace Map (Exact `using` Directives for Referenced Types):",
            ns_map,
            "",
            "### Existing Test Class Preamble (Already Defined — Reuse Existing Mock Fields / `CreateSut()` If Present):",
            f"```csharp\n{fixture_block}\n```",
            "",
            "### Production Method & Local Helpers Under Test:",
            f"```csharp\n{method_source_block}\n```",
            "",
            "### Source-Grounded Test Planning Rules:",
            "\n".join(planning_rules),
        ])

        existing_region_clipped = _truncate_block(current_region_code.strip(), existing_max_chars, label="existing tests trimmed") if current_region_code.strip() else ""

        sections = {
            "dependencies": deps_block,
            "memory": (memory_prompt or "").strip(),
            "failures": failures_block,
            "existing_test": existing_region_clipped,
        }

        def assemble(vals: Dict[str, str]) -> str:
            parts = [
                static_header,
                "\n### Method-Specific Dependency Contracts (Interfaces, DTOs, Models, Enums):\n" + vals["dependencies"],
            ]
            if vals["memory"]:
                parts.append("\n---\n" + vals["memory"])
            if critic_feedback:
                parts.append("\n---\n## CRITIC FEEDBACK FOR THIS METHOD:")
                parts.append(f"Status: {critic_feedback.get('status')} | Overall File Coverage: {critic_feedback.get('coverage_pct', 0.0):.1f}%")
                if uncovered_note:
                    parts.append(uncovered_note)
                if vals["failures"]:
                    parts.append(vals["failures"])
                if fallback_block:
                    parts.append("\n" + fallback_block)
                if vals["existing_test"]:
                    parts.append("\n### Current `#region` Tests to Repair/Extend:\n```csharp\n" + vals["existing_test"] + "\n```")
                parts.append(
                    f"\nReturn the COMPLETE updated `[Fact]`/`[Theory]` test methods for `{entry_chunk.name}` (maximum {max_tests} tests) inside ONE ```csharp ... ``` block."
                )
            else:
                parts.append(
                    f"\nGenerate the complete, compilable xUnit test methods for `{entry_chunk.name}` now inside ONE ```csharp ... ``` block."
                )
            return "\n".join(parts)

        return self._fit_prompt_to_token_budget(
            system_prompt=self.SYSTEM_PROMPT,
            build_user_prompt_fn=assemble,
            section_values=sections,
            max_output_tokens=method_out_tokens,
        )

    def build_prompts(
        self,
        context: Dict[str, Any],
        critic_feedback: Optional[Dict[str, Any]] = None,
        previous_code: Optional[str] = None,
        memory_prompt: Optional[str] = None,
        installed_packages: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Constructs the whole-file prompt (used for fallback full-class repair, final resolve pass, and direct compatibility)."""
        file_name = context["file_name"]
        source_code = context["source_code"]
        source_namespace = context.get("namespace") or "Tests"
        test_namespace = context.get("test_namespace", f"{source_namespace}.Tests")
        dependencies_context = context.get("formatted_dependencies_context", "No additional dependencies.")
        namespace_map = context.get("namespace_map") or ""
        class_summary = context.get("class_structure_summary") or ""

        main_type_name = context["types"][0]["name"] if context.get("types") else None
        method_chunks = context.get("method_chunks") or extract_method_chunks(source_code, class_name=main_type_name)
        uncovered_lines = critic_feedback.get("uncovered_lines", []) if critic_feedback else []
        test_failures = critic_feedback.get("test_failures", []) if critic_feedback else []

        prioritized_chunks = prioritize_methods(
            method_chunks,
            uncovered_lines=uncovered_lines,
            failing_tests=test_failures,
        )
        priority_blueprint = build_priority_blueprint(prioritized_chunks)

        is_refinement = bool(critic_feedback and previous_code)
        target_source_cap = (
            parse_int_env(["REFINEMENT_TARGET_SOURCE_MAX_CHARS", "TARGET_SOURCE_MAX_CHARS"], 11000)
            if is_refinement
            else parse_int_env(["TARGET_SOURCE_MAX_CHARS"], 19000)
        )
        optimized_source_code = build_optimized_target_code(
            source_code,
            prioritized_chunks,
            focus_mode=is_refinement,
            max_chars=target_source_cap,
        )

        dep_cap = (
            parse_int_env(["METHOD_REFINEMENT_DEPENDENCY_MAX_CHARS", "MAX_CONTEXT_CHARS"], 6000)
            if is_refinement
            else parse_int_env(["MAX_CONTEXT_CHARS"], 13500)
        )
        existing_cap = parse_int_env(["EXISTING_TEST_MAX_CHARS"], 16000)
        out_tokens = parse_int_env(["MAX_OUTPUT_TOKENS", "MAX_TOKENS"], 9000)
        pkg_list = installed_packages or ["xunit", "Moq", "FluentAssertions"]
        allow_delete = parse_bool_env("METHOD_REFINEMENT_ALLOW_DELETE", True)

        header_lines = [
            f"## Target File to Test: `{file_name}`",
            f"Source Namespace: `{source_namespace}`",
            f"Test Namespace (USE THIS EXACTLY): `{test_namespace}`",
            f"Allowed Installed Packages: `{', '.join(pkg_list)}`",
            "",
            "### Priority Coverage Plan (Target Functions to Cover):\n" + (priority_blueprint or "Cover all public methods."),
        ]
        if class_summary:
            header_lines.append("\n### Target Class Structure:\n" + class_summary)
        if namespace_map:
            header_lines.append("\n### Verified Namespace Map:\n" + namespace_map)

        header_section = "\n".join(header_lines) + "\n"
        target_code_section = f"### Target File Source Code:\n```csharp\n{optimized_source_code}\n```\n"

        failures_block = _format_bounded_failures(critic_feedback, is_method_mode=False) if critic_feedback else ""
        fallback_block = (
            _build_fallback_guidance(CriticAgent.classify_failure(critic_feedback), pkg_list, allow_delete=allow_delete)
            if critic_feedback
            else ""
        )
        clean_prev = _truncate_block(extract_csharp_code(previous_code), existing_cap, label="Existing test trimmed") if previous_code else ""

        sections = {
            "dependencies": _truncate_block(dependencies_context, dep_cap, label="Dependencies trimmed to MAX_CONTEXT_CHARS"),
            "memory": (memory_prompt or "").strip(),
            "failures": failures_block,
            "existing_test": clean_prev,
        }

        def assemble(vals: Dict[str, str]) -> str:
            parts = [
                header_section,
                target_code_section,
                "### Context & Resolved Dependencies (DTOs, Interfaces to Mock, Enums, DbContext):\n" + vals["dependencies"] + "\n",
            ]
            if vals["memory"]:
                parts.extend(["---", vals["memory"]])
            if is_refinement and critic_feedback:
                parts.extend([
                    "---",
                    "## CRITIC FEEDBACK & EXISTING TEST CODE TO REFINE:",
                    f"Status: {critic_feedback.get('status')}",
                    f"Coverage achieved so far: {critic_feedback.get('coverage_pct', 0.0):.1f}%",
                ])
                if vals["failures"]:
                    parts.append("\n" + vals["failures"])
                if fallback_block:
                    parts.append("\n" + fallback_block)
                if vals["existing_test"]:
                    parts.append("\n### Existing Test Code:\n```csharp\n" + vals["existing_test"] + "\n```\n")
                parts.append(
                    "Fix the compiler/runtime failures and cover missing uncovered lines. Preserve passing tests (deleting only speculative/broken tests if unsupported by source) and output the COMPLETE updated C# test file."
                )
            else:
                parts.append("Generate the complete C# xUnit test file for this class now. Cover the high-priority methods first.")
            return "\n".join(parts)

        return self._fit_prompt_to_token_budget(
            system_prompt=self.SYSTEM_PROMPT,
            build_user_prompt_fn=assemble,
            section_values=sections,
            max_output_tokens=out_tokens,
        )

    def _call_model_and_extract(
        self,
        log_label: str,
        iteration: int,
        prompt_bundle: Dict[str, Any],
        response_contract: str = "complete_file",
    ) -> str:
        system_prompt = prompt_bundle["system_prompt"]
        user_prompt = prompt_bundle["user_prompt"]
        est_tokens = prompt_bundle["est_tokens"]
        context_limit = prompt_bundle["context_limit"]
        max_tokens_val = prompt_bundle["max_tokens"]

        self.logger.info(
            f"   [INFO] Generation request for {self.provider.upper()} ({self.model_name}) "
            f"| CONTEXT_LIMIT: {context_limit} tokens | MAX_OUTPUT_TOKENS: {max_tokens_val}"
        )

        log_prompt_details(
            target_file=log_label,
            iteration=iteration,
            model_name=self.model_name,
            provider=self.provider,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            est_tokens=est_tokens,
        )

        try:
            response = self.model_client.generate(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                model=self.model_name,
                temperature=0.1,
                max_tokens=max_tokens_val,
                timeout=self.model_client.default_timeout,
                response_contract=response_contract,
            )
        except TypeError:
            response = self.model_client.generate(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                model=self.model_name,
                temperature=0.1,
                max_tokens=max_tokens_val,
                timeout=self.model_client.default_timeout,
            )

        if response.finish_reason == "length":
            self.logger.warning(
                f"   [OUTPUT TRUNCATED] Model hit max_tokens limit ({max_tokens_val}). "
                "Applying automatic syntax repair and brace balancing."
            )

        raw_content = response.content or ""
        extracted_code = extract_csharp_code(raw_content)

        bad_libs = detect_forbidden_libraries(extracted_code)
        if bad_libs:
            self.logger.warning(f"   [GUARDRAIL] Detected disallowed library usage in AI output: {', '.join(bad_libs)}")

        log_ai_result_details(
            target_file=log_label,
            iteration=iteration,
            model_name=response.model or self.model_name,
            provider=self.provider,
            generated_code=extracted_code,
            elapsed_sec=response.elapsed_sec,
            raw_response=raw_content,
            usage=response.usage,
        )

        return extracted_code

    def generate_method_tests(
        self,
        file_context: Dict[str, Any],
        entry_chunk: MethodChunk,
        helper_chunks: List[MethodChunk],
        method_dep_context: Dict[str, Any],
        fixture_preamble: str,
        current_region_code: str = "",
        critic_feedback: Optional[Dict[str, Any]] = None,
        iteration: int = 1,
        memory_prompt: Optional[str] = None,
        installed_packages: Optional[List[str]] = None,
    ) -> str:
        """Generates or repairs `[Fact]`/`[Theory]` unit tests for a single entry method."""
        prompt_bundle = self.build_method_prompts(
            file_context=file_context,
            entry_chunk=entry_chunk,
            helper_chunks=helper_chunks,
            method_dep_context=method_dep_context,
            fixture_preamble=fixture_preamble,
            current_region_code=current_region_code,
            critic_feedback=critic_feedback,
            memory_prompt=memory_prompt,
            installed_packages=installed_packages,
        )
        log_label = f"{Path(file_context['file_name']).stem}_{entry_chunk.region_key}.cs"
        return self._call_model_and_extract(
            log_label,
            iteration,
            prompt_bundle,
            response_contract="method_tests",
        )

    def generate_tests(
        self,
        context: Dict[str, Any],
        critic_feedback: Optional[Dict[str, Any]] = None,
        previous_code: Optional[str] = None,
        iteration: int = 1,
        memory_prompt: Optional[str] = None,
        installed_packages: Optional[List[str]] = None,
    ) -> str:
        """Generates or refines unit test code for the whole target C# file."""
        prompt_bundle = self.build_prompts(
            context=context,
            critic_feedback=critic_feedback,
            previous_code=previous_code,
            memory_prompt=memory_prompt,
            installed_packages=installed_packages,
        )
        return self._call_model_and_extract(
            context["file_name"],
            iteration,
            prompt_bundle,
            response_contract="complete_file",
        )


__all__ = [
    "AuthorAgent",
    "ModelNotConfiguredError",
    "ModelRateLimitError",
    "extract_csharp_code",
]
