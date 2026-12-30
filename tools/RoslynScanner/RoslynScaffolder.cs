using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text.Json;
using System.Text.Json.Serialization;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;
using Microsoft.CodeAnalysis.CSharp.Syntax;

namespace RoslynScanner
{
    public class ScaffoldSpec
    {
        [JsonPropertyName("output_path")]
        public string OutputPath { get; set; } = string.Empty;

        [JsonPropertyName("test_namespace")]
        public string TestNamespace { get; set; } = string.Empty;

        [JsonPropertyName("test_class_name")]
        public string TestClassName { get; set; } = string.Empty;

        [JsonPropertyName("target_class")]
        public IndexedTargetClass TargetClass { get; set; } = new();

        [JsonPropertyName("extra_usings")]
        public List<string> ExtraUsings { get; set; } = new();

        [JsonPropertyName("overwrite")]
        public bool Overwrite { get; set; }
    }

    public class ScaffoldResult
    {
        [JsonPropertyName("output_path")]
        public string OutputPath { get; set; } = string.Empty;

        [JsonPropertyName("test_class_name")]
        public string TestClassName { get; set; } = string.Empty;

        [JsonPropertyName("test_class_fqn")]
        public string TestClassFqn { get; set; } = string.Empty;

        [JsonPropertyName("active_usings")]
        public List<string> ActiveUsings { get; set; } = new();

        [JsonPropertyName("field_lines")]
        public List<string> FieldLines { get; set; } = new();

        [JsonPropertyName("override_params")]
        public List<string> OverrideParams { get; set; } = new();

        [JsonPropertyName("guard_tests_added")]
        public int GuardTestsAdded { get; set; }

        [JsonPropertyName("syntax_errors")]
        public List<string> SyntaxErrors { get; set; } = new();
    }

    public class InjectMethodsSpec
    {
        [JsonPropertyName("test_file")]
        public string TestFile { get; set; } = string.Empty;

        [JsonPropertyName("methods")]
        public List<string> Methods { get; set; } = new();

        [JsonPropertyName("extra_usings")]
        public List<string> ExtraUsings { get; set; } = new();
    }

    public class InjectMethodsResult
    {
        [JsonPropertyName("inserted_names")]
        public List<string> InsertedNames { get; set; } = new();

        [JsonPropertyName("added_usings")]
        public List<string> AddedUsings { get; set; } = new();

        [JsonPropertyName("syntax_errors")]
        public List<string> SyntaxErrors { get; set; } = new();
    }

    public static class RoslynScaffolder
    {
        public const string AgentAnchor = "// === AGENT_METHODS_ANCHOR ===";
        private static readonly CSharpParseOptions ParseOpts = CSharpParseOptions.Default.WithLanguageVersion(LanguageVersion.Preview);

        internal static bool HasAnyClassDeclaration(string path)
        {
            if (!File.Exists(path)) return false;
            try
            {
                string content = File.ReadAllText(path);
                if (string.IsNullOrWhiteSpace(content)) return false;
                var root = CSharpSyntaxTree.ParseText(content, ParseOpts).GetCompilationUnitRoot();
                return root.DescendantNodes().OfType<ClassDeclarationSyntax>().Any();
            }
            catch
            {
                return false;
            }
        }

        internal static void WriteAllTextAtomic(string path, string content)
        {
            string fullPath = Path.GetFullPath(path);
            string? dir = Path.GetDirectoryName(fullPath);
            if (!string.IsNullOrEmpty(dir) && !Directory.Exists(dir)) Directory.CreateDirectory(dir);
            string tmpPath = Path.Combine(dir ?? ".", $".{Path.GetFileName(fullPath)}.{Guid.NewGuid():N}.tmp");
            int[] delaysMs = { 0, 100, 250, 500 };
            try
            {
                File.WriteAllText(tmpPath, content);
                for (int i = 0; i < delaysMs.Length; i++)
                {
                    try
                    {
                        if (File.Exists(fullPath))
                        {
                            var attrs = File.GetAttributes(fullPath);
                            if ((attrs & FileAttributes.ReadOnly) != 0)
                            {
                                File.SetAttributes(fullPath, attrs & ~FileAttributes.ReadOnly);
                            }
                        }
                        File.Move(tmpPath, fullPath, overwrite: true);
                        return;
                    }
                    catch (Exception ex) when ((ex is IOException or UnauthorizedAccessException) && i < delaysMs.Length - 1)
                    {
                        System.Threading.Thread.Sleep(delaysMs[i + 1]);
                    }
                }
            }
            finally
            {
                if (File.Exists(tmpPath))
                {
                    try { File.Delete(tmpPath); } catch { }
                }
            }
        }

