using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text.RegularExpressions;
using System.Xml.Linq;

namespace RoslynScanner
{
    public class ProjectBuildMetadata
    {
        public string CsprojPath { get; set; } = string.Empty;
        public string ProjectName { get; set; } = string.Empty;
        public string AssemblyName { get; set; } = string.Empty;
        public string RootNamespace { get; set; } = string.Empty;
        public string TargetFramework { get; set; } = "net10.0";
        public bool ImplicitUsingsEnabled { get; set; }
        public bool NullableEnabled { get; set; }
        public string LangVersion { get; set; } = string.Empty;
        public List<string> DefineConstants { get; set; } = new();
        public List<string> GlobalUsings { get; set; } = new();
        public List<string> RemovedUsings { get; set; } = new();
        public List<string> ProjectReferences { get; set; } = new();
        public List<string> FrameworkReferences { get; set; } = new();
        public Dictionary<string, string> Packages { get; set; } = new(StringComparer.OrdinalIgnoreCase);
        public List<string> InternalsVisibleTo { get; set; } = new();
    }

    public static class RoslynProjectMetadata
    {
        private static readonly Regex PropRefRegex = new(@"\$\(([^)]+)\)", RegexOptions.Compiled);

        public static ProjectBuildMetadata Load(string csprojPath)
        {
            string fullPath = Path.GetFullPath(csprojPath);
            string projName = Path.GetFileNameWithoutExtension(fullPath);

            var props = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase)
            {
                ["MSBuildProjectName"] = projName,
                ["MSBuildProjectDirectory"] = Path.GetDirectoryName(fullPath) ?? ".",
                ["AssemblyName"] = projName,
                ["RootNamespace"] = projName,
            };

            var meta = new ProjectBuildMetadata
            {
                CsprojPath = fullPath,
                ProjectName = projName,
                AssemblyName = projName,
                RootNamespace = projName,
            };

            // Load ancestor Directory.Build.props (farthest -> nearest so nearest overrides)
            var propFiles = CollectAncestorFiles(Path.GetDirectoryName(fullPath) ?? ".", "Directory.Build.props");
            propFiles.Add(fullPath);

            var centralPackages = LoadCentralPackages(Path.GetDirectoryName(fullPath) ?? ".");

            var globalUsings = new HashSet<string>(StringComparer.Ordinal);
            var removedUsings = new HashSet<string>(StringComparer.Ordinal);
            var projRefs = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            var fwRefs = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            var ivts = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            var defines = new HashSet<string>(StringComparer.Ordinal);
            string sdkAttr = string.Empty;

            var visited = new HashSet<string>(StringComparer.OrdinalIgnoreCase);

