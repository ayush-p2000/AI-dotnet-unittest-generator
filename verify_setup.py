"""
Environment & Connectivity Verification Script
==============================================
Checks Custom AI Model configuration, .NET 8 / .NET 10+ SDK availability,
and Roslyn AST Scanner readiness. Pass `--live` to send a test prompt.
"""

import argparse
import subprocess
import sys

from dotenv import load_dotenv

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

load_dotenv()

parser = argparse.ArgumentParser(description="Verify C# TestGen Studio environment")
parser.add_argument("--live", action="store_true", help="Send a live test prompt to the configured AI endpoint")
args = parser.parse_args()

print("=" * 60)
print("  C# TESTGEN STUDIO - ENVIRONMENT VERIFICATION")
print("=" * 60)

# 1. Check Custom AI Model Client
print("\n[1] Checking Custom AI Model Client...")
try:
    from testgen.model_client import CustomModelClient

    client = CustomModelClient()
    if client.is_configured():
        print(f"    [READY] Provider:   {client.provider_name}")
        print(f"    [READY] Endpoint:   {client.endpoint}")
        print(f"    [READY] Model:      {client.model_name}")
        print(f"    [READY] SSL Verify: {client.verify_ssl}")
        print(f"    [READY] Use Proxy:  {client.use_proxy}")
        print(f"    [READY] Timeout:    {client.default_timeout:.0f}s")
        if args.live:
            print("    Testing live completion...")
            res = client.generate(
                system_prompt="You are a helpful assistant.",
                user_prompt="Reply with exactly: OK",
                timeout=30.0,
            )
            print(f"    [OK] Live response: {res.content.strip()[:100]}")
    else:
        print(f"    [PENDING] Provider '{client.provider_name}' is not configured yet.")
        print("    [INFO] Set CUSTOM_MODEL_BASE_URL, CUSTOM_MODEL_API_KEY, and CUSTOM_MODEL_NAME in .env.")
except Exception as e:
    print(f"    [FAIL] Model client check error: {e}")

# 2. Check .NET SDK (.NET 8 and .NET 10+ only)
print("\n[2] Checking .NET SDK (.NET 8 and .NET 10+ only)...")
try:
    from testgen.dotnet import (
        ensure_dotnet_env,
        find_dotnet,
        get_installed_dotnet_sdks,
        get_supported_installed_sdks,
    )

    ensure_dotnet_env()
    dotnet_bin = find_dotnet()
    if dotnet_bin:
        proc = subprocess.run([dotnet_bin, "--version"], capture_output=True, text=True, timeout=15)
        all_sdks = get_installed_dotnet_sdks()
        supported_sdks = get_supported_installed_sdks()
        print(f"    [OK] dotnet binary: {dotnet_bin}")
        print(f"    [OK] Active SDK:    {proc.stdout.strip()}")
        print(f"    [OK] Installed SDKs:{', '.join(v for _, _, v in all_sdks) or 'None'}")
        if supported_sdks:
            print(f"    [READY] Supported (.NET 8 / .NET 10+): {', '.join(v for _, _, v in supported_sdks)}")
        else:
            print("    [WARN] No .NET 8 or .NET 10+ SDK detected. Only .NET 8 and .NET 10+ are supported.")
        from testgen.dotnet import get_nuget_source_name, get_nuget_source_url

        nuget_url = get_nuget_source_url()
        if nuget_url:
            print(f"    [READY] NuGet source ({get_nuget_source_name()}): {nuget_url}")
        else:
            print("    [INFO] NUGET_SOURCE_URL not set; using system NuGet.config.")
    else:
        print("    [FAIL] .NET SDK ('dotnet') not found.")
        print("    [INFO] Install .NET 8 or .NET 10+ SDK: https://dotnet.microsoft.com/download")
except Exception as e:
    print(f"    [FAIL] Could not verify .NET SDK: {e}")

# 3. Check Roslyn AST Scanner
print("\n[3] Checking Roslyn AST Scanner...")
try:
    from testgen.scanner import get_roslyn_status

    status = get_roslyn_status()
    print(f"    [OK] {status['message']}")
    if not status["compiled"]:
        print(f"    [INFO] Build manually with: {status['setup_command']}")
except Exception as e:
    print(f"    [FAIL] Could not verify Roslyn scanner: {e}")

print("\n" + "=" * 60)
print("  VERIFICATION COMPLETE")
print("=" * 60)