        private static string CamelCase(string name)
        {
            if (string.IsNullOrEmpty(name)) return "arg";
            string clean = new string(name.Where(c => char.IsLetterOrDigit(c) || c == '_').ToArray());
            if (string.IsNullOrEmpty(clean)) return "arg";
            return char.ToLowerInvariant(clean[0]) + clean.Substring(1);
        }

        private static string PascalCase(string name)
        {
            if (string.IsNullOrEmpty(name)) return "Arg";
            string clean = new string(name.Where(c => char.IsLetterOrDigit(c) || c == '_').ToArray());
            if (string.IsNullOrEmpty(clean)) return "Arg";
            return char.ToUpperInvariant(clean[0]) + clean.Substring(1);
        }

        private record WiringSpec(
            List<string> FieldDecls,
            List<string> CtorInits,
            string? OverrideParam,
            string SutArg,
            string? DisposeStmt);

        private static bool IsValidUsingNamespace(string? ns)
        {
            if (string.IsNullOrWhiteSpace(ns)) return false;
            string t = ns.Trim();
            if (t.Equals("<global namespace>", StringComparison.OrdinalIgnoreCase)) return false;
            if (t.Contains('<') || t.Contains('>') || t.Any(char.IsWhiteSpace)) return false;
            return true;
        }

        private static string SafeIdent(string name)
        {
            string clean = new string((name ?? "arg").Where(c => char.IsLetterOrDigit(c) || c == '_').ToArray());
            if (string.IsNullOrEmpty(clean) || char.IsDigit(clean[0])) clean = "arg" + clean;
            return SyntaxFacts.GetKeywordKind(clean) != SyntaxKind.None ? "@" + clean : clean;
        }

        private static string RawIdent(string name)
        {
            string clean = new string((name ?? "arg").Where(c => char.IsLetterOrDigit(c) || c == '_').ToArray());
            return string.IsNullOrEmpty(clean) ? "arg" : clean;
        }

        private static string AsNullableType(string type)
        {
            return type.EndsWith("?", StringComparison.Ordinal) ? type : type + "?";
        }

        private static string NonNullType(string type)
        {
            return (type ?? string.Empty).TrimEnd('?');
        }