            void ProcessXmlFile(string xmlPath)
            {
                string abs = Path.GetFullPath(xmlPath);
                if (!File.Exists(abs) || !visited.Add(abs)) return;

                XDocument doc;
                try
                {
                    doc = XDocument.Load(abs);
                }
                catch
                {
                    return;
                }

                if (abs.Equals(fullPath, StringComparison.OrdinalIgnoreCase))
                {
                    sdkAttr = doc.Root?.Attribute("Sdk")?.Value ?? string.Empty;
                }

                // Follow <Import Project="..." />
                foreach (var imp in doc.Descendants().Where(e => e.Name.LocalName.Equals("Import", StringComparison.OrdinalIgnoreCase)))
                {
                    string? rawImp = imp.Attribute("Project")?.Value;
                    if (string.IsNullOrWhiteSpace(rawImp) || rawImp.Contains("$(")) continue;
                    string impAbs = Path.GetFullPath(Path.Combine(Path.GetDirectoryName(abs) ?? ".", rawImp.Replace('\\', Path.DirectorySeparatorChar).Replace('/', Path.DirectorySeparatorChar)));
                    if (File.Exists(impAbs))
                    {
                        ProcessXmlFile(impAbs);
                    }
                }

                // Collect PropertyGroup scalars
                foreach (var pg in doc.Descendants().Where(e => e.Name.LocalName.Equals("PropertyGroup", StringComparison.OrdinalIgnoreCase)))
                {
                    foreach (var el in pg.Elements())
                    {
                        string key = el.Name.LocalName;
                        string rawVal = el.Value.Trim();
                        if (string.IsNullOrEmpty(rawVal)) continue;

                        if (key.Equals("DefineConstants", StringComparison.OrdinalIgnoreCase))
                        {
                            string expanded = ExpandProps(rawVal, props);
                            foreach (var tok in expanded.Split(';', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries))
                            {
                                if (!tok.Contains("$(")) defines.Add(tok);
                            }
                        }
                        else if (key.Equals("TargetFrameworks", StringComparison.OrdinalIgnoreCase) && !props.ContainsKey("TargetFramework"))
                        {
                            props[key] = ExpandProps(rawVal, props);
                        }
                        else
                        {
                            props[key] = ExpandProps(rawVal, props);
                        }
                    }
                }

                // Collect ItemGroup metadata
                string fileDir = Path.GetDirectoryName(abs) ?? ".";
                foreach (var ig in doc.Descendants().Where(e => e.Name.LocalName.Equals("ItemGroup", StringComparison.OrdinalIgnoreCase)))
                {
                    foreach (var el in ig.Elements())
                    {
                        string tag = el.Name.LocalName;
                        if (tag.Equals("ProjectReference", StringComparison.OrdinalIgnoreCase))
                        {
                            string? inc = el.Attribute("Include")?.Value;
                            if (!string.IsNullOrWhiteSpace(inc))
                            {
                                string norm = ExpandProps(inc.Trim(), props).Replace('\\', Path.DirectorySeparatorChar).Replace('/', Path.DirectorySeparatorChar);
                                string refAbs = Path.GetFullPath(Path.Combine(fileDir, norm));
                                if (File.Exists(refAbs)) projRefs.Add(refAbs);
                            }
                        }
                        else if (tag.Equals("PackageReference", StringComparison.OrdinalIgnoreCase))
                        {
                            string? inc = el.Attribute("Include")?.Value ?? el.Attribute("Update")?.Value;
                            if (!string.IsNullOrWhiteSpace(inc))
                            {
                                string pkgName = inc.Trim();
                                string ver = el.Attribute("Version")?.Value
                                    ?? el.Attribute("VersionOverride")?.Value
                                    ?? el.Elements().FirstOrDefault(x => x.Name.LocalName.Equals("Version", StringComparison.OrdinalIgnoreCase))?.Value
                                    ?? string.Empty;
                                ver = ExpandProps(ver.Trim(), props);
                                if (string.IsNullOrEmpty(ver) && centralPackages.TryGetValue(pkgName, out var cVer))
                                {
                                    ver = cVer;
                                }
                                meta.Packages[pkgName] = ver;
                            }
                        }
                        else if (tag.Equals("FrameworkReference", StringComparison.OrdinalIgnoreCase))
                        {
                            string? inc = el.Attribute("Include")?.Value;
                            if (!string.IsNullOrWhiteSpace(inc)) fwRefs.Add(inc.Trim());
                        }
                        else if (tag.Equals("Using", StringComparison.OrdinalIgnoreCase))
                        {
                            string? inc = el.Attribute("Include")?.Value;
                            string? rem = el.Attribute("Remove")?.Value;
                            string? isStatic = el.Attribute("Static")?.Value;
                            string? alias = el.Attribute("Alias")?.Value;
                            bool plainNs = !string.Equals(isStatic, "true", StringComparison.OrdinalIgnoreCase)
                                && string.IsNullOrWhiteSpace(alias);
                            if (!string.IsNullOrWhiteSpace(inc) && plainNs) globalUsings.Add(inc.Trim());
                            if (!string.IsNullOrWhiteSpace(rem)) removedUsings.Add(rem.Trim());
                        }
                        else if (tag.Equals("InternalsVisibleTo", StringComparison.OrdinalIgnoreCase))
                        {
                            string? inc = el.Attribute("Include")?.Value;
                            if (!string.IsNullOrWhiteSpace(inc))
                            {
                                ivts.Add(ExpandProps(inc.Trim(), props));
                            }
                        }
                    }
                }
            }

            foreach (var f in propFiles)
            {
                ProcessXmlFile(f);
            }

            meta.AssemblyName = GetCleanProp(props, "AssemblyName", projName);
            meta.RootNamespace = GetCleanProp(props, "RootNamespace", meta.AssemblyName);
            meta.LangVersion = GetCleanProp(props, "LangVersion", string.Empty);
            meta.ImplicitUsingsEnabled = GetCleanProp(props, "ImplicitUsings", "disable") is "enable" or "true";
            meta.NullableEnabled = GetCleanProp(props, "Nullable", "disable") is "enable" or "annotations";

