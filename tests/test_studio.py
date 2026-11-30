"""
Comprehensive Verification Suite for C# TestGen Studio
======================================================
Validates .NET 8 / .NET 10+ enforcement, C# lexical parsing, regex scanning,
chunking & prioritization, transitive context resolution, memory rollback,
critic parsing, author extraction, custom model blank stub, and Web UI server endpoints.
"""

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from testgen.agent_loop import TestGenLoop
from testgen.author import AuthorAgent, extract_csharp_code
from testgen.chunker import (
    build_optimized_target_code,
    extract_method_chunks,
    prioritize_methods,
    skeletonize_dependency,
)
from testgen.context import ContextBuilder
from testgen.critic import CriticAgent
from testgen.csharp_lexer import (
    count_braces,
    find_matching_brace,
    find_matching_paren,
    find_statement_end,
    mask_comments_and_strings,
)
from testgen.dotnet import is_supported_tfm, parse_tfm_major, select_supported_tfm
from testgen.memory import FileIterationMemory
from testgen.model_client import (
    CustomModelClient,
    ModelNotConfiguredError,
    ModelRateLimitError,
    ModelResponse,
)
from testgen.scaffold import add_package_if_missing, detect_target_framework, get_efcore_version
from testgen.scanner import (
    build_symbol_table,
    extract_file_info,
    is_test_project,
    scan_project_regex,
)
from testgen.state import StateTracker
import ui_server


class TestDotnetCompatibility(unittest.TestCase):
    def test_supported_tfms_only_net8_and_net10_plus(self):
        self.assertTrue(is_supported_tfm("net8.0"))
        self.assertTrue(is_supported_tfm("net8.0-windows"))
        self.assertTrue(is_supported_tfm("net10.0"))
        self.assertTrue(is_supported_tfm("net10.0-linux"))
        self.assertTrue(is_supported_tfm("net11.0"))

        self.assertFalse(is_supported_tfm("net9.0"))
        self.assertFalse(is_supported_tfm("net7.0"))
        self.assertFalse(is_supported_tfm("net6.0"))
        self.assertFalse(is_supported_tfm("netcoreapp3.1"))
        self.assertFalse(is_supported_tfm("netstandard2.0"))
        self.assertFalse(is_supported_tfm("net48"))

    def test_select_supported_tfm_skips_net9_and_older(self):
        with patch("testgen.dotnet.get_supported_installed_sdks", return_value=[(8, 0, "8.0.408"), (10, 0, "10.0.100")]):
            self.assertEqual(select_supported_tfm(["net6.0", "net8.0", "net9.0"]), "net8.0")
            self.assertEqual(select_supported_tfm(["net8.0", "net9.0", "net10.0"]), "net10.0")
            self.assertIsNone(select_supported_tfm(["net7.0", "net9.0"]))

    def test_detect_target_framework_rejects_unsupported_csproj(self):
        with tempfile.TemporaryDirectory() as tmp:
            csproj = Path(tmp) / "Legacy.csproj"
            csproj.write_text('<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net9.0</TargetFramework></PropertyGroup></Project>', encoding="utf-8")
            with self.assertRaises(ValueError):
                detect_target_framework(csproj)

            csproj8 = Path(tmp) / "App8.csproj"
            csproj8.write_text('<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup></Project>', encoding="utf-8")
            self.assertEqual(detect_target_framework(csproj8), "net8.0")
            self.assertEqual(parse_tfm_major("net10.0-windows"), 10)
            self.assertEqual(get_efcore_version(csproj8, "net10.0"), None)

    def test_add_package_if_missing_case_insensitive(self):
        with tempfile.TemporaryDirectory() as tmp:
            csproj = Path(tmp) / "Tests.csproj"
            csproj.write_text('<Project><ItemGroup><PackageReference Include="Moq" Version="4.20.72" /></ItemGroup></Project>', encoding="utf-8")
            with patch("testgen.scaffold.run") as mock_run:
                add_package_if_missing(csproj, "Moq")
                mock_run.assert_not_called()