        private static WiringSpec BuildWiring(IndexedCtorParam p)
        {
            string rawName = RawIdent(p.Name);
            string pName = SafeIdent(p.Name);
            string fieldBase = "_" + CamelCase(p.Name);
            string pType = p.TypeGlobal;
            string nonNullType = NonNullType(pType);
            string inner = NonNullType(string.IsNullOrWhiteSpace(p.InnerTypeGlobal) ? "object" : p.InnerTypeGlobal);
            string innerInit = !string.IsNullOrWhiteSpace(p.DefaultExpr) ? p.DefaultExpr : "new()";

            return p.DiKind switch
            {
                "db_context" => new WiringSpec(
                    FieldDecls: new List<string> { $"private readonly {nonNullType} {fieldBase};" },
                    CtorInits: new List<string>
                    {
                        $"var {rawName}Options = new DbContextOptionsBuilder<{nonNullType}>().UseInMemoryDatabase(Guid.NewGuid().ToString()).Options;",
                        $"{fieldBase} = new {nonNullType}({rawName}Options);"
                    },
                    OverrideParam: $"{AsNullableType(pType)} {pName} = null",
                    SutArg: $"{pName} ?? {fieldBase}",
                    DisposeStmt: $"{fieldBase}.Dispose();"
                ),
                "configuration" => new WiringSpec(
                    FieldDecls: new List<string> { "private readonly Dictionary<string, string?> _configData = new();" },
                    CtorInits: new List<string>(),
                    OverrideParam: $"{AsNullableType(pType)} {pName} = null",
                    SutArg: $"{pName} ?? new ConfigurationBuilder().AddInMemoryCollection(_configData).Build()",
                    DisposeStmt: null
                ),
                "options_snapshot" => new WiringSpec(
                    FieldDecls: new List<string>
                    {
                        $"private readonly {inner} {fieldBase}Value = {innerInit};",
                        $"private readonly Mock<{nonNullType}> {fieldBase}Mock = new();"
                    },
                    CtorInits: new List<string>
                    {
                        $"{fieldBase}Mock.Setup(x => x.Value).Returns(() => {fieldBase}Value);"
                    },
                    OverrideParam: $"{AsNullableType(pType)} {pName} = null",
                    SutArg: $"{pName} ?? {fieldBase}Mock.Object",
                    DisposeStmt: null
                ),
                "options_monitor" => new WiringSpec(
                    FieldDecls: new List<string>
                    {
                        $"private readonly {inner} {fieldBase}Value = {innerInit};",
                        $"private readonly Mock<{nonNullType}> {fieldBase}Mock = new();"
                    },
                    CtorInits: new List<string>
                    {
                        $"{fieldBase}Mock.Setup(x => x.CurrentValue).Returns(() => {fieldBase}Value);"
                    },
                    OverrideParam: $"{AsNullableType(pType)} {pName} = null",
                    SutArg: $"{pName} ?? {fieldBase}Mock.Object",
                    DisposeStmt: null
                ),
                "options" => new WiringSpec(
                    FieldDecls: new List<string> { $"private readonly {inner} {fieldBase}Value = {innerInit};" },
                    CtorInits: new List<string>(),
                    OverrideParam: $"{AsNullableType(pType)} {pName} = null",
                    SutArg: $"{pName} ?? global::Microsoft.Extensions.Options.Options.Create({fieldBase}Value)",
                    DisposeStmt: null
                ),
                "logger" => new WiringSpec(
                    FieldDecls: new List<string> { $"private readonly Mock<{nonNullType}> {fieldBase}Mock = new();" },
                    CtorInits: new List<string>(),
                    OverrideParam: $"{AsNullableType(pType)} {pName} = null",
                    SutArg: $"{pName} ?? {fieldBase}Mock.Object",
                    DisposeStmt: null
                ),
                "http_client_factory" => new WiringSpec(
                    FieldDecls: new List<string>
                    {
                        "private readonly Mock<global::System.Net.Http.HttpMessageHandler> _httpMessageHandlerMock = new();",
                        "private readonly global::System.Net.Http.HttpClient _httpClient;",
                        $"private readonly Mock<{nonNullType}> {fieldBase}Mock = new();"
                    },
                    CtorInits: new List<string>
                    {
                        "_httpClient = new global::System.Net.Http.HttpClient(_httpMessageHandlerMock.Object) { BaseAddress = new Uri(\"https://localhost/\") };",
                        $"{fieldBase}Mock.Setup(x => x.CreateClient(It.IsAny<string>())).Returns(_httpClient);"
                    },
                    OverrideParam: $"{AsNullableType(pType)} {pName} = null",
                    SutArg: $"{pName} ?? {fieldBase}Mock.Object",
                    DisposeStmt: "_httpClient.Dispose();"
                ),
                "http_client" => new WiringSpec(
                    FieldDecls: new List<string>
                    {
                        "private readonly Mock<global::System.Net.Http.HttpMessageHandler> _httpMessageHandlerMock = new();",
                        "private readonly global::System.Net.Http.HttpClient _httpClient;"
                    },
                    CtorInits: new List<string>
                    {
                        "_httpClient = new global::System.Net.Http.HttpClient(_httpMessageHandlerMock.Object) { BaseAddress = new Uri(\"https://localhost/\") };"
                    },
                    OverrideParam: $"{AsNullableType(pType)} {pName} = null",
                    SutArg: $"{pName} ?? _httpClient",
                    DisposeStmt: "_httpClient.Dispose();"
                ),
                "interface" or "virtual_abstract" => new WiringSpec(
                    FieldDecls: new List<string> { $"private readonly Mock<{nonNullType}> {fieldBase}Mock = new();" },
                    CtorInits: new List<string>(),
                    OverrideParam: $"{AsNullableType(pType)} {pName} = null",
                    SutArg: $"{pName} ?? {fieldBase}Mock.Object",
                    DisposeStmt: null
                ),
                "cancellation_token" => new WiringSpec(
                    FieldDecls: new List<string>(),
                    CtorInits: new List<string>(),
                    OverrideParam: $"CancellationToken? {pName} = null",
                    SutArg: $"{pName} ?? CancellationToken.None",
                    DisposeStmt: null
                ),
                "string" => new WiringSpec(
                    FieldDecls: new List<string>(),
                    CtorInits: new List<string>(),
                    OverrideParam: $"string? {pName} = null",
                    SutArg: $"{pName} ?? {p.DefaultExpr ?? "\"test-value\""}",
                    DisposeStmt: null
                ),
                "concrete" when !string.IsNullOrWhiteSpace(p.DefaultExpr) && p.DefaultExpr.StartsWith("new ", StringComparison.Ordinal) => new WiringSpec(
                    FieldDecls: new List<string>(),
                    CtorInits: new List<string>(),
                    OverrideParam: $"{AsNullableType(pType)} {pName} = null",
                    SutArg: $"{pName} ?? {p.DefaultExpr}",
                    DisposeStmt: null
                ),
                _ => new WiringSpec(
                    FieldDecls: new List<string>(),
                    CtorInits: new List<string>(),
                    OverrideParam: null,
                    SutArg: p.DefaultExpr ?? $"default({pType})!",
                    DisposeStmt: null
                )
            };
        }

