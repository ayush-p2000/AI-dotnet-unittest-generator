using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text.Encodings.Web;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Text.RegularExpressions;
using System.Xml.Linq;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;
using Microsoft.CodeAnalysis.CSharp.Syntax;

namespace RoslynScanner
{
    public class SolutionIndexOutput
    {
        [JsonPropertyName("root")]
        public string Root { get; set; } = string.Empty;

        [JsonPropertyName("test_csproj")]
        public string TestCsproj { get; set; } = string.Empty;

        [JsonPropertyName("test_assembly")]
        public string TestAssembly { get; set; } = string.Empty;

        [JsonPropertyName("target_framework")]
        public string TargetFramework { get; set; } = "net10.0";

        [JsonPropertyName("projects")]
        public List<IndexedProject> Projects { get; set; } = new();

        [JsonPropertyName("coverage_assemblies")]
        public List<string> CoverageAssemblies { get; set; } = new();

        [JsonPropertyName("excluded_assemblies")]
        public List<string> ExcludedAssemblies { get; set; } = new();

        [JsonPropertyName("short_name_collisions")]
        public Dictionary<string, List<string>> ShortNameCollisions { get; set; } = new();

        [JsonPropertyName("symbol_table")]
        public Dictionary<string, IndexedSymbolSignature> SymbolTable { get; set; } = new();

        [JsonPropertyName("target_classes")]
        public List<IndexedTargetClass> TargetClasses { get; set; } = new();

        [JsonPropertyName("exemptions")]
        public List<IndexedExemption> Exemptions { get; set; } = new();

        [JsonPropertyName("existing_test_map")]
        public Dictionary<string, List<ExistingTestMatch>> ExistingTestMap { get; set; } = new();
    }

    public class IndexedProject
    {
        [JsonPropertyName("csproj")]
        public string Csproj { get; set; } = string.Empty;

        [JsonPropertyName("project_name")]
        public string ProjectName { get; set; } = string.Empty;

        [JsonPropertyName("assembly_name")]
        public string AssemblyName { get; set; } = string.Empty;

        [JsonPropertyName("target_framework")]
        public string TargetFramework { get; set; } = "net10.0";

        [JsonPropertyName("is_coverage_target")]
        public bool IsCoverageTarget { get; set; }

        [JsonPropertyName("role")]
        public string Role { get; set; } = "dependency";

        [JsonPropertyName("internals_visible_to_test")]
        public bool InternalsVisibleToTest { get; set; }

        [JsonPropertyName("project_references")]
        public List<string> ProjectReferences { get; set; } = new();

        [JsonPropertyName("root_namespace")]
        public string RootNamespace { get; set; } = string.Empty;

        [JsonPropertyName("nullable_enabled")]
        public bool NullableEnabled { get; set; }

        [JsonPropertyName("implicit_usings_enabled")]
        public bool ImplicitUsingsEnabled { get; set; }

        [JsonPropertyName("global_usings")]
        public List<string> GlobalUsings { get; set; } = new();

        [JsonPropertyName("framework_references")]
        public List<string> FrameworkReferences { get; set; } = new();

        [JsonPropertyName("packages")]
        public Dictionary<string, string> Packages { get; set; } = new();
    }

    public class IndexedSymbolSignature
    {
        [JsonPropertyName("name")]
        public string Name { get; set; } = string.Empty;

        [JsonPropertyName("full_name")]
        public string FullName { get; set; } = string.Empty;

        [JsonPropertyName("global_name")]
        public string GlobalName { get; set; } = string.Empty;

        [JsonPropertyName("namespace")]
        public string Namespace { get; set; } = string.Empty;

        [JsonPropertyName("assembly")]
        public string Assembly { get; set; } = string.Empty;

        [JsonPropertyName("kind")]
        public string Kind { get; set; } = string.Empty;

        [JsonPropertyName("is_abstract")]
        public bool IsAbstract { get; set; }

        [JsonPropertyName("is_sealed")]
        public bool IsSealed { get; set; }

        [JsonPropertyName("is_static")]
        public bool IsStatic { get; set; }

        [JsonPropertyName("is_db_context")]
        public bool IsDbContext { get; set; }

        [JsonPropertyName("is_controller")]
        public bool IsController { get; set; }

        [JsonPropertyName("constructors")]
        public List<string> Constructors { get; set; } = new();

        [JsonPropertyName("properties")]
        public List<string> Properties { get; set; } = new();

        [JsonPropertyName("fields")]
        public List<string> Fields { get; set; } = new();

        [JsonPropertyName("referenced_types")]
        public List<string> ReferencedTypes { get; set; } = new();

        [JsonPropertyName("methods")]
        public List<string> Methods { get; set; } = new();

        [JsonPropertyName("enum_members")]
        public List<string> EnumMembers { get; set; } = new();
    }

    public class IndexedTargetClass
    {
        [JsonPropertyName("assembly")]
        public string Assembly { get; set; } = string.Empty;

        [JsonPropertyName("role")]
        public string Role { get; set; } = "bl";

        [JsonPropertyName("name")]
        public string Name { get; set; } = string.Empty;

        [JsonPropertyName("full_name")]
        public string FullName { get; set; } = string.Empty;

        [JsonPropertyName("global_name")]
        public string GlobalName { get; set; } = string.Empty;

        [JsonPropertyName("namespace")]
        public string Namespace { get; set; } = string.Empty;

        [JsonPropertyName("file_path")]
        public string FilePath { get; set; } = string.Empty;

        [JsonPropertyName("is_static")]
        public bool IsStatic { get; set; }

        [JsonPropertyName("is_abstract")]
        public bool IsAbstract { get; set; }

        [JsonPropertyName("is_controller")]
        public bool IsController { get; set; }

        [JsonPropertyName("uses_http_context")]
        public bool UsesHttpContext { get; set; }

        [JsonPropertyName("uses_model_state")]
        public bool UsesModelState { get; set; }

        [JsonPropertyName("uses_user_principal")]
        public bool UsesUserPrincipal { get; set; }

        [JsonPropertyName("uses_nullable")]
        public bool UsesNullable { get; set; } = true;

        [JsonPropertyName("required_usings")]
        public List<string> RequiredUsings { get; set; } = new();

        [JsonPropertyName("selected_constructor")]
        public IndexedConstructor? SelectedConstructor { get; set; }

        [JsonPropertyName("methods")]
        public List<IndexedMethod> Methods { get; set; } = new();

        [JsonPropertyName("private_helpers")]
        public List<IndexedMethod> PrivateHelpers { get; set; } = new();

        [JsonPropertyName("existing_test_matches")]
        public List<ExistingTestMatch> ExistingTestMatches { get; set; } = new();
    }

    public class IndexedConstructor
    {
        [JsonPropertyName("modifiers")]
        public string Modifiers { get; set; } = "public";

        [JsonPropertyName("is_primary")]
        public bool IsPrimary { get; set; }

        [JsonPropertyName("start_line")]
        public int StartLine { get; set; }

        [JsonPropertyName("end_line")]
        public int EndLine { get; set; }

        [JsonPropertyName("parameters")]
        public List<IndexedCtorParam> Parameters { get; set; } = new();

        [JsonPropertyName("null_guard_params")]
        public List<string> NullGuardParams { get; set; } = new();
    }

    public class IndexedCtorParam
    {
        [JsonPropertyName("name")]
        public string Name { get; set; } = string.Empty;

        [JsonPropertyName("type_display")]
        public string TypeDisplay { get; set; } = string.Empty;

        [JsonPropertyName("type_global")]
        public string TypeGlobal { get; set; } = string.Empty;

        [JsonPropertyName("di_kind")]
        public string DiKind { get; set; } = "unknown";

        [JsonPropertyName("inner_type_global")]
        public string? InnerTypeGlobal { get; set; }

        [JsonPropertyName("is_nullable")]
        public bool IsNullable { get; set; }

        [JsonPropertyName("is_mockable")]
        public bool IsMockable { get; set; }

        [JsonPropertyName("has_default")]
        public bool HasDefault { get; set; }

        [JsonPropertyName("default_expr")]
        public string? DefaultExpr { get; set; }
    }

    public class IndexedMethod
    {
        [JsonPropertyName("name")]
        public string Name { get; set; } = string.Empty;

        [JsonPropertyName("signature")]
        public string Signature { get; set; } = string.Empty;

        [JsonPropertyName("return_type")]
        public string ReturnType { get; set; } = string.Empty;

        [JsonPropertyName("return_type_global")]
        public string ReturnTypeGlobal { get; set; } = string.Empty;

        [JsonPropertyName("accessibility")]
        public string Accessibility { get; set; } = "public";

        [JsonPropertyName("is_static")]
        public bool IsStatic { get; set; }

        [JsonPropertyName("is_async")]
        public bool IsAsync { get; set; }

        [JsonPropertyName("start_line")]
        public int StartLine { get; set; }

        [JsonPropertyName("end_line")]
        public int EndLine { get; set; }

        [JsonPropertyName("source_code")]
        public string SourceCode { get; set; } = string.Empty;

        [JsonPropertyName("called_private_helpers")]
        public List<string> CalledPrivateHelpers { get; set; } = new();

        [JsonPropertyName("invoked_dependency_methods")]
        public List<string> InvokedDependencyMethods { get; set; } = new();

        [JsonPropertyName("referenced_types")]
        public List<string> ReferencedTypes { get; set; } = new();

        [JsonPropertyName("branch_checklist")]
        public List<BranchChecklistItem> BranchChecklist { get; set; } = new();

        [JsonPropertyName("static_blockers")]
        public List<string> StaticBlockers { get; set; } = new();
    }

    public class BranchChecklistItem
    {
        [JsonPropertyName("line")]
        public int Line { get; set; }

        [JsonPropertyName("kind")]
        public string Kind { get; set; } = string.Empty;

        [JsonPropertyName("description")]
        public string Description { get; set; } = string.Empty;
    }

    public class IndexedExemption
    {
        [JsonPropertyName("assembly")]
        public string Assembly { get; set; } = string.Empty;

        [JsonPropertyName("class_name")]
        public string ClassName { get; set; } = string.Empty;

        [JsonPropertyName("file_path")]
        public string FilePath { get; set; } = string.Empty;

        [JsonPropertyName("reason")]
        public string Reason { get; set; } = string.Empty;
    }

    public class ExistingTestMatch
    {
        [JsonPropertyName("test_class_fqn")]
        public string TestClassFqn { get; set; } = string.Empty;

        [JsonPropertyName("file_path")]
        public string FilePath { get; set; } = string.Empty;

        [JsonPropertyName("test_methods")]
        public List<string> TestMethods { get; set; } = new();

        [JsonPropertyName("verified_by_roslyn")]
        public bool VerifiedByRoslyn { get; set; }
    }

    public class ParseMethodsOutput
    {
        [JsonPropertyName("syntax_errors")]
        public List<string> SyntaxErrors { get; set; } = new();

        [JsonPropertyName("is_wrapped_in_type")]
        public bool IsWrappedInType { get; set; }

