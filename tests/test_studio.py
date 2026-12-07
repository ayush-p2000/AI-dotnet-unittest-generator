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
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from testgen.agent_loop import TestGenLoop
from testgen.author import AuthorAgent, extract_csharp_code
from testgen.chunker import (
    MethodChunk,
    build_optimized_target_code,
    build_test_class_skeleton,
    detect_forbidden_libraries,
    extract_method_chunks,
    get_region_block,
    prioritize_methods,
    salvage_region_without_failing_tests,
    select_helper_methods,
    skeletonize_dependency,
    splice_method_region,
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
from testgen.dotnet import (
    ensure_test_nuget_config,
    is_supported_tfm,
    parse_tfm_major,
    run_subprocess_safe,
    select_supported_tfm,
    write_text_resilient,
)
from testgen.memory import FileIterationMemory
from testgen.model_client import (
    CustomModelClient,
    ModelNotConfiguredError,
    ModelRateLimitError,
    ModelResponse,
    get_token_budget,
)
from testgen.scaffold import (
    _sync_template_packages_to_available_versions,
    add_package_if_missing,
    detect_target_framework,
    ensure_referenced_projects_linked,
    get_efcore_version,
    repair_nuget_nu1102,
)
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

    def _write_csproj(self, path: Path, tfm: str = "net8.0", refs: list = None) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        ref_lines = "\n".join(
            f'    <ProjectReference Include="{ref}" />' for ref in (refs or [])
        )
        item_group = f"\n  <ItemGroup>\n{ref_lines}\n  </ItemGroup>\n" if ref_lines else ""
        path.write_text(
            '<Project Sdk="Microsoft.NET.Sdk">\n'
            f"  <PropertyGroup><TargetFramework>{tfm}</TargetFramework></PropertyGroup>\n"
            f"{item_group}</Project>\n",
            encoding="utf-8",
        )
        return path

    def test_reference_wiring_discovers_solution_projects_outside_scan_root(self):
        """A scan rooted at a project folder must still reference sibling projects via the .sln."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            app = self._write_csproj(base / "src" / "App" / "App.csproj", refs=[r"..\Core\Core.csproj"])
            core = self._write_csproj(base / "src" / "Core" / "Core.csproj")
            infra = self._write_csproj(base / "src" / "Infra" / "Infra.csproj")
            web = self._write_csproj(base / "src" / "Web" / "Web.csproj")

            sln_lines = ["Microsoft Visual Studio Solution File, Format Version 12.00"]
            for i, project in enumerate((app, core, infra, web)):
                rel = project.relative_to(base)
                sln_lines.append(
                    f'Project("{{FAE04EC0-301F-11D3-BF4B-00C04F79EFBC}}") = "{project.stem}", '
                    f'"{rel}", "{{00000000-0000-0000-0000-00000000000{i}}}"'
                )
                sln_lines.append("EndProject")
            (base / "Bos.sln").write_text("\n".join(sln_lines) + "\n", encoding="utf-8")

            test_csproj = self._write_csproj(
                base / "tests" / "App.Tests" / "App.Tests.csproj",
                refs=[r"..\..\src\App\App.csproj"],
            )

            added = ensure_referenced_projects_linked(
                app,
                test_csproj,
                additional_projects=[],
                root=app.parent,
            )

            text = test_csproj.read_text(encoding="utf-8")
            self.assertEqual(added, 3)
            self.assertIn("Core.csproj", text)
            self.assertIn("Infra.csproj", text)
            self.assertIn("Web.csproj", text)

            # Second run must be idempotent (no duplicate references).
            added_again = ensure_referenced_projects_linked(
                app,
                test_csproj,
                additional_projects=[str(app), str(core), str(infra), str(web)],
                root=app.parent,
            )
            self.assertEqual(added_again, 0)
            self.assertEqual(test_csproj.read_text(encoding="utf-8").count("App.csproj"), 1)

    def test_reference_wiring_uses_manifest_projects_without_solution(self):
        """Manifest project paths are authoritative even when no .sln exists."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            app = self._write_csproj(base / "App" / "App.csproj")
            billing = self._write_csproj(base / "Billing" / "Billing.csproj")
            reporting = self._write_csproj(base / "Reporting" / "Reporting.csproj")
            test_csproj = self._write_csproj(base / "tests" / "App.Tests" / "App.Tests.csproj")

            added = ensure_referenced_projects_linked(
                app,
                test_csproj,
                additional_projects=[app, billing, reporting],
                root=app.parent,
            )

            text = test_csproj.read_text(encoding="utf-8")
            self.assertEqual(added, 3)
            self.assertIn("App.csproj", text)
            self.assertIn("Billing.csproj", text)
            self.assertIn("Reporting.csproj", text)

    def test_reference_wiring_finds_sibling_projects_without_solution(self):
        """No .sln: discovery walks up to the workspace root to find sibling projects."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            app = self._write_csproj(base / "src" / "App" / "App.csproj")
            core = self._write_csproj(base / "src" / "Core" / "Core.csproj")
            infra = self._write_csproj(base / "src" / "Infra" / "Infra.csproj")
            test_csproj = self._write_csproj(base / "tests" / "App.Tests" / "App.Tests.csproj")

            added = ensure_referenced_projects_linked(
                app,
                test_csproj,
                additional_projects=[],
                root=app.parent,
            )

            text = test_csproj.read_text(encoding="utf-8")
            self.assertEqual(added, 3)
            self.assertIn("App.csproj", text)
            self.assertIn("Core.csproj", text)
            self.assertIn("Infra.csproj", text)

    def test_reference_wiring_skips_test_projects_and_incompatible_tfms(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            app = self._write_csproj(base / "App" / "App.csproj")
            good = self._write_csproj(base / "Shared" / "Shared.csproj")
            legacy = self._write_csproj(base / "Legacy" / "Legacy.csproj", tfm="net48")
            test_helper = self._write_csproj(base / "Helper.Tests" / "Helper.Tests.csproj")
            test_csproj = self._write_csproj(base / "tests" / "App.Tests" / "App.Tests.csproj")

            with patch("testgen.scaffold.get_logger") as mock_logger:
                mock_logger.return_value.info = lambda *a, **k: None
                mock_logger.return_value.warning = lambda *a, **k: None
                added = ensure_referenced_projects_linked(
                    app,
                    test_csproj,
                    additional_projects=[app, good, legacy, test_helper],
                    root=app.parent,
                )

            text = test_csproj.read_text(encoding="utf-8")
            self.assertEqual(added, 2)  # App + Shared
            self.assertIn("Shared.csproj", text)
            self.assertNotIn("Legacy.csproj", text)
            self.assertNotIn("Helper.Tests.csproj", text)

    def test_artifactory_nuget_config_source_args_and_nu1102_heal(self):
        with tempfile.TemporaryDirectory() as tmp:
            tests_dir = Path(tmp)
            csproj = tests_dir / "RIM.BOS.BL.Tests.csproj"
            csproj.write_text(
                '<Project Sdk="Microsoft.NET.Sdk">\n'
                '  <ItemGroup>\n'
                '    <PackageReference Include="xunit" Version="2.5.3" />\n'
                '    <PackageReference Include="xunit.runner.visualstudio" Version="2.5.3" />\n'
                '  </ItemGroup>\n'
                '</Project>\n',
                encoding="utf-8",
            )

            art_url = "https://artifactory.example.local/artifactory/api/nuget/v3/nuget-virtual/index.json"
            with patch.dict(
                os.environ,
                {
                    "NUGET_SOURCE_URL": art_url,
                    "NUGET_SOURCE_NAME": "Artifactory",
                    "NUGET_ONLY_CUSTOM_SOURCE": "true",
                    "NUGET_MOQ_VERSION": "4.20.72",
                },
                clear=False,
            ):
                cfg = ensure_test_nuget_config(tests_dir)
                self.assertIsNotNone(cfg)
                cfg_text = cfg.read_text(encoding="utf-8")
                self.assertIn("<clear />", cfg_text)
                self.assertIn(f'key="Artifactory" value="{art_url}" protocolVersion="3"', cfg_text)
                self.assertIn("<disabledPackageSources>", cfg_text)
                self.assertIn('<add key="nuget.org" value="true" />', cfg_text)

                with patch("testgen.scaffold.run") as mock_run:
                    add_package_if_missing(csproj, "Moq")
                    mock_run.assert_called_once()
                    cmd = mock_run.call_args[0][0]
                    self.assertIn("--source", cmd)
                    self.assertIn(art_url, cmd)
                    self.assertIn("--version", cmd)
                    self.assertIn("4.20.72", cmd)

                with patch("testgen.scaffold.run") as mock_sync_run:
                    _sync_template_packages_to_available_versions(csproj)
                    # Should resolve latest available xunit & runner from Artifactory without --version
                    added_pkgs = [call[0][0][4] for call in mock_sync_run.call_args_list]
                    self.assertEqual(added_pkgs, ["xunit", "xunit.runner.visualstudio"])
                    for call in mock_sync_run.call_args_list:
                        cmd = call[0][0]
                        self.assertIn("--source", cmd)
                        self.assertNotIn("--version", cmd)

                # Restore original csproj before checking NuGet.config preservation and NU1102 heal
                csproj.write_text(
                    '<Project Sdk="Microsoft.NET.Sdk">\n'
                    '  <ItemGroup>\n'
                    '    <PackageReference Include="xunit" Version="2.5.3" />\n'
                    '    <PackageReference Include="xunit.runner.visualstudio" Version="2.5.3" />\n'
                    '  </ItemGroup>\n'
                    '</Project>\n',
                    encoding="utf-8",
                )

                # Preserves unmanaged user NuGet.config
                custom_cfg = tests_dir / "NuGet.config"
                custom_cfg.write_text("<configuration><custom /></configuration>", encoding="utf-8")
                ensure_test_nuget_config(tests_dir)
                self.assertIn("<custom />", custom_cfg.read_text(encoding="utf-8"))

            nu1102_err = (
                "RIM.BOS.BL.Tests.csproj : error NU1102: Unable to find package xunit.extensibility.core with version (= 2.8.1)\n"
                "  - Found 2 version(s) in Artifactory [ Nearest version: 2.9.2 ]\n"
                "RIM.BOS.BL.Tests.csproj : error NU1102: Unable to find package xunit.extensibility.execution with version (= 2.8.1)\n"
                "  - Found 2 version(s) in Artifactory [ Nearest version: 2.9.2 ]\n"
            )
            self.assertTrue(repair_nuget_nu1102(csproj, nu1102_err))
            updated = csproj.read_text(encoding="utf-8")
            self.assertIn('Include="xunit" Version="2.9.2"', updated)

    def test_run_subprocess_safe_captures_output_and_kills_on_timeout(self):
        ok_res = run_subprocess_safe(
            [sys.executable, "-c", "print('hello-safe')"],
            timeout=5.0,
        )
        self.assertEqual(ok_res.returncode, 0)
        self.assertIn("hello-safe", ok_res.stdout)

        with self.assertRaises(subprocess.TimeoutExpired):
            run_subprocess_safe(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                timeout=0.3,
            )

    def test_write_text_resilient_clears_readonly_and_retries_locks(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "Locked.csproj"
            target.write_text("old", encoding="utf-8")
            os.chmod(target, stat.S_IREAD)
            write_text_resilient(target, "new-unlocked", encoding="utf-8")
            self.assertEqual(target.read_text(encoding="utf-8"), "new-unlocked")

            attempts = {"n": 0}
            orig_write_text = Path.write_text

            def flaky_write(self_path, data, encoding="utf-8", *args, **kwargs):
                attempts["n"] += 1
                if attempts["n"] < 3:
                    raise PermissionError("Simulated AV/Defender lock")
                return orig_write_text(self_path, data, encoding=encoding, *args, **kwargs)

            with patch.object(Path, "write_text", flaky_write):
                write_text_resilient(target, "after-retry", encoding="utf-8")
            self.assertEqual(attempts["n"], 3)
            self.assertEqual(target.read_text(encoding="utf-8"), "after-retry")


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
            "  public async Task<(bool Ok, OrderDto Item)> TryGetAsync(int id) { return (true, new OrderDto()); }\n"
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
        self.assertEqual([c.name for c in chunks], ["TryGetAsync", "Simple", "Branchy"])

        # Iteration 2: Simple has uncovered line -> promoted to CRITICAL (5)
        ranked = prioritize_methods(chunks, uncovered_lines=[5])
        simple = next(c for c in ranked if c.name == "Simple")
        self.assertEqual(simple.priority_score, 5)

        # Iteration 3: Simple is now covered -> MUST reset back to base score (1)
        ranked2 = prioritize_methods(chunks, uncovered_lines=[])
        simple2 = next(c for c in ranked2 if c.name == "Simple")
        self.assertEqual(simple2.priority_score, 1)
        self.assertEqual(simple2.priority_label, "TRIVIAL")

        # Exact span replacement in focus mode
        ranked_focus = prioritize_methods(chunks, uncovered_lines=[7])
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

    def test_resolve_projects_for_missing_types_and_namespace_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models = root / "Models"
            common = root / "Common"
            models.mkdir()
            common.mkdir()

            (models / "Models.csproj").write_text(
                '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup>'
                "<TargetFramework>net8.0</TargetFramework></PropertyGroup></Project>",
                encoding="utf-8",
            )
            (common / "Common.csproj").write_text(
                '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup>'
                "<TargetFramework>net8.0</TargetFramework></PropertyGroup></Project>",
                encoding="utf-8",
            )
            (models / "UOrder.cs").write_text(
                "namespace RIMS.BOS.BL.Models;\npublic class UOrder { public int Id { get; set; } }",
                encoding="utf-8",
            )
            (common / "FundProductBasicDetail.cs").write_text(
                "namespace RIMS.BOS.Common;\npublic class FundProductBasicDetail { public string Code { get; set; } }",
                encoding="utf-8",
            )

            manifest = scan_project_regex(str(root))
            builder = ContextBuilder(manifest)

            resolved = builder.resolve_projects_for_identifiers(
                {"UOrder", "FundProductBasicDetail", "RIMS"}
            )
            self.assertIn("Models", resolved)
            self.assertIn("Common", resolved)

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
        with patch.dict(os.environ, {"CUSTOM_MODEL_BASE_URL": "", "CUSTOM_MODEL_API_KEY": "", "MODEL_PROVIDER": "custom"}, clear=False):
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
            provider="custom",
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

        # Retry once when content is empty and reasoning is present; reasoning must NOT be reused
        reasoning_body = json.dumps({"choices": [{"message": {"content": "", "reasoning": "thinking..."}}]})
        retry_ok_body = json.dumps({"choices": [{"message": {"content": "```csharp\npublic class RetryTest {}\n```"}, "finish_reason": "stop"}]})
        with patch.object(configured, "_post_json", side_effect=[(200, reasoning_body), (200, retry_ok_body)]) as mock_retry:
            res2 = configured.generate("sys-p", "user-p")
            self.assertEqual(mock_retry.call_count, 2)
            self.assertIn("RetryTest", res2.content)

        # Raise RuntimeError when reasoning is returned without content even after retry
        with patch.object(configured, "_post_json", side_effect=[(200, reasoning_body), (200, reasoning_body)]):
            with self.assertRaises(RuntimeError) as ctx_err:
                configured.generate("sys-p", "user-p")
            self.assertIn("Reasoning cannot be used as generated code", str(ctx_err.exception))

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

        with patch.dict(os.environ, {"MODEL_PROVIDER": "custom"}, clear=False):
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


class TestMethodByMethodArchitecture(unittest.TestCase):
    def test_multi_project_dependency_and_method_slicing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            contracts_dir = root / "Contracts"
            domain_dir = root / "Domain"
            api_dir = root / "Api"
            unrelated_dir = root / "Legacy"
            for d in (contracts_dir, domain_dir, api_dir, unrelated_dir):
                d.mkdir(parents=True)

            (contracts_dir / "Contracts.csproj").write_text(
                '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup></Project>',
                encoding="utf-8",
            )
            (contracts_dir / "OrderItem.cs").write_text(
                "namespace Contracts.Dtos;\npublic class OrderItem { public required string Sku { get; init; } }\n"
                "public class ShippingInfo { public string Carrier { get; set; } = \"\"; }",
                encoding="utf-8",
            )
            (domain_dir / "Domain.csproj").write_text(
                '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup>'
                '<ItemGroup><ProjectReference Include="../Contracts/Contracts.csproj" /></ItemGroup></Project>',
                encoding="utf-8",
            )
            (domain_dir / "IOrderValidator.cs").write_text(
                "namespace Domain.Validation;\nusing Contracts.Dtos;\npublic interface IOrderValidator { bool IsValid(OrderItem item); }",
                encoding="utf-8",
            )
            (api_dir / "Api.csproj").write_text(
                '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup>'
                '<ItemGroup><ProjectReference Include="../Domain/Domain.csproj" /></ItemGroup></Project>',
                encoding="utf-8",
            )
            (unrelated_dir / "Legacy.csproj").write_text(
                '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup></Project>',
                encoding="utf-8",
            )
            (unrelated_dir / "OrderItem.cs").write_text(
                "namespace Legacy.Models;\npublic class OrderItem { public int LegacyId { get; set; } }",
                encoding="utf-8",
            )
            (api_dir / "CheckoutService.cs").write_text(
                "namespace Api.Services;\n"
                "using Domain.Validation;\n"
                "using Contracts.Dtos;\n"
                "public class CheckoutService(IOrderValidator validator)\n"
                "{\n"
                "    public bool Submit(OrderItem item, ShippingInfo shipping)\n"
                "    {\n"
                "        return CheckInternal(item) && !string.IsNullOrEmpty(shipping.Carrier);\n"
                "    }\n"
                "    public int Ping() => 1;\n"
                "    private bool CheckInternal(OrderItem item) => validator.IsValid(item);\n"
                "}\n",
                encoding="utf-8",
            )

            manifest = scan_project_regex(str(root))
            self.assertIn("Domain", manifest["project_dependencies"]["Api"])
            self.assertIn("Contracts", manifest["project_dependencies"]["Api"])

            builder = ContextBuilder(manifest)
            file_ctx = builder.build_prompt_context("CheckoutService.cs", project_name="Api")
            self.assertEqual(file_ctx["project_name"], "Api")

            chunks = file_ctx["method_chunks"]
            submit_chunk = next(c for c in chunks if c.name == "Submit")
            ping_chunk = next(c for c in chunks if c.name == "Ping")

            helpers = select_helper_methods(submit_chunk, chunks, max_total_methods=7, max_source_chars=10000)
            self.assertEqual([h.name for h in helpers], ["CheckInternal"])

            submit_ctx = builder.build_method_prompt_context(file_ctx, submit_chunk, helpers)
            # Must resolve Contracts.Dtos.OrderItem (not Legacy.Models.OrderItem)
            self.assertEqual(submit_ctx["resolved_dependencies"]["OrderItem"]["namespace"], "Contracts.Dtos")
            self.assertIn("ShippingInfo", submit_ctx["resolved_dependencies"])
            self.assertIn("IOrderValidator", submit_ctx["resolved_dependencies"])

            ping_ctx = builder.build_method_prompt_context(file_ctx, ping_chunk, [])
            self.assertNotIn("ShippingInfo", ping_ctx["resolved_dependencies"])

    def test_deterministic_skeleton_splice_and_salvage(self):
        ctx = {
            "file_name": "OrderService.cs",
            "namespace": "Shop.Services",
            "test_namespace": "Shop.Tests.Services",
            "dependency_namespaces": ["Shop.Contracts"],
            "usings": ["System", "AutoFixture"],
            "global_usings": ["Shop.Common"],
            "types": [{
                "kind": "class",
                "name": "OrderService",
                "modifiers": "public",
                "generics": None,
                "constructors": [{"modifiers": "public", "params": "IOrderRepo repo, IEnumerable<IOrderHook> hooks", "style": "primary"}],
            }],
        }
        skel = build_test_class_skeleton(ctx, "OrderService")
        self.assertIn("using Shop.Services;", skel)
        self.assertIn("using Shop.Contracts;", skel)
        self.assertNotIn("using AutoFixture;", skel)
        self.assertIn("namespace Shop.Tests.Services;", skel)
        self.assertIn("private readonly Mock<IOrderRepo> _repoMock = new();", skel)
        self.assertIn("private readonly List<IOrderHook> _hooks = new();", skel)
        self.assertIn("private OrderService CreateSut()", skel)

        m1_code = (
            "using Shop.Extra;\n"
            "[Fact]\n"
            "public void Submit_Valid_ReturnsTrue() { }\n"
            "[Fact]\n"
            "public void HelperDup() { }"
        )
        step1 = splice_method_region(skel, "Submit", m1_code, test_class_name="OrderServiceTest")
        self.assertIn("using Shop.Extra;", step1)
        self.assertIn("#region Submit Tests", step1)
        self.assertIn("Submit_Valid_ReturnsTrue", step1)

        m2_code = (
            "[Fact]\n"
            "public void Cancel_Ok_Runs() { }\n"
            "[Fact]\n"
            "public void Cancel_Bad_Fails() { }\n"
            "[Fact]\n"
            "public void HelperDup() { }"
        )
        step2 = splice_method_region(step1, "Cancel", m2_code, test_class_name="OrderServiceTest")
        # Method 1 region preserved; colliding helper name deduplicated
        self.assertIn("#region Submit Tests", step2)
        self.assertIn("#region Cancel Tests", step2)
        self.assertIn("HelperDup_Cancel", step2)

        salvaged = salvage_region_without_failing_tests(step2, "Cancel", ["Shop.Tests.Services.OrderServiceTest.Cancel_Bad_Fails"])
        self.assertIsNotNone(salvaged)
        self.assertIn("Cancel_Ok_Runs", salvaged)
        self.assertNotIn("Cancel_Bad_Fails", salvaged)
        self.assertIn("Submit_Valid_ReturnsTrue", get_region_block(salvaged, "Submit"))

        self.assertEqual(detect_forbidden_libraries("var f = new Fixture(); Substitute.For<IRepo>();"), ["NSubstitute", "AutoFixture"])

    def test_critic_method_coverage_and_failure_classification(self):
        chunk = MethodChunk(
            name="Process", return_type="bool", modifiers="public", params="int x",
            generics=None, start_line=10, end_line=20, start_char=0, end_char=100,
            body="", full_text="", branch_count=2, has_async=False, has_try_catch=False,
            has_throw=False, is_public=True, complexity_level="MEDIUM",
            base_priority_score=3, base_priority_label="NORMAL",
            priority_score=3, priority_label="NORMAL", region_key="Process",
        )
        eval_ok = {
            "status": "LOW_COVERAGE",
            "passed": True,
            "coverage_pct": 50.0,
            "line_hits": {11: 1, 12: 1, 15: 0, 30: 0},
        }
        mc = CriticAgent.evaluate_method_coverage(eval_ok, chunk, target_coverage_pct=80.0)
        self.assertEqual(mc["total_lines"], 3)
        self.assertEqual(mc["covered_lines"], 2)
        self.assertEqual(mc["uncovered_lines"], [15])
        self.assertFalse(mc["covered_enough"])

        cls_ns = CriticAgent.classify_failure({
            "status": "COMPILE_ERROR",
            "compile_errors": ["OrderServiceTest.cs(12,5): error CS0246: The type or namespace name 'OrderDto' could not be found"],
            "raw_output": "",
        })
        self.assertEqual(cls_ns["category"], "COMPILE_NAMESPACE_TYPE")
        self.assertEqual(cls_ns["missing_symbols"], ["OrderDto"])

        cls_sig = CriticAgent.classify_failure({
            "status": "COMPILE_ERROR",
            "compile_errors": ["OrderServiceTest.cs(12,5): error CS9035: Required member 'OrderDto.Id' must be set"],
            "raw_output": "",
        })
        self.assertEqual(cls_sig["category"], "COMPILE_SIGNATURE_CONTRACT")

    def test_model_client_retry_final_content_and_token_budget(self):
        with patch.dict(
            os.environ,
            {
                "MODEL_CONTEXT_WINDOW": "24000",
                "MODEL_HARD_MAX_OUTPUT_TOKENS": "9000",
                "MODEL_CONTEXT_SAFETY_TOKENS": "1000",
                "PROMPT_OVERFLOW_TOLERANCE_TOKENS": "150",
            },
            clear=False,
        ):
            budget = get_token_budget(requested_output_tokens=8500)
            self.assertEqual(budget["max_output_tokens"], 8500)
            self.assertEqual(budget["max_input_tokens"], 24000 - 8500 - 1000 + 150)

        with patch.dict(
            os.environ,
            {
                "MODEL_PROVIDER": "custom",
                "CUSTOM_MODEL_BASE_URL": "",
                "CUSTOM_MODEL_URL": "https://alias-llm.local/v1",
                "CUSTOM_MODEL_API_KEY": "tok",
                "CUSTOM_MODEL_RETRY_FINAL_CONTENT": "true",
            },
            clear=False,
        ):
            client = CustomModelClient(model_name="Qwen3.5-122B-A10B")
            self.assertEqual(client.endpoint, "https://alias-llm.local/v1/chat/completions")

            r1 = json.dumps({"choices": [{"message": {"content": "", "reasoning": "Let me think first..."}, "finish_reason": "stop"}]})
            r2 = json.dumps({"choices": [{"message": {"content": "```csharp\n[Fact] public void T() {}\n```"}, "finish_reason": "stop"}]})
            with patch.object(client, "_post_json", side_effect=[(200, r1), (200, r2)]) as mock_post:
                out = client.generate("sys", "usr")
                self.assertEqual(mock_post.call_count, 2)
                self.assertIn("[Fact]", out.content)

        with patch.dict(os.environ, {"CUSTOM_MODEL_BASE_URL": "https://alias-llm.local/v1/chat/completions", "CUSTOM_MODEL_API_KEY": "custom-test-key", "CUSTOM_MODEL_NAME": "qwen-coder-3.5"}, clear=False):
            cust = CustomModelClient()
            self.assertEqual(cust.provider_name, "custom")
            self.assertTrue(cust.is_configured())
            self.assertEqual(cust.endpoint, "https://alias-llm.local/v1/chat/completions")
            self.assertEqual(cust.model_name, "qwen-coder-3.5")
            cust_resp = json.dumps({
                "model": "qwen-coder-3.5",
                "choices": [{"message": {"content": "```csharp\n[Fact] public void C() {}\n```"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
            })
            with patch.object(cust, "_post_json", return_value=(200, cust_resp)) as mock_cust_post:
                out_cust = cust.generate("sys", "usr", max_tokens=8500)
                sent_cust = json.loads(mock_cust_post.call_args[0][0])
                self.assertEqual(sent_cust["max_tokens"], 8500)
                self.assertEqual(out_cust.usage["total_tokens"], 20)
                self.assertIn("public void C()", out_cust.content)

        # Verify hard 262K context / 65K output ceilings for Qwen3.5-122B-A10B
        with patch.dict(
            os.environ,
            {
                "MODEL_CONTEXT_WINDOW": "500000",
                "CONTEXT_LIMIT": "500000",
                "MODEL_HARD_MAX_OUTPUT_TOKENS": "100000",
                "CUSTOM_MODEL_MAX_TOKENS": "100000",
                "MAX_OUTPUT_TOKENS": "100000",
            },
            clear=False,
        ):
            clamped_budget = get_token_budget(requested_output_tokens=100000)
            self.assertEqual(clamped_budget["context_window"], 262144)
            self.assertEqual(clamped_budget["max_output_tokens"], 65536)
            self.assertLessEqual(clamped_budget["max_input_tokens"] + clamped_budget["max_output_tokens"], 262144)

    def test_method_by_method_agent_loop_e2e_mocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_dir = root / "DemoApp"
            tests_dir = root / "tests" / "DemoApp.Tests"
            app_dir.mkdir(parents=True)
            tests_dir.mkdir(parents=True)

            (app_dir / "DemoApp.csproj").write_text(
                '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup></Project>',
                encoding="utf-8",
            )
            test_csproj = tests_dir / "DemoApp.Tests.csproj"
            test_csproj.write_text(
                '<Project Sdk="Microsoft.NET.Sdk"><ItemGroup>'
                '<PackageReference Include="xunit" Version="2.9.0" />'
                '<PackageReference Include="Moq" Version="4.20.72" />'
                '<PackageReference Include="FluentAssertions" Version="6.12.0" />'
                '</ItemGroup></Project>',
                encoding="utf-8",
            )
            (app_dir / "Models.cs").write_text(
                "namespace DemoApp.Models;\npublic class CalcInput { public int Value { get; set; } }",
                encoding="utf-8",
            )
            (app_dir / "CalculatorService.cs").write_text(
                "namespace DemoApp.Services;\n"
                "using DemoApp.Models;\n"
                "public class CalculatorService\n"
                "{\n"
                "    public int DoubleIt(CalcInput input)\n"
                "    {\n"
                "        if (input == null) return 0;\n"
                "        return input.Value * 2;\n"
                "    }\n"
                "    public int Square(int n)\n"
                "    {\n"
                "        return n * n;\n"
                "    }\n"
                "}\n",
                encoding="utf-8",
            )

            manifest = scan_project_regex(str(root))
            builder = ContextBuilder(manifest)
            mock_author = AuthorAgent(
                model_client=CustomModelClient(
                    model_name="Qwen3.5-122B-A10B",
                    base_url="https://mock.local/v1/chat/completions",
                    api_key="tok",
                )
            )
            loop = TestGenLoop(
                context_builder=builder,
                test_csproj=test_csproj,
                target_coverage_pct=90.0,
                max_retries=2,
                author_agent=mock_author,
            )

            call_targets: list[str] = []

            def fake_generate_method_tests(**kwargs):
                entry = kwargs["entry_chunk"]
                call_targets.append(entry.name)
                if entry.name == "DoubleIt":
                    return "[Fact]\npublic void DoubleIt_Valid_ReturnsDouble() { var x = new CalcInput { Value = 2 }; }\n"
                return "[Fact]\npublic void Square_Valid_ReturnsSquare() { }\n"

            eval_seq = [
                # After DoubleIt
                {
                    "status": "LOW_COVERAGE", "passed": True, "coverage_pct": 55.0,
                    "total_lines": 4, "covered_lines": 2, "uncovered_lines": [12],
                    "line_hits": {7: 1, 8: 1, 12: 0}, "target_met": False,
                    "test_counts": {"total": 1, "passed": 1, "failed": 0, "skipped": 0, "duration_s": 0.1},
                    "raw_output": "Passed",
                },
                # After Square
                {
                    "status": "SUCCESS", "passed": True, "coverage_pct": 100.0,
                    "total_lines": 3, "covered_lines": 3, "uncovered_lines": [],
                    "line_hits": {7: 1, 8: 1, 12: 1}, "target_met": True,
                    "test_counts": {"total": 2, "passed": 2, "failed": 0, "skipped": 0, "duration_s": 0.1},
                    "raw_output": "Passed",
                },
                # Final resolve check
                {
                    "status": "SUCCESS", "passed": True, "coverage_pct": 100.0,
                    "total_lines": 3, "covered_lines": 3, "uncovered_lines": [],
                    "line_hits": {7: 1, 8: 1, 12: 1}, "target_met": True,
                    "test_counts": {"total": 2, "passed": 2, "failed": 0, "skipped": 0, "duration_s": 0.1},
                    "raw_output": "Passed",
                },
            ]

            with patch.dict(os.environ, {"METHOD_BATCH_ENABLED": "true", "METHOD_BATCH_MIN_METHODS": "1", "METHOD_BATCH_MAX_RETRIES": "3"}):
                with patch.object(mock_author, "generate_method_tests", side_effect=fake_generate_method_tests):
                    with patch.object(loop.critic, "run_tests_and_evaluate", side_effect=eval_seq):
                        res = loop.process_file("CalculatorService.cs")

            self.assertEqual(res["status"], "SUCCESS")
            self.assertEqual(res["coverage_pct"], 100.0)
            self.assertEqual(len(call_targets), 2)
            self.assertEqual(set(call_targets), {"DoubleIt", "Square"})
            final_text = Path(res["test_file"]).read_text(encoding="utf-8")
            self.assertIn("#region DoubleIt Tests", final_text)
            self.assertIn("#region Square Tests", final_text)
            self.assertIn("using DemoApp.Models;", final_text)

    def test_agent_loop_recovers_from_critic_exception_and_stops_on_infra_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_dir = root / "DemoApp"
            test_dir = root / "tests" / "DemoApp.Tests"
            app_dir.mkdir(parents=True)
            test_dir.mkdir(parents=True)

            (app_dir / "DemoApp.csproj").write_text(
                '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup></Project>',
                encoding="utf-8",
            )
            test_csproj = test_dir / "DemoApp.Tests.csproj"
            test_csproj.write_text(
                '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup></Project>',
                encoding="utf-8",
            )
            (app_dir / "Helper.cs").write_text(
                "namespace DemoApp;\npublic class Helper { public int Ping() => 1; }\n",
                encoding="utf-8",
            )

            manifest = scan_project_regex(str(root))
            builder = ContextBuilder(manifest)
            mock_author = AuthorAgent(
                model_client=CustomModelClient(
                    model_name="Qwen3.5-122B-A10B",
                    base_url="https://mock.local/v1/chat/completions",
                    api_key="tok",
                )
            )
            loop = TestGenLoop(
                context_builder=builder,
                test_csproj=test_csproj,
                target_coverage_pct=90.0,
                max_retries=3,
                author_agent=mock_author,
            )

            calls = {"critic": 0}

            def fake_critic(*args, **kwargs):
                calls["critic"] += 1
                if calls["critic"] == 1:
                    raise OSError("Simulated MSBuild lock / OS exception")
                return {
                    "status": "COMPILE_ERROR",
                    "passed": False,
                    "infra_error": True,
                    "coverage_pct": 0.0,
                    "total_lines": 0,
                    "covered_lines": 0,
                    "uncovered_lines": [],
                    "target_met": False,
                    "test_counts": {"total": 0, "passed": 0, "failed": 0, "skipped": 0, "duration_s": 0.0},
                    "compile_errors": ["error NU1102: Unable to find package xunit.extensibility.core"],
                    "feedback_message": "NU1102",
                    "raw_output": "NU1102",
                }

            with patch.dict(os.environ, {"METHOD_BATCH_ENABLED": "true", "METHOD_BATCH_MIN_METHODS": "1", "METHOD_BATCH_MAX_RETRIES": "3"}):
                with patch.object(
                    mock_author,
                    "generate_method_tests",
                    return_value="[Fact]\npublic void Ping_Works() {}\n",
                ):
                    with patch.object(loop.critic, "run_tests_and_evaluate", side_effect=fake_critic):
                        res = loop.process_file("Helper.cs")

            # Attempt 1 caught OSError gracefully; Attempt 2 stopped early on infra_error without retrying a 3rd time
            self.assertEqual(calls["critic"], 2)
            self.assertEqual(res["status"], "ERROR")

    def test_qwen_reasoning_retry_and_chat_template_fallback(self):
        with patch.dict(os.environ, {"MODEL_PROVIDER": "custom", "CUSTOM_MODEL_THINKING_CONTROL": "auto", "CUSTOM_MODEL_RETRY_FINAL_CONTENT": "true"}, clear=False):
            client = CustomModelClient(
                model_name="Qwen3.5-122B-A10B",
                base_url="https://mock-llm.local/v1/chat/completions",
                api_key="tok",
                provider="custom",
            )
            r_reason = json.dumps({"choices": [{"message": {"content": "", "reasoning": "long think"}, "finish_reason": "length"}]})
            r_ok = json.dumps({"choices": [{"message": {"content": "```csharp\n[Fact] public void Ok() {}\n```"}, "finish_reason": "stop"}]})

            # Call 1 returns reasoning-only; Retry 1 attaches chat_template_kwargs -> server returns 400 -> auto-strips and succeeds
            with patch.object(client, "_post_json", side_effect=[(200, r_reason), (400, "unknown field"), (200, r_ok)]) as mock_post:
                res = client.generate("sys", "usr", response_contract="method_tests")
                self.assertEqual(mock_post.call_count, 3)
                first_retry_payload = json.loads(mock_post.call_args_list[1][0][0])
                second_retry_payload = json.loads(mock_post.call_args_list[2][0][0])
                self.assertIn("chat_template_kwargs", first_retry_payload)
                self.assertNotIn("chat_template_kwargs", second_retry_payload)
                self.assertIn("/no_think", second_retry_payload["messages"][-1]["content"])
                self.assertEqual(second_retry_payload["temperature"], 0.0)
                self.assertIn("public void Ok()", res.content)
                self.assertIs(client._supports_thinking_kwargs, False)

    def test_agent_loop_recovers_from_model_error_without_crashing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_dir = root / "DemoApp"
            tests_dir = root / "tests" / "DemoApp.Tests"
            app_dir.mkdir(parents=True)
            tests_dir.mkdir(parents=True)

            (app_dir / "DemoApp.csproj").write_text(
                '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup></Project>',
                encoding="utf-8",
            )
            test_csproj = tests_dir / "DemoApp.Tests.csproj"
            test_csproj.write_text('<Project Sdk="Microsoft.NET.Sdk"></Project>', encoding="utf-8")
            (app_dir / "Worker.cs").write_text(
                "namespace DemoApp;\npublic class Worker { public int Run(int x) => x + 1; }",
                encoding="utf-8",
            )

            manifest = scan_project_regex(str(root))
            builder = ContextBuilder(manifest)
            author = AuthorAgent(
                model_client=CustomModelClient(
                    model_name="Qwen3.5-122B-A10B",
                    base_url="https://mock.local/v1/chat/completions",
                    api_key="tok",
                    provider="custom",
                )
            )
            loop = TestGenLoop(builder, test_csproj, target_coverage_pct=90.0, max_retries=2, author_agent=author)

            calls = {"n": 0}

            def flaky_gen(**kwargs):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise RuntimeError("Model returned reasoning but no final content after one final-answer retry.")
                self.assertEqual((kwargs.get("critic_feedback") or {}).get("status"), "MODEL_ERROR")
                return "[Fact]\npublic void Run_Valid_ReturnsPlusOne() { }\n"

            eval_ok = {
                "status": "SUCCESS", "passed": True, "coverage_pct": 100.0,
                "total_lines": 1, "covered_lines": 1, "uncovered_lines": [],
                "line_hits": {2: 1}, "target_met": True,
                "test_counts": {"total": 1, "passed": 1, "failed": 0, "skipped": 0, "duration_s": 0.1},
                "raw_output": "Passed",
            }
            with patch.dict(os.environ, {"METHOD_BATCH_ENABLED": "true", "METHOD_BATCH_MAX_RETRIES": "3"}):
                with patch.object(author, "generate_method_tests", side_effect=flaky_gen):
                    with patch.object(loop.critic, "run_tests_and_evaluate", side_effect=[eval_ok, eval_ok]):
                        res = loop.process_file("Worker.cs", project_name="DemoApp")
            self.assertEqual(res["status"], "SUCCESS")
            self.assertEqual(calls["n"], 2)

            # Verify empty skeleton is removed cleanly if ALL attempts fail with MODEL_ERROR
            test_file_path = Path(res["test_file"])
            test_file_path.unlink(missing_ok=True)
            with patch.dict(os.environ, {"METHOD_BATCH_ENABLED": "true", "METHOD_BATCH_MAX_RETRIES": "2"}):
                with patch.object(author, "generate_method_tests", side_effect=RuntimeError("offline")):
                    res_fail = loop.process_file("Worker.cs", project_name="DemoApp")
            self.assertEqual(res_fail["status"], "ERROR")
            self.assertFalse(test_file_path.exists())

    def test_batch_multi_project_disambiguates_duplicate_filenames(self):
        import batch_generate

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for proj in ("ProjA", "ProjB"):
                pdir = root / proj
                tdir = root / "tests" / f"{proj}.Tests"
                pdir.mkdir(parents=True)
                tdir.mkdir(parents=True)
                (pdir / f"{proj}.csproj").write_text(
                    '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup></Project>',
                    encoding="utf-8",
                )
                (tdir / f"{proj}.Tests.csproj").write_text('<Project Sdk="Microsoft.NET.Sdk"></Project>', encoding="utf-8")
                (pdir / "Helper.cs").write_text(
                    f"namespace {proj};\npublic class Helper {{ public int Val() => 1; }}",
                    encoding="utf-8",
                )

            manifest = scan_project_regex(str(root))
            builder = ContextBuilder(manifest)
            author = AuthorAgent(
                model_client=CustomModelClient(
                    model_name="Qwen3.5-122B-A10B",
                    base_url="https://mock.local/v1/chat/completions",
                    api_key="tok",
                    provider="custom",
                )
            )
            loop_b = TestGenLoop(builder, root / "tests" / "ProjB.Tests" / "ProjB.Tests.csproj", author_agent=author)
            proj_b_file = next(p["files"][0]["path"] for p in manifest["projects"] if p["project_name"] == "ProjB")

            eval_ok = {
                "status": "SUCCESS", "passed": True, "coverage_pct": 100.0,
                "total_lines": 1, "covered_lines": 1, "uncovered_lines": [],
                "line_hits": {2: 1}, "target_met": True,
                "test_counts": {"total": 1, "passed": 1, "failed": 0, "skipped": 0, "duration_s": 0.1},
                "raw_output": "Passed",
            }
            with patch.object(author, "generate_method_tests", return_value="[Fact]\npublic void Val_ReturnsOne() {}\n"):
                with patch.object(loop_b.critic, "run_tests_and_evaluate", side_effect=[eval_ok, eval_ok]):
                    res = batch_generate.process_single_file(loop_b, proj_b_file, project_name="ProjB")

            self.assertEqual(res["status"], "SUCCESS")
            self.assertIn("ProjB.Tests", res["test_file"])
            test_code = Path(res["test_file"]).read_text(encoding="utf-8")
            self.assertIn("namespace ProjB.Tests;", test_code)