            string tf = GetCleanProp(props, "TargetFramework", string.Empty);
            if (string.IsNullOrEmpty(tf))
            {
                string tfs = GetCleanProp(props, "TargetFrameworks", "net10.0");
                var parts = tfs.Split(';', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries);
                tf = parts.FirstOrDefault(p => p.StartsWith("net10", StringComparison.OrdinalIgnoreCase))
                    ?? parts.FirstOrDefault(p => p.StartsWith("net8", StringComparison.OrdinalIgnoreCase))
                    ?? parts.FirstOrDefault()
                    ?? "net10.0";
            }
            meta.TargetFramework = tf;

            // Default SDK implicit usings when enabled
            if (meta.ImplicitUsingsEnabled)
            {
                foreach (var u in new[]
                {
                    "System", "System.Collections.Generic", "System.IO", "System.Linq",
                    "System.Net.Http", "System.Threading", "System.Threading.Tasks"
                })
                {
                    globalUsings.Add(u);
                }
                if (sdkAttr.Equals("Microsoft.NET.Sdk.Web", StringComparison.OrdinalIgnoreCase))
                {
                    foreach (var u in new[]
                    {
                        "System.Net.Http.Json", "Microsoft.AspNetCore.Builder",
                        "Microsoft.AspNetCore.Hosting", "Microsoft.AspNetCore.Http",
                        "Microsoft.AspNetCore.Routing", "Microsoft.Extensions.Configuration",
                        "Microsoft.Extensions.DependencyInjection", "Microsoft.Extensions.Hosting",
                        "Microsoft.Extensions.Logging"
                    })
                    {
                        globalUsings.Add(u);
                    }
                }
            }

            foreach (var r in removedUsings)
            {
                globalUsings.Remove(r);
            }

            meta.GlobalUsings = globalUsings.OrderBy(u => u, StringComparer.Ordinal).ToList();
            meta.RemovedUsings = removedUsings.OrderBy(u => u, StringComparer.Ordinal).ToList();
            meta.ProjectReferences = projRefs.OrderBy(p => p, StringComparer.OrdinalIgnoreCase).ToList();
            meta.FrameworkReferences = fwRefs.OrderBy(f => f, StringComparer.OrdinalIgnoreCase).ToList();
            meta.InternalsVisibleTo = ivts.OrderBy(i => i, StringComparer.OrdinalIgnoreCase).ToList();
            meta.DefineConstants = defines.OrderBy(d => d, StringComparer.Ordinal).ToList();

            return meta;
        }

        private static string GetCleanProp(Dictionary<string, string> props, string key, string fallback)
        {
            if (props.TryGetValue(key, out var val) && !string.IsNullOrWhiteSpace(val) && !val.Contains("$("))
            {
                return val.Trim();
            }
            return fallback;
        }

        private static string ExpandProps(string value, Dictionary<string, string> props)
        {
            string cur = value;
            for (int i = 0; i < 4; i++)
            {
                string next = PropRefRegex.Replace(cur, m =>
                {
                    string k = m.Groups[1].Value.Trim();
                    return props.TryGetValue(k, out var rep) ? rep : m.Value;
                });
                if (next == cur) break;
                cur = next;
            }
            return cur;
        }

        private static List<string> CollectAncestorFiles(string startDir, string fileName)
        {
            var stack = new List<string>();
            var cur = new DirectoryInfo(startDir);
            while (cur != null)
            {
                string cand = Path.Combine(cur.FullName, fileName);
                if (File.Exists(cand))
                {
                    stack.Add(cand);
                }
                cur = cur.Parent;
            }
            stack.Reverse();
            return stack;
        }

        private static Dictionary<string, string> LoadCentralPackages(string startDir)
        {
            var map = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            foreach (var file in CollectAncestorFiles(startDir, "Directory.Packages.props"))
            {
                try
                {
                    var doc = XDocument.Load(file);
                    foreach (var pv in doc.Descendants().Where(e => e.Name.LocalName.Equals("PackageVersion", StringComparison.OrdinalIgnoreCase)))
                    {
                        string? inc = pv.Attribute("Include")?.Value;
                        string? ver = pv.Attribute("Version")?.Value;
                        if (!string.IsNullOrWhiteSpace(inc) && !string.IsNullOrWhiteSpace(ver))
                        {
                            map[inc.Trim()] = ver.Trim();
                        }
                    }
                }
                catch
                {
                    // ignore malformed props
                }
            }
            return map;
        }
    }
}
