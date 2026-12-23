"""
Phase 2 & AST Helpers: Roslyn Semantic Indexer Client
=====================================================
Invokes `tools/RoslynScanner` (`index`, `parse-methods`, `remove-methods`) built
strictly offline with `--no-restore`, providing collision-safe `global::` symbols,
constructor DI classifications, private helper call-graphs, branch checklists,
Roslyn-verified existing test matches, and `[Fact]`/`[Theory]` AST splitting.
"""

import json
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from testgen.dotnet import get_dotnet_cmd, run_subprocess_safe
from testgen.logger import get_logger

_ROSLYN_DIR = Path(__file__).resolve().parent.parent.parent / "tools" / "RoslynScanner"


def _find_roslyn_dll() -> Optional[Path]:
    for rel in ("bin/Release/net10.0/RoslynScanner.dll", "bin/Debug/net10.0/RoslynScanner.dll"):
        cand = _ROSLYN_DIR / rel
        if cand.is_file():
            return cand
    matches = sorted(_ROSLYN_DIR.glob("bin/**/RoslynScanner.dll"), key=lambda p: p.stat().st_mtime, reverse=True)
    return matches[0] if matches else None


def ensure_roslyn_scanner_dll(rebuild: bool = False) -> Path:
    """Ensures `RoslynScanner.dll` exists, building strictly with `--no-restore` if needed."""
    dll = None if rebuild else _find_roslyn_dll()
    if dll is not None and dll.is_file():
        return dll

    logger = get_logger()
    csproj = _ROSLYN_DIR / "RoslynScanner.csproj"
    if not csproj.is_file():
        raise FileNotFoundError(f"RoslynScanner project missing at: {csproj}")

    dotnet_cmd = get_dotnet_cmd()
    cmd = [dotnet_cmd, "build", str(csproj), "-c", "Release", "--no-restore"]
    logger.info(f"[ROSLYN] Building RoslynScanner offline: {' '.join(cmd)}")
    proc = run_subprocess_safe(cmd, timeout=180.0)
    if proc.returncode != 0:
        raise RuntimeError(
            f"RoslynScanner offline build failed (exit={proc.returncode}):\n{proc.stderr}\n{proc.stdout}"
        )
    dll = _find_roslyn_dll()
    if dll is None:
        raise RuntimeError("RoslynScanner build succeeded, but RoslynScanner.dll was not found.")
    return dll


def _exec_roslyn(subcmd: str, target_path: Path, extra_args: Optional[List[str]] = None, output_json: Optional[Path] = None) -> Dict[str, Any]:
    dll = ensure_roslyn_scanner_dll()
    dotnet_cmd = get_dotnet_cmd()
    temp_out: Optional[Path] = None
    out_path = output_json

    if out_path is None:
        fd = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
        temp_out = Path(fd.name)
        fd.close()
        out_path = temp_out

    try:
        cmd = [dotnet_cmd, "exec", "--roll-forward", "Major", str(dll), subcmd, str(target_path)]
        if extra_args:
            cmd.extend(extra_args)
        cmd.extend(["--output", str(out_path)])
        proc = run_subprocess_safe(cmd, timeout=180.0)
        if proc.returncode != 0:
            raise RuntimeError(
                f"RoslynScanner `{subcmd}` failed (exit={proc.returncode}):\n{proc.stderr}\n{proc.stdout}"
            )
        return json.loads(out_path.read_text(encoding="utf-8-sig"))
    finally:
        if temp_out is not None and temp_out.exists():
            try:
                temp_out.unlink(missing_ok=True)
            except OSError:
                pass


def run_roslyn_index(test_csproj: Path, output_json: Optional[Path] = None) -> Dict[str, Any]:
    """Runs Phase 2 full solution semantic indexing & Phase 3.1 existing-test matching."""
    logger = get_logger()
    logger.info(f"[ROSLYN] Indexing solution symbols & test matches for `{Path(test_csproj).name}`...")
    data = _exec_roslyn("index", Path(test_csproj).resolve(), output_json=output_json)
    logger.info(
        f"[ROSLYN] Indexed {len(data.get('projects', []))} project(s), "
        f"{len(data.get('symbol_table', {}))} symbol(s), "
        f"{len(data.get('target_classes', []))} coverage target class(es), "
        f"{len(data.get('short_name_collisions', {}))} name collision(s), "
        f"{len(data.get('exemptions', []))} exemption(s)."
    )
    return data


def parse_test_methods_roslyn(code: str) -> Dict[str, Any]:
    """Parses LLM-generated C# output into individual Roslyn `MethodDeclarationSyntax` nodes."""
    # `newline=""` prevents Windows text-mode `\r\n` -> `\r\r\n` doubling, which shifts Roslyn line numbers!
    with tempfile.NamedTemporaryFile("w", suffix=".cs", encoding="utf-8", newline="", delete=False) as tf:
        tf.write(code or "")
        tmp_path = Path(tf.name)
    try:
        return _exec_roslyn("parse-methods", tmp_path)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def remove_test_methods_roslyn(test_file: Path, method_names: Set[str]) -> int:
    """Removes ONLY the specified method names from `test_file` using Roslyn AST editing."""
    names = sorted(n.strip() for n in method_names if n and n.strip())
    if not names:
        return 0
    res = _exec_roslyn("remove-methods", Path(test_file).resolve(), extra_args=["--names", ",".join(names)])
    return int(res.get("removed", 0))


def scaffold_test_file_roslyn(spec: Dict[str, Any]) -> Dict[str, Any]:
    """Generates `*_AutoGenTests.cs` entirely via Roslyn `SyntaxFactory` + `NormalizeWhitespace()`."""
    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as tf:
        json.dump(spec, tf)
        spec_path = Path(tf.name)
    try:
        return _exec_roslyn("scaffold", spec_path)
    finally:
        try:
            spec_path.unlink(missing_ok=True)
        except OSError:
            pass


def inject_methods_roslyn(
    test_file: Path,
    method_snippets: List[str],
    extra_usings: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Injects `[Fact]`/`[Theory]` methods & missing `using` directives via Roslyn AST."""
    spec = {
        "test_file": str(Path(test_file).resolve()),
        "methods": list(method_snippets),
        "extra_usings": list(extra_usings or []),
    }
    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as tf:
        json.dump(spec, tf)
        spec_path = Path(tf.name)
    try:
        return _exec_roslyn("inject-methods", spec_path)
    finally:
        try:
            spec_path.unlink(missing_ok=True)
        except OSError:
            pass


def list_test_methods_roslyn(test_file: Path) -> List[str]:
    """Lists all method names currently declared in `test_file` via Roslyn AST."""
    path = Path(test_file).resolve()
    if not path.is_file():
        return []
    res = _exec_roslyn("list-methods", path)
    return list(res.get("methods") or [])