        private static MemberDeclarationSyntax ParseMember(string snippet)
        {
            string wrapped = "public class __H {\n" + snippet + "\n}";
            var tree = CSharpSyntaxTree.ParseText(wrapped, ParseOpts);
            var cls = tree.GetCompilationUnitRoot().DescendantNodes().OfType<ClassDeclarationSyntax>().First();
            return cls.Members.First();
        }

        public static ScaffoldResult GenerateScaffold(ScaffoldSpec spec)
        {
            var tc = spec.TargetClass;
            string testClassName = spec.TestClassName;
            string testNs = spec.TestNamespace;
            string targetGlobal = tc.GlobalName;
            bool isStatic = tc.IsStatic;
            bool isController = tc.IsController;

            var ctorParams = tc.SelectedConstructor?.Parameters ?? new List<IndexedCtorParam>();
            var nullGuards = new HashSet<string>(tc.SelectedConstructor?.NullGuardParams ?? new List<string>(), StringComparer.Ordinal);
            var wirings = ctorParams.Select(BuildWiring).ToList();

            var seenFields = new HashSet<string>(StringComparer.Ordinal);
            var fieldDecls = new List<string>();
            var ctorInits = new List<string>();
            var disposes = new List<string>();
            var overrideParams = new List<string>();
            var sutArgs = new List<string>();

            foreach (var w in wirings)
            {
                foreach (var fd in w.FieldDecls)
                {
                    if (seenFields.Add(fd)) fieldDecls.Add(fd);
                }
                foreach (var ci in w.CtorInits)
                {
                    if (!ctorInits.Contains(ci)) ctorInits.Add(ci);
                }
                if (w.DisposeStmt != null && !disposes.Contains(w.DisposeStmt))
                {
                    disposes.Add(w.DisposeStmt);
                }
                if (w.OverrideParam != null) overrideParams.Add(w.OverrideParam);
                sutArgs.Add(w.SutArg);
            }

            // Build complete deduplicated `using` directives from Roslyn metadata + .csproj global usings.
            // Only emit optional package namespaces (`Microsoft.EntityFrameworkCore`, `Microsoft.Extensions.Configuration`)
            // when actually needed by constructor DI or explicitly requested, preventing CS0234 on pure .NET 10 repos.
            var usingSet = new HashSet<string>(StringComparer.Ordinal)
            {
                "System",
                "System.Collections.Generic",
                "System.Linq",
                "System.Threading",
                "System.Threading.Tasks",
                "Moq",
                "Xunit",
            };
            if (ctorParams.Any(p => p.DiKind == "db_context"))
            {
                usingSet.Add("Microsoft.EntityFrameworkCore");
            }
            if (ctorParams.Any(p => p.DiKind == "configuration"))
            {
                usingSet.Add("Microsoft.Extensions.Configuration");
            }
            if (isController)
            {
                usingSet.Add("Microsoft.AspNetCore.Mvc");
            }
            if (IsValidUsingNamespace(tc.Namespace)) usingSet.Add(tc.Namespace.Trim());
            foreach (var u in tc.RequiredUsings ?? new List<string>())
            {
                if (IsValidUsingNamespace(u)) usingSet.Add(u.Trim());
            }
            foreach (var u in spec.ExtraUsings ?? new List<string>())
            {
                if (IsValidUsingNamespace(u)) usingSet.Add(u.Trim());
            }
            var sortedUsings = usingSet.OrderBy(u => u, StringComparer.Ordinal).ToList();

            // Build class members via Roslyn SyntaxFactory
            var members = new List<MemberDeclarationSyntax>();
            int guardCount = 0;

            if (!isStatic)
            {
                members.Add(ParseMember($"private readonly {targetGlobal} _sut;"));
                foreach (var fd in fieldDecls)
                {
                    members.Add(ParseMember(fd));
                }

                string ctorBody = string.Join("\n", ctorInits.Append("_sut = CreateSut();"));
                members.Add(ParseMember($"public {testClassName}()\n{{\n{ctorBody}\n}}"));

                string createBody = $"var sut = new {targetGlobal}({string.Join(", ", sutArgs)});\n";
                if (isController)
                {
                    createBody +=
                        "sut.ControllerContext = new global::Microsoft.AspNetCore.Mvc.ControllerContext\n" +
                        "{\n    HttpContext = new global::Microsoft.AspNetCore.Http.DefaultHttpContext()\n};\n";
                }
                createBody += "return sut;";
                members.Add(ParseMember(
                    $"private {targetGlobal} CreateSut({string.Join(", ", overrideParams)})\n{{\n{createBody}\n}}"
                ));

                if (isController && tc.UsesUserPrincipal)
                {
                    members.Add(ParseMember(
                        "private void SetAuthenticatedUser(global::System.Security.Claims.ClaimsPrincipal? principal = null)\n" +
                        "{\n" +
                        "    _sut.ControllerContext.HttpContext.User = principal\n" +
                        "        ?? new global::System.Security.Claims.ClaimsPrincipal(\n" +
                        "            new global::System.Security.Claims.ClaimsIdentity(\n" +
                        "                new[] { new global::System.Security.Claims.Claim(global::System.Security.Claims.ClaimTypes.Name, \"test-user\") },\n" +
                        "                \"TestAuth\"));\n" +
                        "}"
                    ));
                }

                if (disposes.Count > 0)
                {
                    members.Add(ParseMember($"public void Dispose()\n{{\n{string.Join("\n", disposes)}\n}}"));
                }

                // Deterministic constructor null-guard [Fact] tests
                for (int i = 0; i < ctorParams.Count; i++)
                {
                    var p = ctorParams[i];
                    if (!nullGuards.Contains(p.Name)) continue;
                    if (p.DiKind is "primitive" or "cancellation_token") continue;

                    var args = new List<string>();
                    for (int j = 0; j < wirings.Count; j++)
                    {
                        if (j == i)
                        {
                            args.Add("null!");
                        }
                        else
                        {
                            string sa = wirings[j].SutArg;
                            int sep = sa.IndexOf(" ?? ", StringComparison.Ordinal);
                            args.Add(sep >= 0 ? sa.Substring(sep + 4) : sa);
                        }
                    }

                    string testName = $"Constructor_When{PascalCase(p.Name)}IsNull_ThrowsArgumentNullException";
                    members.Add(ParseMember(
                        $"[Fact]\n" +
                        $"public void {testName}()\n" +
                        $"{{\n" +
                        $"    var ex = Assert.Throws<ArgumentNullException>(() => new {targetGlobal}({string.Join(", ", args)}));\n" +
                        $"    Assert.Equal(\"{p.Name}\", ex.ParamName);\n" +
                        $"}}"
                    ));
                    guardCount++;
                }
            }

            // Build class declaration with exact AGENT_METHODS_ANCHOR comment right before closing brace
            var clsDecl = SyntaxFactory.ClassDeclaration(testClassName)
                .AddModifiers(
                    SyntaxFactory.Token(SyntaxKind.PublicKeyword),
                    SyntaxFactory.Token(SyntaxKind.SealedKeyword))
                .WithMembers(SyntaxFactory.List(members));

            if (disposes.Count > 0)
            {
                clsDecl = clsDecl.WithBaseList(
                    SyntaxFactory.BaseList(
                        SyntaxFactory.SingletonSeparatedList<BaseTypeSyntax>(
                            SyntaxFactory.SimpleBaseType(SyntaxFactory.IdentifierName("IDisposable")))));
            }

            // Attach anchor comment on closing brace leading trivia
            var closeBraceWithAnchor = SyntaxFactory.Token(
                SyntaxFactory.TriviaList(
                    SyntaxFactory.CarriageReturnLineFeed,
                    SyntaxFactory.Comment(AgentAnchor),
                    SyntaxFactory.CarriageReturnLineFeed),
                SyntaxKind.CloseBraceToken,
                SyntaxFactory.TriviaList());
            clsDecl = clsDecl.WithCloseBraceToken(closeBraceWithAnchor);

            var nsDecl = SyntaxFactory.FileScopedNamespaceDeclaration(SyntaxFactory.ParseName(testNs))
                .WithMembers(SyntaxFactory.SingletonList<MemberDeclarationSyntax>(clsDecl));

            var usingDirectives = sortedUsings
                .Select(u => SyntaxFactory.UsingDirective(SyntaxFactory.ParseName(u)))
                .ToList();

            var cu = SyntaxFactory.CompilationUnit()
                .WithUsings(SyntaxFactory.List(usingDirectives))
                .WithMembers(SyntaxFactory.SingletonList<MemberDeclarationSyntax>(nsDecl))
                .NormalizeWhitespace(eol: "\n");

            string header =
                "// <auto-generated>\n" +
                "// Generated deterministically by Roslyn SyntaxFactory (C# TestGen Pipeline).\n" +
                "// Pure xUnit Assert.* + Moq + EF Core InMemory only (NO FluentAssertions).\n" +
                "// </auto-generated>\n" +
                "#nullable enable\n\n";

            string fullCode = header + cu.ToFullString() + "\n";
            var verifyTree = CSharpSyntaxTree.ParseText(fullCode, ParseOpts);
            var syntaxErrors = verifyTree.GetDiagnostics()
                .Where(d => d.Severity == DiagnosticSeverity.Error)
                .Select(d =>
                {
                    var line = d.Location.GetLineSpan().StartLinePosition;
                    return $"Line {line.Line + 1}, column {line.Character + 1}: {d.Id}: {d.GetMessage()}";
                })
                .ToList();

            string outPath = Path.GetFullPath(spec.OutputPath);
            if (syntaxErrors.Count == 0 && (spec.Overwrite || !HasAnyClassDeclaration(outPath)))
            {
                WriteAllTextAtomic(outPath, fullCode);
            }

            return new ScaffoldResult
            {
                OutputPath = outPath,
                TestClassName = testClassName,
                TestClassFqn = $"{testNs}.{testClassName}",
                ActiveUsings = sortedUsings,
                FieldLines = fieldDecls,
                OverrideParams = overrideParams,
                GuardTestsAdded = guardCount,
                SyntaxErrors = syntaxErrors,
            };
        }

