"""
.NET SDK Discovery, Environment Setup, and Version Compatibility (.NET 8 & .NET 10+ only)
========================================================================================
Ensures `dotnet` is discoverable across Windows, macOS, and Linux, and enforces
compatibility strictly with .NET 8 (net8.0) and .NET 10+ (net10.0 and above).
"""

import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from xml.sax.saxutils import escape as xml_escape

TFM_PATTERN = re.compile(r"^net(\d+)\.(\d+)(?:-([a-z0-9._-]+))?$", re.IGNORECASE)


def parse_tfm_major(tfm: str) -> Optional[int]:
    """Extracts the major .NET version from a TFM like 'net8.0' or 'net10.0-windows'."""
    if not tfm:
        return None
    m = TFM_PATTERN.match(tfm.strip())
    if not m:
        return None
    return int(m.group(1))


def is_supported_tfm(tfm: str) -> bool:
    """
    Returns True only for .NET 8 (net8.0*) and .NET 10+ (net10.0*, net11.0*, ...).
    Explicitly rejects .NET 9, .NET 7, .NET 6, .NET Core 3.1, .NET Framework, etc.
    """
    major = parse_tfm_major(tfm)
    if major is None:
        return False
    return major == 8 or major >= 10


def get_base_tfm(tfm: str) -> str:
    """Strips optional OS platform suffix (e.g. 'net8.0-windows' -> 'net8.0')."""
    m = TFM_PATTERN.match((tfm or "").strip())
    if not m:
        return tfm
    return f"net{m.group(1)}.{m.group(2)}"


def find_dotnet() -> Optional[str]:
    """
    Locates the dotnet executable across PATH, DOTNET_ROOT, and standard install locations.
    Returns the absolute path to dotnet, or None if not found.
    """
    found = shutil.which("dotnet")
    if found:
        return str(Path(found).resolve())

    dotnet_root = os.environ.get("DOTNET_ROOT")
    if dotnet_root:
        bin_name = "dotnet.exe" if sys.platform == "win32" else "dotnet"
        cand = Path(dotnet_root) / bin_name
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand.resolve())

    candidates: List[Path] = []
    if sys.platform == "darwin":
        candidates = [
            Path.home() / ".dotnet" / "dotnet",
            Path("/usr/local/share/dotnet/dotnet"),
            Path("/opt/homebrew/bin/dotnet"),
            Path("/usr/local/bin/dotnet"),
        ]
    elif sys.platform == "win32":
        candidates = [
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "dotnet" / "dotnet.exe",
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "dotnet" / "dotnet.exe",
            Path.home() / ".dotnet" / "dotnet.exe",
            Path.home() / "AppData" / "Local" / "Microsoft" / "dotnet" / "dotnet.exe",
        ]
    else:
        candidates = [
            Path.home() / ".dotnet" / "dotnet",
            Path("/usr/share/dotnet/dotnet"),
            Path("/usr/bin/dotnet"),
            Path("/usr/local/bin/dotnet"),
            Path("/snap/bin/dotnet"),
        ]

    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand.resolve())

    return None


def ensure_dotnet_env() -> Optional[str]:
    """
    Ensures DOTNET_ROOT and PATH in os.environ are configured so that child
    processes can find 'dotnet'. Returns the resolved path to dotnet, or None.
    """
    dotnet_bin = find_dotnet()
    if not dotnet_bin:
        return None

    dotnet_dir = str(Path(dotnet_bin).parent)

    if "DOTNET_ROOT" not in os.environ:
        if (Path(dotnet_dir) / "shared").is_dir() or (Path(dotnet_dir) / "host").is_dir():
            os.environ["DOTNET_ROOT"] = dotnet_dir
        elif (Path.home() / ".dotnet").is_dir():
            os.environ["DOTNET_ROOT"] = str(Path.home() / ".dotnet")

    current_path = os.environ.get("PATH", "")
    paths = current_path.split(os.pathsep) if current_path else []

    candidates_to_add = [
        dotnet_dir,
        str(Path.home() / ".dotnet"),
        str(Path.home() / ".dotnet" / "tools"),
    ]
    if sys.platform != "win32":
        candidates_to_add.extend(["/opt/homebrew/bin", "/usr/local/bin"])

    to_add = [p for p in candidates_to_add if p not in paths and Path(p).is_dir()]
    if to_add:
        os.environ["PATH"] = os.pathsep.join(to_add) + (os.pathsep + current_path if current_path else "")

    return dotnet_bin