class TestCSharpLexer(unittest.TestCase):
    def test_handles_escaped_backslashes_verbatim_raw_and_interpolated_strings(self):
        code = (
            'public class Foo {\n'
            '  // { fake brace in comment\n'
            '  string path = "C:\\\\";\n'
            '  string verb = @"has ""{"" braces";\n'
            '  string raw = """\n'
            '    { "json": "value" }\n'
            '  """;\n'
            '  string interp = $"val={dict["k"]}";\n'
            '  char ch = \'{\';\n'
            '  public int Run() { return 1; }\n'
            '}'
        )
        open_idx = code.index("{")
        close_idx = find_matching_brace(code, open_idx)
        self.assertEqual(close_idx, len(code) - 1)
        o, c = count_braces(code)
        self.assertEqual((o, c), (2, 2))

    def test_find_matching_paren_and_statement_end(self):
        sig = 'void M(CancellationToken ct = default(CancellationToken), string s = "(a)") => Foo(";");'
        open_p = sig.index("(")
        close_p = find_matching_paren(sig, open_p)
        self.assertEqual(sig[open_p : close_p + 1], '(CancellationToken ct = default(CancellationToken), string s = "(a)")')
        arrow = sig.index("=>")
        semi = find_statement_end(sig, arrow + 2)
        self.assertEqual(semi, len(sig) - 1)

    def test_mask_preserves_offsets_and_newlines(self):
        src = 'var a = "hello";\n// class Fake {}\nclass Real {}'
        masked = mask_comments_and_strings(src)
        self.assertEqual(len(masked), len(src))
        self.assertEqual(masked.count("\n"), src.count("\n"))
        self.assertNotIn("Fake", masked)
        self.assertIn("Real", masked)


class TestScannerAndChunker(unittest.TestCase):
    def test_regex_scanner_modern_csharp_and_nested_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ComplexService.cs"
            p.write_text(
                """using System;
namespace Demo.Services;

// public class CommentedOut { public void Nope() {} }

public class ComplexService(IRepo repo) : IComplexService
{
    public required string Name { get; init; }
    public int Count { get { return _count; } set { _count = value; } }
    private int _count;

    public (bool Ok, string Error) Validate(CancellationToken ct = default(CancellationToken))
    {
        if (string.IsNullOrEmpty(Name)) return (false, "missing {braces}");
        return (true, "");
    }

    public string Format() => ";";

    private class InnerHelper
    {
        public void ShouldNotLeakToOuter() { }
    }
}

public enum Status { Active = 1, Inactive = 2 }
""",
                encoding="utf-8",
            )
            info = extract_file_info(p, project_dir=Path(tmp))
            self.assertEqual(info["namespace"], "Demo.Services")
            self.assertEqual(info["relative_path"], "ComplexService.cs")
            types = {t["name"]: t for t in info["types"]}
            self.assertIn("ComplexService", types)
            self.assertIn("InnerHelper", types)
            self.assertIn("Status", types)

            outer = types["ComplexService"]
            self.assertEqual(outer["constructors"][0]["style"], "primary")
            prop_names = {pr["name"] for pr in outer["properties"]}
            self.assertEqual(prop_names, {"Name", "Count"})
            method_names = [m["name"] for m in outer["methods"]]
            self.assertEqual(method_names, ["Validate", "Format"])
            self.assertNotIn("ShouldNotLeakToOuter", method_names)

            enum_members = {em["name"]: em["value"] for em in types["Status"]["enum_members"]}
            self.assertEqual(enum_members, {"Active": "1", "Inactive": "2"})

    def test_scan_mock_project_and_symbol_table(self):
        manifest = scan_project_regex("mock_project")
        self.assertEqual(len(manifest["projects"]), 1)
        proj = manifest["projects"][0]
        self.assertEqual(proj["project_name"], "MockCommerce")
        self.assertTrue(proj["dotnet_supported"])
        self.assertIn("MockCommerce.Services.PaymentService", manifest["symbol_table"])
        self.assertIn("PaymentService", manifest["symbol_table"])
        self.assertFalse(is_test_project(Path("mock_project/MockCommerce/MockCommerce.csproj")))
        self.assertTrue(is_test_project(Path("mock_project/tests/MockCommerce.Tests/MockCommerce.Tests.csproj")))

    def test_symbol_table_merges_partial_classes(self):
        projects = [
            {
                "project_name": "App",
                "files": [
                    {
                        "path": "Part1.cs",
                        "namespace": "App",
                        "types": [{
                            "kind": "class", "name": "Svc", "bases": [], "constructors": [],
                            "properties": [], "fields": [], "enum_members": [],
                            "methods": [{"modifiers": "public", "return_type": "void", "name": "A", "params": ""}],
                        }],
                    },
                    {
                        "path": "Part2.cs",
                        "namespace": "App",
                        "types": [{
                            "kind": "class", "name": "Svc", "bases": [], "constructors": [],
                            "properties": [], "fields": [], "enum_members": [],
                            "methods": [{"modifiers": "public", "return_type": "void", "name": "B", "params": ""}],
                        }],
                    },
                ],
            }
        ]
        sym = build_symbol_table(projects)
        self.assertEqual(len(sym["App.Svc"]["methods"]), 2)
        self.assertEqual(len(sym["Svc"]["methods"]), 2)

    def test_chunker_resets_priority_and_skeletonizes_service_with_dbcontext(self):
        src = (
            "public class Svc {\n"
            "  private readonly AppDbContext _db;\n"
            "  public Svc(AppDbContext db) { _db = db; }\n"
            "  public int Simple(int x) { return x + 1; }\n"
            "  public int Branchy(int x) {\n"
            "    if (x < 0) return -1;\n"
            "    if (x == 0) return 0;\n"
            "    if (x > 10) return 10;\n"
            "    if (x > 5) return 5;\n"
            "    return x;\n"
            "  }\n"
            "}\n"
        )
        chunks = extract_method_chunks(src, class_name="Svc")
        self.assertEqual([c.name for c in chunks], ["Simple", "Branchy"])

        # Iteration 2: Simple has uncovered line -> promoted to CRITICAL (5)
        ranked = prioritize_methods(chunks, uncovered_lines=[4])
        simple = next(c for c in ranked if c.name == "Simple")
        self.assertEqual(simple.priority_score, 5)

        # Iteration 3: Simple is now covered -> MUST reset back to base score (1)
        ranked2 = prioritize_methods(chunks, uncovered_lines=[])
        simple2 = next(c for c in ranked2 if c.name == "Simple")
        self.assertEqual(simple2.priority_score, 1)
        self.assertEqual(simple2.priority_label, "TRIVIAL")

        # Exact span replacement in focus mode
        ranked_focus = prioritize_methods(chunks, uncovered_lines=[6])
        opt = build_optimized_target_code(src, ranked_focus, focus_mode=True)
        self.assertIn("if (x < 0) return -1;", opt)

        # Skeletonize a service that injects AppDbContext (must NOT misclassify as DbContext!)
        long_service = "\n".join([f"// line {i}" for i in range(30)]) + "\n" + src
        skel = skeletonize_dependency(long_service, "class", "Svc")
        self.assertIn("Svc(AppDbContext db);", skel)
        self.assertIn("int Simple(int x);", skel)
        self.assertNotIn("Model configuration omitted", skel)


