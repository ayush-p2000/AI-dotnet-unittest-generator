"""
Verification Suite for Deterministic Roslyn-First, Two-Agent TestGen Pipeline
=============================================================================
Validates Phases 1–6 (including real RoslynScanner CSharpCompilation indexing,
global:: collision detection, offline preflight, Cobertura scoping, deterministic
scaffolding, per-[Fact] salvaging & locking, checkpointing, and final reports).
"""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from testgen.model_client import CustomModelClient, ModelResponse
from testgen.roslyn_pipeline.agents import (
    MAX_PROMPT_CHARS,
    BuildAndCoverageAgent,
    TestGeneratorAgent,
    build_method_prompt,
)
from testgen.roslyn_pipeline.coverage import (
    CoverageSnapshot,
    MethodWorkItem,
    build_coverlet_scope_filters,
    build_work_queue,
    parse_cobertura_xml,
)
from testgen.roslyn_pipeline.indexer import (
    parse_test_methods_roslyn,
    remove_test_methods_roslyn,
    run_roslyn_index,
)
from testgen.roslyn_pipeline.preflight import (
    LOCKED_TEST_PACKAGES,
    PreflightError,
    sync_project_references,
    verify_locked_packages_offline,
)
from testgen.roslyn_pipeline.reporter import (
    PipelineCheckpoint,
    generate_coverage_reports,
)
from testgen.roslyn_pipeline.scaffolder import (
    AGENT_ANCHOR,
    inject_methods_at_anchor,
    scaffold_target_test_file,
)