def get_dotnet_cmd(required: bool = True) -> str:
    """
    Returns the dotnet command path to execute.
    If required=True and dotnet cannot be found, raises FileNotFoundError.
    """
    dotnet_bin = ensure_dotnet_env()
    if dotnet_bin:
        return dotnet_bin

    if required:
        error_msg = (
            ".NET SDK ('dotnet') was not found on your system.\n\n"
            "Please install .NET 8 SDK or .NET 10+ SDK and add it to your PATH:\n"
            "  https://dotnet.microsoft.com/download\n"
        )
        raise FileNotFoundError(error_msg)

    return "dotnet"


def get_installed_dotnet_sdks() -> List[Tuple[int, int, str]]:
    """
    Runs `dotnet --list-sdks` and returns a list of (major, minor, version_str) tuples.
    Returns an empty list if dotnet is unavailable or fails.
    """
    dotnet_bin = find_dotnet()
    if not dotnet_bin:
        return []
    try:
        proc = subprocess.run(
            [dotnet_bin, "--list-sdks"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=15,
        )
        if proc.returncode != 0:
            return []
        sdks: List[Tuple[int, int, str]] = []
        for line in proc.stdout.splitlines():
            m = re.match(r"^\s*(\d+)\.(\d+)\.(\S+)", line)
            if m:
                sdks.append((int(m.group(1)), int(m.group(2)), f"{m.group(1)}.{m.group(2)}.{m.group(3)}"))
        return sdks
    except Exception:
        return []


def get_supported_installed_sdks() -> List[Tuple[int, int, str]]:
    """Returns installed .NET SDKs compatible with .NET 8 or .NET 10+."""
    return [(maj, min_, ver) for maj, min_, ver in get_installed_dotnet_sdks() if maj == 8 or maj >= 10]


def select_supported_tfm(candidates: List[str], prefer_installed: bool = True) -> Optional[str]:
    """
    Selects the best supported TFM (.NET 8 or .NET 10+) from a list of candidate TFMs.
    If multiple supported TFMs are present (e.g. ['net8.0', 'net9.0', 'net10.0']):
    - Filters out unsupported TFMs like net9.0, net7.0, net6.0.
    - If `prefer_installed` is True and supported SDKs are detected, prefers a TFM whose
      major version has a matching or newer supported SDK installed.
    - Prefers the highest supported major version (e.g. net10.0+ over net8.0).
    Returns None if no candidate is a supported .NET 8 or .NET 10+ TFM.
    """
    supported = [c.strip() for c in candidates if is_supported_tfm(c.strip())]
    if not supported:
        return None

    # Sort descending by major version (10+ > 8)
    supported_sorted = sorted(supported, key=lambda t: parse_tfm_major(t) or 0, reverse=True)

    if prefer_installed:
        installed_majors = {maj for maj, _, _ in get_supported_installed_sdks()}
        if installed_majors:
            max_installed = max(installed_majors)
            # Prefer TFMs runnable on the installed supported SDKs
            runnable = [t for t in supported_sorted if (parse_tfm_major(t) or 0) <= max_installed]
            if runnable:
                return runnable[0]

    return supported_sorted[0]


_NUGET_CONFIG_MARKER = "<!-- Generated by C# TestGen Studio -->"

_PACKAGE_VERSION_ENV_MAP: Dict[str, str] = {
    "xunit": "NUGET_XUNIT_VERSION",
    "xunit.runner.visualstudio": "NUGET_XUNIT_RUNNER_VERSION",
    "microsoft.net.test.sdk": "NUGET_TEST_SDK_VERSION",
    "coverlet.collector": "NUGET_COVERLET_VERSION",
    "moq": "NUGET_MOQ_VERSION",
    "fluentassertions": "NUGET_FLUENTASSERTIONS_VERSION",
    "microsoft.entityframeworkcore.inmemory": "NUGET_EFCORE_INMEMORY_VERSION",
}


def _parse_bool_flag(raw: Optional[str], default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _extract_source_from_nuget_config(cfg_path: Path) -> Optional[Tuple[str, str]]:
    """Extracts `(key, url)` for the first active package source in a `NuGet.config` file."""
    import xml.etree.ElementTree as ET

    try:
        root = ET.parse(cfg_path).getroot()
        disabled = set()
        for add_el in root.findall("./disabledPackageSources/add"):
            key = (add_el.attrib.get("key") or "").strip().lower()
            val = (add_el.attrib.get("value") or "").strip().lower()
            if key and val in ("true", "1", "yes"):
                disabled.add(key)

        for add_el in root.findall("./packageSources/add"):
            key = (add_el.attrib.get("key") or "").strip()
            val = (add_el.attrib.get("value") or "").strip()
            if key and val and key.lower() not in disabled:
                return key, val
    except Exception:
        pass
    return None


def find_existing_nuget_config(search_from: Optional[Path] = None) -> Optional[Path]:
    """
    Searches for an existing `NuGet.config` in `search_from` (and its parents)
    or at the TestGen Studio repository root.
    """
    candidates: List[Path] = []
    if search_from is not None:
        cur = Path(search_from).resolve()
        if cur.is_file():
            cur = cur.parent
        while cur != cur.parent:
            candidates.append(cur)
            cur = cur.parent

    tool_root = Path(__file__).resolve().parent.parent
    if tool_root not in candidates:
        candidates.append(tool_root)

    for folder in candidates:
        for fname in ("NuGet.config", "nuget.config", "NuGet.Config"):
            cand = folder / fname
            if cand.is_file():
                return cand
    return None


def get_nuget_source_url(search_from: Optional[Path] = None) -> Optional[str]:
    """
    Returns the configured custom NuGet / Artifactory package source URL from `.env`
    (`NUGET_SOURCE_URL`, `ARTIFACTORY_NUGET_URL`, `NUGET_SOURCE`, `DOTNET_NUGET_SOURCE`),
    falling back to an existing `NuGet.config` discovered near `search_from` or tool root.
    """
    for env_name in ("NUGET_SOURCE_URL", "ARTIFACTORY_NUGET_URL", "NUGET_SOURCE", "DOTNET_NUGET_SOURCE"):
        raw = (os.environ.get(env_name) or "").strip()
        if raw and not raw.lower().startswith("your_"):
            return raw

    cfg_path = find_existing_nuget_config(search_from)
    if cfg_path:
        extracted = _extract_source_from_nuget_config(cfg_path)
        if extracted and extracted[1]:
            return extracted[1]
    return None


def get_nuget_source_name(search_from: Optional[Path] = None) -> str:
    """Returns the logical source key used in generated `NuGet.config`."""
    for env_name in ("NUGET_SOURCE_NAME", "ARTIFACTORY_SOURCE_NAME"):
        raw = (os.environ.get(env_name) or "").strip()
        if raw:
            return raw

    cfg_path = find_existing_nuget_config(search_from)
    if cfg_path:
        extracted = _extract_source_from_nuget_config(cfg_path)
        if extracted and extracted[0]:
            return extracted[0]
    return "Artifactory"


def get_nuget_package_version_override(package_name: str) -> Optional[str]:
    """Returns an optional `.env` package version pin for well-known test packages."""
    env_key = _PACKAGE_VERSION_ENV_MAP.get((package_name or "").strip().lower())
    if not env_key:
        return None
    val = (os.environ.get(env_key) or "").strip()
    return val or None


def get_nuget_source_cli_args(search_from: Optional[Path] = None) -> List[str]:
    """Returns `['--source', url]` when a custom NuGet / Artifactory source is configured."""
    url = get_nuget_source_url(search_from=search_from)
    return ["--source", url] if url else []


def write_text_resilient(path: Path, content: str, encoding: str = "utf-8") -> None:
    """
    Writes text to `path` while clearing any read-only flag and retrying transient
    Windows `PermissionError` locks (e.g. antivirus/Defender/MSBuild scans right after
    `dotnet new` or `dotnet add` creates or modifies a `.csproj` file).
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    delays = (0.1, 0.25, 0.5, 0.8, 1.2, 1.5)
    last_err: Optional[PermissionError] = None
    for idx in range(len(delays) + 1):
        tmp_path = path.parent / f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp"
        try:
            if path.exists():
                try:
                    os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
                except OSError:
                    pass
            # Write atomically via temp file + os.replace so crashes/locks never truncate target to 0 bytes.
            # `newline=""` preserves exact line endings on Windows (prevents `\r\n` -> `\r\r\n` doubling on repeated writes).
            tmp_path.write_text(content, encoding=encoding, newline="")
            os.replace(tmp_path, path)
            return
        except PermissionError as err:
            last_err = err
            if tmp_path.exists():
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            if idx < len(delays):
                time.sleep(delays[idx])
        except Exception:
            if tmp_path.exists():
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
    if last_err is not None:
        raise PermissionError(
            f"{last_err} (If Visual Studio, VS Code, or an antivirus scanner has '{path.name}' locked or read-only, close/unlock it and retry.)"
        ) from last_err


def ensure_test_nuget_config(target_dir: Path) -> Optional[Path]:
    """
    Creates or updates `<target_dir>/NuGet.config` pointing exclusively to `NUGET_SOURCE_URL`
    (with `<clear />`, `protocolVersion="3"`, and `<disabledPackageSources>` disabling `nuget.org`),
    or copies a discovered `NuGet.config` from the repository / tool root if present.
    Leaves unmanaged user-created `NuGet.config` files already inside `<target_dir>` untouched.
    """
    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    config_path = target_dir / "NuGet.config"

    if config_path.exists():
        try:
            existing = config_path.read_text(encoding="utf-8-sig", errors="ignore")
            if _NUGET_CONFIG_MARKER not in existing:
                return config_path
        except Exception:
            return config_path

    env_url = None
    for env_name in ("NUGET_SOURCE_URL", "ARTIFACTORY_NUGET_URL", "NUGET_SOURCE", "DOTNET_NUGET_SOURCE"):
        raw = (os.environ.get(env_name) or "").strip()
        if raw and not raw.lower().startswith("your_"):
            env_url = raw
            break

    if not env_url:
        discovered = find_existing_nuget_config(target_dir)
        if discovered and discovered.resolve() != config_path.resolve():
            try:
                src_text = discovered.read_text(encoding="utf-8-sig", errors="ignore")
                if not config_path.exists() or config_path.read_text(encoding="utf-8-sig", errors="ignore") != src_text:
                    write_text_resilient(config_path, src_text, encoding="utf-8")
                return config_path
            except Exception:
                return discovered
        return None

    source_url = env_url
    source_name = get_nuget_source_name(target_dir)
    only_custom = _parse_bool_flag(os.environ.get("NUGET_ONLY_CUSTOM_SOURCE"), default=True)
    allow_insecure = _parse_bool_flag(
        os.environ.get("NUGET_ALLOW_INSECURE"),
        default=source_url.lower().startswith("http://"),
    )
    proto_ver = (os.environ.get("NUGET_PROTOCOL_VERSION") or "").strip()
    if not proto_ver and ("/v3/" in source_url.lower() or source_url.lower().endswith(".json")):
        proto_ver = "3"

    proto_attr = f' protocolVersion="{xml_escape(proto_ver)}"' if proto_ver else ""
    insecure_attr = ' allowInsecureConnections="true"' if allow_insecure else ""
    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        _NUGET_CONFIG_MARKER,
        "<configuration>",
        "  <packageSources>",
    ]
    if only_custom:
        lines.append("    <clear />")
    lines.append(
        f'    <add key="{xml_escape(source_name)}" value="{xml_escape(source_url)}"{proto_attr}{insecure_attr} />'
    )
    lines.append("  </packageSources>")

    if only_custom:
        lines.extend([
            "  <disabledPackageSources>",
            '    <add key="nuget.org" value="true" />',
            "  </disabledPackageSources>",
        ])

    username = (os.environ.get("NUGET_USERNAME") or os.environ.get("ARTIFACTORY_USERNAME") or "").strip()
    password = (
        os.environ.get("NUGET_PASSWORD")
        or os.environ.get("NUGET_API_KEY")
        or os.environ.get("ARTIFACTORY_API_KEY")
        or ""
    ).strip()
    if username and password:
        safe_key = re.sub(r"[^A-Za-z0-9._-]", "_", source_name) or "Artifactory"
        lines.extend([
            "  <packageSourceCredentials>",
            f"    <{safe_key}>",
            f'      <add key="Username" value="{xml_escape(username)}" />',
            f'      <add key="ClearTextPassword" value="{xml_escape(password)}" />',
            f"    </{safe_key}>",
            "  </packageSourceCredentials>",
        ])

    lines.append("</configuration>")
    content = "\n".join(lines) + "\n"

    if not config_path.exists() or config_path.read_text(encoding="utf-8-sig", errors="ignore") != content:
        write_text_resilient(config_path, content, encoding="utf-8")
    return config_path


def _kill_process_tree(proc: subprocess.Popen) -> None:
    """Forcefully terminates `proc` and any spawned MSBuild/VBCSCompiler/testhost child processes."""
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        pass
    try:
        proc.kill()
        proc.wait(timeout=5)
    except Exception:
        pass


def run_subprocess_safe(
    cmd: List[str],
    cwd: Optional[Path] = None,
    timeout: Optional[float] = None,
    env: Optional[Dict[str, str]] = None,
) -> subprocess.CompletedProcess:
    """
    Runs a `.NET` CLI command safely without Windows pipe-EOF deadlocks or interactive stdin hangs.

    Writes stdout/stderr to temporary files (instead of OS pipes held open by MSBuild/VBCSCompiler
    grandchildren) and terminates the full process tree if `timeout` expires.
    """
    merged_env = os.environ.copy()
    merged_env.setdefault("DOTNET_NOLOGO", "1")
    merged_env.setdefault("DOTNET_CLI_TELEMETRY_OPTOUT", "1")
    merged_env.setdefault("DOTNET_CLI_DO_NOT_USE_MSBUILD_SERVER", "1")
    merged_env.setdefault("MSBUILDDISABLENODEREUSE", "1")
    if env:
        merged_env.update(env)

    popen_kwargs: Dict[str, object] = {
        "cwd": str(cwd) if cwd else None,
        "stdin": subprocess.DEVNULL,
        "env": merged_env,
    }
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True

    stdout_text = ""
    stderr_text = ""
    with tempfile.TemporaryFile(mode="w+b") as out_f, tempfile.TemporaryFile(mode="w+b") as err_f:
        proc = subprocess.Popen(cmd, stdout=out_f, stderr=err_f, **popen_kwargs)  # type: ignore[arg-type]
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            _kill_process_tree(proc)
            try:
                out_f.seek(0)
                err_f.seek(0)
                stdout_text = out_f.read().decode("utf-8", errors="ignore")
                stderr_text = err_f.read().decode("utf-8", errors="ignore")
            except Exception:
                pass
            raise subprocess.TimeoutExpired(
                cmd=cmd,
                timeout=timeout or 0,
                output=stdout_text,
                stderr=stderr_text,
            ) from exc

        out_f.seek(0)
        err_f.seek(0)
        stdout_text = out_f.read().decode("utf-8", errors="ignore")
        stderr_text = err_f.read().decode("utf-8", errors="ignore")
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout_text, stderr_text)


# Automatically configure dotnet environment on import
ensure_dotnet_env()