class TestContextAuthorMemoryCritic(unittest.TestCase):
    def test_context_transitive_dependencies_and_fence_closing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            svc_path = root / "OrderService.cs"
            iface_path = root / "IOrderRepo.cs"
            dto_path = root / "OrderDto.cs"
            enum_path = root / "OrderStatus.cs"

            enum_path.write_text("namespace App.Models;\npublic enum OrderStatus { Pending, Paid }", encoding="utf-8")
            dto_path.write_text("namespace App.Models;\npublic class OrderDto { public OrderStatus Status { get; set; } }", encoding="utf-8")
            iface_path.write_text("namespace App.Repos;\nusing App.Models;\npublic interface IOrderRepo { OrderDto Get(int id); }", encoding="utf-8")
            svc_path.write_text("namespace App.Services;\nusing App.Repos;\npublic class OrderService(IOrderRepo repo) { public void Run() { var x = repo.Get(1); } }", encoding="utf-8")
            csproj = root / "App.csproj"
            csproj.write_text('<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup></Project>', encoding="utf-8")

            manifest = scan_project_regex(str(root))
            builder = ContextBuilder(manifest)
            ctx = builder.build_prompt_context("OrderService.cs")
            deps = ctx["resolved_dependencies"]
            self.assertIn("IOrderRepo", deps)
            self.assertIn("OrderDto", deps)
            self.assertIn("OrderStatus", deps)

    def test_extract_csharp_code_preserves_json_braces_and_endregion(self):
        raw = (
            "Here are your tests:\n"
            "```csharp\n"
            "using Xunit;\n"
            "namespace Foo.Tests;\n"
            "public class BarTest\n"
            "{\n"
            "    #region Test\n"
            "    [Fact]\n"
            "    public void ParsesJson()\n"
            "    {\n"
            "        var json = \"{\\\"k\\\": 1}\";\n"
            "        Assert.Contains(\"{\", json);\n"
            "    }\n"
            "    #endregion\n"
            "}\n"
            "```\n"
            "Hope this helps!"
        )
        extracted = extract_csharp_code(raw)
        self.assertNotIn("AUTO-REPAIR", extracted)
        self.assertTrue(extracted.endswith("}"))
        self.assertIn("#endregion", extracted)

    def test_author_prompt_trim_keeps_source_code_intact(self):
        author = AuthorAgent()
        ctx = {
            "file_name": "Target.cs",
            "namespace": "App",
            "test_namespace": "App.Tests",
            "source_code": "public class Target { public int UniqueMarkerMethod() => 42; }",
            "formatted_dependencies_context": "// dep\n" * 5000,
            "types": [{"name": "Target"}],
        }
        with patch.dict(os.environ, {"CONTEXT_LIMIT": "1000"}):
            prompts = author.build_prompts(ctx)
        self.assertIn("UniqueMarkerMethod", prompts["user_prompt"])
        self.assertIn("[Dependencies trimmed to fit CONTEXT_LIMIT]", prompts["user_prompt"])

    def test_custom_model_client_unconfigured_and_http_contract(self):
        with patch.dict(os.environ, {"CUSTOM_MODEL_BASE_URL": "", "CUSTOM_MODEL_API_KEY": ""}, clear=False):
            unconfigured = CustomModelClient()
            self.assertFalse(unconfigured.is_configured())
            with self.assertRaises(ModelNotConfiguredError):
                unconfigured.generate("sys", "user")

            author = AuthorAgent(model_client=unconfigured)
            with self.assertRaises(ModelNotConfiguredError):
                author.generate_tests({
                    "file_name": "OrderDto.cs",
                    "namespace": "MockCommerce.Models",
                    "test_namespace": "MockCommerce.Tests.Models",
                    "source_code": "public class OrderDto {}",
                    "types": [{"name": "OrderDto"}],
                })

        configured = CustomModelClient(
            model_name="custom-test-model",
            base_url="https://mock-llm.local/v1/chat/completions",
            api_key="test-jwt-token",
            verify_ssl=False,
            use_proxy=False,
        )
        self.assertTrue(configured.is_configured())
        self.assertFalse(configured.use_proxy)
        self.assertEqual(configured.endpoint, "https://mock-llm.local/v1/chat/completions")

        # Content response
        ok_body = json.dumps({
            "model": "custom-test-model",
            "choices": [{"message": {"content": "```csharp\npublic class ATest {}\n```"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        })
        with patch.object(configured, "_post_json", return_value=(200, ok_body)) as mock_post:
            res = configured.generate("sys-p", "user-p")
            sent_payload = json.loads(mock_post.call_args[0][0])
            self.assertEqual(sent_payload["model"], "custom-test-model")
            self.assertEqual(sent_payload["temperature"], 0.1)
            self.assertEqual(sent_payload["messages"][0]["content"], "sys-p")
            self.assertEqual(sent_payload["messages"][1]["content"], "user-p")
            self.assertIn("ATest", res.content)
            self.assertEqual(res.usage["total_tokens"], 15)

        # Fallback to reasoning when content is empty
        reasoning_body = json.dumps({"choices": [{"message": {"content": "", "reasoning": "fallback-code"}}]})
        with patch.object(configured, "_post_json", return_value=(200, reasoning_body)):
            res2 = configured.generate("sys-p", "user-p")
            self.assertEqual(res2.content, "fallback-code")

        # HTTP 429 raises ModelRateLimitError
        with patch.object(configured, "_post_json", return_value=(429, "rate limited")):
            with self.assertRaises(ModelRateLimitError):
                configured.generate("sys-p", "user-p")

    def test_memory_rollback_notice_matches_actual_rollback(self):
        mem = FileIterationMemory("Foo.cs")
        mem.record_iteration(1, "// v1", {"status": "LOW_COVERAGE", "coverage_pct": 80.0, "passed": True, "test_counts": {"total": 4, "passed": 4, "failed": 0}})
        mem.record_iteration(2, "// v2", {"status": "COMPILE_ERROR", "coverage_pct": 0.0, "passed": False, "test_counts": {"total": 0, "passed": 0, "failed": 0}, "compile_errors": ["CS1002"]})
        base = mem.get_base_code_for_next_iteration("// v2")
        self.assertEqual(base, "// v1")
        prompt = mem.format_memory_prompt()
        self.assertIn("ROLLED BACK to Iteration 1", prompt)

        # No rollback case
        mem2 = FileIterationMemory("Bar.cs")
        mem2.record_iteration(1, "// v1", {"status": "LOW_COVERAGE", "coverage_pct": 60.0, "passed": True, "test_counts": {"total": 2, "passed": 2, "failed": 0}})
        mem2.record_iteration(2, "// v2", {"status": "LOW_COVERAGE", "coverage_pct": 75.0, "passed": True, "test_counts": {"total": 3, "passed": 3, "failed": 0}})
        base2 = mem2.get_base_code_for_next_iteration("// v2")
        self.assertEqual(base2, "// v2")
        self.assertNotIn("ROLLED BACK", mem2.format_memory_prompt())

    def test_critic_coverage_does_not_inflate_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            res_dir = Path(tmp)
            cov_xml = res_dir / "coverage.cobertura.xml"
            cov_xml.write_text(
                '<?xml version="1.0" encoding="utf-8"?>'
                '<coverage line-rate="0.95"><packages><package><classes>'
                '<class name="Other.Service" filename="/app/OtherService.cs"><lines>'
                '<line number="10" hits="5" />'
                '</lines></class>'
                '</classes></package></packages></coverage>',
                encoding="utf-8",
            )
            critic = CriticAgent(Path(tmp) / "Tests.csproj")
            cov = critic._parse_coverage(res_dir, "TargetService.cs")
            self.assertEqual(cov["coverage_pct"], 0.0)
            self.assertEqual(cov["total_lines"], 0)

    def test_state_tracker_thread_safe_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            test_file = Path(tmp) / "OrderTest.cs"
            test_file.write_text("public class OrderTest { [Fact] public void T() {} }\n" + "// pad\n" * 5, encoding="utf-8")
            tracker = StateTracker(str(state_path))
            tracker.record_file_result("Proj", "Order.cs", {
                "status": "SUCCESS", "coverage_pct": 95.0, "iterations": 1, "test_file": str(test_file),
            })
            self.assertTrue(tracker.is_completed("Proj", "Order.cs", min_coverage=90.0))
            self.assertEqual(tracker.get_summary("Proj")["succeeded"], 1)


class TestUIServer(unittest.TestCase):
    def _invoke_handler(self, method: str, path: str, body: dict = None) -> tuple[int, dict]:
        raw_body = json.dumps(body).encode("utf-8") if body is not None else b""
        handler = ui_server.StudioHandler.__new__(ui_server.StudioHandler)
        handler.path = path
        handler.request_version = "HTTP/1.1"
        handler.headers = {"Origin": "http://127.0.0.1:5000", "Content-Length": str(len(raw_body))}
        handler.rfile = io.BytesIO(raw_body)
        handler.wfile = io.BytesIO()
        status_holder = {}
        handler.send_response = lambda code, msg=None: status_holder.setdefault("code", code)
        handler.send_header = lambda k, v: None
        handler.end_headers = lambda: None
        handler.send_error = lambda code, msg=None: status_holder.setdefault("code", code)
        if method == "GET":
            handler.do_GET()
        else:
            handler.do_POST()
        raw_out = handler.wfile.getvalue().decode("utf-8")
        return status_holder["code"], json.loads(raw_out) if raw_out else {}

    def test_ui_server_endpoints_and_semaphore_safety(self):
        code, cfg = self._invoke_handler("GET", "/api/config")
        self.assertEqual(code, 200)
        self.assertEqual(set(cfg.keys()), {"project_root"})

        code, prov = self._invoke_handler("GET", "/api/providers/models")
        self.assertEqual(code, 200)
        self.assertEqual(prov["default_provider"], "custom")
        self.assertIn("custom", prov["providers"])
        self.assertTrue(prov["providers"]["custom"]["available"])
        self.assertEqual(prov["providers"]["custom"]["default_model"], "Qwen3.5-122B-A10B")

        # Cursor-based log streaming
        seq = ui_server.add_log("hello-cursor", "info")
        code, log_resp = self._invoke_handler("GET", f"/api/logs?since={seq - 1}")
        self.assertEqual(code, 200)
        self.assertTrue(any(l["msg"] == "hello-cursor" for l in log_resp["lines"]))

        # Invalid numeric parameters must return 400 and NEVER leak GEN_SEMAPHORE
        with tempfile.TemporaryDirectory() as tmp:
            orig_cwd = os.getcwd()
            os.chdir(tmp)
            try:
                Path("scan_output.json").write_text(json.dumps({"root": tmp, "projects": []}), encoding="utf-8")
                for _ in range(4):
                    code, _ = self._invoke_handler("POST", "/api/testgen/single", {"file_name": "Foo.cs", "coverage": "bad"})
                    self.assertEqual(code, 400)
                acquired1 = ui_server.GEN_SEMAPHORE.acquire(blocking=False)
                acquired2 = ui_server.GEN_SEMAPHORE.acquire(blocking=False)
                self.assertTrue(acquired1 and acquired2)
                ui_server.GEN_SEMAPHORE.release()
                ui_server.GEN_SEMAPHORE.release()
            finally:
                os.chdir(orig_cwd)


if __name__ == "__main__":
    unittest.main(verbosity=2)