        public static InjectMethodsResult InjectMethods(InjectMethodsSpec spec)
        {
            string filePath = Path.GetFullPath(spec.TestFile);
            string src = File.ReadAllText(filePath);
            var tree = CSharpSyntaxTree.ParseText(src, ParseOpts);
            var root = tree.GetCompilationUnitRoot();

            var existingNames = root.DescendantNodes()
                .OfType<MethodDeclarationSyntax>()
                .Select(m => m.Identifier.Text)
                .ToHashSet(StringComparer.Ordinal);

            var existingUsings = root.Usings
                .Select(u => u.Name?.ToString() ?? string.Empty)
                .Where(u => !string.IsNullOrEmpty(u))
                .ToHashSet(StringComparer.Ordinal);

            var addedUsings = new List<string>();
            var newUsingNodes = root.Usings.ToList();
            foreach (var u in (spec.ExtraUsings ?? new List<string>()).Distinct(StringComparer.Ordinal))
            {
                string clean = u.Trim();
                if (!IsValidUsingNamespace(clean) || existingUsings.Contains(clean)) continue;
                existingUsings.Add(clean);
                addedUsings.Add(clean);
                newUsingNodes.Add(SyntaxFactory.UsingDirective(SyntaxFactory.ParseName(clean)));
            }

            var targetClass = root.DescendantNodes().OfType<ClassDeclarationSyntax>().FirstOrDefault();
            if (targetClass == null)
            {
                return new InjectMethodsResult
                {
                    SyntaxErrors = new List<string> { $"No class declaration found in {filePath}" },
                };
            }

            var newMembers = targetClass.Members.ToList();
            var insertedNames = new List<string>();

            foreach (var snippet in spec.Methods ?? new List<string>())
            {
                if (string.IsNullOrWhiteSpace(snippet)) continue;
                string wrapped = "public class __H {\n" + snippet.Trim() + "\n}";
                var mTree = CSharpSyntaxTree.ParseText(wrapped, ParseOpts);
                var parsedMethods = mTree.GetCompilationUnitRoot()
                    .DescendantNodes()
                    .OfType<MethodDeclarationSyntax>()
                    .ToList();

                foreach (var pm in parsedMethods)
                {
                    string origName = pm.Identifier.Text;
                    string uniqueName = origName;
                    int suffix = 2;
                    while (existingNames.Contains(uniqueName))
                    {
                        uniqueName = $"{origName}_{suffix++}";
                    }
                    existingNames.Add(uniqueName);
                    insertedNames.Add(uniqueName);

                    var updated = uniqueName != origName
                        ? pm.WithIdentifier(SyntaxFactory.Identifier(uniqueName))
                        : pm;
                    newMembers.Add(updated);
                }
            }

            var closeBraceWithAnchor = SyntaxFactory.Token(
                SyntaxFactory.TriviaList(
                    SyntaxFactory.CarriageReturnLineFeed,
                    SyntaxFactory.Comment(AgentAnchor),
                    SyntaxFactory.CarriageReturnLineFeed),
                SyntaxKind.CloseBraceToken,
                SyntaxFactory.TriviaList());

            var updatedClass = targetClass
                .WithMembers(SyntaxFactory.List(newMembers))
                .WithCloseBraceToken(closeBraceWithAnchor);

            var sortedUsings = newUsingNodes
                .Select(u => u.WithoutTrivia())
                .OrderBy(u => u.Name?.ToString() ?? string.Empty, StringComparer.Ordinal)
                .ToList();

            var updatedRoot = root
                .ReplaceNode(targetClass, updatedClass)
                .WithUsings(SyntaxFactory.List(sortedUsings))
                .NormalizeWhitespace(eol: "\n");

            // Preserve clean single auto-generated header comments & #nullable enable
            string header =
                "// <auto-generated>\n" +
                "// Generated deterministically by Roslyn SyntaxFactory (C# TestGen Pipeline).\n" +
                "// Pure xUnit Assert.* + Moq + EF Core InMemory only (NO FluentAssertions).\n" +
                "// </auto-generated>\n" +
                "#nullable enable\n\n";

            string finalText = header + updatedRoot.ToFullString() + "\n";
            var finalLines = finalText.Split('\n');
            var verifyTree = CSharpSyntaxTree.ParseText(finalText, ParseOpts);
            var syntaxErrors = verifyTree.GetDiagnostics()
                .Where(d => d.Severity == DiagnosticSeverity.Error)
                .Select(d =>
                {
                    int ln = d.Location.GetLineSpan().StartLinePosition.Line;
                    string codeLine = ln >= 0 && ln < finalLines.Length ? finalLines[ln].Trim() : string.Empty;
                    if (codeLine.Length > 100) codeLine = codeLine.Substring(0, 100) + "...";
                    return string.IsNullOrEmpty(codeLine)
                        ? $"Line {ln + 1}: {d.Id}: {d.GetMessage()}"
                        : $"Line {ln + 1} (`{codeLine}`): {d.Id}: {d.GetMessage()}";
                })
                .ToList();

            if (syntaxErrors.Count == 0)
            {
                WriteAllTextAtomic(filePath, finalText);
            }

            return new InjectMethodsResult
            {
                InsertedNames = insertedNames,
                AddedUsings = addedUsings,
                SyntaxErrors = syntaxErrors,
            };
        }

        public static List<string> ListMethodNames(string filePath)
        {
            if (!File.Exists(filePath)) return new List<string>();
            var tree = CSharpSyntaxTree.ParseText(File.ReadAllText(filePath), ParseOpts);
            return tree.GetCompilationUnitRoot()
                .DescendantNodes()
                .OfType<MethodDeclarationSyntax>()
                .Select(m => m.Identifier.Text)
                .ToList();
        }
    }
}