        [JsonPropertyName("methods")]
        public List<ParsedTestMethod> Methods { get; set; } = new();
    }

    public class ParsedTestMethod
    {
        [JsonPropertyName("name")]
        public string Name { get; set; } = string.Empty;

        [JsonPropertyName("full_text")]
        public string FullText { get; set; } = string.Empty;

        [JsonPropertyName("start_line")]
        public int StartLine { get; set; }

        [JsonPropertyName("end_line")]
        public int EndLine { get; set; }

        [JsonPropertyName("has_test_attr")]
        public bool HasTestAttr { get; set; }

        [JsonPropertyName("uses_fluent_assertions")]
        public bool UsesFluentAssertions { get; set; }

        [JsonPropertyName("uses_dbcontext_mock")]
        public bool UsesDbContextMock { get; set; }
    }

    public static class SemanticIndexer
    {
        private static readonly HashSet<string> BenignStaticTypes = new(StringComparer.OrdinalIgnoreCase)
        {
            "System.String", "System.Math", "System.Guid", "System.DateTime", "System.DateTimeOffset",
            "System.TimeSpan", "System.TimeProvider", "System.Task", "System.Threading.Tasks.Task",
            "System.Threading.Tasks.ValueTask", "System.Array", "System.Convert", "System.Enum",
            "System.Linq.Enumerable", "System.Linq.Queryable", "System.Text.Json.JsonSerializer",
            "System.ArgumentNullException", "System.ArgumentException", "System.InvalidOperationException",
            "System.Collections.Generic.EqualityComparer", "System.Text.Encoding",
            "System.Int32", "System.Int64", "System.Decimal", "System.Double", "System.Boolean",
            "System.Uri", "System.StringComparer", "System.StringComparison",
            "Microsoft.Extensions.Options.Options"
        };

        private static readonly HashSet<string> ExcludeDirNames = new(StringComparer.OrdinalIgnoreCase)
        {
            "bin", "obj", ".git", ".vs", "node_modules", "Migrations", "AutoGenerated", "TestResults"
        };

        private static readonly CSharpParseOptions PreviewParseOpts = CSharpParseOptions.Default
            .WithLanguageVersion(LanguageVersion.Preview);

        private static readonly SymbolDisplayFormat GlobalFormat = SymbolDisplayFormat.FullyQualifiedFormat
            .WithMiscellaneousOptions(
                SymbolDisplayMiscellaneousOptions.EscapeKeywordIdentifiers
                | SymbolDisplayMiscellaneousOptions.UseSpecialTypes
                | SymbolDisplayMiscellaneousOptions.IncludeNullableReferenceTypeModifier);

        private static readonly SymbolDisplayFormat SimpleFormat = SymbolDisplayFormat.MinimallyQualifiedFormat
            .WithMiscellaneousOptions(SymbolDisplayMiscellaneousOptions.IncludeNullableReferenceTypeModifier);

        public static int HandleSubcommand(string[] args)
        {
            string cmd = args[0].ToLowerInvariant();
            string? outputPath = null;
            var positional = new List<string>();
            string? namesArg = null;

            for (int i = 1; i < args.Length; i++)
            {
                if (args[i] == "--output" && i + 1 < args.Length)
                {
                    outputPath = Path.GetFullPath(args[i + 1]);
                    i++;
                }
                else if (args[i] == "--names" && i + 1 < args.Length)
                {
                    namesArg = args[i + 1];
                    i++;
                }
                else
                {
                    positional.Add(args[i]);
                }
            }

            if (positional.Count == 0)
            {
                Console.Error.WriteLine($"Usage: RoslynScanner {cmd} <path> [--output <json>]");
                return 1;
            }

            var jsonOpts = new JsonSerializerOptions
            {
                WriteIndented = true,
                Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping,
                DefaultIgnoreCondition = JsonIgnoreCondition.Never
            };

            try
            {
                if (cmd == "index")
                {
                    var result = BuildSolutionIndex(Path.GetFullPath(positional[0]));
                    WriteJsonOrStdout(JsonSerializer.Serialize(result, jsonOpts), outputPath);
                    return 0;
                }
                if (cmd == "parse-methods")
                {
                    string src = File.ReadAllText(Path.GetFullPath(positional[0]));
                    var result = ParseTestMethods(src);
                    WriteJsonOrStdout(JsonSerializer.Serialize(result, jsonOpts), outputPath);
                    return 0;
                }
                if (cmd == "remove-methods")
                {
                    var names = (namesArg ?? string.Empty)
                        .Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries)
                        .ToHashSet(StringComparer.Ordinal);
                    int removed = RemoveMethodsFromFile(Path.GetFullPath(positional[0]), names);
                    WriteJsonOrStdout(JsonSerializer.Serialize(new { removed }, jsonOpts), outputPath);
                    return 0;
                }
                if (cmd == "scaffold")
                {
                    var spec = JsonSerializer.Deserialize<ScaffoldSpec>(File.ReadAllText(Path.GetFullPath(positional[0])))
                        ?? throw new InvalidOperationException("Invalid scaffold spec JSON.");
                    var result = RoslynScaffolder.GenerateScaffold(spec);
                    WriteJsonOrStdout(JsonSerializer.Serialize(result, jsonOpts), outputPath);
                    return 0;
                }
                if (cmd == "inject-methods")
                {
                    var spec = JsonSerializer.Deserialize<InjectMethodsSpec>(File.ReadAllText(Path.GetFullPath(positional[0])))
                        ?? throw new InvalidOperationException("Invalid inject-methods spec JSON.");
                    var result = RoslynScaffolder.InjectMethods(spec);
                    WriteJsonOrStdout(JsonSerializer.Serialize(result, jsonOpts), outputPath);
                    return 0;
                }
                if (cmd == "list-methods")
                {
                    var names = RoslynScaffolder.ListMethodNames(Path.GetFullPath(positional[0]));
                    WriteJsonOrStdout(JsonSerializer.Serialize(new { methods = names }, jsonOpts), outputPath);
                    return 0;
                }
            }
            catch (Exception ex)
            {
                Console.Error.WriteLine($"[RoslynScanner {cmd} ERROR] {ex.Message}\n{ex.StackTrace}");
                return 1;
            }

            Console.Error.WriteLine($"Unknown subcommand: {cmd}");
            return 1;
        }

        private static void WriteJsonOrStdout(string json, string? outputPath)
        {
            if (!string.IsNullOrEmpty(outputPath))
            {
                var dir = Path.GetDirectoryName(outputPath);
                if (!string.IsNullOrEmpty(dir) && !Directory.Exists(dir))
                {
                    Directory.CreateDirectory(dir);
                }
                File.WriteAllText(outputPath, json);
                Console.WriteLine($"[RoslynScanner] Written output to {outputPath}");
            }
            else
            {
                Console.WriteLine(json);
            }
        }

        private static string GetAssemblyName(string csprojPath)
        {
            try
            {
                var doc = XDocument.Load(csprojPath);
                var asm = doc.Descendants()
                    .FirstOrDefault(e => e.Name.LocalName.Equals("AssemblyName", StringComparison.OrdinalIgnoreCase));
                if (asm != null && !string.IsNullOrWhiteSpace(asm.Value))
                {
                    return asm.Value.Trim();
                }
            }
            catch
            {
                // fallback to filename
            }
            return Path.GetFileNameWithoutExtension(csprojPath);
        }

        private static List<string> GetProjectReferences(string csprojPath)
        {
            var refs = new List<string>();
            var projDir = Path.GetDirectoryName(csprojPath) ?? ".";
            try
            {
                var doc = XDocument.Load(csprojPath);
                foreach (var pr in doc.Descendants().Where(e => e.Name.LocalName.Equals("ProjectReference", StringComparison.OrdinalIgnoreCase)))
                {
                    var inc = pr.Attribute("Include")?.Value;
                    if (!string.IsNullOrWhiteSpace(inc))
                    {
                        string normalized = inc.Trim().Replace('\\', Path.DirectorySeparatorChar).Replace('/', Path.DirectorySeparatorChar);
                        string abs = Path.GetFullPath(Path.Combine(projDir, normalized));
                        if (File.Exists(abs))
                        {
                            refs.Add(abs);
                        }
                    }
                }
            }
            catch
            {
                // ignore malformed project XML
            }
            return refs.Distinct(StringComparer.OrdinalIgnoreCase).ToList();
        }

        private static (bool IsTarget, string Role) ClassifyProjectRole(string assemblyName, string csprojPath)
        {
            string lower = assemblyName.ToLowerInvariant();
            if (lower.Contains("viewmodel") || lower.Contains(".dto") || lower.EndsWith("dto")
                || lower.Contains("dtos") || lower.Contains("contracts") || lower.Contains("migrations"))
            {
                return (false, "dto");
            }
            if (lower.EndsWith(".models") || lower.Contains(".models.") || lower.EndsWith("model"))
            {
                return (false, "model");
            }
            if (lower.EndsWith(".tests") || lower.EndsWith(".unittests") || lower.EndsWith(".test"))
            {
                return (false, "test");
            }
            if (lower.Contains(".api") || lower.EndsWith("api") || IsWebSdkProject(csprojPath))
            {
                return (true, "api");
            }
            if (lower.Contains(".bl") || lower.EndsWith("bl") || lower.Contains("business") || lower.Contains("service"))
            {
                return (true, "bl");
            }
            if (lower.Contains("common") || lower.Contains("shared") || lower.Contains("library"))
            {
                return (false, "common");
            }
            return (true, "bl");
        }

        private static bool IsWebSdkProject(string csprojPath)
        {
            try
            {
                var doc = XDocument.Load(csprojPath);
                var sdk = doc.Root?.Attribute("Sdk")?.Value ?? string.Empty;
                if (sdk.Equals("Microsoft.NET.Sdk.Web", StringComparison.OrdinalIgnoreCase))
                {
                    return true;
                }
                return doc.Descendants().Any(e =>
                    e.Name.LocalName.Equals("FrameworkReference", StringComparison.OrdinalIgnoreCase)
                    && (e.Attribute("Include")?.Value ?? "").Contains("AspNetCore", StringComparison.OrdinalIgnoreCase));
            }
            catch
            {
                return false;
            }
        }

        private static string GetTargetFramework(string csprojPath)
        {
            try
            {
                return RoslynProjectMetadata.Load(csprojPath).TargetFramework;
            }
            catch
            {
                return "net10.0";
            }
        }

        private static Version ParseNumericVersion(string? raw)
        {
            if (string.IsNullOrWhiteSpace(raw)) return new Version(0, 0);
            string head = raw.Split('-')[0];
            if (head.StartsWith("net", StringComparison.OrdinalIgnoreCase)) head = head.Substring(3);
            return Version.TryParse(head, out var v) ? v : new Version(0, 0);
        }

