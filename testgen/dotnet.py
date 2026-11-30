"""
.NET SDK Discovery, Environment Setup, and Version Compatibility (.NET 8 & .NET 10+ only)
========================================================================================
Ensures `dotnet` is discoverable across Windows, macOS, and Linux, and enforces
compatibility strictly with .NET 8 (net8.0) and .NET 10+ (net10.0 and above).
"""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Tuple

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


# Automatically configure dotnet environment on import
ensure_dotnet_env()