def _create_synthetic_solution(root: Path) -> dict:
    """Creates a realistic multi-project .NET 10 solution with BL, Api, ViewModels, Common library, and UnitTests."""
    common_dir = root / "Library" / "Demo.Common"
    vm_dir = root / "src" / "Demo.ViewModels"
    bl_dir = root / "src" / "Demo.BL"
    api_dir = root / "src" / "Demo.Api"
    test_dir = root / "src" / "Demo.UnitTests"
    for d in (common_dir, vm_dir, bl_dir, api_dir, test_dir):
        d.mkdir(parents=True, exist_ok=True)

    common_csproj = common_dir / "Demo.Common.csproj"
    common_csproj.write_text(
        '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net10.0</TargetFramework></PropertyGroup></Project>',
        encoding="utf-8",
    )
    (common_dir / "IOrderRepository.cs").write_text(
        "namespace Demo.Common;\n"
        "public interface IOrderRepository { Task<string?> FindAsync(int id, CancellationToken ct = default); }\n"
        "public sealed class AppSettings { public string Currency { get; set; } = \"USD\"; }\n"
        "public enum OrderStatus { Pending = 0, Completed = 1 }\n",
        encoding="utf-8",
    )

    vm_csproj = vm_dir / "Demo.ViewModels.csproj"
    vm_csproj.write_text(
        '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net10.0</TargetFramework></PropertyGroup></Project>',
        encoding="utf-8",
    )
    (vm_dir / "Order.cs").write_text(
        "namespace Demo.ViewModels;\n"
        "public class Order { public int Id { get; set; } public string Code { get; set; } = \"\"; }\n",
        encoding="utf-8",
    )

    bl_csproj = bl_dir / "Demo.BL.csproj"
    bl_csproj.write_text(
        '<Project Sdk="Microsoft.NET.Sdk">\n'
        '  <PropertyGroup><TargetFramework>net10.0</TargetFramework><Nullable>enable</Nullable></PropertyGroup>\n'
        '  <ItemGroup>\n'
        '    <ProjectReference Include="..\\Demo.ViewModels\\Demo.ViewModels.csproj" />\n'
        '    <ProjectReference Include="..\\..\\Library\\Demo.Common\\Demo.Common.csproj" />\n'
        '  </ItemGroup>\n'
        '</Project>',
        encoding="utf-8",
    )
    (bl_dir / "Order.cs").write_text(
        "namespace Demo.BL;\n"
        "public class Order { public int Id { get; set; } public decimal Total { get; set; } }\n",
        encoding="utf-8",
    )
    (bl_dir / "AppDbContext.cs").write_text(
        "namespace Demo.BL;\n"
        "public class DbContext { }\n"
        "public class AppDbContext : DbContext { public AppDbContext(object opts) { } }\n",
        encoding="utf-8",
    )
    (bl_dir / "OrderService.cs").write_text(
        "using System;\n"
        "using System.Threading;\n"
        "using System.Threading.Tasks;\n"
        "using Demo.Common;\n"
        "namespace Demo.BL;\n"
        "public interface IConfiguration { string? this[string key] { get; } }\n"
        "public interface IOptions<T> { T Value { get; } }\n"
        "public interface ILogger<T> { }\n"
        "public interface IHttpClientFactory { System.Net.Http.HttpClient CreateClient(string name); }\n"
        "public class OrderService\n"
        "{\n"
        "    private readonly IOrderRepository _repo;\n"
        "    private readonly AppDbContext _db;\n"
        "    private readonly IConfiguration _config;\n"
        "    private readonly IOptions<AppSettings> _opts;\n"
        "    private readonly ILogger<OrderService> _logger;\n"
        "    private readonly IHttpClientFactory _httpFactory;\n"
        "    public OrderService(IOrderRepository repo, AppDbContext db, IConfiguration config, IOptions<AppSettings> opts, ILogger<OrderService> logger, IHttpClientFactory httpFactory)\n"
        "    {\n"
        "        ArgumentNullException.ThrowIfNull(repo);\n"
        "        _repo = repo;\n"
        "        _db = db;\n"
        "        _config = config;\n"
        "        _opts = opts;\n"
        "        _logger = logger;\n"
        "        _httpFactory = httpFactory;\n"
        "    }\n"
        "    public async Task<string> CreateOrder(int id, decimal amount, CancellationToken ct = default)\n"
        "    {\n"
        "        try\n"
        "        {\n"
        "            if (id <= 0)\n"
        "            {\n"
        "                return \"invalid\";\n"
        "            }\n"
        "            else\n"
        "            {\n"
        "                var found = await _repo.FindAsync(id, ct) ?? \"missing\";\n"
        "                var norm = NormalizeAmount(amount);\n"
        "                return found + \":\" + norm;\n"
        "            }\n"
        "        }\n"
        "        catch (InvalidOperationException)\n"
        "        {\n"
        "            return \"error\";\n"
        "        }\n"
        "    }\n"
        "    private string NormalizeAmount(decimal amount)\n"
        "    {\n"
        "        return amount switch\n"
        "        {\n"
        "            <= 0 => \"zero\",\n"
        "            _ => amount.ToString(),\n"
        "        };\n"
        "    }\n"
        "}\n"
        "internal class InternalOnlyService\n"
        "{\n"
        "    public int Secret() => 42;\n"
        "}\n"
        "public static class ExternalHelper { public static int Compute(int x) => x + 1; }\n"
        "public class LegacyStaticCaller\n"
        "{\n"
        "    public int Run(int x) => ExternalHelper.Compute(x);\n"
        "}\n"
        "public static class ServiceCollectionExtensions\n"
        "{\n"
        "    public static object AddDemo(this IServiceCollection s) => s;\n"
        "}\n"
        "public interface IServiceCollection { }\n",
        encoding="utf-8",
    )

    api_csproj = api_dir / "Demo.Api.csproj"
    api_csproj.write_text(
        '<Project Sdk="Microsoft.NET.Sdk">\n'
        '  <PropertyGroup><TargetFramework>net10.0</TargetFramework><Nullable>enable</Nullable></PropertyGroup>\n'
        '  <ItemGroup><ProjectReference Include="..\\Demo.BL\\Demo.BL.csproj" /></ItemGroup>\n'
        '</Project>',
        encoding="utf-8",
    )
    (api_dir / "Program.cs").write_text(
        "namespace Demo.Api; public class Program { public static void Main() {} }\n",
        encoding="utf-8",
    )
    (api_dir / "OrdersController.cs").write_text(
        "using Demo.BL;\n"
        "namespace Demo.Api;\n"
        "public class ControllerBase\n"
        "{\n"
        "    public object? HttpContext { get; set; }\n"
        "    public object? User { get; set; }\n"
        "    public FakeModelState ModelState { get; } = new();\n"
        "}\n"
        "public class FakeModelState { public bool IsValid { get; set; } = true; }\n"
        "public class OrdersController : ControllerBase\n"
        "{\n"
        "    private readonly OrderService _svc;\n"
        "    public OrdersController(OrderService svc) { _svc = svc; }\n"
        "    public string Get(int id)\n"
        "    {\n"
        "        if (!ModelState.IsValid) return \"bad\";\n"
        "        var _ = HttpContext;\n"
        "        var __ = User;\n"
        "        return id.ToString();\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )

    test_csproj = test_dir / "Demo.UnitTests.csproj"
    test_csproj.write_text(
        '<Project Sdk="Microsoft.NET.Sdk">\n'
        '  <PropertyGroup><TargetFramework>net10.0</TargetFramework><ImplicitUsings>enable</ImplicitUsings><Nullable>enable</Nullable></PropertyGroup>\n'
        '  <ItemGroup><ProjectReference Include="..\\Demo.BL\\Demo.BL.csproj" /></ItemGroup>\n'
        '</Project>',
        encoding="utf-8",
    )
    (test_dir / "OrderServiceTests.cs").write_text(
        "using Demo.BL;\n"
        "namespace Demo.UnitTests;\n"
        "public class FactAttribute : System.Attribute {}\n"
        "public class OrderServiceTests\n"
        "{\n"
        "    [Fact]\n"
        "    public void Smoke() { OrderService? s = null; _ = s; }\n"
        "}\n",
        encoding="utf-8",
    )

    return {
        "root": root,
        "common_csproj": common_csproj,
        "vm_csproj": vm_csproj,
        "bl_csproj": bl_csproj,
        "api_csproj": api_csproj,
        "test_csproj": test_csproj,
    }


class TestRoslynPipeline(unittest.TestCase):
    def test_phase1_transitive_sync_and_offline_package_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            sol = _create_synthetic_solution(Path(tmp))
            bl_before = sol["bl_csproj"].read_text(encoding="utf-8")

            added = sync_project_references(sol["test_csproj"], [sol["api_csproj"], sol["bl_csproj"]])
            # Production csproj must NEVER be modified
            self.assertEqual(sol["bl_csproj"].read_text(encoding="utf-8"), bl_before)
            self.assertTrue(any("Demo.Api.csproj" in a for a in added))
            self.assertTrue(any("Demo.ViewModels.csproj" in a for a in added))
            self.assertTrue(any("Demo.Common.csproj" in a for a in added))

            # Missing assets & packages MUST halt immediately with PreflightError
            with self.assertRaises(PreflightError) as ctx:
                verify_locked_packages_offline(sol["test_csproj"])
            self.assertIn("project.assets.json", str(ctx.exception))
            self.assertIn("Moq", str(ctx.exception))

            # Passing offline check when exact locked versions exist in assets + cache
            fake_cache = Path(tmp) / "nuget_cache"
            pkg_refs_xml = []
            assets_libs = {}
            for name, ver in LOCKED_TEST_PACKAGES.items():
                pkg_refs_xml.append(f'    <PackageReference Include="{name}" Version="{ver}" />')
                assets_libs[f"{name}/{ver}"] = {"type": "package"}
                (fake_cache / name.lower() / ver).mkdir(parents=True, exist_ok=True)

            sol["test_csproj"].write_text(
                '<Project Sdk="Microsoft.NET.Sdk"><ItemGroup>\n'
                + "\n".join(pkg_refs_xml)
                + "\n</ItemGroup></Project>",
                encoding="utf-8",
            )
            obj_dir = sol["test_csproj"].parent / "obj"
            obj_dir.mkdir(exist_ok=True)
            (obj_dir / "project.assets.json").write_text(
                json.dumps({"packageFolders": {str(fake_cache): {}}, "libraries": assets_libs}),
                encoding="utf-8",
            )
            verified = verify_locked_packages_offline(sol["test_csproj"])
            self.assertEqual(verified["Moq"], "4.20.72")
            self.assertEqual(verified["xunit.analyzers"], "1.17.0")
            self.assertEqual(verified["coverlet.msbuild"], "6.0.4")

            # Flex mode accepts alternate cached versions for arbitrary .NET 10 repos (still strictly offline)
            (fake_cache / "xunit" / "2.9.3").mkdir(parents=True, exist_ok=True)
            assets_libs["xunit/2.9.3"] = {"type": "package"}
            (obj_dir / "project.assets.json").write_text(
                json.dumps({"packageFolders": {str(fake_cache): {}}, "libraries": assets_libs}),
                encoding="utf-8",
            )
            flex_verified = verify_locked_packages_offline(sol["test_csproj"], strict_locked=False)
            self.assertEqual(flex_verified["xunit"], "2.9.3")
            self.assertEqual(flex_verified["Moq"], "4.20.72")

    def test_phase2_and_phase4_real_roslyn_index_and_scaffolder(self):
        with tempfile.TemporaryDirectory() as tmp:
            sol = _create_synthetic_solution(Path(tmp))
            sync_project_references(sol["test_csproj"], [sol["api_csproj"], sol["bl_csproj"]])

            idx = run_roslyn_index(sol["test_csproj"])
            self.assertIn("Demo.BL", idx["coverage_assemblies"])
            self.assertIn("Demo.Api", idx["coverage_assemblies"])
            self.assertIn("Demo.ViewModels", idx["excluded_assemblies"])
            self.assertIn("Demo.Common", idx["excluded_assemblies"])

            # Collision detection for BL.Order vs ViewModels.Order
            self.assertIn("Order", idx["short_name_collisions"])
            self.assertIn("global::Demo.BL.Order", idx["short_name_collisions"]["Order"])
            self.assertIn("global::Demo.ViewModels.Order", idx["short_name_collisions"]["Order"])

            # Exemptions (Internal without IVT, Program.cs, DI extension, pure DTO)
            exempt_names = {e["class_name"] for e in idx["exemptions"]}
            self.assertTrue(any("InternalOnlyService" in n for n in exempt_names))
            self.assertTrue(any("Program" in n for n in exempt_names))
            self.assertTrue(any("ServiceCollectionExtensions" in n for n in exempt_names))

            targets = {t["name"]: t for t in idx["target_classes"]}
            self.assertIn("OrderService", targets)
            self.assertIn("OrdersController", targets)

            order_svc = targets["OrderService"]
            di_kinds = {p["name"]: p["di_kind"] for p in order_svc["selected_constructor"]["parameters"]}
            self.assertEqual(di_kinds["repo"], "interface")
            self.assertEqual(di_kinds["db"], "db_context")
            self.assertEqual(di_kinds["config"], "configuration")
            self.assertEqual(di_kinds["opts"], "options")
            self.assertEqual(di_kinds["logger"], "logger")
            self.assertEqual(di_kinds["httpFactory"], "http_client_factory")
            self.assertIn("repo", order_svc["selected_constructor"]["null_guard_params"])

            create_order = next(m for m in order_svc["methods"] if m["name"] == "CreateOrder")
            self.assertIn("NormalizeAmount", create_order["called_private_helpers"])
            branch_kinds = {b["kind"] for b in create_order["branch_checklist"]}
            self.assertTrue({"if", "else", "null_coalesce", "try_catch", "early_return"}.issubset(branch_kinds))

            # Static blocker detected
            legacy = targets["LegacyStaticCaller"]
            run_m = next(m for m in legacy["methods"] if m["name"] == "Run")
            self.assertTrue(any("ExternalHelper.Compute" in b for b in run_m["static_blockers"]))

            # Controller flags
            ctrl = targets["OrdersController"]
            self.assertTrue(ctrl["is_controller"])
            self.assertTrue(ctrl["uses_http_context"])
            self.assertTrue(ctrl["uses_model_state"])
            self.assertTrue(ctrl["uses_user_principal"])

            # Existing test matched via Roslyn SemanticModel
            self.assertTrue(any(m["test_class_fqn"].endswith("OrderServiceTests") and m["verified_by_roslyn"]
                                for m in order_svc["existing_test_matches"]))

            # Phase 4: Deterministic Scaffolding
            sc = scaffold_target_test_file(sol["test_csproj"], order_svc)
            sc_code = sc["file_path"].read_text(encoding="utf-8")
            self.assertIn("AutoGenerated", str(sc["file_path"]))
            self.assertIn("UseInMemoryDatabase", sc_code)
            self.assertIn(": IDisposable", sc_code)
            self.assertIn("AddInMemoryCollection(_configData)", sc_code)
            self.assertIn("Options.Create(", sc_code)
            self.assertIn("HttpMessageHandler", sc_code)
            self.assertIn("Constructor_WhenRepoIsNull_ThrowsArgumentNullException", sc_code)
            self.assertIn(AGENT_ANCHOR, sc_code)
            self.assertNotIn("using FluentAssertions", sc_code)
            self.assertNotIn("Mock<global::Demo.BL.AppDbContext>", sc_code)

            ctrl_sc = scaffold_target_test_file(sol["test_csproj"], ctrl)
            ctrl_code = ctrl_sc["file_path"].read_text(encoding="utf-8")
            self.assertIn("DefaultHttpContext", ctrl_code)
            self.assertIn("SetAuthenticatedUser", ctrl_code)

            # Parse & remove methods via real Roslyn AST
            parsed = parse_test_methods_roslyn(
                "[Fact]\npublic void Ok_Test() { Assert.True(true); }\n"
                "[Fact]\npublic void Bad_Fluent() { var x = 1; x.Should().Be(1); }\n"
                "[Fact]\npublic void Bad_Db() { var m = new Mock<AppDbContext>(); }\n"
            )
            by_name = {m["name"]: m for m in parsed["methods"]}
            self.assertFalse(by_name["Ok_Test"]["uses_fluent_assertions"])
            self.assertTrue(by_name["Bad_Fluent"]["uses_fluent_assertions"])
            self.assertTrue(by_name["Bad_Db"]["uses_dbcontext_mock"])

            inserted = inject_methods_at_anchor(sc["file_path"], [by_name["Ok_Test"], by_name["Bad_Fluent"]])
            self.assertEqual(inserted, ["Ok_Test", "Bad_Fluent"])
            removed = remove_test_methods_roslyn(sc["file_path"], {"Bad_Fluent"})
            self.assertEqual(removed, 1)
            after_rm = sc["file_path"].read_text(encoding="utf-8")
            self.assertIn("Ok_Test", after_rm)
            self.assertNotIn("Bad_Fluent", after_rm)
            self.assertIn(AGENT_ANCHOR, after_rm)

    def test_phase3_cobertura_scoping_and_phase6_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            xml_path = Path(tmp) / "baseline.cobertura.xml"
            xml_path.write_text(
                '<coverage line-rate="0.5" branch-rate="0.5" branches-valid="4" branches-covered="2">\n'
                '  <packages>\n'
                '    <package name="Demo.BL">\n'
                '      <classes>\n'
                '        <class name="Demo.BL.OrderService" filename="OrderService.cs">\n'
                '          <lines>\n'
                '            <line number="10" hits="1" />\n'
                '            <line number="11" hits="1" branch="true" condition-coverage="50% (1/2)" />\n'
                '            <line number="12" hits="0" />\n'
                '            <line number="50" hits="0" />\n'
                '          </lines>\n'
                '        </class>\n'
                '      </classes>\n'
                '    </package>\n'
                '    <package name="Demo.ViewModels">\n'
                '      <classes>\n'
                '        <class name="Demo.ViewModels.Order" filename="Order.cs">\n'
                '          <lines><line number="1" hits="0" /></lines>\n'
                '        </class>\n'
                '      </classes>\n'
                '    </package>\n'
                '  </packages>\n'
                '</coverage>\n',
                encoding="utf-8",
            )
            inc, exc, attrs = build_coverlet_scope_filters(["Demo.BL", "Demo.Api"], ["Demo.ViewModels"])
            self.assertEqual(inc, "[Demo.BL]*,[Demo.Api]*")
            self.assertIn("[*ViewModel*]*", exc)
            self.assertIn("ExcludeFromCodeCoverageAttribute", attrs)

            snap = parse_cobertura_xml(xml_path, allowed_assemblies={"Demo.BL"})
            self.assertEqual(snap.lines_valid, 4)
            self.assertEqual(snap.lines_covered, 2)
            self.assertAlmostEqual(snap.overall_line_rate, 0.5)
            self.assertNotIn("Demo.ViewModels.Order", snap.classes)
            self.assertEqual(snap.classes["Demo.BL.OrderService"].partial_branch_lines[11], "50% (1/2)")

            idx_data = {
                "test_csproj": "Demo.UnitTests.csproj",
                "coverage_assemblies": ["Demo.BL"],
                "excluded_assemblies": ["Demo.ViewModels"],
                "short_name_collisions": {},
                "symbol_table": {},
                "exemptions": [{"assembly": "Demo.BL", "class_name": "Demo.BL.InternalOnly", "reason": "No IVT"}],
                "target_classes": [
                    {
                        "assembly": "Demo.BL",
                        "role": "bl",
                        "name": "OrderService",
                        "full_name": "Demo.BL.OrderService",
                        "global_name": "global::Demo.BL.OrderService",
                        "methods": [
                            {
                                "name": "CreateOrder",
                                "accessibility": "public",
                                "start_line": 10,
                                "end_line": 15,
                                "source_code": "public void CreateOrder()\n{\n    var x = 1;\n}",
                                "called_private_helpers": ["Helper"],
                                "branch_checklist": [{"line": 11, "kind": "if", "description": "if x"}],
                                "static_blockers": ["Line 12: static call `Foo.Bar()`"],
                            }
                        ],
                        "private_helpers": [
                            {"name": "Helper", "start_line": 49, "end_line": 55, "source_code": "private void Helper()\n{\n    return;\n}"}
                        ],
                        "existing_test_matches": [{"test_class_fqn": "T.OrderServiceTests", "test_methods": ["Smoke"]}],
                    }
                ],
            }
            cls_q, m_map = build_work_queue(idx_data, snap)
            self.assertEqual(len(cls_q), 1)
            wi = m_map["Demo.BL.OrderService"][0]
            self.assertEqual(wi.uncovered_lines, [12])
            self.assertEqual(wi.attached_private_helpers[0]["uncovered_lines"], [50])

            # Prompt slicer stays under budget and includes inline markers
            sys_p, usr_p = build_method_prompt("Test Class: OrderService_AutoGenTests", wi, {}, {})
            self.assertIn("Assert.Equivalent", sys_p)
            self.assertLessEqual(len(usr_p), MAX_PROMPT_CHARS)
            self.assertIn("UNCOVERED LINE #12", usr_p)
            self.assertIn("<CalledHelperContracts>", usr_p)
            self.assertIn("private void Helper()", usr_p)

            # Checkpoint & Report Generation
            cp = PipelineCheckpoint(Path(tmp) / "cp.json")
            cp.record_class("Demo.BL.OrderService", "Demo.BL", "bl", 0.5, 0.95, 0.9, 1, 4, "", [], [])
            self.assertTrue(cp.is_completed("Demo.BL.OrderService"))

            fin_snap = CoverageSnapshot(
                overall_line_rate=0.95,
                overall_branch_rate=0.90,
                lines_valid=20,
                lines_covered=19,
                branches_valid=10,
                branches_covered=9,
                classes=snap.classes,
            )
            paths = generate_coverage_reports(Path(tmp), idx_data, snap, fin_snap, cp, threshold_exit_code=0)
            md = paths["markdown"].read_text(encoding="utf-8")
            rpt = json.loads(paths["json"].read_text(encoding="utf-8"))
            self.assertIn("PASS (>90%)", md)
            self.assertTrue(rpt["coverage_scope"]["viewmodel_dto_excluded"])
            self.assertIn("Static dependency call", md)

    def test_phase5_agent1_filters_and_agent2_pass_locking(self):
        with tempfile.TemporaryDirectory() as tmp:
            test_csproj = Path(tmp) / "Demo.UnitTests.csproj"
            test_csproj.write_text("<Project></Project>", encoding="utf-8")
            target_cls = {
                "assembly": "Demo.BL",
                "role": "bl",
                "name": "Calc",
                "full_name": "Demo.BL.Calc",
                "global_name": "global::Demo.BL.Calc",
                "namespace": "Demo.BL",
                "methods": [],
                "existing_test_matches": [],
            }
            sc = scaffold_target_test_file(test_csproj, target_cls)
            wi = MethodWorkItem(
                target_class=target_cls,
                method={"name": "Add", "start_line": 1, "end_line": 4, "source_code": "public int Add(int a) => a;"},
                uncovered_lines=[2, 3],
            )

            mock_client = CustomModelClient(model_name="Qwen", base_url="https://mock/v1/chat/completions", api_key="tok")
            gen = TestGeneratorAgent(model_client=mock_client)
            r1 = ModelResponse(
                content=(
                    "```csharp\n"
                    "[Fact]\npublic void Add_Good() { Assert.Equal(2, 2); }\n"
                    "[Fact]\npublic void Add_Fluent() { 2.Should().Be(2); }\n"
                    "```"
                ),
                model="Qwen",
            )
            with patch.object(mock_client, "generate", return_value=r1):
                methods = gen.generate_methods("hdr", wi, {}, {})
            self.assertEqual([m["name"] for m in methods], ["Add_Good"])

            # Agent 2 locks passing method even when another fails
            agent2 = BuildAndCoverageAgent(test_csproj=test_csproj, generator=gen)
            seq_methods = [
                [{"name": "Add_Pass", "full_text": "[Fact]\npublic void Add_Pass() { Assert.True(true); }"},
                 {"name": "Add_Fail", "full_text": "[Fact]\npublic void Add_Fail() { Assert.True(false); }"}],
                [{"name": "Add_Fix", "full_text": "[Fact]\npublic void Add_Fix() { Assert.True(true); }"}],
            ]
            from testgen.roslyn_pipeline.coverage import ClassCoverage
            snap1 = CoverageSnapshot(
                overall_line_rate=0.5, overall_branch_rate=0.5, lines_valid=2, lines_covered=1,
                branches_valid=2, branches_covered=1, returncode=1,
                raw_output="Passed Add_Pass\nFailed Add_Fail",
                classes={"Demo.BL.Calc": ClassCoverage("Demo.BL", "Demo.BL.Calc", "Calc.cs", 0.5, 0.5, 2, 1, [3], {}, {2: 1, 3: 0})},
            )
            snap2 = CoverageSnapshot(
                overall_line_rate=1.0, overall_branch_rate=1.0, lines_valid=2, lines_covered=2,
                branches_valid=2, branches_covered=2, returncode=0,
                raw_output="Passed Add_Fix",
                classes={"Demo.BL.Calc": ClassCoverage("Demo.BL", "Demo.BL.Calc", "Calc.cs", 1.0, 1.0, 2, 2, [], {}, {2: 1, 3: 1})},
            )
            with patch.object(gen, "generate_methods", side_effect=seq_methods):
                with patch.object(agent2, "_fast_build_no_restore", return_value=(True, "")):
                    with patch("testgen.roslyn_pipeline.agents.run_scoped_coverage", side_effect=[snap1, snap2]):
                        res = agent2.process_method(wi, sc, {}, {}, max_sub_iterations=0)
            self.assertEqual(res.status, "PASS")
            self.assertEqual(res.iterations_used, 2)
            self.assertIn("Add_Pass", res.locked_passed)
            self.assertIn("Add_Fix", res.locked_passed)
            self.assertIn("Add_Fail", res.removed_failed)

    def test_hard_constraints_no_dotnet_restore_and_model_client_untouched(self):
        # Verify zero `dotnet restore` invocations in new pipeline code
        pipeline_dir = Path("testgen/roslyn_pipeline")
        for py in list(pipeline_dir.glob("*.py")) + [Path("run_roslyn_pipeline.py")]:
            text = py.read_text(encoding="utf-8")
            self.assertNotIn('"restore"', text, f"Found forbidden dotnet restore in {py}")
            self.assertNotIn("'restore'", text, f"Found forbidden dotnet restore in {py}")

        # Verify model_client.py was NOT modified
        proc = subprocess.run(["git", "diff", "--name-only", "testgen/model_client.py"], capture_output=True, text=True)
        self.assertEqual(proc.stdout.strip(), "", "testgen/model_client.py MUST NOT be modified!")

    def test_discovery_regex_scan_and_offline_test_csproj_creator(self):
        from testgen.roslyn_pipeline.discovery import (
            create_offline_xunit_test_project,
            derive_solution_root,
            discover_repo_projects,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Source project WITH matching test project
            svc_a = root / "RegionA" / "SvcA.BL"
            svc_a_tests = root / "RegionA" / "SvcA.UnitTests"
            svc_a.mkdir(parents=True)
            svc_a_tests.mkdir(parents=True)
            (svc_a / "SvcA.BL.csproj").write_text(
                '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net10.0</TargetFramework></PropertyGroup></Project>',
                encoding="utf-8",
            )
            test_a = svc_a_tests / "SvcA.UnitTests.csproj"
            test_a.write_text(
                '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net10.0</TargetFramework></PropertyGroup>'
                '<ItemGroup><ProjectReference Include="..\\SvcA.BL\\SvcA.BL.csproj" /></ItemGroup></Project>',
                encoding="utf-8",
            )
            # 2. Non-standard test project detected by <PackageReference Include="xunit">
            weird_tests = root / "RegionA" / "CustomVerify"
            weird_tests.mkdir(parents=True)
            (weird_tests / "CustomVerify.csproj").write_text(
                '<Project Sdk="Microsoft.NET.Sdk"><ItemGroup><PackageReference Include="xunit" Version="2.9.2" /></ItemGroup></Project>',
                encoding="utf-8",
            )
            # 3. Source project WITHOUT any unit test project
            svc_b = root / "RegionB" / "SvcB.Api"
            svc_b.mkdir(parents=True)
            src_b = svc_b / "SvcB.Api.csproj"
            src_b.write_text(
                '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net10.0</TargetFramework></PropertyGroup></Project>',
                encoding="utf-8",
            )
            # 4. ViewModel library (should NOT be listed as uncovered logic candidate)
            vm_dir = root / "RegionB" / "SvcB.ViewModels"
            vm_dir.mkdir(parents=True)
            (vm_dir / "SvcB.ViewModels.csproj").write_text(
                '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net10.0</TargetFramework></PropertyGroup></Project>',
                encoding="utf-8",
            )

            scan = discover_repo_projects(root)
            self.assertEqual(len(scan.test_projects), 2)
            self.assertEqual([p.name for p in scan.uncovered_source_projects], ["SvcB.Api"])
            self.assertEqual(derive_solution_root(test_a, root), (root / "RegionA").resolve())

            # Fake local offline NuGet cache
            fake_cache = root / "_nuget_cache"
            for pkg, ver in [
                ("microsoft.net.test.sdk", "17.12.0"),
                ("xunit", "2.9.2"),
                ("xunit.runner.visualstudio", "2.8.2"),
                ("moq", "4.20.72"),
                ("coverlet.collector", "6.0.0"),
                ("microsoft.entityframeworkcore.inmemory", "10.0.15"),
            ]:
                (fake_cache / pkg / ver).mkdir(parents=True, exist_ok=True)

            created, selected, _missing = create_offline_xunit_test_project(
                source_csproj=src_b,
                cache_folders=[fake_cache],
            )
            self.assertTrue(created.is_file())
            self.assertEqual(selected["Microsoft.EntityFrameworkCore.InMemory"], "10.0.15")
            xml = created.read_text(encoding="utf-8")
            self.assertIn("<IsTestProject>true</IsTestProject>", xml)
            self.assertIn("SvcB.Api.csproj", xml)
            self.assertIn('<Using Include="Xunit" />', xml)

    def test_preflight_default_does_not_inject_transitive_refs(self):
        from testgen.roslyn_pipeline.preflight import run_preflight

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s = _create_synthetic_solution(root)
            test_csproj = s["test_csproj"]
            xml_with_pkgs = test_csproj.read_text(encoding="utf-8").replace(
                "</Project>",
                '  <ItemGroup>\n'
                '    <PackageReference Include="xunit" Version="2.9.2" />\n'
                '    <PackageReference Include="xunit.runner.visualstudio" Version="2.8.2" />\n'
                '    <PackageReference Include="Moq" Version="4.20.72" />\n'
                '    <PackageReference Include="coverlet.collector" Version="6.0.0" />\n'
                '  </ItemGroup>\n</Project>',
            )
            test_csproj.write_text(xml_with_pkgs, encoding="utf-8")
            before = xml_with_pkgs

            # Seed fake assets & cache so offline check passes with flex mode
            cache = root / "_cache"
            libs = {}
            pkgs = [
                ("xunit", "2.9.2"),
                ("xunit.runner.visualstudio", "2.8.2"),
                ("Moq", "4.20.72"),
                ("coverlet.collector", "6.0.0"),
            ]
            for name, ver in pkgs:
                (cache / name.lower() / ver).mkdir(parents=True, exist_ok=True)
                libs[f"{name}/{ver}"] = {"type": "package"}
            obj_dir = test_csproj.parent / "obj"
            obj_dir.mkdir(parents=True, exist_ok=True)
            (obj_dir / "project.assets.json").write_text(
                json.dumps({"packageFolders": {str(cache): {}}, "libraries": libs}),
                encoding="utf-8",
            )

            res = run_preflight(root, test_csproj_hint=test_csproj, strict_locked=False, sync_refs=False, skip_build=True)
            self.assertEqual(res.added_references, [])
            self.assertEqual(test_csproj.read_text(encoding="utf-8"), before)

    def test_coverage_falls_back_to_collector_when_msbuild_emits_no_xml(self):
        from testgen.roslyn_pipeline.coverage import _run_coverlet_test

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            test_csproj = root / "Sample.UnitTests.csproj"
            test_csproj.write_text(
                '<Project Sdk="Microsoft.NET.Sdk"><ItemGroup>'
                '<PackageReference Include="coverlet.msbuild" Version="6.0.4" />'
                '<PackageReference Include="coverlet.collector" Version="6.0.0" />'
                '</ItemGroup></Project>',
                encoding="utf-8",
            )
            out_xml = root / "TestResults" / "baseline.cobertura.xml"
            collector_xml = root / "TestResults" / "_collector_baseline.cobertura" / "abc" / "coverage.cobertura.xml"

            calls = []

            def fake_run(cmd, timeout=None, cwd=None):
                calls.append(list(cmd))
                if len(calls) == 1:
                    # Simulate coverlet.msbuild exiting non-zero without writing XML
                    return subprocess.CompletedProcess(cmd, 1, "Test summary: total: 10, failed: 1, succeeded: 9", "")
                # Simulate coverlet.collector writing coverage.cobertura.xml despite 1 failed test
                collector_xml.parent.mkdir(parents=True, exist_ok=True)
                collector_xml.write_text(
                    '<?xml version="1.0" encoding="utf-8"?>'
                    '<coverage line-rate="0.4" branch-rate="0.5" lines-valid="10" lines-covered="4" branches-valid="2" branches-covered="1">'
                    '<packages><package name="Demo.BL"><classes>'
                    '<class name="Demo.BL.Svc" filename="Svc.cs"><lines>'
                    + "".join(f'<line number="{i}" hits="{1 if i <= 4 else 0}" />' for i in range(1, 11))
                    + '</lines></class></classes></package></packages></coverage>',
                    encoding="utf-8",
                )
                return subprocess.CompletedProcess(cmd, 1, "Test summary: total: 10, failed: 1, succeeded: 9", "")

            with patch("testgen.roslyn_pipeline.coverage.run_subprocess_safe", side_effect=fake_run):
                snap = _run_coverlet_test(
                    test_csproj=test_csproj,
                    output_xml=out_xml,
                    include_filter="[Demo.BL]*",
                    allowed_assemblies={"Demo.BL"},
                )

            self.assertEqual(len(calls), 2)
            self.assertTrue(any("XPlat Code Coverage" in a for a in calls[1]))
            self.assertAlmostEqual(snap.overall_line_rate, 0.4, places=2)
            self.assertEqual(snap.lines_covered, 4)
            self.assertEqual(snap.lines_valid, 10)

    def test_existing_failing_test_fixer_guards_and_atomic_rollback(self):
        from testgen.roslyn_pipeline.test_fixer import (
            MAX_FIX_PROMPT_CHARS,
            FailingTestCase,
            build_fix_prompt,
            fix_failing_tests,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            test_csproj = root / "Demo.UnitTests.csproj"
            test_csproj.write_text('<Project Sdk="Microsoft.NET.Sdk"></Project>', encoding="utf-8")
            test_file = root / "MathTests.cs"
            original_cs = (
                "using Xunit;\n"
                "namespace Demo.UnitTests;\n"
                "public class MathTests\n"
                "{\n"
                "    private readonly int _seed = 2;\n"
                "\n"
                "    [Fact]\n"
                "    public void Add_ReturnsSum()\n"
                "    {\n"
                "        Assert.Equal(5, _seed + 2);\n"
                "    }\n"
                "\n"
                "    [Fact]\n"
                "    public void Sub_StillFails()\n"
                "    {\n"
                "        Assert.Equal(9, _seed - 1);\n"
                "    }\n"
                "}\n"
            )
            test_file.write_text(original_cs, encoding="utf-8")

            env_case = FailingTestCase(
                full_test_name="Demo.UnitTests.DbTests.ConnectsSql",
                class_fqn="Demo.UnitTests.DbTests",
                method_name="ConnectsSql",
                error_message="SqlException: network error",
                stack_trace="No connection could be made because target machine refused it",
                test_file=test_file,
            )
            am_case = FailingTestCase(
                full_test_name="Demo.UnitTests.ProfileTests.CreatesMapper",
                class_fqn="Demo.UnitTests.ProfileTests",
                method_name="CreatesMapper",
                error_message="NullReferenceException",
                stack_trace="at AutoMapper.Licensing.LicenseAccessor..ctor()",
                test_file=test_file,
            )
            _am_sys, am_usr = build_fix_prompt(am_case, "public void CreatesMapper() {}", "")
            self.assertIn("NullLoggerFactory.Instance", am_usr)
            fix_case = FailingTestCase(
                full_test_name="Demo.UnitTests.MathTests.Add_ReturnsSum",
                class_fqn="Demo.UnitTests.MathTests",
                method_name="Add_ReturnsSum",
                error_message="Assert.Equal() Failure: Expected: 5, Actual: 4",
                test_file=test_file,
            )
            rollback_case = FailingTestCase(
                full_test_name="Demo.UnitTests.MathTests.Sub_StillFails",
                class_fqn="Demo.UnitTests.MathTests",
                method_name="Sub_StillFails",
                error_message="Assert.Equal() Failure: Expected: 9, Actual: 1",
                test_file=test_file,
            )

            _sys_p, usr_p = build_fix_prompt(fix_case, "public void Add_ReturnsSum() {}", "private readonly int _seed = 2;")
            self.assertLessEqual(len(usr_p), MAX_FIX_PROMPT_CHARS)

            mock_client = CustomModelClient(model_name="Qwen", base_url="https://mock/v1/chat/completions", api_key="tok")
            responses = [
                # Attempt 1 for Add_ReturnsSum: cheat rejected
                ModelResponse(content="```csharp\n[Fact]\npublic void Add_ReturnsSum() { Assert.True(true); }\n```", model="Qwen"),
                # Attempt 2 for Add_ReturnsSum: valid fix
                ModelResponse(content="```csharp\n[Fact]\npublic void Add_ReturnsSum() { Assert.Equal(4, _seed + 2); }\n```", model="Qwen"),
                # Attempt 1 & 2 for Sub_StillFails: still fails test -> must rollback
                ModelResponse(content="```csharp\n[Fact]\npublic void Sub_StillFails() { Assert.Equal(8, _seed - 1); }\n```", model="Qwen"),
                ModelResponse(content="```csharp\n[Fact]\npublic void Sub_StillFails() { Assert.Equal(7, _seed - 1); }\n```", model="Qwen"),
            ]

            def fake_build_test(_csproj, _cls, m_name, **_kw):
                return (True, "PASS") if m_name == "Add_ReturnsSum" else (False, "TEST ERROR: Expected 7 Actual 1")

            with patch.object(mock_client, "generate", side_effect=responses):
                with patch("testgen.roslyn_pipeline.test_fixer._build_and_test_single", side_effect=fake_build_test):
                    results = fix_failing_tests(
                        test_csproj=test_csproj,
                        model_client=mock_client,
                        cases=[env_case, fix_case, rollback_case],
                    )

            self.assertEqual([r.status for r in results], ["SKIPPED", "FIXED", "FAILED"])
            final_text = test_file.read_text(encoding="utf-8")
            self.assertIn("Assert.Equal(4, _seed + 2);", final_text)
            self.assertIn("Assert.Equal(9, _seed - 1);", final_text)  # Rolled back intact!
            self.assertNotIn("\r\r", test_file.read_bytes().decode("latin1"))
            self.assertLessEqual(len(final_text.splitlines()), len(original_cs.splitlines()))

            # Indentation preservation check: 8-space LLM output must snap back to original 4-space indent
            from testgen.roslyn_pipeline.test_fixer import _replace_method_lines
            snapped = _replace_method_lines(
                original_cs,
                7,
                10,
                "        [Fact]\n        public void Add_ReturnsSum()\n        {\n            Assert.Equal(4, _seed + 2);\n        }",
            )
            self.assertIn("\n    [Fact]\n    public void Add_ReturnsSum()\n", snapped)
            self.assertNotIn("\n        [Fact]", snapped)

            # VSTest banner skipping check: real assertion message must be extracted for retry #2
            from testgen.roslyn_pipeline.test_fixer import _compact_error
            banner = (
                "Test run for C:\\proj\\Foo.UnitTests.dll (.NETCoreApp,Version=v10.0)\n"
                "VSTest version 17.11.1 (x64)\n"
                "Starting test execution, please wait...\n"
                "A total of 1 test files matched the specified pattern.\n"
                "  Failed MyTest [12 ms]\n"
                "  Error Message:\n"
                "   Assert.Equal() Failure: Values differ\n"
                "   Expected: \"OK\"\n"
                "   Actual:   \"ERR\"\n"
            )
            err = _compact_error(banner, 400)
            self.assertNotIn("Test run for", err)
            self.assertIn("Assert.Equal()", err)
            self.assertIn('Expected: "OK"', err)

    def test_agent_auto_fix_slips_and_diagnostic_repair_hints(self):
        from testgen.roslyn_pipeline.agents import (
            _auto_fix_common_syntax_slips,
            _build_diagnostic_symbol_hints,
            _resolve_missing_usings_from_code,
            _summarize_cs_errors,
        )

        m = {"name": "T1", "full_text": "[Fact]\npublic void T1() { var x = _sut().Run(); Assert.NotNull(x); }"}
        fixed = _auto_fix_common_syntax_slips(m)
        self.assertIn("_sut.Run()", fixed["full_text"])
        self.assertNotIn("_sut()", fixed["full_text"])

        sym_table = {
            "global::Demo.Models.OrderRequest": {
                "name": "OrderRequest",
                "namespace": "Demo.Models",
                "kind": "class",
                "properties": ["string Code { get; set; }"],
            },
            "global::Demo.BL.Order": {"name": "Order", "namespace": "Demo.BL", "kind": "class"},
            "global::Demo.VM.Order": {"name": "Order", "namespace": "Demo.VM", "kind": "class"},
        }
        collisions = {"Order": ["global::Demo.BL.Order", "global::Demo.VM.Order"]}

        usings = _resolve_missing_usings_from_code(
            methods=[{"full_text": "var r = new OrderRequest(); var o = new Order();"}],
            base_ref_types=[],
            symbol_table=sym_table,
            collisions=collisions,
        )
        self.assertIn("Demo.Models", usings)
        self.assertNotIn("Demo.BL", usings)
        self.assertNotIn("Demo.VM", usings)

        errs = [
            "Foo_AutoGenTests.cs(10,5): error CS0246: The type or namespace name 'OrderRequest' could not be found",
            "Foo_AutoGenTests.cs(11,5): error CS0104: 'Order' is an ambiguous reference between 'Demo.BL.Order' and 'Demo.VM.Order'",
        ]
        hints = _build_diagnostic_symbol_hints(errs, sym_table, collisions)
        self.assertIn("OrderRequest", hints)
        self.assertIn("string Code { get; set; }", hints)
        self.assertIn("COLLISION `Order`", hints)
        self.assertEqual(_summarize_cs_errors(errs), "CS0246('OrderRequest'), CS0104('Order')")

        # Verify CS0029 nested DTO lookup via `new TypeName` in broken snippet (no type name in error string!)
        cs0029_table = {
            "global::Demo.Header.APIRequesterContext": {
                "name": "APIRequesterContext",
                "namespace": "Demo.Header",
                "kind": "class",
                "properties": ["string RequestAt { get; set; }"],
                "fields": [],
            },
            "global::Demo.Constants.CommonConstants": {
                "name": "CommonConstants",
                "namespace": "Demo.Constants",
                "kind": "static class",
                "fields": ['const string AssetClassUt = "UT"'],
            },
        }
        cs0029_hints = _build_diagnostic_symbol_hints(
            ["CommonService_AutoGenTests.cs(60,30): error CS0029: Cannot implicitly convert type 'System.DateTime' to 'string'"],
            cs0029_table,
            {},
            broken_snippets=["var x = new APIRequesterContext { RequestAt = new DateTime(2025, 1, 1) }; var a = CommonConstants.AssetClassUt;"],
        )
        self.assertIn("string RequestAt { get; set; }", cs0029_hints)
        self.assertIn('const string AssetClassUt = "UT"', cs0029_hints)

    def test_extract_throwing_source_snippet_and_one_shot_example(self):
        from testgen.roslyn_pipeline.agents import (
            _extract_one_shot_existing_test,
            _extract_throwing_source_snippets,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prod = root / "CommonService.cs"
            prod.write_text(
                "\n".join(f"var line{i} = {i};" for i in range(1, 20)),
                encoding="utf-8",
            )
            test_file = root / "CommonService_AutoGenTests.cs"
            test_file.write_text("// test", encoding="utf-8")

            fail_msgs = {
                "MyTest": f"NullReferenceException\n  at Svc.Helper() in {prod}:line 10\n  at T.MyTest() in {test_file}:line 25"
            }
            snip, locs = _extract_throwing_source_snippets(fail_msgs, test_file, radius=2)
            self.assertEqual(locs.get("MyTest"), "CommonService.cs:10")
            self.assertIn(">>> 10: var line10 = 10;  // <--- EXCEPTION THROWN HERE", snip)

            existing = root / "CommonServiceTests.cs"
            existing.write_text(
                "using Xunit;\n"
                "public class CommonServiceTests {\n"
                "    [Fact]\n"
                "    public void CheckRedeem_ValidInput_ReturnsOk() {\n"
                '        var req = "SG|ENT-1|20250101";\n'
                "        Assert.NotNull(req);\n"
                "    }\n"
                "}\n",
                encoding="utf-8",
            )
            one_shot = _extract_one_shot_existing_test(
                {"existing_test_matches": [{"file_path": str(existing), "test_methods": ["CheckRedeem_ValidInput_ReturnsOk"]}]},
                "CheckRedeem",
            )
            self.assertIn("SG|ENT-1|20250101", one_shot)
            self.assertIn("CommonServiceTests.cs", one_shot)

    def test_agent2_sub_iteration_repairs_failing_test_and_locks_it(self):
        from testgen.roslyn_pipeline.coverage import ClassCoverage

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            test_csproj = root / "Demo.UnitTests.csproj"
            test_csproj.write_text('<Project Sdk="Microsoft.NET.Sdk"></Project>', encoding="utf-8")
            target_cls = {
                "assembly": "Demo.BL",
                "role": "bl",
                "name": "Calc",
                "full_name": "Demo.BL.Calc",
                "global_name": "global::Demo.BL.Calc",
                "namespace": "Demo.BL",
                "methods": [],
                "existing_test_matches": [],
            }
            sc = scaffold_target_test_file(test_csproj, target_cls)
            wi = MethodWorkItem(
                target_class=target_cls,
                method={"name": "Add", "start_line": 1, "end_line": 4, "source_code": "public int Add(int a) => a;"},
                uncovered_lines=[2, 3],
            )
            mock_client = CustomModelClient(model_name="Qwen", base_url="https://mock/v1/chat/completions", api_key="tok")
            gen = TestGeneratorAgent(model_client=mock_client)
            agent2 = BuildAndCoverageAgent(test_csproj=test_csproj, generator=gen)

            batch1 = [
                {"name": "Add_Pass", "full_text": "[Fact]\npublic void Add_Pass() { Assert.True(true); }"},
                {"name": "Add_Fail", "full_text": "[Fact]\npublic void Add_Fail() { Assert.Equal(9, 2); }"},
            ]
            fixed_single = {"name": "Add_Fail", "full_text": "[Fact]\npublic void Add_Fail() { Assert.Equal(2, 2); }"}
            snap1 = CoverageSnapshot(
                overall_line_rate=0.5, overall_branch_rate=0.5, lines_valid=2, lines_covered=1,
                branches_valid=2, branches_covered=1, returncode=1,
                raw_output="Passed Add_Pass\nFailed Add_Fail",
                classes={"Demo.BL.Calc": ClassCoverage("Demo.BL", "Demo.BL.Calc", "Calc.cs", 0.5, 0.5, 2, 1, [3], {}, {2: 1, 3: 0})},
            )
            snap2 = CoverageSnapshot(
                overall_line_rate=1.0, overall_branch_rate=1.0, lines_valid=2, lines_covered=2,
                branches_valid=2, branches_covered=2, returncode=0,
                raw_output="Passed Add_Pass\nPassed Add_Fail",
                classes={"Demo.BL.Calc": ClassCoverage("Demo.BL", "Demo.BL.Calc", "Calc.cs", 1.0, 1.0, 2, 2, [], {}, {2: 1, 3: 1})},
            )
            with patch.object(gen, "generate_methods", side_effect=[batch1, []]):
                with patch.object(gen, "repair_single_test", return_value=fixed_single) as mock_sub:
                    with patch.object(agent2, "_fast_build_no_restore", return_value=(True, "")):
                        with patch.object(agent2, "_fast_test_single_no_build", return_value=(True, "Passed")):
                            with patch("testgen.roslyn_pipeline.agents.run_scoped_coverage", side_effect=[snap1, snap2]):
                                res = agent2.process_method(wi, sc, {}, {}, max_sub_iterations=2)

            self.assertEqual(mock_sub.call_count, 1)
            self.assertIn("Add_Pass", res.locked_passed)
            self.assertIn("Add_Fail", res.locked_passed)
            self.assertNotIn("Add_Fail", res.removed_failed)
            self.assertTrue(agent2.repo_lessons, "Expected repo-wide lesson recorded from sub-fix")
            self.assertIn("Demo.BL.Calc", agent2.class_lessons)
            self.assertIn("Add_Fail", agent2.class_verified_examples["Demo.BL.Calc"])

            # Verify `<VerifiedWorkingPattern>` carries learned lessons & rescued example into next iterations
            _s, usr_p = build_method_prompt(
                scaffold_header="hdr",
                work_item=wi,
                symbol_table={},
                collisions={},
                learned_lessons=["Avoided `length ('-1')` @ CommonService.cs:706"],
                verified_passing_example="[Fact]\npublic void Rescued() { Assert.Equal(1, 1); }",
            )
            self.assertIn("<VerifiedWorkingPattern>", usr_p)
            self.assertIn("CommonService.cs:706", usr_p)
            self.assertIn("public void Rescued()", usr_p)

    def test_rewrite_config_data_add_and_uncovered_blocks(self):
        from testgen.roslyn_pipeline.agents import (
            _extract_uncovered_blocks_with_predicates,
            _rewrite_config_data_add,
        )

        raw = (
            '_configData.Add("hostUrl", "https://example.test");\n'
            '_configData.Add("key,with,comma", Helper(1, 2));\n'
        )
        rewritten = _rewrite_config_data_add(raw)
        self.assertIn('_configData["hostUrl"] = "https://example.test";', rewritten)
        self.assertIn('_configData["key,with,comma"] = Helper(1, 2);', rewritten)
        self.assertNotIn("_configData.Add(", rewritten)

        src = (
            "public string Eval(int x, bool flag)\n"
            "{\n"
            "    if (x > 0)\n"
            "    {\n"
            "        if (flag)\n"
            "        {\n"
            "            return \"yes\";\n"
            "        }\n"
            "        else\n"
            "        {\n"
            "            var a = 1;\n"
            "            var b = 2;\n"
            "            return (a + b).ToString();\n"
            "        }\n"
            "    }\n"
            "    return \"neg\";\n"
            "}\n"
        )
        blocks = _extract_uncovered_blocks_with_predicates(src, start_line=10, uncovered_lines=[20, 21, 22])
        self.assertEqual(len(blocks), 1)
        self.assertIn("lines 20-22", blocks[0])
        self.assertIn("if (x > 0)", blocks[0])
        self.assertIn("else", blocks[0])

    def test_agent2_reverts_zero_gain_batch_and_stops_early(self):
        from testgen.roslyn_pipeline.coverage import ClassCoverage

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            test_csproj = root / "Demo.UnitTests.csproj"
            test_csproj.write_text('<Project Sdk="Microsoft.NET.Sdk"></Project>', encoding="utf-8")
            target_cls = {
                "assembly": "Demo.BL",
                "role": "bl",
                "name": "Svc",
                "full_name": "Demo.BL.Svc",
                "global_name": "global::Demo.BL.Svc",
                "namespace": "Demo.BL",
                "methods": [],
                "existing_test_matches": [],
            }
            sc = scaffold_target_test_file(test_csproj, target_cls)
            wi = MethodWorkItem(
                target_class=target_cls,
                method={"name": "Run", "start_line": 1, "end_line": 5, "source_code": "public int Run(int x) { return x > 0 ? 1 : 0; }"},
                uncovered_lines=[3, 4],
            )
            mock_client = CustomModelClient(model_name="Qwen", base_url="https://mock/v1/chat/completions", api_key="tok")
            gen = TestGeneratorAgent(model_client=mock_client)
            agent2 = BuildAndCoverageAgent(test_csproj=test_csproj, generator=gen)

            # Every batch passes but covers ZERO new lines (still missing lines 3, 4)
            dup_batch_1 = [{"name": "Run_Dup1", "full_text": "[Fact]\npublic void Run_Dup1() { Assert.Equal(0, 0); }"}]
            dup_batch_2 = [{"name": "Run_Dup2", "full_text": "[Fact]\npublic void Run_Dup2() { Assert.Equal(0, 0); }"}]
            dup_batch_3 = [{"name": "Run_Dup3", "full_text": "[Fact]\npublic void Run_Dup3() { Assert.Equal(0, 0); }"}]
            no_gain_snap = CoverageSnapshot(
                overall_line_rate=0.5, overall_branch_rate=0.5, lines_valid=4, lines_covered=2,
                branches_valid=2, branches_covered=1, returncode=0,
                raw_output="Passed Run_Dup",
                classes={"Demo.BL.Svc": ClassCoverage("Demo.BL", "Demo.BL.Svc", "Svc.cs", 0.5, 0.5, 4, 2, [3, 4], {}, {1: 1, 2: 1, 3: 0, 4: 0})},
            )
            with patch.object(gen, "generate_methods", side_effect=[dup_batch_1, dup_batch_2, dup_batch_3]):
                with patch.object(agent2, "_fast_build_no_restore", return_value=(True, "")):
                    with patch("testgen.roslyn_pipeline.agents.run_scoped_coverage", return_value=no_gain_snap):
                        res = agent2.process_method(wi, sc, {}, {}, max_iterations=5)

            # Should stop early after 2 consecutive zero-gain batches and revert BOTH
            self.assertEqual(res.iterations_used, 2)
            self.assertEqual(res.locked_passed, [])
            content = sc["file_path"].read_text(encoding="utf-8")
            self.assertNotIn("Run_Dup1", content)
            self.assertNotIn("Run_Dup2", content)
            self.assertNotIn("Demo.BL.Svc", agent2.class_verified_examples)

    def test_fixer_restores_missing_attrs_heals_slips_and_loads_target_logic(self):
        from testgen.roslyn_pipeline.test_fixer import (
            FailingTestCase,
            _build_common_trap_hints,
            _find_target_method_source,
            _restore_missing_test_attrs,
            fix_failing_tests,
        )

        # 1. Attribute restoration
        orig_src = '[Theory]\n[InlineData("a")]\npublic void M(string x)\n{\n    Assert.NotNull(x);\n}'
        cand = {"name": "M", "has_test_attr": False, "full_text": 'public void M(string x)\n{\n    Assert.Equal("a", x);\n}'}
        restored = _restore_missing_test_attrs(orig_src, cand)
        self.assertTrue(restored["has_test_attr"])
        self.assertIn("[Theory]", restored["full_text"])
        self.assertIn('[InlineData("a")]', restored["full_text"])

        # 2. Trap hints cover -1 length, Assert.Single, duplicate key, and NullReferenceException
        hints = _build_common_trap_hints(
            "ArgumentOutOfRangeException: length ('-1') | Assert.Single() Failure: The collection was empty | An item with the same key has already been added",
            "",
        )
        self.assertIn("length ('-1')", hints)
        self.assertIn("Assert.Single", hints)
        self.assertIn("_configData", hints)

        # 3. End-to-end fixer: target logic lookup + missing [Fact] restore + _configData.Add heal
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_dir = root / "Demo.BL"
            tst_dir = root / "Demo.UnitTests"
            src_dir.mkdir()
            tst_dir.mkdir()
            (src_dir / "Demo.BL.csproj").write_text('<Project Sdk="Microsoft.NET.Sdk"></Project>', encoding="utf-8")
            (src_dir / "CommonService.cs").write_text(
                "public class CommonService {\n"
                "    public string CheckRedeem(string a, string b, string c) { return \"THREE\"; }\n"
                "    public string CheckRedeem(string code) { return code.Contains('|') ? \"OK\" : \"\"; }\n"
                "}\n",
                encoding="utf-8",
            )
            test_csproj = tst_dir / "Demo.UnitTests.csproj"
            test_csproj.write_text(
                '<Project Sdk="Microsoft.NET.Sdk"><ItemGroup>'
                '<ProjectReference Include="..\\Demo.BL\\Demo.BL.csproj" />'
                '</ItemGroup></Project>',
                encoding="utf-8",
            )
            test_file = tst_dir / "CommonService_AutoGenTests.cs"
            test_file.write_text(
                "using Xunit;\n"
                "public class CommonService_AutoGenTests {\n"
                "    private readonly CommonService _sut = new();\n"
                "    [Fact]\n"
                "    public void CheckRedeem_Valid_ReturnsOk() {\n"
                '        Assert.Equal("OK", _sut.CheckRedeem("bad"));\n'
                "    }\n"
                "}\n",
                encoding="utf-8",
            )

            logic = _find_target_method_source(
                test_csproj,
                "Demo.UnitTests.CommonService_AutoGenTests",
                'Assert.Equal("OK", _sut.CheckRedeem("bad"));',
                "CheckRedeem_Valid_ReturnsOk",
            )
            self.assertIn("CheckRedeem", logic)
            self.assertIn("Contains('|')", logic)

            case = FailingTestCase(
                full_test_name="Demo.UnitTests.CommonService_AutoGenTests.CheckRedeem_Valid_ReturnsOk",
                class_fqn="Demo.UnitTests.CommonService_AutoGenTests",
                method_name="CheckRedeem_Valid_ReturnsOk",
                error_message="Assert.Equal() Failure: Strings differ | Expected: \"OK\" | Actual: \"\"",
                test_file=test_file,
                test_line=5,
            )
            mock_client = CustomModelClient(model_name="Qwen", base_url="https://mock/v1/chat/completions", api_key="tok")
            # Model omits [Fact] AND uses _configData.Add(k, v)
            llm_reply = ModelResponse(
                content=(
                    "```csharp\n"
                    "public void CheckRedeem_Valid_ReturnsOk() {\n"
                    '    _configData.Add("hostUrl", "https://localhost");\n'
                    '    Assert.Equal("OK", _sut.CheckRedeem("A|B"));\n'
                    "}\n```"
                ),
                model="Qwen",
            )
            with patch.object(mock_client, "generate", return_value=llm_reply):
                with patch("testgen.roslyn_pipeline.test_fixer._build_and_test_single", return_value=(True, "PASS")):
                    results = fix_failing_tests(test_csproj, model_client=mock_client, cases=[case])

            self.assertEqual(results[0].status, "FIXED")
            updated = test_file.read_text(encoding="utf-8")
            self.assertIn("[Fact]", updated)
            self.assertIn('_configData["hostUrl"] = "https://localhost";', updated)
            self.assertNotIn("_configData.Add(", updated)

    def test_general_audit_guards_scaffolder_reporter_and_preflight_flex(self):
        from testgen.roslyn_pipeline.scaffolder import _compute_test_class_and_path

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            test_csproj = root / "App.UnitTests.csproj"
            test_csproj.write_text('<Project Sdk="Microsoft.NET.Sdk"></Project>', encoding="utf-8")

            # 1. Duplicate class names in different parent namespaces ending in `.Services` stay collision-free
            cls_a, path_a, _ = _compute_test_class_and_path(
                test_csproj, {"name": "OrderService", "namespace": "App.ModuleA.Services"}, {"OrderService"}
            )
            cls_b, path_b, _ = _compute_test_class_and_path(
                test_csproj, {"name": "OrderService", "namespace": "App.ModuleB.Services"}, {"OrderService"}
            )
            self.assertNotEqual(cls_a, cls_b)
            self.assertNotEqual(path_a, path_b)

            # 2. inject_methods_at_anchor returns [] when Roslyn reports syntax errors (no ghost locks)
            target = root / "Dummy_AutoGenTests.cs"
            target.write_text("public class Dummy_AutoGenTests { // === AGENT_METHODS_ANCHOR ===\n}\n", encoding="utf-8")
            with patch(
                "testgen.roslyn_pipeline.scaffolder.inject_methods_roslyn",
                return_value={"inserted_names": ["Ghost"], "syntax_errors": ["CS1002: ; expected"]},
            ):
                captured_errs = []
                self.assertEqual(
                    inject_methods_at_anchor(
                        target,
                        [{"full_text": "[Fact] public void Ghost() { }"}],
                        syntax_errors_out=captured_errs,
                    ),
                    [],
                )
                self.assertEqual(captured_errs, ["CS1002: ; expected"])

            # 3. Flex package verification accepts coverlet.msbuild even when coverlet.collector is absent
            fake_cache = root / "cache"
            pkgs = {
                "xunit": "2.9.3",
                "xunit.runner.visualstudio": "2.8.2",
                "Moq": "4.20.72",
                "coverlet.msbuild": "6.0.4",
            }
            assets_libs = {}
            refs_xml = []
            for nm, ver in pkgs.items():
                refs_xml.append(f'<PackageReference Include="{nm}" Version="{ver}" />')
                assets_libs[f"{nm}/{ver}"] = {"type": "package"}
                (fake_cache / nm.lower() / ver).mkdir(parents=True, exist_ok=True)
            test_csproj.write_text(
                '<Project Sdk="Microsoft.NET.Sdk"><ItemGroup>' + "".join(refs_xml) + "</ItemGroup></Project>",
                encoding="utf-8",
            )
            (root / "obj").mkdir(exist_ok=True)
            (root / "obj" / "project.assets.json").write_text(
                json.dumps({"packageFolders": {str(fake_cache): {}}, "libraries": assets_libs}),
                encoding="utf-8",
            )
            flex = verify_locked_packages_offline(test_csproj, strict_locked=False)
            self.assertEqual(flex["coverlet.msbuild"], "6.0.4")

            # 4. Reporter respects custom coverage_target (e.g. 80%)
            cp = PipelineCheckpoint(root / "state.json")
            cp.record_class("App.Svc", "App", "bl", 0.5, 0.85, 0.8, 0, 2, str(target), [10], [], min_rate=0.80)
            self.assertEqual(cp.data["classes"]["App.Svc"]["status"], "PASS")
            snap = CoverageSnapshot(0.85, 0.80, 20, 17, 10, 8, {}, None)
            out_paths = generate_coverage_reports(
                root / "reports",
                {"target_classes": [{"full_name": "App.Svc", "assembly": "App", "role": "bl", "existing_test_matches": []}], "coverage_assemblies": ["App"], "excluded_assemblies": []},
                snap,
                snap,
                cp,
                coverage_target=80.0,
            )
            md_text = out_paths["markdown"].read_text(encoding="utf-8")
            self.assertIn("PASS (>80%)", md_text)
            self.assertNotIn(">90%", md_text)

    def test_fixer_advances_prompt_to_latest_attempt_on_multi_step_failure(self):
        from testgen.roslyn_pipeline.test_fixer import FailingTestCase, fix_failing_tests

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            test_csproj = root / "App.UnitTests.csproj"
            test_csproj.write_text('<Project Sdk="Microsoft.NET.Sdk"></Project>', encoding="utf-8")
            test_file = root / "SvcTests.cs"
            test_file.write_text(
                "using Xunit;\n"
                "public class SvcTests {\n"
                "    [Fact]\n"
                "    public void Check_Header() {\n"
                "        Assert.Single(new int[0]);\n"
                "    }\n"
                "}\n",
                encoding="utf-8",
            )
            case = FailingTestCase(
                full_test_name="App.UnitTests.SvcTests.Check_Header",
                class_fqn="App.UnitTests.SvcTests",
                method_name="Check_Header",
                error_message="Assert.Single() Failure: The collection was empty",
                test_file=test_file,
                test_line=5,
            )
            seen_prompts = []

            def fake_generate(system_prompt, user_prompt, **kwargs):
                seen_prompts.append(user_prompt)
                if len(seen_prompts) == 1:
                    return ModelResponse(
                        content="```csharp\n[Fact]\npublic void Check_Header() { Assert.Null(\"0000\"); }\n```",
                        model="mock",
                    )
                return ModelResponse(
                    content="```csharp\n[Fact]\npublic void Check_Header() { Assert.Equal(\"0000\", \"0000\"); }\n```",
                    model="mock",
                )

            mock_client = CustomModelClient(model_name="mock", base_url="https://mock/v1/chat/completions", api_key="tok")
            with patch.object(mock_client, "generate", side_effect=fake_generate):
                with patch(
                    "testgen.roslyn_pipeline.test_fixer._build_and_test_single",
                    side_effect=[(False, 'TEST ERROR: Assert.Null() Failure | Expected: null | Actual: "0000"'), (True, "PASS")],
                ):
                    results = fix_failing_tests(test_csproj, model_client=mock_client, cases=[case])

            self.assertEqual(results[0].status, "FIXED")
            self.assertEqual(results[0].attempts, 2)
            # Attempt 2 must see Attempt 1's Assert.Null code AND the new "0000" error (not stale Assert.Single!)
            self.assertIn('Assert.Null("0000")', seen_prompts[1])
            self.assertIn('Actual: "0000"', seen_prompts[1])
            self.assertNotIn("Assert.Single", seen_prompts[1])

    def test_anti_crash_dodge_and_known_runtime_pitfalls(self):
        from testgen.roslyn_pipeline.test_fixer import _validate_fixed_method

        # 1. test_fixer rejects turning a normal test into Assert.Throws<NullReferenceException>
        orig_normal = '[Fact]\npublic void Calc() { Assert.Equal(1, _sut.Run("a")); }'
        dodged = {
            "name": "Calc",
            "has_test_attr": True,
            "uses_fluent_assertions": False,
            "full_text": '[Fact]\npublic void Calc() { Assert.Throws<ArgumentOutOfRangeException>(() => _sut.Run("a")); }',
        }
        self.assertIsNotNone(_validate_fixed_method("Calc", dodged, original_source=orig_normal))
        # Allowed when original test already asserted Assert.Throws
        orig_throws = '[Fact]\npublic void Calc() { Assert.Throws<ArgumentOutOfRangeException>(() => _sut.Run("")); }'
        self.assertIsNone(_validate_fixed_method("Calc", dodged, original_source=orig_throws))

        # 2. repair_single_test rejects crash-dodging Assert.Throws and surfaces explicit reason
        mock_client = CustomModelClient(model_name="mock", base_url="https://mock/v1/chat/completions", api_key="tok")
        gen = TestGeneratorAgent(model_client=mock_client)
        reasons = []
        with patch.object(
            mock_client,
            "generate",
            return_value=ModelResponse(
                content='```csharp\n[Fact]\npublic void Run_Test() { Assert.Throws<ArgumentOutOfRangeException>(() => _sut.Run("bad")); }\n```',
                model="mock",
            ),
        ):
            res = gen.repair_single_test(
                scaffold_header="hdr",
                method_name="Run_Test",
                broken_code='[Fact]\npublic void Run_Test() { Assert.NotNull(_sut.Run("bad")); }',
                error_detail="ArgumentOutOfRangeException: length ('-1')",
                reject_reason_out=reasons,
            )
        self.assertIsNone(res)
        self.assertTrue(reasons and "Do NOT dodge" in reasons[0])

        # 3. build_method_prompt carries <KnownRuntimePitfalls> into subsequent iterations/methods
        target_cls = {"global_name": "global::Demo.Svc", "name": "Svc", "existing_test_matches": []}
        wi = MethodWorkItem(target_class=target_cls, method={"name": "Run", "start_line": 1, "end_line": 5, "source_code": "public void Run() {}"})
        _s, prompt = build_method_prompt(
            scaffold_header="hdr",
            work_item=wi,
            symbol_table={},
            collisions={},
            blocker_code_snippets=">>> 706: var v = sessionId.Substring(0, sessionId.IndexOf('_'));",
        )
        self.assertIn("<KnownRuntimePitfalls>", prompt)
        self.assertIn("IndexOf('_')", prompt)

    def test_restore_redacted_global_and_agent1_crash_dodge_filter(self):
        from testgen.roslyn_pipeline.agents import _restore_redacted_csharp_tokens

        self.assertEqual(
            _restore_redacted_csharp_tokens(
                'var r = new global<IP_ADDRESS> Demo.Api.Req(); var s = "keep <IP_ADDRESS> here"; var t = global<IP_ADDRESS>System.Guid.Empty;'
            ),
            'var r = new global::Demo.Api.Req(); var s = "keep <IP_ADDRESS> here"; var t = global::System.Guid.Empty;',
        )

        mock_client = CustomModelClient(model_name="mock", base_url="https://mock/v1/chat/completions", api_key="tok")
        gen = TestGeneratorAgent(model_client=mock_client)
        target_cls = {"global_name": "global::Demo.Svc", "name": "Svc", "existing_test_matches": []}

        # Rejects crash-dodging Assert.Throws<NullReferenceException> during generate_methods,
        # while restoring global<IP_ADDRESS> on the valid method
        wi_normal = MethodWorkItem(target_class=target_cls, method={"name": "Calc", "start_line": 1, "end_line": 5, "source_code": "public int Calc(string s) => s.Length;"})
        with patch.object(
            mock_client,
            "generate",
            return_value=ModelResponse(
                content=(
                    "```csharp\n"
                    "[Fact]\n"
                    "public void Calc_Dodge() { Assert.Throws<NullReferenceException>(() => _sut.Calc(null!)); }\n"
                    "[Fact]\n"
                    "public void Calc_Valid() { var x = new global<IP_ADDRESS> System.Text.StringBuilder(); Assert.NotNull(x); }\n"
                    "```"
                ),
                model="mock",
            ),
        ):
            methods = gen.generate_methods("hdr", wi_normal, {}, {})
        self.assertEqual([m["name"] for m in methods], ["Calc_Valid"])
        self.assertIn("global::System.Text.StringBuilder", methods[0]["full_text"])

        # Allows Assert.Throws<ArgumentOutOfRangeException> when target method explicitly throws it
        wi_explicit = MethodWorkItem(
            target_class=target_cls,
            method={"name": "Calc", "start_line": 1, "end_line": 5, "source_code": "public int Calc(int i) { if (i < 0) throw new ArgumentOutOfRangeException(nameof(i)); return i; }"},
        )
        with patch.object(
            mock_client,
            "generate",
            return_value=ModelResponse(
                content="```csharp\n[Fact]\npublic void Calc_Neg() { Assert.Throws<ArgumentOutOfRangeException>(() => _sut.Calc(-1)); }\n```",
                model="mock",
            ),
        ):
            methods_explicit = gen.generate_methods("hdr", wi_explicit, {}, {})
        self.assertEqual([m["name"] for m in methods_explicit], ["Calc_Neg"])

    def test_pentest_hardening_fixes(self):
        from testgen.roslyn_pipeline.agents import _restore_redacted_csharp_tokens, _rewrite_config_data_add
        from testgen.roslyn_pipeline.test_fixer import _apply_automapper_null_logger_fix, _validate_fixed_method

        # 1. Case-insensitive DLP global<ip_address> restoration
        self.assertEqual(
            _restore_redacted_csharp_tokens("var x = new global<ip_address> Demo.Item();"),
            "var x = new global::Demo.Item();",
        )

        # 2. _rewrite_config_data_add ignores other identifiers, member accesses, and string literals
        self.assertEqual(_rewrite_config_data_add('my_configData.Add("k", "v");'), 'my_configData.Add("k", "v");')
        self.assertEqual(_rewrite_config_data_add('other._configData.Add("k", "v");'), 'other._configData.Add("k", "v");')
        self.assertEqual(_rewrite_config_data_add('var s = "_configData.Add(a, b)";'), 'var s = "_configData.Add(a, b)";')
        self.assertEqual(_rewrite_config_data_add('_configData.Add("a,b", @"c)d");'), '_configData["a,b"] = @"c)d";')

        # 3. AutoMapper v15+ null logger fast-path handles braces, CreateMap<A, B>(), and multiline lambdas
        ml = "var cfg = new MapperConfiguration(c =>\n{\n    c.CreateMap<A, B>();\n}, null);"
        fixed_am = _apply_automapper_null_logger_fix(ml)
        self.assertIsNotNone(fixed_am)
        self.assertIn("NullLoggerFactory.Instance", fixed_am)
        expr_am = "var cfg = new MapperConfiguration(c => c.CreateMap<A, B>(), null);"
        self.assertIn("NullLoggerFactory.Instance", _apply_automapper_null_logger_fix(expr_am) or "")

        # 4. Crash-dodge bypasses blocked in _validate_fixed_method
        orig = '[Fact]\npublic void T() { Assert.Equal("ok", _sut.Run("a_b")); }'
        for body in (
            '[Fact]\npublic void T() { Assert.ThrowsAny<Exception>(() => _sut.Run("a")); }',
            '[Fact]\npublic void T() { try { _sut.Run("a"); } catch (NullReferenceException) { } }',
            '[Fact]\npublic void T() { var ex = Record.Exception(() => _sut.Run("a")); Assert.IsType<ArgumentOutOfRangeException>(ex); }',
            '[Fact]\npublic void T() { _sut.Run("a_b"); Assert.True(1 == 1); }',
        ):
            cand = {"name": "T", "has_test_attr": True, "uses_fluent_assertions": False, "full_text": body}
            self.assertIsNotNone(_validate_fixed_method("T", cand, original_source=orig), body)

    def test_interaction_log_and_consecutive_empty_breaker(self):
        import testgen.logger as tg_log
        from testgen.logger import get_current_interaction_log_file, setup_logger

        orig_logs_dir = tg_log._active_logs_dir
        with tempfile.TemporaryDirectory() as td:
            log_dir = Path(td)
            try:
                setup_logger(session_name="roslyn_test", custom_log_dir=log_dir)
                ilog = get_current_interaction_log_file()
                self.assertIsNotNone(ilog)
                self.assertIn("_interactions_", ilog.name)

                mock_client = CustomModelClient(model_name="mock-m", base_url="https://mock/v1/chat/completions", api_key="SUPER_SECRET_KEY_123")
                gen = TestGeneratorAgent(model_client=mock_client)
                target_cls = {
                    "global_name": "global::Demo.Svc",
                    "full_name": "Demo.Svc",
                    "name": "Svc",
                    "existing_test_matches": [],
                }
                wi = MethodWorkItem(
                    target_class=target_cls,
                    method={"name": "Run", "start_line": 1, "end_line": 5, "source_code": "public void Run() {}"},
                    uncovered_lines=[2, 3],
                )
                test_file = log_dir / "Svc_AutoGenTests.cs"
                test_file.write_text("public class Svc_AutoGenTests { }\n", encoding="utf-8")
                scaffold_info = {"file_path": test_file, "test_class_fqn": "Demo.Svc_AutoGenTests", "scaffold_header": "hdr"}

                agent2 = BuildAndCoverageAgent(
                    test_csproj=log_dir / "Demo.UnitTests.csproj",
                    generator=gen,
                )
                with (
                    patch.object(agent2, "_fast_build_no_restore", return_value=(True, "")),
                    patch.object(
                        mock_client,
                        "generate",
                        return_value=ModelResponse(content="no code fence here", model="mock-m", finish_reason="length", usage={"completion_tokens": 9000}, elapsed_sec=101.2),
                    ),
                ):
                    res = agent2.process_method(wi, scaffold_info, {}, {}, max_iterations=5)

                # Stops after 2 consecutive empty/unparseable responses instead of burning all 5
                self.assertEqual(res.iterations_used, 2)
                ilog_text = ilog.read_text(encoding="utf-8")
                self.assertIn("AGENT=AGENT_1 TARGET=Svc.Run ATTEMPT=1/5", ilog_text)
                self.assertIn("FINISH_REASON=length", ilog_text)
                self.assertIn("OUTCOME=empty:roslyn_0_methods", ilog_text)
                self.assertIn("MODEL RESPONSE", ilog_text)
                self.assertIn("no code fence here", ilog_text)
                self.assertNotIn("SUPER_SECRET_KEY_123", ilog_text)
            finally:
                # Restore default logger dir outside temp dir
                tg_log._active_logs_dir = orig_logs_dir
                setup_logger(session_name="testgen")

    def test_no_think_output_now_and_same_class_called_methods(self):
        target_cls = {
            "global_name": "global::Demo.OrderSvc",
            "full_name": "Demo.OrderSvc",
            "name": "OrderSvc",
            "existing_test_matches": [],
            "methods": [
                {
                    "name": "Outer",
                    "start_line": 10,
                    "end_line": 14,
                    "source_code": "public string Outer(string id) => FetchRemote(id);",
                },
                {
                    "name": "FetchRemote",
                    "start_line": 30,
                    "end_line": 34,
                    "source_code": "public string FetchRemote(string id) => id.Substring(0, id.IndexOf('_'));",
                },
                {
                    "name": "UnusedMethod",
                    "start_line": 50,
                    "end_line": 52,
                    "source_code": "public void UnusedMethod() {}",
                },
            ],
        }
        wi = MethodWorkItem(target_class=target_cls, method=target_cls["methods"][0], uncovered_lines=[12])
        sys_p, user_p = build_method_prompt("hdr", wi, {}, {})
        self.assertTrue(sys_p.startswith("/no_think"))
        self.assertIn("VERY FIRST character with ```csharp", sys_p)
        self.assertTrue(user_p.rstrip().endswith("</OutputNow>"))
        self.assertIn("<SameClassCalledMethods>", user_p)
        self.assertIn("IndexOf('_')", user_p)
        self.assertNotIn("UnusedMethod", user_p)

    def test_single_test_per_call_large_method_slicing_and_block_rotation(self):
        from testgen.roslyn_pipeline.agents import _extract_uncovered_block_specs
        from testgen.roslyn_pipeline.coverage import ClassCoverage

        # 1. Single-test-per-call keeps only the first valid test method
        mock_client = CustomModelClient(model_name="mock", base_url="https://mock/v1/chat/completions", api_key="tok")
        gen = TestGeneratorAgent(model_client=mock_client)
        target_cls = {
            "assembly": "Demo.BL",
            "role": "bl",
            "global_name": "global::Demo.BigSvc",
            "full_name": "Demo.BigSvc",
            "name": "BigSvc",
            "methods": [],
            "existing_test_matches": [
                {"test_class_fqn": "Demo.BigSvcTests", "test_methods": ["Unrelated_One", "BigOp_Existing"]}
            ],
        }

        # 2. Large 150-line method + 35 DTO dependencies stays compact under MAX_PROMPT_CHARS
        lines = [
            "public string BigOp(TargetReq req)",
            "{",
            "    var prefix = req.Code;",
            "    var acc = 0;",
        ]
        for k in range(1, 120):
            lines.append(f"    if (req.Flag{k}) {{ acc += {k}; }}")
        lines.extend([
            "    if (req.SpecialMode)",
            "    {",
            "        var target = new FocusDto { Name = prefix };",
            "        return target.Name;",
            "    }",
            "    return acc.ToString();",
            "}",
        ])
        big_src = "\n".join(lines)
        target_line_start = 10 + 125
        target_line_end = target_line_start + 1
        sym_table = {
            "global::Demo.FocusDto": {
                "name": "FocusDto",
                "kind": "class",
                "properties": ["string Name { get; set; }"],
                "referenced_types": [],
            }
        }
        ref_types = ["global::Demo.FocusDto"]
        for d in range(35):
            gn = f"global::Demo.UnusedDto{d}"
            ref_types.append(gn)
            sym_table[gn] = {
                "name": f"UnusedDto{d}",
                "kind": "class",
                "properties": [f"string Prop{p} {{ get; set; }}" for p in range(15)],
                "referenced_types": [],
            }
        wi = MethodWorkItem(
            target_class=target_cls,
            method={
                "name": "BigOp",
                "start_line": 10,
                "end_line": 10 + len(lines) - 1,
                "source_code": big_src,
                "referenced_types": ref_types,
            },
            uncovered_lines=[target_line_start, target_line_end],
        )
        specs = _extract_uncovered_block_specs(big_src, 10, [target_line_start, target_line_end])
        self.assertEqual(len(specs), 1)
        header = (
            "Test Class: `BigSvc_AutoGenTests`\n"
            "Active Usings: " + ", ".join(f"Demo.Ns{i}" for i in range(40)) + "\n"
            "Field: `private readonly global::Demo.BigSvc _sut;`"
        )
        _sys, usr = build_method_prompt(header, wi, sym_table, {}, target_block=specs[0])
        self.assertLessEqual(len(usr), MAX_PROMPT_CHARS)
        self.assertNotIn("Active Usings:", usr)
        self.assertIn("if (req.SpecialMode)", usr)
        self.assertIn("var target = new FocusDto", usr)
        self.assertIn("omitted]", usr)
        self.assertIn("FocusDto", usr)
        self.assertIn("<TargetBlock>", usr)
        self.assertNotIn("Unrelated_One", usr)
        self.assertIn("BigOp_Existing", usr)
        self.assertNotIn("<BranchChecklist>", usr)

        multi_resp = ModelResponse(
            content=(
                "```csharp\n"
                "[Fact]\npublic void BigOp_First() { Assert.NotNull(_sut); }\n"
                "[Fact]\npublic void BigOp_Second() { Assert.NotNull(_sut); }\n"
                "[Fact]\npublic void BigOp_Third() { Assert.NotNull(_sut); }\n"
                "```"
            ),
            model="mock",
        )
        with patch.object(mock_client, "generate", return_value=multi_resp):
            picked = gen.generate_methods(header, wi, sym_table, {}, target_block=specs[0])
        self.assertEqual([m["name"] for m in picked], ["BigOp_First"])

        # 3. Zero-gain on block 1 marks it attempted and rotates straight to block 2
        with tempfile.TemporaryDirectory() as tmp:
            tproj = Path(tmp) / "Demo.UnitTests.csproj"
            tproj.write_text('<Project Sdk="Microsoft.NET.Sdk"></Project>', encoding="utf-8")
            sc = scaffold_target_test_file(tproj, target_cls)
            two_blk_src = (
                "public int Two(int x)\n"
                "{\n"
                "    if (x == 1) {\n"
                "        var a = 1;\n"
                "        var b = 2;\n"
                "        return a + b;\n"
                "    }\n"
                "    if (x == 2) {\n"
                "        return 20;\n"
                "    }\n"
                "    return 0;\n"
                "}"
            )
            wi2 = MethodWorkItem(
                target_class=target_cls,
                method={"name": "Two", "start_line": 1, "end_line": 12, "source_code": two_blk_src},
                uncovered_lines=[4, 5, 6, 9],
            )
            agent2 = BuildAndCoverageAgent(test_csproj=tproj, generator=gen)
            seen_blocks = []

            def _fake_gen(*_args, **kwargs):
                seen_blocks.append(kwargs["target_block"]["key"])
                idx = len(seen_blocks)
                return [{"name": f"Two_{idx}", "full_text": f"[Fact]\npublic void Two_{idx}() {{ Assert.Equal(0, 0); }}"}]

            no_gain = CoverageSnapshot(
                overall_line_rate=0.5, overall_branch_rate=0.5, lines_valid=8, lines_covered=4,
                branches_valid=4, branches_covered=2, returncode=0,
                raw_output="Passed Two_1",
                classes={"Demo.BigSvc": ClassCoverage("Demo.BL", "Demo.BigSvc", "BigSvc.cs", 0.5, 0.5, 8, 4, [4, 5, 6, 9], {}, {4: 0, 5: 0, 6: 0, 9: 0})},
            )
            with patch.object(gen, "generate_methods", side_effect=_fake_gen):
                with patch.object(agent2, "_fast_build_no_restore", return_value=(True, "")):
                    with patch("testgen.roslyn_pipeline.agents.run_scoped_coverage", return_value=no_gain):
                        res = agent2.process_method(wi2, sc, {}, {}, max_iterations=4)
            self.assertEqual(seen_blocks, ["main:4-6", "main:9-9"])
            self.assertEqual(res.iterations_used, 2)

    def test_slicer_and_helper_gain_edge_cases(self):
        from testgen.roslyn_pipeline.agents import (
            _extract_uncovered_block_specs,
            _slice_large_method_for_target_block,
        )
        from testgen.roslyn_pipeline.coverage import ClassCoverage

        # 1. `} else if (...) {`, braces inside strings/comments, multi-line `if (...)`, and nested braceless `if`
        tricky = (
            "public string Edge(string s, int x, int y)\n"
            "{\n"
            '    var dummy = "{ fake brace }"; // if (ignored) {\n'
            "    if (x == 1) {\n"
            "        return \"one\";\n"
            "    } else if (\n"
            "        x == 2 &&\n"
            "        y == 3\n"
            "    ) {\n"
            "        if (s.Length > 1)\n"
            "            if (s.StartsWith(\"A\"))\n"
            "                return s;\n"
            "    }\n"
            "    return \"none\";\n"
            "}"
        )
        # Line 12 is `return s;`
        specs = _extract_uncovered_block_specs(tricky, 1, [12])
        self.assertEqual(len(specs), 1)
        g = specs[0]["guard_str"]
        self.assertIn("else if (", g)
        self.assertNotIn("if (x == 1)", g)
        self.assertNotIn("if (ignored)", g)
        self.assertIn("if (s.Length > 1)", g)
        self.assertIn('if (s.StartsWith("A"))', g)

        # Multi-line `else if (...)` condition lines preserved when slicing a 100+ line method
        filler = [f"    var v{i} = {i};" for i in range(95)]
        big = "\n".join(tricky.splitlines()[:2] + filler + tricky.splitlines()[2:])
        b_target_line = 12 + 95
        sliced = _slice_large_method_for_target_block(big, 1, [b_target_line], [b_target_line], {})
        self.assertIn("x == 2 &&", sliced)
        self.assertIn("y == 3", sliced)
        self.assertIn('if (s.StartsWith("A"))', sliced)
        self.assertIn(f"UNCOVERED LINE #{b_target_line} [TARGET]", sliced)

        # 2. Extreme 400-line contiguous uncovered block + huge ScaffoldHeader STILL obeys MAX_PROMPT_CHARS
        huge_lines = ["public int Huge(int x) {"] + [f"    x += {i}; // padding line for extreme stress test" for i in range(420)] + ["    return x;", "}"]
        huge_src = "\n".join(huge_lines)
        huge_uncov = list(range(2, 422))
        huge_header = "Test Class: `Huge_AutoGenTests`\n" + "\n".join(
            f"Field: `private readonly Mock<global::Demo.IService{i}> _svc{i}Mock = new();`" for i in range(90)
        )
        cls = {
            "assembly": "Demo.BL",
            "role": "bl",
            "global_name": "global::Demo.HugeSvc",
            "full_name": "Demo.HugeSvc",
            "name": "HugeSvc",
            "methods": [],
            "existing_test_matches": [],
        }
        wi_huge = MethodWorkItem(
            target_class=cls,
            method={"name": "Huge", "start_line": 1, "end_line": len(huge_lines), "source_code": huge_src},
            uncovered_lines=huge_uncov,
        )
        _s, usr_huge = build_method_prompt(huge_header, wi_huge, {}, {}, target_block=_extract_uncovered_block_specs(huge_src, 1, huge_uncov)[0])
        self.assertLessEqual(len(usr_huge), MAX_PROMPT_CHARS)
        self.assertIn("middle trimmed to fit prompt budget", usr_huge)
        self.assertTrue(usr_huge.rstrip().endswith("</OutputNow>"))

        # 3. Helper-block test covering ONLY private helper lines counts as GAIN (NOT falsely reverted!)
        with tempfile.TemporaryDirectory() as tmp:
            tproj = Path(tmp) / "Demo.UnitTests.csproj"
            tproj.write_text('<Project Sdk="Microsoft.NET.Sdk"></Project>', encoding="utf-8")
            sc = scaffold_target_test_file(tproj, cls)
            helper_info = {
                "name": "CalcHelper",
                "start_line": 20,
                "end_line": 25,
                "source_code": "private int CalcHelper(int v) {\n    if (v > 0)\n        return v * 2;\n    return 0;\n}",
                "uncovered_lines": [22],
                "partial_branch_lines": {},
            }
            wi_h = MethodWorkItem(
                target_class=cls,
                method={"name": "Entry", "start_line": 1, "end_line": 5, "source_code": "public int Entry(int v) => CalcHelper(v);"},
                attached_private_helpers=[helper_info],
                uncovered_lines=[],
                baseline_line_rate=1.0,
            )
            mock_client = CustomModelClient(model_name="mock", base_url="https://mock/v1/chat/completions", api_key="tok")
            gen = TestGeneratorAgent(model_client=mock_client)
            agent2 = BuildAndCoverageAgent(test_csproj=tproj, generator=gen)
            snap_h = CoverageSnapshot(
                overall_line_rate=1.0, overall_branch_rate=1.0, lines_valid=5, lines_covered=5,
                branches_valid=2, branches_covered=2, returncode=0,
                raw_output="Passed Entry_HelperBranch",
                classes={"Demo.HugeSvc": ClassCoverage("Demo.BL", "Demo.HugeSvc", "HugeSvc.cs", 1.0, 1.0, 5, 5, [], {}, {1: 1, 20: 1, 21: 1, 22: 1, 23: 1})},
            )
            with patch.object(gen, "generate_methods", return_value=[{"name": "Entry_HelperBranch", "full_text": "[Fact]\npublic void Entry_HelperBranch() { Assert.Equal(2, _sut.Entry(1)); }"}]):
                with patch.object(agent2, "_fast_build_no_restore", return_value=(True, "")):
                    with patch("testgen.roslyn_pipeline.agents.run_scoped_coverage", return_value=snap_h):
                        res_h = agent2.process_method(wi_h, sc, {}, {}, max_iterations=3)
            self.assertEqual(res_h.status, "PASS")
            self.assertEqual(res_h.locked_passed, ["Entry_HelperBranch"])
            self.assertIn("Entry_HelperBranch", sc["file_path"].read_text(encoding="utf-8"))

        # 4. Out-of-range / empty inputs never crash slicer or block extractor
        self.assertEqual(_extract_uncovered_block_specs("", 1, [1, 2]), [])
        self.assertEqual(_extract_uncovered_block_specs("public void F() {}", 10, [1, 99]), [])
        self.assertIn("public void F()", _slice_large_method_for_target_block("public void F() {}", 1, [999], [999], {}))

    def test_full_repo_audit_bug_fixes(self):
        from testgen.roslyn_pipeline.coverage import (
            ClassCoverage,
            CoverageSnapshot,
            _has_package_ref,
            get_class_coverage,
            parse_cobertura_xml,
        )
        from testgen.roslyn_pipeline.discovery import classify_csproj
        from testgen.roslyn_pipeline.test_fixer import (
            _count_call_args,
            _extract_locations,
            _restore_missing_test_attrs,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. preflight sync_project_references must NOT skip Order.csproj when MyOrder.csproj is referenced
            my_order = root / "MyOrder"
            order = root / "Order"
            ut = root / "Order.UnitTests"
            for d in (my_order, order, ut):
                d.mkdir(parents=True, exist_ok=True)
            (my_order / "MyOrder.csproj").write_text("<Project></Project>", encoding="utf-8")
            (order / "Order.csproj").write_text("<Project></Project>", encoding="utf-8")
            ut_proj = ut / "Order.UnitTests.csproj"
            ut_proj.write_text(
                '<Project Sdk="Microsoft.NET.Sdk"><ItemGroup><ProjectReference Include="..\\MyOrder\\MyOrder.csproj" /></ItemGroup></Project>',
                encoding="utf-8",
            )
            added = sync_project_references(ut_proj, [order / "Order.csproj"])
            self.assertTrue(any("Order.csproj" in a and "MyOrder" not in a for a in added), str(added))

            # 2. _has_package_ref handles single quotes and spaces around '='
            sq_proj = root / "Sq.UnitTests.csproj"
            sq_proj.write_text("<Project><ItemGroup><PackageReference Include = 'coverlet.collector' Version='6.0.2' /></ItemGroup></Project>", encoding="utf-8")
            self.assertTrue(_has_package_ref(sq_proj, "coverlet.collector"))

            # 3. flex preflight accepts coverlet.collector resolved in project.assets.json even if omitted from csproj XML
            obj_dir = ut / "obj"
            obj_dir.mkdir(exist_ok=True)
            ut_proj.write_text(
                '<Project Sdk="Microsoft.NET.Sdk"><ItemGroup>'
                '<PackageReference Include="xunit" Version="2.9.2" />'
                '<PackageReference Include="xunit.runner.visualstudio" Version="2.8.2" />'
                '<PackageReference Include="Moq" Version="4.20.72" />'
                '</ItemGroup></Project>',
                encoding="utf-8",
            )
            cache = root / "cache"
            for pkg, ver in (("xunit", "2.9.2"), ("xunit.runner.visualstudio", "2.8.2"), ("moq", "4.20.72"), ("coverlet.collector", "6.0.2")):
                (cache / pkg / ver).mkdir(parents=True, exist_ok=True)
            (obj_dir / "project.assets.json").write_text(
                json.dumps({
                    "packageFolders": {str(cache): {}},
                    "libraries": {
                        "xunit/2.9.2": {},
                        "xunit.runner.visualstudio/2.8.2": {},
                        "Moq/4.20.72": {},
                        "coverlet.collector/6.0.2": {},
                    },
                }),
                encoding="utf-8",
            )
            verified = verify_locked_packages_offline(ut_proj, strict_locked=False)
            self.assertIn("coverlet.collector", verified)

            # 4. get_class_coverage normalizes '+' nested class names & parse_cobertura keeps distinct assemblies separate
            cov_xml = root / "multi.xml"
            cov_xml.write_text(
                '<?xml version="1.0"?><coverage line-rate="0.5" branch-rate="0.5">'
                '<packages>'
                '<package name="AsmA"><classes><class name="Demo.Outer+Inner" filename="Outer.cs"><lines><line number="10" hits="1"/></lines></class></classes></package>'
                '<package name="AsmB"><classes><class name="Demo.Outer+Inner" filename="Outer.cs"><lines><line number="10" hits="0"/></lines></class></classes></package>'
                '</packages></coverage>',
                encoding="utf-8",
            )
            snap = parse_cobertura_xml(cov_xml)
            self.assertEqual(len(snap.classes), 2)
            self.assertIsNotNone(get_class_coverage(snap, "Demo.Outer.Inner"))

            # 5. _extract_locations avoids Foo vs FooBar prefix collision
            foo_dir = root / "Foo"
            foobar_dir = root / "FooBar"
            foo_dir.mkdir(exist_ok=True)
            foobar_dir.mkdir(exist_ok=True)
            p_file = foobar_dir / "Svc.cs"
            p_file.write_text("class Svc {}", encoding="utf-8")
            tf, _tl, pf, pl = _extract_locations(f"   at Svc.Run() in {p_file}:line 5", foo_dir)
            self.assertIsNone(tf)
            self.assertEqual(pf, p_file.resolve())
            self.assertEqual(pl, 5)

            # 6. discovery skips Samples / Templates projects
            sample_proj = root / "Demo.Samples.Web.csproj"
            sample_proj.write_text("<Project></Project>", encoding="utf-8")
            self.assertFalse(classify_csproj(sample_proj, root).is_logic_candidate)

        # 7. _count_call_args handles verbatim string ending with backslash (@"C:\")
        call = 'Run(@"C:\\", "b,c")'
        self.assertEqual(_count_call_args(call, call.index("(")), 2)

        # 8. _restore_missing_test_attrs ignores '[' / ']' inside strings
        orig_attr = '[Theory]\n[InlineData("a[0]", "b")]\npublic void T(string a, string b) { Assert.NotNull(a); }'
        restored = _restore_missing_test_attrs(orig_attr, {"name": "T", "has_test_attr": False, "full_text": "public void T(string a, string b) { Assert.NotNull(b); }"})
        self.assertTrue(restored["has_test_attr"])
        self.assertIn('[InlineData("a[0]", "b")]', restored["full_text"])

        # 9. Roslyn parse-methods lifts stray `using` directive outside wrapper class cleanly
        parsed = parse_test_methods_roslyn("using System;\n[Fact]\npublic void Ok() { Assert.True(1 < 2); }")
        self.assertEqual([m["name"] for m in parsed.get("methods", [])], ["Ok"])
        self.assertEqual(parsed.get("syntax_errors"), [])

    def test_class_wide_sibling_coverage_gain_not_reverted(self):
        from testgen.roslyn_pipeline.coverage import ClassCoverage

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            test_csproj = root / "Demo.UnitTests.csproj"
            test_csproj.write_text('<Project Sdk="Microsoft.NET.Sdk"></Project>', encoding="utf-8")
            target_cls = {
                "assembly": "Demo.BL",
                "role": "bl",
                "name": "Conv",
                "full_name": "Demo.BL.Conv",
                "global_name": "global::Demo.BL.Conv",
                "namespace": "Demo.BL",
                "methods": [],
                "existing_test_matches": [],
                "_baseline_line_rate": 0.0,
                "_uncovered_lines": [10, 11, 12, 20, 21, 22],
            }
            sc = scaffold_target_test_file(test_csproj, target_cls)
            wi = MethodWorkItem(
                target_class=target_cls,
                method={"name": "Write", "start_line": 20, "end_line": 22, "source_code": "public void Write() { }"},
                uncovered_lines=[20, 21, 22],
                baseline_line_rate=0.0,
            )
            mock_client = CustomModelClient(model_name="mock", base_url="https://mock/v1/chat/completions", api_key="tok")
            gen = TestGeneratorAgent(model_client=mock_client)
            agent2 = BuildAndCoverageAgent(test_csproj=test_csproj, generator=gen)

            # Test hits sibling Read (lines 10, 11, 12) while Write (20, 21, 22) remains uncovered
            sib_gain_snap = CoverageSnapshot(
                overall_line_rate=0.5, overall_branch_rate=0.5, lines_valid=6, lines_covered=3,
                branches_valid=2, branches_covered=1, returncode=0,
                raw_output="Passed Read_HitsSibling",
                classes={"Demo.BL.Conv": ClassCoverage("Demo.BL", "Demo.BL.Conv", "Conv.cs", 0.5, 0.5, 6, 3, [20, 21, 22], {}, {10: 1, 11: 1, 12: 1, 20: 0, 21: 0, 22: 0})},
            )
            gen_1 = [{"name": "Read_HitsSibling", "full_text": "[Fact]\npublic void Read_HitsSibling() { Assert.True(true); }"}]
            gen_2 = [{"name": "Read_DupZeroGain", "full_text": "[Fact]\npublic void Read_DupZeroGain() { Assert.True(true); }"}]
            with patch.object(gen, "generate_methods", side_effect=[gen_1, gen_2]):
                with patch.object(agent2, "_fast_build_no_restore", return_value=(True, "")):
                    with patch("testgen.roslyn_pipeline.agents.run_scoped_coverage", return_value=sib_gain_snap):
                        res = agent2.process_method(wi, sc, {}, {}, max_iterations=2)

            # First test MUST be kept (+3 sibling lines); second test MUST be reverted (0 new lines)
            self.assertEqual(res.locked_passed, ["Read_HitsSibling"])
            content = sc["file_path"].read_text(encoding="utf-8")
            self.assertIn("Read_HitsSibling", content)
            self.assertNotIn("Read_DupZeroGain", content)

    def test_empty_or_classless_scaffold_auto_heals_and_inject_never_crashes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            test_csproj = root / "Demo.UnitTests.csproj"
            test_csproj.write_text('<Project Sdk="Microsoft.NET.Sdk"></Project>', encoding="utf-8")
            ag_dir = root / "AutoGenerated"
            ag_dir.mkdir(parents=True, exist_ok=True)
            target_file = ag_dir / "Svc_AutoGenTests.cs"
            # Simulate leftover 0-byte / comment-only file from interrupted previous run
            target_file.write_text("// truncated\n", encoding="utf-8")

            # 1. inject_methods_at_anchor returns [] + descriptive error (does NOT throw RuntimeError)
            errs = []
            inserted = inject_methods_at_anchor(
                target_file,
                [{"name": "T", "full_text": "[Fact]\npublic void T() { Assert.True(true); }"}],
                syntax_errors_out=errs,
            )
            self.assertEqual(inserted, [])
            self.assertTrue(any("No class declaration found" in e for e in errs), str(errs))

            # 2. scaffold_target_test_file with overwrite=False automatically repairs classless file
            target_cls = {
                "assembly": "Demo.BL",
                "role": "bl",
                "name": "Svc",
                "full_name": "Demo.BL.Svc",
                "global_name": "global::Demo.BL.Svc",
                "namespace": "Demo.BL",
                "methods": [],
                "existing_test_matches": [],
            }
            sc = scaffold_target_test_file(test_csproj, target_cls, overwrite=False)
            healed = sc["file_path"].read_text(encoding="utf-8")
            self.assertIn("public sealed class Svc_AutoGenTests", healed)
            self.assertIn("// === AGENT_METHODS_ANCHOR ===", healed)

            # 3. Injection now succeeds cleanly on the repaired file
            inserted2 = inject_methods_at_anchor(
                sc["file_path"],
                [{"name": "T", "full_text": "[Fact]\npublic void T() { Assert.True(true); }"}],
            )
            self.assertEqual(inserted2, ["T"])

    def test_helper_contracts_dep_priority_and_subfix_error_focus(self):
        from testgen.roslyn_pipeline.agents import (
            _extract_focused_test_error,
            _extract_uncovered_block_specs,
        )

        # 1. Non-targeted 80-line private helper emits contract only (no body dumped into <TargetMethod>),
        #    while <DependencySignatures> includes helper's DTO types and sits ahead of helper contracts.
        filler_body = "\n".join(f"    var x{i} = {i};" for i in range(60))
        helper_src = (
            "private HelperRes FormatHelper(HelperReq input)\n{\n"
            + filler_body
            + "\n    return new HelperRes { Tag = input.Code };\n}"
        )
        cls = {
            "assembly": "Demo.BL",
            "role": "bl",
            "global_name": "global::Demo.Svc",
            "full_name": "Demo.Svc",
            "name": "Svc",
            "methods": [],
            "existing_test_matches": [],
        }
        sym = {
            "global::Demo.HelperReq": {
                "name": "HelperReq",
                "kind": "class",
                "properties": ["string Code { get; set; }"],
                "referenced_types": [],
            },
            "global::Demo.HelperRes": {
                "name": "HelperRes",
                "kind": "class",
                "properties": ["string Tag { get; set; }"],
                "referenced_types": [],
            },
        }
        wi = MethodWorkItem(
            target_class=cls,
            method={
                "name": "Run",
                "start_line": 1,
                "end_line": 5,
                "source_code": (
                    "public HelperRes Run(HelperReq req)\n{\n"
                    "    if (req.Code != null && req.Code.Length > 3 && req.Code.StartsWith(\"AB\") && req.Code.EndsWith(\"YZ\") && req.Code.Contains(\"_\"))\n"
                    "        return FormatHelper(req);\n"
                    "    return new HelperRes();\n}"
                ),
                "referenced_types": ["global::Demo.HelperReq"],
            },
            attached_private_helpers=[{
                "name": "FormatHelper",
                "start_line": 20,
                "end_line": 85,
                "signature": "private HelperRes FormatHelper(HelperReq input)",
                "source_code": helper_src,
                "uncovered_lines": [50],
                "referenced_types": ["global::Demo.HelperRes"],
            }],
            uncovered_lines=[4],
        )
        main_blk = _extract_uncovered_block_specs(wi.method["source_code"], 1, [4])[0]
        self.assertIn("Contains(\"_\")", main_blk["guard_str"])  # not clipped at 110 chars

        _s, usr = build_method_prompt("hdr", wi, sym, {}, target_block=main_blk)
        self.assertNotIn("var x25 = 25;", usr)
        self.assertIn("<CalledHelperContracts>", usr)
        self.assertIn("private HelperRes FormatHelper(HelperReq input)", usr)
        self.assertIn("<DependencySignatures>", usr)
        self.assertIn("string Tag { get; set; }", usr)
        self.assertLess(usr.index("<DependencySignatures>"), usr.index("<CalledHelperContracts>"))

        # 2. Targeted private helper (is_helper=True) STILL includes its sliced body inside <TargetMethod>
        h_blk = _extract_uncovered_block_specs(helper_src, 20, [50], is_helper=True, helper_name="FormatHelper")[0]
        _s2, usr_h = build_method_prompt("hdr", wi, sym, {}, target_block=h_blk)
        self.assertIn("// --- Targeted Private Helper ---", usr_h)
        self.assertIn("UNCOVERED LINE #50 [TARGET]", usr_h)

        # 3. _extract_focused_test_error preserves assertion line even with huge trailing text
        raw_out = "Build started...\nFailed SvcTests.T\nAssert.NotNull() Failure: Value is null\n" + ("trailer line\n" * 120)
        focused = _extract_focused_test_error(raw_out)
        self.assertIn("Assert.NotNull() Failure: Value is null", focused)

        # 4. repair_single_test keeps tail `return` of >3000-char method and emits Assert.NotNull hint
        mock_client = CustomModelClient(model_name="mock", base_url="https://mock/v1/chat/completions", api_key="tok")
        gen = TestGeneratorAgent(model_client=mock_client)
        long_m = "public string LongOp() {\n" + ("    var step = 1234567890;\n" * 140) + '    return "FINAL_RET";\n}'
        captured = []

        def fake_gen(system_prompt, user_prompt, **_kw):
            captured.append(user_prompt)
            return ModelResponse(content="```csharp\n[Fact]\npublic void T() { Assert.Null(null); }\n```", model="mock")

        with patch.object(mock_client, "generate", side_effect=fake_gen):
            gen.repair_single_test(
                scaffold_header="hdr",
                method_name="T",
                broken_code="[Fact]\npublic void T() { Assert.NotNull(null); }",
                error_detail="Assert.NotNull() Failure: Value is null",
                target_method_source=long_m,
            )
        self.assertIn("FINAL_RET", captured[0])
        self.assertIn("middle omitted", captured[0])
        self.assertIn("Assert.NotNull", captured[0])

    def test_copilot_diagnosis_fixes(self):
        from testgen.roslyn_pipeline.agents import (
            _build_compile_error_coaching,
            _build_diagnostic_symbol_hints,
            _format_dependency_signatures,
        )
        from testgen.roslyn_pipeline.coverage import ClassCoverage

        sym_table = {
            "global::Demo.Model.UTFundProfile": {
                "name": "UTFundProfile",
                "kind": "class",
                "properties": ["bool IsActive { get; set; }"],
                "referenced_types": [],
            },
            "global::Demo.Model.UTFundProduct": {
                "name": "UTFundProduct",
                "kind": "class",
                "properties": ["[JsonPropertyName(\"tx_flag\")] bool TransactionControls { get; set; }"],
                "referenced_types": [],
            },
            "global::Demo.Data.ProductContext": {
                "name": "ProductContext",
                "kind": "class",
                "properties": ["DbSet<UTFundProfile> Profiles { get; set; }"],
                "referenced_types": [],
            },
            "global::Demo.Common.AppSettings": {
                "name": "AppSettings",
                "kind": "class",
                "properties": ["string BaseUrl { get; set; }"],
                "referenced_types": [],
            },
        }

        # 1. Fuzzy CS0234/CS0246 + case-insensitive + JSON Path 'Prop' lookup
        hints = _build_diagnostic_symbol_hints(
            [
                "error CS0234: The type or namespace name 'UTFP' does not exist",
                "error CS0246: The type or namespace name 'utfundproduct' could not be found",
                "Newtonsoft.Json.JsonReaderException: Could not convert string to boolean: Y. Path 'TransactionControls'",
            ],
            sym_table,
            {},
        )
        self.assertIn("global::Demo.Model.UTFundProfile", hints)
        self.assertIn("global::Demo.Model.UTFundProduct", hints)
        self.assertIn("bool TransactionControls { get; set; }", hints)

        # 2. CS0029, CS1503 IOptions<T>, and CS1061 coaching
        coach = _build_compile_error_coaching([
            "error CS0029: Cannot implicitly convert type 'System.DateTime' to 'string'",
            "error CS1503: cannot convert from 'AppSettings' to 'IOptions<AppSettings>'",
            "error CS1061: 'ProductContext' does not contain a definition for 'WrongSet'",
        ])
        self.assertIn("CS0029", coach)
        self.assertIn("Options.Create", coach)
        self.assertIn("CS1061", coach)

        # 3. Constructor db_context + options inner types seeded into <DependencySignatures>
        target_cls = {
            "selected_constructor": {
                "parameters": [
                    {"di_kind": "db_context", "type_global": "global::Demo.Data.ProductContext"},
                    {"di_kind": "options", "type_global": "global::Microsoft.Extensions.Options.IOptions<global::Demo.Common.AppSettings>", "inner_type_global": "global::Demo.Common.AppSettings"},
                ]
            }
        }
        dep_txt = _format_dependency_signatures({"referenced_types": []}, [], sym_table, {}, target_cls=target_cls)
        self.assertIn("global::Demo.Data.ProductContext", dep_txt)
        self.assertIn("global::Demo.Common.AppSettings", dep_txt)

        # 4. JsonReaderException trap hint in repair_single_test
        mock_client = CustomModelClient(model_name="mock", base_url="https://mock/v1/chat/completions", api_key="tok")
        gen = TestGeneratorAgent(model_client=mock_client)
        seen_prompts = []

        def _cap(system_prompt, user_prompt, **_kw):
            seen_prompts.append(user_prompt)
            return ModelResponse(content="```csharp\n[Fact]\npublic void J() { Assert.True(true); }\n```", model="mock")

        with patch.object(mock_client, "generate", side_effect=_cap):
            gen.repair_single_test(
                scaffold_header="hdr",
                method_name="J",
                broken_code='[Fact]\npublic void J() { Assert.NotNull("{}"); }',
                error_detail="Newtonsoft.Json.JsonReaderException: Could not convert string to boolean: Y. Path 'TransactionControls'",
            )
        self.assertIn("true`/`false", seen_prompts[0])

        # 5. Checkpoint is_completed skips ONLY classes > min_rate (never BELOW_TARGET even if done=True!)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cp = PipelineCheckpoint(root / "cp.json")
            cp.record_class("Demo.Low", "Demo", "bl", 0.05, 0.40, 0.30, 0, 1, "", [10], [], min_rate=0.95)
            self.assertFalse(cp.is_completed("Demo.Low", min_rate=0.95))
            cp.record_class("Demo.High", "Demo", "bl", 0.80, 0.96, 0.90, 2, 3, "", [], [], min_rate=0.95)
            self.assertTrue(cp.is_completed("Demo.High", min_rate=0.95))

            # Report preserves checkpoint final_line_rate when final_snapshot is empty (lines_valid=0)
            base_snap = CoverageSnapshot(0.05, 0.05, 100, 5, 20, 1, {}, None)
            empty_fin = CoverageSnapshot(0.0, 0.0, 0, 0, 0, 0, {}, None)
            out = generate_coverage_reports(
                root / "reports",
                {"target_classes": [{"full_name": "Demo.Low", "assembly": "Demo", "role": "bl", "existing_test_matches": []}], "coverage_assemblies": ["Demo"], "excluded_assemblies": []},
                base_snap,
                empty_fin,
                cp,
                coverage_target=95.0,
            )
            rep = json.loads(out["json"].read_text(encoding="utf-8"))
            self.assertEqual(rep["classes"][0]["final_line_pct"], 40.0)
            self.assertIn("BELOW", rep["overall"]["gate_status"])

            # 6. Unrescued failing-only execution must NOT advance class_uncovered_lines!
            tproj = root / "Demo.UnitTests.csproj"
            tproj.write_text('<Project Sdk="Microsoft.NET.Sdk"></Project>', encoding="utf-8")
            tcls = {
                "assembly": "Demo",
                "role": "bl",
                "name": "Svc",
                "full_name": "Demo.Svc",
                "global_name": "global::Demo.Svc",
                "namespace": "Demo",
                "methods": [],
                "existing_test_matches": [],
                "_baseline_line_rate": 0.0,
                "_uncovered_lines": [10, 11, 12],
            }
            sc = scaffold_target_test_file(tproj, tcls)
            wi = MethodWorkItem(
                target_class=tcls,
                method={"name": "Run", "start_line": 10, "end_line": 12, "source_code": "public void Run() {}"},
                uncovered_lines=[10, 11, 12],
                baseline_line_rate=0.0,
            )
            agent2 = BuildAndCoverageAgent(test_csproj=tproj, generator=gen)
            crash_snap = CoverageSnapshot(
                overall_line_rate=0.33, overall_branch_rate=0.0, lines_valid=3, lines_covered=1,
                branches_valid=0, branches_covered=0, returncode=1,
                raw_output="Failed Run_Crashes",
                classes={"Demo.Svc": ClassCoverage("Demo", "Demo.Svc", "Svc.cs", 0.33, 0.0, 3, 1, [11, 12], {}, {10: 1, 11: 0, 12: 0})},
            )
            with patch.object(gen, "generate_methods", return_value=[{"name": "Run_Crashes", "full_text": "[Fact]\npublic void Run_Crashes() { Assert.True(true); }"}]):
                with patch.object(agent2, "_fast_build_no_restore", return_value=(True, "")):
                    with patch("testgen.roslyn_pipeline.agents.run_scoped_coverage", return_value=crash_snap):
                        res_crash = agent2.process_method(wi, sc, sym_table, {}, max_iterations=1, max_sub_iterations=0)
            self.assertEqual(agent2.class_uncovered_lines["Demo.Svc"], {10, 11, 12})
            self.assertEqual(res_crash.final_line_rate, 0.0)
            self.assertEqual(wi.uncovered_lines, [10, 11, 12])

    def test_copilot_round2_metadata_json_and_repair_memory(self):
        from testgen.roslyn_pipeline.agents import _format_dependency_signatures

        # 1. Focus DTO property #35 kept, JSON contract prioritized, unrelated DbContext entity skipped
        big_props = [f"string Filler{i:02d} {{ get; set; }}" for i in range(34)] + [
            '[JsonProperty("tx_ctrl")] bool TargetFlag { get; set; }'
        ]
        sym = {
            "global::Demo.OrderDto": {
                "name": "OrderDto",
                "kind": "class",
                "properties": big_props,
                "referenced_types": [],
            },
            "global::Demo.AppDbContext": {
                "name": "AppDbContext",
                "kind": "class",
                "is_db_context": True,
                "properties": ["DbSet<UsedEntity> Used { get; set; }", "DbSet<UnrelatedEntity> Unrelated { get; set; }"],
                "referenced_types": ["global::Demo.UsedEntity", "global::Demo.UnrelatedEntity"],
            },
            "global::Demo.UsedEntity": {
                "name": "UsedEntity",
                "kind": "class",
                "properties": ["int Id { get; set; }"],
                "referenced_types": [],
            },
            "global::Demo.UnrelatedEntity": {
                "name": "UnrelatedEntity",
                "kind": "class",
                "properties": ["string Noise { get; set; }"],
                "referenced_types": [],
            },
        }
        tcls = {
            "selected_constructor": {
                "parameters": [{"di_kind": "db_context", "type_global": "global::Demo.AppDbContext"}]
            }
        }
        dep = _format_dependency_signatures(
            {"referenced_types": ["global::Demo.OrderDto"]},
            [],
            sym,
            {},
            focus_text="JsonConvert.DeserializeObject<OrderDto>(raw); if (dto.TargetFlag) { var u = _dbContext.Used; }",
            target_cls=tcls,
        )
        self.assertIn("JSON Contract:", dep)
        self.assertIn('[JsonProperty("tx_ctrl")] bool TargetFlag { get; set; }', dep)
        self.assertIn("global::Demo.UsedEntity", dep)
        self.assertNotIn("global::Demo.UnrelatedEntity", dep)

        # 2. _repair_single_failing_method preserves prior failed values across sub-attempts
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tproj = root / "Demo.UnitTests.csproj"
            tproj.write_text('<Project Sdk="Microsoft.NET.Sdk"></Project>', encoding="utf-8")
            sc = scaffold_target_test_file(
                tproj,
                {"assembly": "Demo", "role": "bl", "name": "Svc", "full_name": "Demo.Svc", "global_name": "global::Demo.Svc", "namespace": "Demo", "methods": [], "existing_test_matches": []},
            )
            mock_client = CustomModelClient(model_name="mock", base_url="https://mock/v1/chat/completions", api_key="tok")
            gen = TestGeneratorAgent(model_client=mock_client)
            agent2 = BuildAndCoverageAgent(test_csproj=tproj, generator=gen)
            seen = []

            def _fake_gen(system_prompt, user_prompt, **_kw):
                seen.append(user_prompt)
                return ModelResponse(content='```csharp\n[Fact]\npublic void Map_Test() { Assert.NotNull("ok"); }\n```', model="mock")

            with (
                patch.object(mock_client, "generate", side_effect=_fake_gen),
                patch.object(agent2, "_fast_build_no_restore", return_value=(True, "")),
                patch.object(agent2, "_fast_test_single_no_build", return_value=(False, "Newtonsoft.Json.JsonReaderException: Could not convert string to boolean: Y. Path 'TargetFlag'")),
            ):
                agent2._repair_single_failing_method(
                    test_file=sc["file_path"],
                    test_fqn=sc["test_class_fqn"],
                    scaffold_header="hdr",
                    method_name="Map_Test",
                    broken_code='[Fact]\npublic void Map_Test() { Assert.NotNull("{}"); }',
                    initial_error="Newtonsoft.Json.JsonReaderException: Unexpected character encountered while parsing value: [. Path 'TargetFlag'",
                    initial_throwing_snippet="",
                    symbol_table=sym,
                    collisions={},
                    extra_usings=[],
                    max_sub_iterations=2,
                )
            self.assertEqual(len(seen), 2)
            self.assertIn("<PreviousFailedAttempts>", seen[1])
            self.assertIn("parsing value: [", seen[1])
            self.assertIn("'['", seen[1])
            self.assertIn("'Y'", seen[1])
            self.assertIn("bool TargetFlag { get; set; }", seen[1])

    def test_options_mutability_prop_cap_jsonconvert_and_compile_history(self):
        from testgen.roslyn_pipeline.agents import (
            _build_compile_error_coaching,
            _format_symbol_block,
            _resolve_missing_usings_from_code,
        )

        # 1. Non-focus DTO keeps 25 properties (not truncated down to 12!)
        dto_25 = {"name": "BigDto", "kind": "class", "properties": [f"string P{i:02d} {{ get; set; }}" for i in range(25)]}
        blk = _format_symbol_block("global::Demo.BigDto", dto_25, {}, is_focus_type=False)
        self.assertIn("P24", blk)

        # 2. CS1503 bool? & JsonConvert CS0103 coaching
        coach = _build_compile_error_coaching([
            "error CS1503: cannot convert from 'bool?' to 'bool'",
            "error CS0103: The name 'JsonConvert' does not exist in the current context",
        ])
        self.assertIn("Assert.True(val == true)", coach)
        self.assertIn("global::Newtonsoft.Json.JsonConvert", coach)

        # 3. _resolve_missing_usings_from_code adds Newtonsoft.Json only when referenced by project/target
        usings = _resolve_missing_usings_from_code(
            [{"full_text": "var s = JsonConvert.SerializeObject(new object());"}],
            ["global::Newtonsoft.Json.JsonConvert"],
            {},
            {},
        )
        self.assertIn("Newtonsoft.Json", usings)
        usings_none = _resolve_missing_usings_from_code(
            [{"full_text": "var s = JsonConvert.SerializeObject(new object());"}],
            [],
            {},
            {},
        )
        self.assertNotIn("Newtonsoft.Json", usings_none)

        # 4. Roslyn scaffold makes IOptions<T> `_*Value` field mutable (no readonly -> no CS0191) and emits header note
        with tempfile.TemporaryDirectory() as tmp:
            tproj = Path(tmp) / "Demo.UnitTests.csproj"
            tproj.write_text('<Project Sdk="Microsoft.NET.Sdk"></Project>', encoding="utf-8")
            tcls = {
                "assembly": "Demo",
                "role": "bl",
                "name": "CfgSvc",
                "full_name": "Demo.CfgSvc",
                "global_name": "global::Demo.CfgSvc",
                "namespace": "Demo",
                "methods": [],
                "existing_test_matches": [],
                "selected_constructor": {
                    "parameters": [{
                        "name": "appSettings",
                        "type_display": "IOptions<AppSettings>",
                        "type_global": "global::Microsoft.Extensions.Options.IOptions<global::Demo.AppSettings>",
                        "di_kind": "options",
                        "inner_type_global": "global::Demo.AppSettings",
                        "default_expr": "new()",
                    }]
                },
            }
            sc = scaffold_target_test_file(tproj, tcls)
            cs_text = sc["file_path"].read_text(encoding="utf-8")
            self.assertIn("private global::Demo.AppSettings _appSettingsValue = new();", cs_text)
            self.assertNotIn("private readonly global::Demo.AppSettings _appSettingsValue", cs_text)
            self.assertIn("Options.Create", sc["scaffold_header"])

    def test_sut_cs0191_auto_fix_dbcontext_filter_and_depth3_nested_dto(self):
        from testgen.roslyn_pipeline.agents import _auto_fix_common_syntax_slips, _format_dependency_signatures

        # 1. `_sut = CreateSut(...)` auto-rewrites to local variable safely (prevents CS0191 on old scaffolds!)
        fixed = _auto_fix_common_syntax_slips({
            "full_text": (
                "[Fact]\npublic void T() {\n"
                '    var before = _sut.ToString(); // keep "_sut"\n'
                "    _sut = CreateSut();\n"
                '    var msg = "_sut.Stay()";\n'
                "    Assert.NotNull(_sut.Run(before + msg));\n"
                "}"
            )
        })["full_text"]
        self.assertIn("var before = _sut.ToString();", fixed)
        self.assertIn("var _localSut = CreateSut();", fixed)
        self.assertIn('var msg = "_sut.Stay()";', fixed)
        self.assertIn("_localSut.Run(before + msg)", fixed)

        # 2. 40-table DbContext emits only the touched DbSet<Used> AND depth-3 nested DTO still fits!
        db_props = [f"DbSet<UnusedTable{i:02d}> Unused{i:02d} {{ get; set; }}" for i in range(40)] + [
            "DbSet<UsedRow> UsedRows { get; set; }"
        ]
        sym = {
            "global::Demo.BigDbContext": {
                "name": "BigDbContext",
                "kind": "class",
                "is_db_context": True,
                "properties": db_props,
                "referenced_types": ["global::Demo.UsedRow"],
            },
            "global::Demo.UsedRow": {"name": "UsedRow", "kind": "class", "properties": ["int Id { get; set; }"], "referenced_types": []},
            "global::Demo.Root": {"name": "Root", "kind": "class", "properties": ["Level1 Details { get; set; }"], "referenced_types": ["global::Demo.Level1"]},
            "global::Demo.Level1": {"name": "Level1", "kind": "class", "properties": ["Level2 Controls { get; set; }"], "referenced_types": ["global::Demo.Level2"]},
            "global::Demo.Level2": {"name": "Level2", "kind": "class", "properties": ["Level3 Leaf { get; set; }"], "referenced_types": ["global::Demo.Level3"]},
            "global::Demo.Level3": {"name": "Level3", "kind": "class", "properties": ["bool Enabled { get; set; }"], "referenced_types": []},
        }
        dep = _format_dependency_signatures(
            {"referenced_types": ["global::Demo.Root"], "source_code": "var r = _dbContext.UsedRows.ToList();"},
            [],
            sym,
            {},
            focus_text="Root x;",
            target_cls={"selected_constructor": {"parameters": [{"di_kind": "db_context", "type_global": "global::Demo.BigDbContext"}]}},
        )
        self.assertIn("UsedRows", dep)
        self.assertNotIn("UnusedTable15", dep)
        self.assertIn("global::Demo.Level3", dep)
        self.assertIn("bool Enabled { get; set; }", dep)

        # 3. Roslyn scaffold emits mutable `private ... _sut;` (no readonly -> no CS0191)
        with tempfile.TemporaryDirectory() as tmp:
            tproj = Path(tmp) / "Demo.UnitTests.csproj"
            tproj.write_text('<Project Sdk="Microsoft.NET.Sdk"></Project>', encoding="utf-8")
            sc = scaffold_target_test_file(
                tproj,
                {"assembly": "Demo", "role": "bl", "name": "Svc", "full_name": "Demo.Svc", "global_name": "global::Demo.Svc", "namespace": "Demo", "methods": [], "existing_test_matches": []},
            )
            cs_text = sc["file_path"].read_text(encoding="utf-8")
            self.assertIn("private global::Demo.Svc _sut;", cs_text)
            self.assertNotIn("private readonly global::Demo.Svc _sut;", cs_text)


if __name__ == "__main__":
    unittest.main()
