"""
Author Agent (Unit Test Generator)
==================================
Assembles priority-ordered C# unit test prompts and delegates completion
to the configured `CustomModelClient`. Includes syntax-aware C# code extraction.
"""

import os
import re
from typing import Any, Dict, List, Optional

from testgen.chunker import (
    build_optimized_target_code,
    build_priority_blueprint,
    extract_method_chunks,
    prioritize_methods,
)
from testgen.csharp_lexer import count_braces
from testgen.logger import get_logger, log_ai_result_details, log_prompt_details
from testgen.model_client import (
    CustomModelClient,
    ModelNotConfiguredError,
    ModelRateLimitError,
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

    # 1. Prefer closed ```csharp / ```cs / ``` blocks; pick the largest block if multiple exist
    closed_blocks = re.findall(
        r"```(?:csharp|cs)?[ \t]*\r?\n([\s\S]*?)\r?\n```(?=[ \t]*(?:\r?\n|$))",
        text,
        flags=re.IGNORECASE,
    )
    if closed_blocks:
        extracted = max(closed_blocks, key=lambda b: len(b.strip())).strip()
    else:
        # Handle unclosed fence (e.g. response truncated at max_tokens) or single-line fence
        open_fence = re.search(r"```(?:csharp|cs)?[ \t]*\r?\n?([\s\S]*?)(?:```|$)", text, re.IGNORECASE)
        extracted = open_fence.group(1).strip() if open_fence else text.strip()

    # 2. Strip any accidental leading/trailing fence remnants
    extracted = re.sub(r"^```(?:csharp|cs)?[ \t]*\r?\n?", "", extracted, flags=re.IGNORECASE)
    extracted = re.sub(r"\r?\n?```\s*$", "", extracted).strip()

    # 3. Strip leading conversational text before the first C# token
    first_code = re.search(
        r"^(?=\s*(?:using\s+[A-Za-z0-9_.]+|global\s+using\s+|namespace\s+[A-Za-z0-9_.]+|\[\s*(?:Fact|Theory|assembly|TestFixture|Collection)|#region|//|/\*))",
        extracted,
        re.MULTILINE,
    )
    if first_code:
        extracted = extracted[first_code.start() :].strip()

    # 4. Strip trailing non-C# commentary after the last closing brace
    last_brace = extracted.rfind("}")
    if last_brace != -1:
        after_brace = extracted[last_brace + 1 :].strip()
        if after_brace and not any(
            kw in after_brace for kw in [";", "{", "}", "class ", "namespace ", "using ", "#endregion", "#endif"]
        ):
            extracted = extracted[: last_brace + 1].strip()

    # 5. Repair truncated output ONLY if code braces (excluding strings/comments) are unbalanced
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


def _parse_int_env(keys: List[str], default: int) -> int:
    for k in keys:
        raw = os.environ.get(k)
        if raw:
            try:
                val = int(raw)
                if val > 0:
                    return val
            except ValueError:
                pass
    return default


class AuthorAgent:
    """
    Unit Test Author Agent.
    Builds rich C# context prompts and delegates generation to `CustomModelClient`.
    """

    SYSTEM_PROMPT = (
        "You are an expert modern .NET (.NET 8 and .NET 10+) / C# (C# 12 / C# 14) Unit Test Engineer specializing in xUnit, Moq, and FluentAssertions.\n"
        "Your task is to write comprehensive, production-grade unit tests for the provided C# file to achieve >= 90% code coverage.\n\n"
        "Guidelines:\n"
        "1. Frameworks & Naming: Use xUnit ([Fact], [Theory], [InlineData]), Moq (Mock<T>, It.IsAny<T>(), Setup, Verify), and FluentAssertions (.Should().Be(), .Should().ThrowAsync<T>(), .Should().NotBeNull()). Name the test class `public class <TargetFileNameWithoutExtension>Test`.\n"
        "2. Modern C# (.NET 8 & .NET 10+ / C# 12 - C# 14):\n"
        "   - PRIMARY CONSTRUCTORS: Target classes may use C# 12+ primary constructors. Instantiate them directly in test setups.\n"
        "   - REQUIRED MEMBERS: If a class or DTO defines `required` properties or `init`-only setters, set ALL required members in object initializers to avoid CS9035.\n"
        "   - COLLECTION EXPRESSIONS: Prefer modern C# collection expressions (`[]`, `[item1, item2]`) or standard collections when initializing lists/arrays.\n"
        "   - TIMEPROVIDER: If the class injects `System.TimeProvider`, mock `new Mock<TimeProvider>()` with `.Setup(t => t.GetUtcNow()).Returns(...)`, or use `TimeProvider.System`.\n"
        "   - FILE-SCOPED NAMESPACES & RAW STRING LITERALS: Supported cleanly.\n"
        "3. NAMESPACE (CRITICAL): Use the exact test namespace provided in the prompt ('Test Namespace'). "
        "Do NOT derive the test namespace from the source namespace or append '.Tests' manually.\n"
        "4. Dependency Injection & Mocking:\n"
        "   - Only mock interfaces or virtual/abstract methods. Never mock non-virtual methods, sealed classes, records, or DTOs.\n"
        "   - STATIC EXTENSION METHODS (CRITICAL): Static C# extension methods cannot be mocked with Moq (NotSupportedException). Mock the underlying declared interface method instead.\n"
        "   - METHOD OVERLOADS (CRITICAL): Match the exact parameter count and types called in the source code.\n"
        "   - Async methods: use `.ReturnsAsync(...)` for Task<T>/ValueTask<T>, and `.Returns(Task.CompletedTask)` for Task. Use `It.IsAny<CancellationToken>()` for CancellationToken parameters.\n"
        "   - For `ILogger<T>`, use `Mock.Of<ILogger<T>>()` or `new Mock<ILogger<T>>()`.\n"
        "   - For `HttpClient` / `IHttpClientFactory`, mock `HttpMessageHandler.Protected().Setup<Task<HttpResponseMessage>>(\"SendAsync\", ...)`.\n"
        "5. DbContext & EF Core Entities (if applicable):\n"
        "   - Use `DbContextOptionsBuilder<TContext>().UseInMemoryDatabase(Guid.NewGuid().ToString())` per test.\n"
        "   - Initialize ALL `required` and non-nullable properties and navigation collections.\n"
        "6. ASP.NET Core & Web APIs (if applicable):\n"
        "   - For MVC `Controller` classes returning `View()`, `RedirectToAction()`, or using `TempData`/`ModelState`, configure `ControllerContext` with `DefaultHttpContext` and `TempDataDictionary`.\n"
        "7. Factory Methods & Private Constructors: Use static factory methods when constructors are private.\n"
        "8. High Coverage & Edge Cases: Cover happy paths, null/invalid arguments, empty collections, exception flows, and every conditional branch.\n"
        "9. Type Name Disambiguation: If a local type shadows a BCL type (e.g. `Process`, `Timer`, `Task`), use `global::System...`.\n"
        "10. Large Files & Refinement: Organize large test suites with `#region <FunctionName> Tests` blocks. During refinement, PRESERVE all existing passing tests.\n"
        "11. Output Format: Return ONLY valid, complete C# code within a single ```csharp ... ``` code block with balanced braces.\n"
        "12. IDisposable & Finalizers Safety: Never throw inside `Dispose(bool disposing)` when `disposing == false`; call `GC.SuppressFinalize(this)` in mock/subclass constructors."
    )

    def __init__(
        self,
        model_name: Optional[str] = None,
        provider: Optional[str] = None,
        model_client: Optional[CustomModelClient] = None,
    ):
        self.logger = get_logger()
        self.provider = provider or "custom"
        self.model_client = model_client or CustomModelClient(model_name=model_name)
        self.model_name = model_name or self.model_client.model_name

    def build_prompts(
        self,
        context: Dict[str, Any],
        critic_feedback: Optional[Dict[str, Any]] = None,
        previous_code: Optional[str] = None,
        memory_prompt: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Constructs the system and user prompts with token-budgeted dependencies."""
        file_name = context["file_name"]
        source_code = context["source_code"]
        source_namespace = context.get("namespace") or "Tests"
        test_namespace = context.get("test_namespace", f"{source_namespace}.Tests")
        dependencies_context = context.get("formatted_dependencies_context", "No additional dependencies.")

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
        optimized_source_code = build_optimized_target_code(
            source_code,
            prioritized_chunks,
            focus_mode=is_refinement,
        )

        critical_targets = [c.name for c in prioritized_chunks if c.priority_score >= 4]
        if critical_targets:
            self.logger.info(f"   [CHUNKER] Priority method targets for {file_name}: {', '.join(critical_targets)}")

        is_large_file = len(prioritized_chunks) > 4 or len(source_code) > 6000

        header_section = "\n".join([
            f"## Target File to Test: `{file_name}`",
            f"Source Namespace: `{source_namespace}`",
            f"Test Namespace (USE THIS EXACTLY): `{test_namespace}`\n",
            "### Priority Coverage Plan (Target Functions to Cover):\n" + (priority_blueprint or "Cover all public methods.") + "\n",
        ])
        target_code_section = f"### Target File Source Code:\n```csharp\n{optimized_source_code}\n```\n"
        deps_section = f"### Context & Resolved Dependencies (DTOs, Interfaces to Mock, Enums, DbContext):\n{dependencies_context}\n"

        extra_sections: List[str] = []
        if is_large_file:
            extra_sections.append(
                "### LARGE FILE NOTICE - SPLIT FUNCTION-BY-FUNCTION:\n"
                "This target class has multiple functions. Structure your unit tests function-by-function using `#region <FunctionName> Tests` blocks.\n"
                "Prioritize writing test methods for the highest-priority functions listed above. Keep all tests modular and self-contained.\n"
            )

        if memory_prompt:
            extra_sections.extend(["---", memory_prompt])

        if is_refinement:
            clean_previous_code = extract_csharp_code(previous_code) if previous_code else ""
            extra_sections.extend([
                "---",
                "## CRITIC FEEDBACK & EXISTING TEST CODE TO REFINE:",
                f"Status: {critic_feedback.get('status')}",
                f"Coverage achieved so far: {critic_feedback.get('coverage_pct', 0.0):.1f}%\n",
                f"Issues / Failure Details / Missing Lines:\n{critic_feedback.get('feedback_message', 'Please review and fix errors.')}\n",
                "### Existing Test Code:\n```csharp\n" + clean_previous_code + "\n```\n",
                "Please fix the compiler errors / failing tests and add missing test methods for uncovered branches. Preserve all existing working tests and output the COMPLETE updated C# test file.",
            ])
        else:
            extra_sections.append(
                "Generate the complete C# xUnit test file for this class now. Cover the high-priority methods first."
            )

        context_limit = _parse_int_env(["CONTEXT_LIMIT", "MAX_CONTEXT_TOKENS"], 32768)
        max_tokens_val = _parse_int_env(["MAX_OUTPUT_TOKENS", "MAX_TOKENS"], 16384)

        def assemble(dep_sec: str) -> str:
            return "\n".join([header_section, target_code_section, dep_sec, *extra_sections])

        user_prompt = assemble(deps_section)
        est_tokens = int((len(self.SYSTEM_PROMPT) + len(user_prompt)) / 3.5)

        if est_tokens > context_limit and dependencies_context:
            excess_chars = int((est_tokens - context_limit) * 3.5)
            available_dep_chars = max(1000, len(dependencies_context) - excess_chars)
            if len(dependencies_context) > available_dep_chars:
                trimmed_deps = dependencies_context[:available_dep_chars]
                if trimmed_deps.count("```") % 2 == 1:
                    trimmed_deps += "\n```"
                trimmed_deps += "\n\n// ... [Dependencies trimmed to fit CONTEXT_LIMIT]"
                deps_section = f"### Context & Resolved Dependencies (DTOs, Interfaces to Mock, Enums, DbContext):\n{trimmed_deps}\n"
                user_prompt = assemble(deps_section)
                est_tokens = int((len(self.SYSTEM_PROMPT) + len(user_prompt)) / 3.5)
                self.logger.info(f"   [CONTEXT LIMIT] Trimmed prompt dependencies to fit CONTEXT_LIMIT={context_limit} tokens.")

        return {
            "system_prompt": self.SYSTEM_PROMPT,
            "user_prompt": user_prompt,
            "est_tokens": est_tokens,
            "context_limit": context_limit,
            "max_tokens": max_tokens_val,
        }

    def generate_tests(
        self,
        context: Dict[str, Any],
        critic_feedback: Optional[Dict[str, Any]] = None,
        previous_code: Optional[str] = None,
        iteration: int = 1,
        memory_prompt: Optional[str] = None,
    ) -> str:
        """
        Generates or refines unit test code for the target C# file using `CustomModelClient`.
        """
        file_name = context["file_name"]
        prompt_bundle = self.build_prompts(
            context=context,
            critic_feedback=critic_feedback,
            previous_code=previous_code,
            memory_prompt=memory_prompt,
        )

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
            target_file=file_name,
            iteration=iteration,
            model_name=self.model_name,
            provider=self.provider,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            est_tokens=est_tokens,
        )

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

        log_ai_result_details(
            target_file=file_name,
            iteration=iteration,
            model_name=response.model or self.model_name,
            provider=self.provider,
            generated_code=extracted_code,
            elapsed_sec=response.elapsed_sec,
            raw_response=raw_content,
            usage=response.usage,
        )

        return extracted_code


__all__ = [
    "AuthorAgent",
    "ModelNotConfiguredError",
    "ModelRateLimitError",
    "extract_csharp_code",
]