        private static List<MetadataReference> CollectOfflineMetadataReferences(string testCsproj, bool includeAspNet)
        {
            var refsByName = new Dictionary<string, MetadataReference>(StringComparer.OrdinalIgnoreCase);

            void TryAddDll(string dllPath)
            {
                if (!File.Exists(dllPath)) return;
                string key = Path.GetFileName(dllPath);
                if (refsByName.ContainsKey(key)) return;
                try
                {
                    refsByName[key] = MetadataReference.CreateFromFile(dllPath);
                }
                catch
                {
                    // skip invalid/native DLLs
                }
            }

            // 1. Installed .NET reference packs sorted by real numeric Version (prefers target TFM major, e.g. net10.0)
            string targetTfm = GetTargetFramework(testCsproj);
            int targetMajor = ParseNumericVersion(targetTfm).Major;

            string? dotnetRoot = Environment.GetEnvironmentVariable("DOTNET_ROOT");
            if (string.IsNullOrWhiteSpace(dotnetRoot))
            {
                dotnetRoot = RuntimeInformation.IsOSPlatform(OSPlatform.Windows)
                    ? Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles), "dotnet")
                    : "/usr/share/dotnet";
            }

            var packNames = new List<string> { "Microsoft.NETCore.App.Ref" };
            if (includeAspNet)
            {
                packNames.Add("Microsoft.AspNetCore.App.Ref");
            }

            foreach (var pack in packNames)
            {
                string packDir = Path.Combine(dotnetRoot, "packs", pack);
                if (!Directory.Exists(packDir)) continue;
                var bestVer = Directory.GetDirectories(packDir)
                    .Select(Path.GetFileName)
                    .Where(v => v != null)
                    .OrderByDescending(v => targetMajor > 0 && ParseNumericVersion(v).Major == targetMajor ? 1 : 0)
                    .ThenByDescending(v => ParseNumericVersion(v))
                    .FirstOrDefault();
                if (bestVer == null) continue;
                string refRoot = Path.Combine(packDir, bestVer, "ref");
                if (!Directory.Exists(refRoot)) continue;
                var tfmDir = Directory.GetDirectories(refRoot)
                    .OrderByDescending(d => targetMajor > 0 && ParseNumericVersion(Path.GetFileName(d)).Major == targetMajor ? 1 : 0)
                    .ThenByDescending(d => ParseNumericVersion(Path.GetFileName(d)))
                    .FirstOrDefault();
                if (tfmDir == null) continue;
                foreach (var dll in Directory.GetFiles(tfmDir, "*.dll"))
                {
                    TryAddDll(dll);
                }
            }

            // Fallback to runtime directory if packs weren't found
            if (refsByName.Count == 0)
            {
                string runtimeDir = RuntimeEnvironment.GetRuntimeDirectory();
                if (Directory.Exists(runtimeDir))
                {
                    foreach (var dll in Directory.GetFiles(runtimeDir, "*.dll"))
                    {
                        TryAddDll(dll);
                    }
                }
            }

            // 2. Compile-time DLLs from project.assets.json (offline cache only)
            string assetsPath = Path.Combine(Path.GetDirectoryName(testCsproj) ?? ".", "obj", "project.assets.json");
            if (File.Exists(assetsPath))
            {
                try
                {
                    using var doc = JsonDocument.Parse(File.ReadAllText(assetsPath));
                    var root = doc.RootElement;
                    string? pkgFolder = Environment.GetEnvironmentVariable("NUGET_PACKAGES");
                    if (string.IsNullOrWhiteSpace(pkgFolder))
                    {
                        pkgFolder = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), ".nuget", "packages");
                    }

                    if (root.TryGetProperty("packageFolders", out var pfObj))
                    {
                        foreach (var pf in pfObj.EnumerateObject())
                        {
                            if (Directory.Exists(pf.Name))
                            {
                                pkgFolder = pf.Name;
                                break;
                            }
                        }
                    }

                    var libPaths = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
                    if (root.TryGetProperty("libraries", out var libsObj))
                    {
                        foreach (var lib in libsObj.EnumerateObject())
                        {
                            if (lib.Value.TryGetProperty("path", out var pEl))
                            {
                                var rel = pEl.GetString();
                                if (!string.IsNullOrEmpty(rel))
                                {
                                    libPaths[lib.Name] = Path.Combine(pkgFolder, rel.Replace('/', Path.DirectorySeparatorChar));
                                }
                            }
                        }
                    }

                    if (root.TryGetProperty("targets", out var targetsObj))
                    {
                        foreach (var target in targetsObj.EnumerateObject())
                        {
                            foreach (var lib in target.Value.EnumerateObject())
                            {
                                if (!libPaths.TryGetValue(lib.Name, out var baseDir)) continue;
                                if (lib.Value.TryGetProperty("compile", out var compileObj))
                                {
                                    foreach (var dllProp in compileObj.EnumerateObject())
                                    {
                                        if (dllProp.Name.EndsWith(".dll", StringComparison.OrdinalIgnoreCase))
                                        {
                                            TryAddDll(Path.Combine(baseDir, dllProp.Name.Replace('/', Path.DirectorySeparatorChar)));
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
                catch
                {
                    // Ignore asset parse errors; base ref assemblies remain loaded
                }
            }

            return refsByName.Values.ToList();
        }

        private static List<string> CollectProjectCsFiles(string csprojPath, bool skipAutoGenerated = true)
        {
            var projDir = Path.GetDirectoryName(csprojPath);
            var files = new List<string>();
            if (string.IsNullOrEmpty(projDir) || !Directory.Exists(projDir)) return files;

            void Walk(string dir)
            {
                foreach (var file in Directory.GetFiles(dir, "*.cs").OrderBy(f => f, StringComparer.OrdinalIgnoreCase))
                {
                    string name = Path.GetFileName(file);
                    if (name.EndsWith(".Designer.cs", StringComparison.OrdinalIgnoreCase)
                        || name.EndsWith(".g.cs", StringComparison.OrdinalIgnoreCase)
                        || name.EndsWith(".g.i.cs", StringComparison.OrdinalIgnoreCase)
                        || name.Equals("AssemblyInfo.cs", StringComparison.OrdinalIgnoreCase))
                    {
                        continue;
                    }
                    if (skipAutoGenerated && name.EndsWith("_AutoGenTests.cs", StringComparison.OrdinalIgnoreCase))
                    {
                        continue;
                    }
                    files.Add(file);
                }

                foreach (var sub in Directory.GetDirectories(dir).OrderBy(d => d, StringComparer.OrdinalIgnoreCase))
                {
                    string dn = Path.GetFileName(sub);
                    if (ExcludeDirNames.Contains(dn)) continue;
                    Walk(sub);
                }
            }

            Walk(projDir);
            return files;
        }

        private static List<string> TopologicalSortProjects(string rootTestCsproj)
        {
            var visited = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            var visiting = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            var ordered = new List<string>();

            void Dfs(string csproj)
            {
                if (visited.Contains(csproj) || visiting.Contains(csproj)) return;
                visiting.Add(csproj);
                foreach (var dep in GetProjectReferences(csproj))
                {
                    Dfs(dep);
                }
                visiting.Remove(csproj);
                visited.Add(csproj);
                if (!csproj.Equals(rootTestCsproj, StringComparison.OrdinalIgnoreCase))
                {
                    ordered.Add(csproj);
                }
            }

            Dfs(rootTestCsproj);
            return ordered;
        }

        public static SolutionIndexOutput BuildSolutionIndex(string testCsprojPath)
        {
            string testAsm = GetAssemblyName(testCsprojPath);
            string testDir = Path.GetDirectoryName(testCsprojPath) ?? ".";
            string solutionRoot = Directory.GetParent(testDir)?.FullName ?? testDir;

            var projPaths = TopologicalSortProjects(testCsprojPath);
            bool needsAspNet = IsWebSdkProject(testCsprojPath) || projPaths.Any(IsWebSdkProject);
            var baseRefs = CollectOfflineMetadataReferences(testCsprojPath, needsAspNet);

            var parseOpts = CSharpParseOptions.Default.WithLanguageVersion(LanguageVersion.Preview);
            var compilations = new Dictionary<string, CSharpCompilation>(StringComparer.OrdinalIgnoreCase);
            var syntaxTreesByProj = new Dictionary<string, List<SyntaxTree>>(StringComparer.OrdinalIgnoreCase);

            var output = new SolutionIndexOutput
            {
                Root = solutionRoot,
                TestCsproj = testCsprojPath,
                TestAssembly = testAsm,
                TargetFramework = GetTargetFramework(testCsprojPath)
            };

            // Build real CSharpCompilation per referenced project in topological order
            var testMeta = RoslynProjectMetadata.Load(testCsprojPath);
            output.TestAssembly = testMeta.AssemblyName;
            output.TargetFramework = testMeta.TargetFramework;
            var directRefSet = new HashSet<string>(
                (testMeta.ProjectReferences.Count > 0 ? testMeta.ProjectReferences : GetProjectReferences(testCsprojPath))
                    .Select(p => Path.GetFullPath(p)),
                StringComparer.OrdinalIgnoreCase
            );

            foreach (var csproj in projPaths)
            {
                var projMeta = RoslynProjectMetadata.Load(csproj);
                string asmName = projMeta.AssemblyName;
                string projName = projMeta.ProjectName;
                var (roleIsTarget, role) = ClassifyProjectRole(asmName, csproj);
                // Only scaffold/target projects DIRECTLY referenced by the unit test .csproj;
                // transitive/plugin projects stay indexed in SymbolTable without breaking compilation (CS0234).
                bool isTarget = roleIsTarget && directRefSet.Contains(Path.GetFullPath(csproj));
                var projRefs = projMeta.ProjectReferences.Count > 0 ? projMeta.ProjectReferences : GetProjectReferences(csproj);

                var projParseOpts = CSharpParseOptions.Default
                    .WithLanguageVersion(LanguageVersion.Preview)
                    .WithPreprocessorSymbols(projMeta.DefineConstants);

                var trees = new List<SyntaxTree>();
                foreach (var file in CollectProjectCsFiles(csproj))
                {
                    string src = File.ReadAllText(file);
                    trees.Add(CSharpSyntaxTree.ParseText(src, projParseOpts, path: file));
                }
                syntaxTreesByProj[csproj] = trees;

                var metaRefs = new List<MetadataReference>(baseRefs);
                foreach (var depCsproj in projRefs)
                {
                    if (compilations.TryGetValue(depCsproj, out var depComp))
                    {
                        metaRefs.Add(depComp.ToMetadataReference());
                    }
                }

                var compOptions = new CSharpCompilationOptions(OutputKind.DynamicallyLinkedLibrary)
                    .WithNullableContextOptions(projMeta.NullableEnabled ? NullableContextOptions.Enable : NullableContextOptions.Disable);
                var comp = CSharpCompilation.Create(asmName, trees, metaRefs, compOptions);
                compilations[csproj] = comp;

                bool ivt = projMeta.InternalsVisibleTo.Any(v =>
                        v.Equals(testMeta.AssemblyName, StringComparison.OrdinalIgnoreCase)
                        || v.Equals("$(AssemblyName).Tests", StringComparison.OrdinalIgnoreCase))
                    || HasInternalsVisibleToAttribute(comp, testMeta.AssemblyName);

                output.Projects.Add(new IndexedProject
                {
                    Csproj = csproj,
                    ProjectName = projName,
                    AssemblyName = asmName,
                    TargetFramework = projMeta.TargetFramework,
                    IsCoverageTarget = isTarget,
                    Role = role,
                    InternalsVisibleToTest = ivt,
                    ProjectReferences = projRefs,
                    RootNamespace = projMeta.RootNamespace,
                    NullableEnabled = projMeta.NullableEnabled,
                    ImplicitUsingsEnabled = projMeta.ImplicitUsingsEnabled,
                    GlobalUsings = projMeta.GlobalUsings,
                    FrameworkReferences = projMeta.FrameworkReferences,
                    Packages = new Dictionary<string, string>(projMeta.Packages, StringComparer.OrdinalIgnoreCase),
                });

                if (isTarget)
                {
                    output.CoverageAssemblies.Add(asmName);
                }
                else
                {
                    output.ExcludedAssemblies.Add(asmName);
                }
            }

            // First pass: index ALL symbols (including DTO/ViewModel/Common) & detect short-name collisions
            var shortNameToGlobals = new Dictionary<string, HashSet<string>>(StringComparer.Ordinal);
            var targetTypeSymbols = new List<(IndexedProject Proj, CSharpCompilation Comp, INamedTypeSymbol Symbol, ClassDeclarationSyntax Syntax)>();

            foreach (var proj in output.Projects)
            {
                var comp = compilations[proj.Csproj];
                foreach (var tree in syntaxTreesByProj[proj.Csproj])
                {
                    var model = comp.GetSemanticModel(tree);
                    var root = tree.GetCompilationUnitRoot();

                    foreach (var td in root.DescendantNodes().OfType<BaseTypeDeclarationSyntax>())
                    {
                        if (model.GetDeclaredSymbol(td) is not INamedTypeSymbol sym) continue;
                        if (sym.ContainingType != null && sym.DeclaredAccessibility == Accessibility.Private) continue;

                        string globalName = sym.ToDisplayString(GlobalFormat);
                        string fullName = sym.ToDisplayString(SymbolDisplayFormat.CSharpErrorMessageFormat);
                        string shortName = sym.Name;

                        if (!shortNameToGlobals.TryGetValue(shortName, out var set))
                        {
                            set = new HashSet<string>(StringComparer.Ordinal);
                            shortNameToGlobals[shortName] = set;
                        }
                        set.Add(globalName);

                        if (!output.SymbolTable.ContainsKey(globalName))
                        {
                            output.SymbolTable[globalName] = BuildSymbolSignature(sym);
                        }

                        if (proj.IsCoverageTarget && td is ClassDeclarationSyntax clsDecl)
                        {
                            targetTypeSymbols.Add((proj, comp, sym, clsDecl));
                        }
                    }
                }
            }

            foreach (var kv in shortNameToGlobals.Where(k => k.Value.Count > 1))
            {
                output.ShortNameCollisions[kv.Key] = kv.Value.OrderBy(v => v, StringComparer.Ordinal).ToList();
            }

            // Second pass: analyze coverage-target classes (BL & Api)
            var seenTargetFull = new HashSet<string>(StringComparer.Ordinal);
            foreach (var (proj, comp, sym, clsDecl) in targetTypeSymbols)
            {
                string fullName = sym.ToDisplayString(SymbolDisplayFormat.CSharpErrorMessageFormat);
                if (seenTargetFull.Contains(fullName)) continue;
                seenTargetFull.Add(fullName);

                string filePath = clsDecl.SyntaxTree.FilePath;
                string fileName = Path.GetFileName(filePath);

                string? exemption = CheckClassExemption(proj, sym, clsDecl, filePath, fileName);
                if (exemption != null)
                {
                    output.Exemptions.Add(new IndexedExemption
                    {
                        Assembly = proj.AssemblyName,
                        ClassName = fullName,
                        FilePath = filePath,
                        Reason = exemption
                    });
                    continue;
                }

                // Collect ALL partial declarations for this class
                var allDecls = sym.DeclaringSyntaxReferences
                    .Select(r => r.GetSyntax())
                    .OfType<ClassDeclarationSyntax>()
                    .ToList();

                var ctor = SelectGreedyConstructor(sym, proj.InternalsVisibleToTest, comp);
                if (!sym.IsStatic && !sym.IsAbstract && ctor == null)
                {
                    output.Exemptions.Add(new IndexedExemption
                    {
                        Assembly = proj.AssemblyName,
                        ClassName = fullName,
                        FilePath = filePath,
                        Reason = "No accessible constructor (internal/private without InternalsVisibleTo)"
                    });
                    continue;
                }

                bool isController = InheritsFrom(sym, "ControllerBase") || InheritsFrom(sym, "Controller");
                bool usesHttpContext = false;
                bool usesModelState = false;
                bool usesUserPrincipal = false;

                var methods = new List<IndexedMethod>();
                var privateHelpers = new List<IndexedMethod>();

                foreach (var decl in allDecls)
                {
                    var model = comp.GetSemanticModel(decl.SyntaxTree);
                    if (isController)
                    {
                        foreach (var id in decl.DescendantNodes().OfType<IdentifierNameSyntax>())
                        {
                            string idText = id.Identifier.Text;
                            if (idText is not ("HttpContext" or "Request" or "Response" or "ModelState" or "User")) continue;
                            var symInfo = model.GetSymbolInfo(id).Symbol;
                            // Accept resolved ControllerBase member OR property symbol with matching name
                            if (symInfo == null || symInfo is IPropertySymbol)
                            {
                                if (idText is "HttpContext" or "Request" or "Response") usesHttpContext = true;
                                else if (idText == "ModelState") usesModelState = true;
                                else if (idText == "User") usesUserPrincipal = true;
                            }
                        }
                    }

                    foreach (var mDecl in decl.Members.OfType<MethodDeclarationSyntax>())
                    {
                        var mSym = model.GetDeclaredSymbol(mDecl);
                        if (mSym == null) continue;
                        if (HasAttributeNamed(mSym, "GeneratedCode") || HasAttributeNamed(mSym, "ExcludeFromCodeCoverage"))
                        {
                            continue;
                        }

                        var span = mDecl.GetLocation().GetLineSpan();
                        var indexedMethod = new IndexedMethod
                        {
                            Name = mSym.Name,
                            Signature = mSym.ToDisplayString(SimpleFormat),
                            ReturnType = mSym.ReturnType.ToDisplayString(SimpleFormat),
                            ReturnTypeGlobal = mSym.ReturnType.ToDisplayString(GlobalFormat),
                            Accessibility = mSym.DeclaredAccessibility.ToString().ToLowerInvariant(),
                            IsStatic = mSym.IsStatic,
                            IsAsync = mSym.IsAsync || mSym.ReturnType.Name.Contains("Task"),
                            StartLine = span.StartLinePosition.Line + 1,
                            EndLine = span.EndLinePosition.Line + 1,
                            SourceCode = mDecl.ToFullString().TrimEnd()
                        };

                        AnalyzeMethodSemantics(mDecl, model, sym, indexedMethod, output.SymbolTable);

                        if (mSym.DeclaredAccessibility == Accessibility.Private)
                        {
                            privateHelpers.Add(indexedMethod);
                        }
                        else if (mSym.DeclaredAccessibility == Accessibility.Public
                                 || mSym.DeclaredAccessibility == Accessibility.Protected
                                 || mSym.DeclaredAccessibility == Accessibility.ProtectedOrInternal
                                 || (proj.InternalsVisibleToTest && mSym.DeclaredAccessibility == Accessibility.Internal))
                        {
                            methods.Add(indexedMethod);
                        }
                    }
                }

                // Expand called private helpers transitively
                var helperMap = privateHelpers.GroupBy(h => h.Name).ToDictionary(g => g.Key, g => g.ToList(), StringComparer.Ordinal);
                foreach (var m in methods)
                {
                    var expanded = new List<string>();
                    var seenH = new HashSet<string>(StringComparer.Ordinal);
                    var queue = new Queue<string>(m.CalledPrivateHelpers);
                    while (queue.Count > 0)
                    {
                        var hName = queue.Dequeue();
                        if (!seenH.Add(hName) || !helperMap.ContainsKey(hName)) continue;
                        expanded.Add(hName);
                        foreach (var helper in helperMap[hName])
                        {
                            foreach (var next in helper.CalledPrivateHelpers)
                            {
                                if (!seenH.Contains(next)) queue.Enqueue(next);
                            }
                        }
                    }
                    m.CalledPrivateHelpers = expanded;
                }

                if (methods.Count == 0)
                {
                    output.Exemptions.Add(new IndexedExemption
                    {
                        Assembly = proj.AssemblyName,
                        ClassName = fullName,
                        FilePath = filePath,
                        Reason = "No accessible executable methods"
                    });
                    continue;
                }

                // Collect exact required `using` namespaces via Roslyn metadata (target + ctor + referenced types + .csproj globals)
                var reqUsings = new HashSet<string>(StringComparer.Ordinal);
                string targetNs = SafeNamespace(sym.ContainingNamespace);
                if (!string.IsNullOrWhiteSpace(targetNs)) reqUsings.Add(targetNs);
                foreach (var gu in proj.GlobalUsings)
                {
                    if (!string.IsNullOrWhiteSpace(gu) && !gu.Contains("=")) reqUsings.Add(gu);
                }
                if (ctor != null)
                {
                    foreach (var cp in ctor.Parameters)
                    {
                        if (output.SymbolTable.TryGetValue(cp.TypeGlobal, out var cpSym) && !string.IsNullOrWhiteSpace(cpSym.Namespace))
                        {
                            reqUsings.Add(cpSym.Namespace);
                        }
                        if (!string.IsNullOrWhiteSpace(cp.InnerTypeGlobal)
                            && output.SymbolTable.TryGetValue(cp.InnerTypeGlobal, out var inSym)
                            && !string.IsNullOrWhiteSpace(inSym.Namespace))
                        {
                            reqUsings.Add(inSym.Namespace);
                        }
                    }
                }
                foreach (var m in methods.Concat(privateHelpers))
                {
                    foreach (var rt in m.ReferencedTypes)
                    {
                        if (output.SymbolTable.TryGetValue(rt, out var rtSym)
                            && !string.IsNullOrWhiteSpace(rtSym.Namespace)
                            && !output.ShortNameCollisions.ContainsKey(rtSym.Name))
                        {
                            reqUsings.Add(rtSym.Namespace);
                        }
                    }
                }

                output.TargetClasses.Add(new IndexedTargetClass
                {
                    Assembly = proj.AssemblyName,
                    Role = proj.Role,
                    Name = sym.Name,
                    FullName = fullName,
                    GlobalName = sym.ToDisplayString(GlobalFormat),
                    Namespace = targetNs,
                    FilePath = filePath,
                    IsStatic = sym.IsStatic,
                    IsAbstract = sym.IsAbstract,
                    IsController = isController,
                    UsesHttpContext = usesHttpContext,
                    UsesModelState = usesModelState,
                    UsesUserPrincipal = usesUserPrincipal,
                    UsesNullable = proj.NullableEnabled,
                    RequiredUsings = reqUsings.OrderBy(u => u, StringComparer.Ordinal).ToList(),
                    SelectedConstructor = ctor,
                    Methods = methods,
                    PrivateHelpers = privateHelpers
                });
            }

            // Phase 3.1: Regex + Roslyn SemanticModel existing test matching
            MatchExistingTests(testCsprojPath, baseRefs, compilations, output, parseOpts);

            return output;
        }

        private static bool HasInternalsVisibleToAttribute(CSharpCompilation comp, string testAsmName)
        {
            foreach (var attr in comp.Assembly.GetAttributes())
            {
                if (attr.AttributeClass?.Name is "InternalsVisibleToAttribute" or "InternalsVisibleTo")
                {
                    var arg = attr.ConstructorArguments.FirstOrDefault().Value as string;
                    if (string.IsNullOrEmpty(arg)) continue;
                    string shortArg = arg.Split(',')[0].Trim();
                    if (shortArg.Equals(testAsmName, StringComparison.OrdinalIgnoreCase))
                    {
                        return true;
                    }
                }
            }
            return false;
        }

        private static bool HasAttributeNamed(ISymbol sym, string attrPrefix)
        {
            return sym.GetAttributes().Any(a =>
            {
                string n = a.AttributeClass?.Name ?? string.Empty;
                return n.StartsWith(attrPrefix, StringComparison.OrdinalIgnoreCase);
            });
        }

        private static bool InheritsFrom(INamedTypeSymbol sym, string baseName)
        {
            var cur = sym.BaseType;
            while (cur != null)
            {
                if (cur.Name.Equals(baseName, StringComparison.Ordinal)
                    || cur.ToDisplayString().Equals(baseName, StringComparison.Ordinal))
                {
                    return true;
                }
                cur = cur.BaseType;
            }
            return false;
        }

        private static string? CheckClassExemption(
            IndexedProject proj,
            INamedTypeSymbol sym,
            ClassDeclarationSyntax clsDecl,
            string filePath,
            string fileName)
        {
            if (fileName.Equals("Program.cs", StringComparison.OrdinalIgnoreCase)
                || fileName.Equals("Startup.cs", StringComparison.OrdinalIgnoreCase))
            {
                return "Boilerplate entry point (Program.cs/Startup.cs)";
            }
            if (filePath.Contains($"{Path.DirectorySeparatorChar}Migrations{Path.DirectorySeparatorChar}", StringComparison.OrdinalIgnoreCase)
                || filePath.Contains("/Migrations/", StringComparison.OrdinalIgnoreCase))
            {
                return "EF Core Migration";
            }
            if (HasAttributeNamed(sym, "GeneratedCode"))
            {
                return "[GeneratedCode] attribute";
            }
            if (HasAttributeNamed(sym, "ExcludeFromCodeCoverage"))
            {
                return "[ExcludeFromCodeCoverage] attribute";
            }
            if (sym.IsAbstract && !sym.IsStatic)
            {
                return "Abstract base class";
            }
            if (sym.IsGenericType || (clsDecl.TypeParameterList != null && clsDecl.TypeParameterList.Parameters.Count > 0))
            {
                return "Open generic type requires closed type arguments";
            }
            if (sym.DeclaredAccessibility == Accessibility.Private)
            {
                return "Private nested class";
            }
            if (sym.DeclaredAccessibility == Accessibility.Internal && !proj.InternalsVisibleToTest)
            {
                return "Internal class without [InternalsVisibleTo]";
            }

            // DI container wiring extension classes
            if (sym.IsStatic)
            {
                var methods = sym.GetMembers().OfType<IMethodSymbol>().Where(m => m.MethodKind == MethodKind.Ordinary).ToList();
                if (methods.Count > 0 && methods.All(m => m.IsExtensionMethod && m.Parameters.Length > 0
                    && (m.Parameters[0].Type.Name.Contains("IServiceCollection")
                        || m.Parameters[0].Type.Name.Contains("WebApplicationBuilder")
                        || m.Parameters[0].Type.Name.Contains("IHostApplicationBuilder")
                        || m.Parameters[0].Type.Name.Contains("IEndpointRouteBuilder"))))
                {
                    return "DI container wiring extension class";
                }
            }

            // Pure auto-property class with zero branching logic
            var allMethods = sym.DeclaringSyntaxReferences
                .Select(r => r.GetSyntax())
                .OfType<ClassDeclarationSyntax>()
                .SelectMany(c => c.Members.OfType<MethodDeclarationSyntax>())
                .ToList();
            if (allMethods.Count == 0)
            {
                return "Pure property/DTO class with zero executable methods";
            }

            return null;
        }

        private static IndexedConstructor? SelectGreedyConstructor(
            INamedTypeSymbol sym,
            bool internalsVisible,
            CSharpCompilation comp)
        {
            if (sym.IsStatic) return null;

            var candidates = sym.InstanceConstructors
                .Where(c =>
                    c.DeclaredAccessibility == Accessibility.Public
                    || (internalsVisible && c.DeclaredAccessibility == Accessibility.Internal))
                .OrderByDescending(c => c.Parameters.Length)
                .ToList();

            if (candidates.Count == 0) return null;

            var chosen = candidates[0];
            var syntax = chosen.DeclaringSyntaxReferences.FirstOrDefault()?.GetSyntax();
            var span = syntax?.GetLocation().GetLineSpan();
            bool isPrimary = syntax is ClassDeclarationSyntax;

            var paramList = new List<IndexedCtorParam>();
            foreach (var p in chosen.Parameters)
            {
                var (diKind, innerGlobal, isMockable, defaultExpr) = ClassifyDiParameter(p);
                paramList.Add(new IndexedCtorParam
                {
                    Name = p.Name,
                    TypeDisplay = p.Type.ToDisplayString(SimpleFormat),
                    TypeGlobal = p.Type.ToDisplayString(GlobalFormat),
                    DiKind = diKind,
                    InnerTypeGlobal = innerGlobal,
                    IsNullable = p.NullableAnnotation == NullableAnnotation.Annotated,
                    IsMockable = isMockable,
                    HasDefault = p.HasExplicitDefaultValue,
                    DefaultExpr = defaultExpr
                });
            }

            var nullGuards = new List<string>();
            if (syntax is ConstructorDeclarationSyntax ctorSyntax && ctorSyntax.Body != null)
            {
                var paramNameSet = chosen.Parameters.Select(p => p.Name).ToHashSet(StringComparer.Ordinal);
                var guardSet = new HashSet<string>(StringComparer.Ordinal);

                foreach (var node in ctorSyntax.Body.DescendantNodes())
                {
                    // ArgumentNullException.ThrowIfNull(param)
                    if (node is InvocationExpressionSyntax inv
                        && inv.Expression is MemberAccessExpressionSyntax ma
                        && ma.Name.Identifier.Text == "ThrowIfNull"
                        && ma.Expression.ToString().EndsWith("ArgumentNullException", StringComparison.Ordinal)
                        && inv.ArgumentList.Arguments.Count >= 1
                        && inv.ArgumentList.Arguments[0].Expression is IdentifierNameSyntax argId
                        && paramNameSet.Contains(argId.Identifier.Text))
                    {
                        guardSet.Add(argId.Identifier.Text);
                    }
                    // param ?? throw new ArgumentNullException(...)
                    else if (node is BinaryExpressionSyntax bin
                        && bin.IsKind(SyntaxKind.CoalesceExpression)
                        && bin.Left is IdentifierNameSyntax leftId
                        && paramNameSet.Contains(leftId.Identifier.Text)
                        && bin.Right is ThrowExpressionSyntax thrExpr
                        && thrExpr.Expression is ObjectCreationExpressionSyntax oce
                        && oce.Type.ToString().EndsWith("ArgumentNullException", StringComparison.Ordinal))
                    {
                        guardSet.Add(leftId.Identifier.Text);
                    }
                    // if (param == null / is null) throw new ArgumentNullException(...)
                    else if (node is IfStatementSyntax ifStmt
                        && ifStmt.DescendantNodes().OfType<ThrowStatementSyntax>()
                            .Any(ts => ts.Expression is ObjectCreationExpressionSyntax tOce
                                && tOce.Type.ToString().EndsWith("ArgumentNullException", StringComparison.Ordinal)))
                    {
                        string? checkedParam = null;
                        if (ifStmt.Condition is BinaryExpressionSyntax eq && eq.IsKind(SyntaxKind.EqualsExpression))
                        {
                            if (eq.Left is IdentifierNameSyntax l && eq.Right.IsKind(SyntaxKind.NullLiteralExpression)) checkedParam = l.Identifier.Text;
                            else if (eq.Right is IdentifierNameSyntax r && eq.Left.IsKind(SyntaxKind.NullLiteralExpression)) checkedParam = r.Identifier.Text;
                        }
                        else if (ifStmt.Condition is IsPatternExpressionSyntax isPat
                            && isPat.Expression is IdentifierNameSyntax pId
                            && isPat.Pattern.ToString().Trim() == "null")
                        {
                            checkedParam = pId.Identifier.Text;
                        }
                        if (checkedParam != null && paramNameSet.Contains(checkedParam))
                        {
                            guardSet.Add(checkedParam);
                        }
                    }
                }
                nullGuards.AddRange(chosen.Parameters.Select(p => p.Name).Where(guardSet.Contains));
            }

            return new IndexedConstructor
            {
                Modifiers = chosen.DeclaredAccessibility.ToString().ToLowerInvariant(),
                IsPrimary = isPrimary,
                StartLine = span.HasValue ? span.Value.StartLinePosition.Line + 1 : 1,
                EndLine = span.HasValue ? span.Value.EndLinePosition.Line + 1 : 1,
                Parameters = paramList,
                NullGuardParams = nullGuards
            };
        }

        private static (string DiKind, string? InnerGlobal, bool IsMockable, string? DefaultExpr) ClassifyDiParameter(IParameterSymbol p)
        {
            var t = p.Type;
            string full = t.ToDisplayString(SymbolDisplayFormat.CSharpErrorMessageFormat);
            string norm = full.TrimEnd('?');

            if (norm == "Microsoft.Extensions.Configuration.IConfiguration" || t.Name == "IConfiguration")
            {
                return ("configuration", null, false, null);
            }
            if (t is INamedTypeSymbol ntOpts && ntOpts.IsGenericType)
            {
                string gName = ntOpts.Name;
                if (gName is "IOptions" or "IOptionsSnapshot" or "IOptionsMonitor")
                {
                    var innerSym = ntOpts.TypeArguments[0];
                    string inner = innerSym.ToDisplayString(GlobalFormat);
                    string optKind = gName switch
                    {
                        "IOptionsSnapshot" => "options_snapshot",
                        "IOptionsMonitor" => "options_monitor",
                        _ => "options",
                    };
                    bool canNew = innerSym.TypeKind == TypeKind.Struct
                        || (innerSym is INamedTypeSymbol innerNt
                            && innerNt.TypeKind == TypeKind.Class
                            && !innerNt.IsAbstract
                            && innerNt.InstanceConstructors.Any(c =>
                                c.Parameters.Length == 0
                                && c.DeclaredAccessibility == Accessibility.Public));
                    return (optKind, inner, gName != "IOptions", canNew ? "new()" : $"default({inner})!");
                }
                if (gName == "ILogger")
                {
                    string inner = ntOpts.TypeArguments[0].ToDisplayString(GlobalFormat);
                    return ("logger", inner, true, null);
                }
            }
            if (t.Name == "ILogger")
            {
                return ("logger", null, true, null);
            }
            if (t.Name == "IHttpClientFactory" || norm == "System.Net.Http.IHttpClientFactory")
            {
                return ("http_client_factory", null, true, null);
            }
            if (t.Name == "HttpClient" || norm == "System.Net.Http.HttpClient")
            {
                return ("http_client", null, false, null);
            }
            if (t.Name == "CancellationToken" || norm == "System.Threading.CancellationToken")
            {
                return ("cancellation_token", null, false, "CancellationToken.None");
            }
            if (t.Name == "TimeProvider" || norm == "System.TimeProvider")
            {
                return ("primitive", null, false, "global::System.TimeProvider.System");
            }
            if (t is INamedTypeSymbol ntColl && ntColl.IsGenericType)
            {
                string cg = ntColl.Name;
                if (cg is "IEnumerable" or "IReadOnlyList" or "IReadOnlyCollection")
                {
                    string elem = ntColl.TypeArguments[0].ToDisplayString(GlobalFormat);
                    return ("primitive", null, false, $"global::System.Array.Empty<{elem}>()");
                }
                if (cg is "IList" or "ICollection")
                {
                    string elem = ntColl.TypeArguments[0].ToDisplayString(GlobalFormat);
                    return ("primitive", null, false, $"new global::System.Collections.Generic.List<{elem}>()");
                }
                if (cg is "IDictionary" or "IReadOnlyDictionary")
                {
                    string k = ntColl.TypeArguments[0].ToDisplayString(GlobalFormat);
                    string v = ntColl.TypeArguments[1].ToDisplayString(GlobalFormat);
                    return ("primitive", null, false, $"new global::System.Collections.Generic.Dictionary<{k}, {v}>()");
                }
            }
            if (t is INamedTypeSymbol ntDb && ntDb.TypeKind == TypeKind.Class && !ntDb.IsAbstract && (ntDb.Name.EndsWith("DbContext") || InheritsFrom(ntDb, "DbContext")))
            {
                return ("db_context", null, false, null);
            }
            if (t.TypeKind == TypeKind.Interface)
            {
                return ("interface", null, true, null);
            }
            if (t is INamedTypeSymbol ntCls && ntCls.TypeKind == TypeKind.Class && (ntCls.IsAbstract || (!ntCls.IsSealed && ntCls.GetMembers().Any(m => m.IsVirtual))))
            {
                bool hasMockableParamlessCtor = ntCls.InstanceConstructors.Any(c =>
                    c.Parameters.Length == 0
                    && c.DeclaredAccessibility is Accessibility.Public or Accessibility.Protected or Accessibility.ProtectedOrInternal);
                if (hasMockableParamlessCtor)
                {
                    return ("virtual_abstract", null, true, null);
                }
            }
            if (t.SpecialType == SpecialType.System_String)
            {
                return ("string", null, false, "\"test-value\"");
            }
            if (t.SpecialType is SpecialType.System_Int32 or SpecialType.System_Int64 or SpecialType.System_Int16)
            {
                return ("primitive", null, false, "1");
            }
            if (t.SpecialType == SpecialType.System_Decimal)
            {
                return ("primitive", null, false, "1m");
            }
            if (t.SpecialType == SpecialType.System_Single)
            {
                return ("primitive", null, false, "1.0f");
            }
            if (t.SpecialType == SpecialType.System_Double)
            {
                return ("primitive", null, false, "1.0");
            }
            if (t.SpecialType == SpecialType.System_Boolean)
            {
                return ("primitive", null, false, "true");
            }
            if (t.TypeKind == TypeKind.Enum)
            {
                return ("primitive", null, false, $"default({t.ToDisplayString(GlobalFormat)})");
            }
            if (norm == "System.Guid")
            {
                return ("primitive", null, false, "global::System.Guid.NewGuid()");
            }
            if (norm == "System.DateTime")
            {
                return ("primitive", null, false, "new global::System.DateTime(2026, 1, 1, 0, 0, 0, global::System.DateTimeKind.Utc)");
            }
            if (norm == "System.DateTimeOffset")
            {
                return ("primitive", null, false, "new global::System.DateTimeOffset(2026, 1, 1, 0, 0, 0, global::System.TimeSpan.Zero)");
            }
            if (norm == "System.TimeSpan")
            {
                return ("primitive", null, false, "global::System.TimeSpan.Zero");
            }
            if (t is INamedTypeSymbol concreteNt
                && concreteNt.TypeKind is TypeKind.Class or TypeKind.Struct
                && !concreteNt.IsAbstract
                && !concreteNt.IsStatic
                && !concreteNt.IsUnboundGenericType)
            {
                string cns = SafeNamespace(concreteNt.ContainingNamespace);
                bool isUnsafeSystemHandle = cns.StartsWith("System.IO", StringComparison.Ordinal)
                    || cns.StartsWith("System.Net.Sockets", StringComparison.Ordinal)
                    || cns.StartsWith("System.Diagnostics", StringComparison.Ordinal)
                    || cns.StartsWith("System.Threading", StringComparison.Ordinal);
                bool hasRequired = false;
                for (INamedTypeSymbol? cur = concreteNt; cur != null && cur.SpecialType != SpecialType.System_Object; cur = cur.BaseType)
                {
                    if (cur.GetMembers().OfType<IPropertySymbol>().Any(pr => pr.IsRequired)
                        || cur.GetMembers().OfType<IFieldSymbol>().Any(fl => fl.IsRequired))
                    {
                        hasRequired = true;
                        break;
                    }
                }
                bool canNewConcrete = concreteNt.TypeKind == TypeKind.Struct
                    || concreteNt.InstanceConstructors.Any(c =>
                        c.Parameters.Length == 0
                        && c.DeclaredAccessibility == Accessibility.Public);
                if (!isUnsafeSystemHandle && !hasRequired && canNewConcrete)
                {
                    return ("concrete", null, false, $"new {concreteNt.ToDisplayString(GlobalFormat).TrimEnd('?')}()");
                }
            }
            return ("concrete", null, false, $"default({t.ToDisplayString(GlobalFormat)})!");
        }

        private static string SafeNamespace(INamespaceSymbol? ns)
        {
            if (ns == null || ns.IsGlobalNamespace) return string.Empty;
            string s = ns.ToDisplayString();
            if (string.IsNullOrWhiteSpace(s) || s.Equals("<global namespace>", StringComparison.OrdinalIgnoreCase))
                return string.Empty;
            return s;
        }

        private static void CollectNestedTypeGlobals(ITypeSymbol? t, HashSet<string> outGlobals)
        {
            if (t == null) return;
            if (t is IArrayTypeSymbol arr) { CollectNestedTypeGlobals(arr.ElementType, outGlobals); return; }
            if (t is INamedTypeSymbol nt)
            {
                if (nt.IsGenericType)
                {
                    foreach (var arg in nt.TypeArguments) CollectNestedTypeGlobals(arg, outGlobals);
                }
                if (nt.SpecialType != SpecialType.None) return;
                string ns = SafeNamespace(nt.ContainingNamespace);
                if (ns.Equals("System", StringComparison.Ordinal) || ns.StartsWith("System.", StringComparison.Ordinal))
                {
                    if (!nt.Name.EndsWith("Exception", StringComparison.Ordinal)) return;
                }
                string rawGn = nt.ToDisplayString(GlobalFormat).TrimEnd('?');
                outGlobals.Add(rawGn);
            }
        }

        private static IndexedSymbolSignature BuildSymbolSignature(INamedTypeSymbol sym)
        {
            string kind = sym.TypeKind switch
            {
                TypeKind.Interface => "interface",
                TypeKind.Enum => "enum",
                TypeKind.Struct => sym.IsRecord ? "record struct" : "struct",
                TypeKind.Delegate => "delegate",
                _ => sym.IsRecord ? "record" : (sym.IsStatic ? "static class" : "class")
            };

            var sig = new IndexedSymbolSignature
            {
                Name = sym.Name,
                FullName = sym.ToDisplayString(SymbolDisplayFormat.CSharpErrorMessageFormat),
                GlobalName = sym.ToDisplayString(GlobalFormat),
                Namespace = SafeNamespace(sym.ContainingNamespace),
                Assembly = sym.ContainingAssembly?.Name ?? string.Empty,
                Kind = kind,
                IsAbstract = sym.IsAbstract,
                IsSealed = sym.IsSealed,
                IsStatic = sym.IsStatic,
                IsDbContext = sym.TypeKind == TypeKind.Class && !sym.IsAbstract && (sym.Name.EndsWith("DbContext") || InheritsFrom(sym, "DbContext")),
                IsController = sym.TypeKind == TypeKind.Class && (InheritsFrom(sym, "ControllerBase") || InheritsFrom(sym, "Controller"))
            };

            if (sym.TypeKind == TypeKind.Enum)
            {
                sig.EnumMembers = sym.GetMembers()
                    .OfType<IFieldSymbol>()
                    .Where(f => f.HasConstantValue)
                    .Select(f => $"{f.Name} = {f.ConstantValue}")
                    .Take(50)
                    .ToList();
                return sig;
            }

            var refGlobals = new HashSet<string>(StringComparer.Ordinal);

            foreach (var c in sym.InstanceConstructors.Where(c => c.DeclaredAccessibility == Accessibility.Public).Take(6))
            {
                sig.Constructors.Add(c.ToDisplayString(SimpleFormat));
                foreach (var param in c.Parameters) CollectNestedTypeGlobals(param.Type, refGlobals);
            }

            // Include inherited base-class public properties (skipping System.Object) so DTOs like
            // `DerivedRequest : BaseRequest` never lose base properties such as `RequestHeader`.
            var seenProps = new HashSet<string>(StringComparer.Ordinal);
            var seenFields = new HashSet<string>(StringComparer.Ordinal);
            int propCap = sig.IsDbContext ? 80 : 60;
            for (INamedTypeSymbol? cur = sym; cur != null && cur.SpecialType != SpecialType.System_Object; cur = cur.BaseType)
            {
                foreach (var p in cur.GetMembers().OfType<IPropertySymbol>()
                    .Where(p => p.DeclaredAccessibility == Accessibility.Public))
                {
                    if (!seenProps.Add(p.Name)) continue;
                    string getSet = p.SetMethod != null
                        ? (p.SetMethod.IsInitOnly ? "{ get; init; }" : "{ get; set; }")
                        : "{ get; }";
                    string attrTag = FormatPropertySerializationAttrs(p);
                    sig.Properties.Add($"{attrTag}{p.Type.ToDisplayString(SimpleFormat)} {p.Name} {getSet}");
                    CollectNestedTypeGlobals(p.Type, refGlobals);
                    if (sig.Properties.Count >= propCap) break;
                }

                // Capture public `const` / `static readonly` / instance fields (e.g. `CommonConstants.AssetClassUt`)
                foreach (var f in cur.GetMembers().OfType<IFieldSymbol>()
                    .Where(f => f.DeclaredAccessibility == Accessibility.Public && !f.IsImplicitlyDeclared))
                {
                    if (!seenFields.Add(f.Name)) continue;
                    string prefix = f.IsConst ? "const " : (f.IsStatic ? (f.IsReadOnly ? "static readonly " : "static ") : "");
                    string valSuffix = f.HasConstantValue && f.ConstantValue != null
                        ? (f.ConstantValue is string sv ? $" = \"{sv}\"" : $" = {f.ConstantValue}")
                        : "";
                    sig.Fields.Add($"{prefix}{f.Type.ToDisplayString(SimpleFormat)} {f.Name}{valSuffix}");
                    CollectNestedTypeGlobals(f.Type, refGlobals);
                    if (sig.Fields.Count >= 50) break;
                }
            }

            foreach (var m in sym.GetMembers().OfType<IMethodSymbol>()
                .Where(m => m.MethodKind == MethodKind.Ordinary && m.DeclaredAccessibility == Accessibility.Public)
                .Take(35))
            {
                sig.Methods.Add(m.ToDisplayString(SimpleFormat));
            }

            refGlobals.Remove(sig.GlobalName);
            sig.ReferencedTypes = refGlobals.OrderBy(x => x, StringComparer.Ordinal).Take(80).ToList();
            return sig;
        }

        private static string FormatPropertySerializationAttrs(IPropertySymbol p)
        {
            var tags = new List<string>();
            foreach (var attr in p.GetAttributes())
            {
                string nm = attr.AttributeClass?.Name ?? string.Empty;
                if (nm is "JsonPropertyAttribute" or "JsonPropertyNameAttribute" && attr.ConstructorArguments.Length > 0 && attr.ConstructorArguments[0].Value is string jn && !string.IsNullOrWhiteSpace(jn))
                {
                    tags.Add($"[{nm.Replace("Attribute", "")}(\"{jn}\")]");
                }
                else if (nm == "JsonConverterAttribute" && attr.ConstructorArguments.Length > 0 && attr.ConstructorArguments[0].Value is ITypeSymbol convType)
                {
                    tags.Add($"[JsonConverter(typeof({convType.Name}))]");
                }
                else if (nm == "RequiredAttribute")
                {
                    tags.Add("[Required]");
                }
                if (tags.Count >= 2) break;
            }
            return tags.Count > 0 ? string.Join(" ", tags) + " " : string.Empty;
        }

        private static void AnalyzeMethodSemantics(
            MethodDeclarationSyntax mDecl,
            SemanticModel model,
            INamedTypeSymbol containingType,
            IndexedMethod target,
            Dictionary<string, IndexedSymbolSignature> symbolTable)
        {
            var calledHelpers = new HashSet<string>(StringComparer.Ordinal);
            var depMethods = new HashSet<string>(StringComparer.Ordinal);
            var refTypes = new HashSet<string>(StringComparer.Ordinal);
            var staticBlockers = new HashSet<string>(StringComparer.Ordinal);
            var branches = new List<BranchChecklistItem>();

            void AddRefType(ITypeSymbol? ts, int depth = 0)
            {
                if (ts == null || depth > 3) return;
                if (ts is IArrayTypeSymbol arr) { AddRefType(arr.ElementType, depth); return; }
                if (ts is INamedTypeSymbol nt)
                {
                    if (nt.TypeKind == TypeKind.Error || nt.IsUnboundGenericType) return;
                    if (nt.SpecialType != SpecialType.None && !nt.IsGenericType) return;
                    if (nt.IsGenericType)
                    {
                        foreach (var arg in nt.TypeArguments) AddRefType(arg, depth);
                    }
                    string gn = nt.ToDisplayString(GlobalFormat).TrimEnd('?');
                    string ns = SafeNamespace(nt.ContainingNamespace);
                    bool isSys = ns.Equals("System", StringComparison.Ordinal) || ns.StartsWith("System.", StringComparison.Ordinal);
                    if (!isSys || nt.Name.EndsWith("Exception", StringComparison.Ordinal))
                    {
                        if (!refTypes.Add(gn)) return;
                        // Index BOTH source types AND metadata-only types (NuGet / precompiled enterprise DTO DLLs!)
                        if (!symbolTable.ContainsKey(gn))
                        {
                            symbolTable[gn] = BuildSymbolSignature(nt);
                        }
                        bool isDbCtxNode = nt.TypeKind == TypeKind.Class && !nt.IsAbstract && (nt.Name.EndsWith("DbContext") || InheritsFrom(nt, "DbContext"));
                        if (!isDbCtxNode && depth < 3 && nt.TypeKind is TypeKind.Class or TypeKind.Struct)
                        {
                            for (INamedTypeSymbol? cur = nt; cur != null && cur.SpecialType != SpecialType.System_Object; cur = cur.BaseType)
                            {
                                foreach (var prop in cur.GetMembers().OfType<IPropertySymbol>()
                                    .Where(p => p.DeclaredAccessibility == Accessibility.Public).Take(80))
                                {
                                    AddRefType(prop.Type, depth + 1);
                                }
                                if (cur.IsStatic) break;
                            }
                        }
                    }
                }
            }

            // Parameters & return type
            var mSym = model.GetDeclaredSymbol(mDecl);
            if (mSym != null)
            {
                AddRefType(mSym.ReturnType);
                foreach (var p in mSym.Parameters) AddRefType(p.Type);
            }

            foreach (var node in mDecl.DescendantNodes())
            {
                int line = node.GetLocation().GetLineSpan().StartLinePosition.Line + 1;
                switch (node)
                {
                    case InvocationExpressionSyntax inv:
                        var symInfo = model.GetSymbolInfo(inv);
                        if (symInfo.Symbol is IMethodSymbol im)
                        {
                            if (SymbolEqualityComparer.Default.Equals(im.ContainingType, containingType)
                                && im.DeclaredAccessibility == Accessibility.Private)
                            {
                                calledHelpers.Add(im.Name);
                            }
                            else
                            {
                                string ctNs = SafeNamespace(im.ContainingType?.ContainingNamespace);
                                bool isSystemType = ctNs.Equals("System", StringComparison.Ordinal)
                                    || ctNs.StartsWith("System.", StringComparison.Ordinal);
                                if (im.ContainingType != null && !isSystemType)
                                {
                                    // Always collect generic type args, return types, and parameter types even for
                                    // benign static helpers like `JsonConvert.DeserializeObject<MyDto>(...)`!
                                    foreach (var ta in im.TypeArguments) AddRefType(ta);
                                    if (im.IsStatic && !im.IsExtensionMethod)
                                    {
                                        string ctFull = im.ContainingType.ToDisplayString(SymbolDisplayFormat.CSharpErrorMessageFormat);
                                        bool isBenign = BenignStaticTypes.Contains(ctFull)
                                            || ctFull.Equals("Newtonsoft.Json.JsonConvert", StringComparison.Ordinal);
                                        if (ctFull.Equals("Newtonsoft.Json.JsonConvert", StringComparison.Ordinal))
                                        {
                                            // Ensure `using Newtonsoft.Json;` is emitted in scaffolds & tracked for CS0103 prevention
                                            depMethods.Add($"{im.ContainingType.ToDisplayString(GlobalFormat)}.{im.ToDisplayString(SimpleFormat)}");
                                        }
                                        AddRefType(im.ReturnType);
                                        foreach (var p in im.Parameters) AddRefType(p.Type);
                                        if (!isBenign
                                            && !SymbolEqualityComparer.Default.Equals(im.ContainingType, containingType))
                                        {
                                            staticBlockers.Add($"Line {line}: static call `{ctFull}.{im.Name}(...)`");
                                        }
                                    }
                                    else if (!SymbolEqualityComparer.Default.Equals(im.ContainingType, containingType))
                                    {
                                        depMethods.Add($"{im.ContainingType.ToDisplayString(GlobalFormat)}.{im.ToDisplayString(SimpleFormat)}");
                                        AddRefType(im.ContainingType);
                                        AddRefType(im.ReturnType);
                                        foreach (var p in im.Parameters) AddRefType(p.Type);
                                    }
                                }
                                else if (im.ContainingType != null && isSystemType)
                                {
                                    // Capture DTO types flowing through `JsonSerializer.Deserialize<T>`, LINQ `Where`/`Select`, etc.
                                    foreach (var ta in im.TypeArguments) AddRefType(ta);
                                    if (im.IsExtensionMethod) AddRefType(im.ReturnType);
                                }
                            }
                        }
                        break;

                    case MemberAccessExpressionSyntax ma:
                        var maSym = model.GetSymbolInfo(ma).Symbol;
                        if (maSym is IPropertySymbol propSym)
                        {
                            AddRefType(propSym.ContainingType);
                            AddRefType(propSym.Type);
                        }
                        else if (maSym is IFieldSymbol fldSym && !fldSym.IsImplicitlyDeclared)
                        {
                            AddRefType(fldSym.ContainingType);
                            AddRefType(fldSym.Type);
                        }
                        break;

                    case VariableDeclarationSyntax varDecl:
                        if (!varDecl.Type.IsVar)
                        {
                            AddRefType(model.GetTypeInfo(varDecl.Type).Type);
                        }
                        break;

                    case CastExpressionSyntax castExpr:
                        AddRefType(model.GetTypeInfo(castExpr.Type).Type);
                        break;

                    case TypeOfExpressionSyntax typeofExpr:
                        AddRefType(model.GetTypeInfo(typeofExpr.Type).Type);
                        break;

                    case ImplicitObjectCreationExpressionSyntax impCreate:
                        if (model.GetTypeInfo(impCreate).Type is INamedTypeSymbol impType)
                        {
                            AddRefType(impType);
                        }
                        break;

                    case ObjectCreationExpressionSyntax objCreate:
                        if (model.GetTypeInfo(objCreate).Type is INamedTypeSymbol createdType)
                        {
                            AddRefType(createdType);
                        }
                        break;

                    case IfStatementSyntax ifStmt:
                        string cond = ifStmt.Condition.ToString();
                        branches.Add(new BranchChecklistItem { Line = line, Kind = "if", Description = $"if ({Trunc(cond, 70)})" });
                        if (cond.Contains("ModelState.IsValid", StringComparison.Ordinal))
                        {
                            branches.Add(new BranchChecklistItem { Line = line, Kind = "model_state", Description = "Test both ModelState.IsValid == true and invalid ModelState error" });
                        }
                        if (ifStmt.Else != null)
                        {
                            int elseLine = ifStmt.Else.GetLocation().GetLineSpan().StartLinePosition.Line + 1;
                            branches.Add(new BranchChecklistItem { Line = elseLine, Kind = "else", Description = $"else branch of ({Trunc(cond, 60)})" });
                        }
                        break;

                    case SwitchSectionSyntax swSec:
                        string lbl = string.Join(", ", swSec.Labels.Select(l => l.ToString().Trim()));
                        branches.Add(new BranchChecklistItem { Line = line, Kind = "switch_arm", Description = $"switch {Trunc(lbl, 60)}" });
                        break;

                    case SwitchExpressionArmSyntax swArm:
                        branches.Add(new BranchChecklistItem { Line = line, Kind = "switch_expr_arm", Description = $"switch arm `{Trunc(swArm.Pattern.ToString(), 50)}`" });
                        break;

                    case BinaryExpressionSyntax bin when bin.IsKind(SyntaxKind.CoalesceExpression):
                        branches.Add(new BranchChecklistItem { Line = line, Kind = "null_coalesce", Description = $"null-coalescing `??` at line {line}" });
                        break;

                    case CatchClauseSyntax cc:
                        string exType = cc.Declaration?.Type.ToString() ?? "Exception";
                        branches.Add(new BranchChecklistItem { Line = line, Kind = "try_catch", Description = $"catch ({exType})" });
                        if (cc.Declaration?.Type != null)
                        {
                            AddRefType(model.GetTypeInfo(cc.Declaration.Type).Type);
                        }
                        break;

                    case ReturnStatementSyntax ret:
                        if (ret.Parent is BlockSyntax || ret.Parent is IfStatementSyntax)
                        {
                            branches.Add(new BranchChecklistItem { Line = line, Kind = "early_return", Description = $"return {Trunc(ret.Expression?.ToString() ?? "", 50)}" });
                        }
                        break;

                    case ThrowStatementSyntax thr:
                        branches.Add(new BranchChecklistItem { Line = line, Kind = "throw", Description = $"throw {Trunc(thr.Expression?.ToString() ?? "", 60)}" });
                        break;
                }
            }

            target.CalledPrivateHelpers = calledHelpers.OrderBy(x => x).ToList();
            target.InvokedDependencyMethods = depMethods.OrderBy(x => x).Take(30).ToList();
            target.ReferencedTypes = refTypes.OrderBy(x => x).Take(80).ToList();
            target.StaticBlockers = staticBlockers.OrderBy(x => x).Take(10).ToList();
            target.BranchChecklist = branches.OrderBy(b => b.Line).Take(40).ToList();
        }

        private static string Trunc(string s, int max)
        {
            s = Regex.Replace(s ?? string.Empty, @"\s+", " ").Trim();
            return s.Length <= max ? s : s.Substring(0, max) + "...";
        }

        private static void MatchExistingTests(
            string testCsprojPath,
            List<MetadataReference> baseRefs,
            Dictionary<string, CSharpCompilation> prodCompilations,
            SolutionIndexOutput output,
            CSharpParseOptions parseOpts)
        {
            var testFiles = CollectProjectCsFiles(testCsprojPath, skipAutoGenerated: true);
            if (testFiles.Count == 0 || output.TargetClasses.Count == 0) return;

            var testTrees = new List<SyntaxTree>();
            var fileTextMap = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            foreach (var f in testFiles)
            {
                string src = File.ReadAllText(f);
                fileTextMap[f] = src;
                testTrees.Add(CSharpSyntaxTree.ParseText(src, parseOpts, path: f));
            }

            var testRefs = new List<MetadataReference>(baseRefs);
            foreach (var comp in prodCompilations.Values)
            {
                testRefs.Add(comp.ToMetadataReference());
            }

            var testComp = CSharpCompilation.Create(
                output.TestAssembly,
                testTrees,
                testRefs,
                new CSharpCompilationOptions(OutputKind.DynamicallyLinkedLibrary));

            foreach (var target in output.TargetClasses)
            {
                var matches = new List<ExistingTestMatch>();
                var nameRegex = new Regex($@"\b{Regex.Escape(target.Name)}\b");
                var fileRegex = new Regex($@"{Regex.Escape(target.Name)}Tests?\.cs$", RegexOptions.IgnoreCase);
                var ctorRegex = new Regex($@"new\s+(?:[\w.]+\.)?{Regex.Escape(target.Name)}\s*\(");

                foreach (var tree in testTrees)
                {
                    string fPath = tree.FilePath;
                    string src = fileTextMap[fPath];
                    if (!fileRegex.IsMatch(Path.GetFileName(fPath)) && !ctorRegex.IsMatch(src) && !nameRegex.IsMatch(src))
                    {
                        continue;
                    }

                    var model = testComp.GetSemanticModel(tree);
                    var root = tree.GetCompilationUnitRoot();

                    foreach (var cls in root.DescendantNodes().OfType<ClassDeclarationSyntax>())
                    {
                        var testMethods = cls.Members.OfType<MethodDeclarationSyntax>()
                            .Where(HasXunitTestAttribute)
                            .Select(m => m.Identifier.Text)
                            .ToList();
                        if (testMethods.Count == 0) continue;

                        bool roslynVerified = false;
                        foreach (var id in cls.DescendantNodes().OfType<IdentifierNameSyntax>())
                        {
                            if (id.Identifier.Text != target.Name) continue;
                            var si = model.GetSymbolInfo(id).Symbol;
                            if (si is INamedTypeSymbol nts
                                && nts.ToDisplayString(GlobalFormat).Equals(target.GlobalName, StringComparison.Ordinal))
                            {
                                roslynVerified = true;
                                break;
                            }
                            if (si is IMethodSymbol ms && ms.MethodKind == MethodKind.Constructor
                                && ms.ContainingType.ToDisplayString(GlobalFormat).Equals(target.GlobalName, StringComparison.Ordinal))
                            {
                                roslynVerified = true;
                                break;
                            }
                        }

                        if (!roslynVerified && !fileRegex.IsMatch(Path.GetFileName(fPath)) && !ctorRegex.IsMatch(cls.ToString()))
                        {
                            continue;
                        }

                        var clsSym = model.GetDeclaredSymbol(cls);
                        string fqn = clsSym?.ToDisplayString(SymbolDisplayFormat.CSharpErrorMessageFormat) ?? cls.Identifier.Text;

                        matches.Add(new ExistingTestMatch
                        {
                            TestClassFqn = fqn,
                            FilePath = fPath,
                            TestMethods = testMethods,
                            VerifiedByRoslyn = roslynVerified
                        });
                    }
                }

                target.ExistingTestMatches = matches;
                output.ExistingTestMap[target.FullName] = matches;
            }
        }

        public static ParseMethodsOutput ParseTestMethods(string sourceCode)
        {
            var result = new ParseMethodsOutput();
            string trimmed = sourceCode.Trim();
            if (string.IsNullOrEmpty(trimmed))
            {
                return result;
            }

            // Detect wrapper namespace/class (lifting stray `using` directives outside the wrapper class)
            var rawTree = CSharpSyntaxTree.ParseText(trimmed, PreviewParseOpts);
            var rawRoot = rawTree.GetCompilationUnitRoot();
            bool hasTypeDecl = rawRoot.Members.Any(m => m is NamespaceDeclarationSyntax or FileScopedNamespaceDeclarationSyntax or TypeDeclarationSyntax);
            result.IsWrappedInType = hasTypeDecl;

            SyntaxTree tree;
            int lineOffset = 0;
            if (hasTypeDecl)
            {
                tree = rawTree;
            }
            else if (rawRoot.Usings.Count > 0)
            {
                var usingsBlock = string.Join("\n", rawRoot.Usings.Select(u => u.ToString().Trim()));
                var bodyWithoutUsings = string.Join("\n", rawRoot.Members.Select(m => m.ToFullString()));
                string wrappedWithUsings = usingsBlock + "\npublic class __TempTestHolder {\n" + bodyWithoutUsings + "\n}";
                tree = CSharpSyntaxTree.ParseText(wrappedWithUsings, PreviewParseOpts);
                lineOffset = rawRoot.Usings.Count + 1;
            }
            else
            {
                string wrapped = "public class __TempTestHolder {\n" + trimmed + "\n}";
                tree = CSharpSyntaxTree.ParseText(wrapped, PreviewParseOpts);
                lineOffset = 1;
            }

            foreach (var diag in tree.GetDiagnostics().Where(d => d.Severity == DiagnosticSeverity.Error))
            {
                var ls = diag.Location.GetLineSpan();
                int ln = Math.Max(1, ls.StartLinePosition.Line + 1 - lineOffset);
                result.SyntaxErrors.Add($"Line {ln}: {diag.Id} {diag.GetMessage()}");
            }

            foreach (var m in tree.GetCompilationUnitRoot().DescendantNodes().OfType<MethodDeclarationSyntax>())
            {
                bool hasAttr = HasXunitTestAttribute(m);
                string text = m.ToFullString().Trim();
                var span = m.GetLocation().GetLineSpan();
                bool usesFluent = text.Contains(".Should(", StringComparison.Ordinal)
                    || text.Contains("FluentAssertions", StringComparison.Ordinal);
                bool usesDbMock = Regex.IsMatch(text, @"Mock<\s*[\w.:]*DbContext\s*>")
                    || Regex.IsMatch(text, @"\.Setup\([^)]*DbSet");

                result.Methods.Add(new ParsedTestMethod
                {
                    Name = m.Identifier.Text,
                    FullText = text,
                    StartLine = Math.Max(1, span.StartLinePosition.Line + 1 - lineOffset),
                    EndLine = Math.Max(1, span.EndLinePosition.Line + 1 - lineOffset),
                    HasTestAttr = hasAttr,
                    UsesFluentAssertions = usesFluent,
                    UsesDbContextMock = usesDbMock
                });
            }

            return result;
        }

        private static bool HasXunitTestAttribute(MethodDeclarationSyntax m)
        {
            foreach (var attr in m.AttributeLists.SelectMany(a => a.Attributes))
            {
                string raw = attr.Name.ToString().Trim();
                if (raw.StartsWith("global::", StringComparison.Ordinal)) raw = raw.Substring(8);
                string shortName = raw.Contains('.') ? raw.Substring(raw.LastIndexOf('.') + 1) : raw;
                if (shortName is "Fact" or "FactAttribute" or "Theory" or "TheoryAttribute")
                {
                    return true;
                }
            }
            return false;
        }

        public static int RemoveMethodsFromFile(string filePath, HashSet<string> methodNames)
        {
            if (methodNames.Count == 0 || !File.Exists(filePath)) return 0;
            string src = File.ReadAllText(filePath);
            var tree = CSharpSyntaxTree.ParseText(src, PreviewParseOpts);
            var root = tree.GetCompilationUnitRoot();

            var toRemove = root.DescendantNodes()
                .OfType<MethodDeclarationSyntax>()
                .Where(m => methodNames.Contains(m.Identifier.Text))
                .ToList();

            if (toRemove.Count == 0) return 0;

            var newRoot = root.RemoveNodes(toRemove, SyntaxRemoveOptions.KeepExteriorTrivia);
            if (newRoot != null)
            {
                RoslynScaffolder.WriteAllTextAtomic(filePath, newRoot.ToFullString());
            }
            return toRemove.Count;
        }
    }
}
