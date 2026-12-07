"""
Web UI HTTP Backend Server
==========================
Serves the single-page Studio dashboard and provides REST endpoints for
scanning, scaffolding, single/batch test generation, and live log streaming.
"""

import collections
import http.server
import json
import logging
import os
import socketserver
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Deque, Dict, Optional
from urllib.parse import parse_qs, urlparse

from dotenv import load_dotenv

from testgen.dotnet import ensure_dotnet_env
from testgen.model_client import CustomModelClient

load_dotenv()
ensure_dotnet_env()

MAX_JSON_BODY_BYTES = 10 * 1024 * 1024  # 10 MB

# Bounded cursor-indexed log ring buffer (non-destructive across browser tabs)
LOG_BUFFER: Deque[Dict[str, Any]] = collections.deque(maxlen=1000)
LOG_SEQ = 0
LOG_LOCK = threading.Lock()

JOBS: Dict[str, Dict[str, Any]] = {}
JOBS_LOCK = threading.Lock()
GEN_SEMAPHORE = threading.Semaphore(2)


def add_log(msg: str, log_type: str = "info") -> int:
    global LOG_SEQ
    with LOG_LOCK:
        LOG_SEQ += 1
        LOG_BUFFER.append({"seq": LOG_SEQ, "msg": str(msg), "type": log_type})
        return LOG_SEQ


def get_logs_since(since: Optional[int] = None) -> Dict[str, Any]:
    with LOG_LOCK:
        if since is None:
            lines = list(LOG_BUFFER)
        else:
            lines = [entry for entry in LOG_BUFFER if entry["seq"] > since]
        return {"lines": lines, "next_since": LOG_SEQ}


class UILoggingHandler(logging.Handler):
    """Bridges centralized testgen logger output into the UI web terminal drawer."""
    is_ui_handler = True

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            if not msg.strip():
                return
            level = record.levelno
            if level >= logging.ERROR:
                log_type = "error"
            elif level >= logging.WARNING:
                log_type = "warn"
            elif any(s in msg for s in ["[SUCCESS]", "[TARGET MET]", "Passed!"]):
                log_type = "success"
            elif any(s in msg for s in ["[sys]", "[PROMPT", "[AI RESULT", "[ITERATION"]):
                log_type = "sys"
            else:
                log_type = "info"
            add_log(msg, log_type)
        except Exception:
            pass


_testgen_logger = logging.getLogger("testgen")
if not any(getattr(h, "is_ui_handler", False) for h in _testgen_logger.handlers):
    _ui_handler = UILoggingHandler()
    _ui_handler.setFormatter(logging.Formatter("%(message)s"))
    _testgen_logger.addHandler(_ui_handler)


def create_job() -> str:
    """Create an in-memory job whose completion can be polled by the UI."""
    job_id = uuid.uuid4().hex
    with JOBS_LOCK:
        JOBS[job_id] = {"status": "RUNNING"}
    return job_id


def finish_job(job_id: str, result: Dict[str, Any]) -> None:
    """Store a completed job result while bounding memory usage."""
    with JOBS_LOCK:
        JOBS[job_id] = result
        if len(JOBS) > 100:
            completed = [key for key, value in JOBS.items() if value.get("status") != "RUNNING"]
            for key in completed[: len(JOBS) - 100]:
                JOBS.pop(key, None)


def get_job(job_id: str) -> Optional[Dict[str, Any]]:
    with JOBS_LOCK:
        result = JOBS.get(job_id)
        return dict(result) if result else None


class StudioHandler(http.server.SimpleHTTPRequestHandler):
    """HTTP handler serving UI static assets and REST API endpoints."""

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _get_allowed_origin(self) -> str:
        origin = self.headers.get("Origin", "")
        if origin and any(
            origin.startswith(prefix)
            for prefix in ("http://localhost", "http://127.0.0.1", "https://localhost", "https://127.0.0.1")
        ):
            return origin
        return "http://127.0.0.1:5000"

    def _send_json(self, data: Any, status_code: int = 200) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", self._get_allowed_origin())
        self.send_header("Vary", "Origin")
        self.end_headers()
        self.wfile.write(body)

    def _send_error(self, message: str, status_code: int = 400) -> None:
        self._send_json({"error": str(message)}, status_code)

    def _read_json_body(self) -> Dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "0")
        content_length = int(raw_len)
        if content_length < 0 or content_length > MAX_JSON_BODY_BYTES:
            raise ValueError("Invalid or oversized request body.")
        if content_length == 0:
            return {}
        raw = self.rfile.read(content_length).decode("utf-8")
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("JSON request body must be an object.")
        return parsed

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", self._get_allowed_origin())
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Vary", "Origin")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/health":
            self._send_json({"status": "ok", "time": time.time()})
            return

        elif path == "/api/config":
            self._send_json({"project_root": os.getcwd()})
            return

        elif path == "/api/scan-data":
            manifest_path = Path("scan_output.json")
            if manifest_path.exists():
                try:
                    data = json.loads(manifest_path.read_text(encoding="utf-8"))
                    root = Path(data.get("root", os.getcwd()))
                    for p in data.get("projects", []):
                        p_name = p.get("project_name", "")
                        test_csproj = root / "tests" / f"{p_name}.Tests" / f"{p_name}.Tests.csproj"
                        p["scaffolded"] = test_csproj.exists()
                        p["test_csproj"] = str(test_csproj) if test_csproj.exists() else None
                    self._send_json(data)
                    return
                except Exception as e:
                    self._send_error(f"Error loading scan_output.json: {e}", 500)
                    return
            self._send_json({"projects": []})
            return

        elif path == "/api/logs":
            qs = parse_qs(parsed.query)
            since_val: Optional[int] = None
            if "since" in qs and qs["since"]:
                try:
                    since_val = int(qs["since"][0])
                except ValueError:
                    since_val = None
            self._send_json(get_logs_since(since_val))
            return

        elif path.startswith("/api/jobs/"):
            job = get_job(path.rsplit("/", 1)[-1])
            if job is None:
                self._send_error("Job not found.", 404)
            else:
                self._send_json(job)
            return

        elif path == "/api/providers/models":
            client = CustomModelClient()
            self._send_json({
                "default_provider": client.provider_name,
                "providers": {
                    client.provider_name: {
                        "name": "Custom AI Model (Blank Stub)" if not client.is_configured() else "Custom AI Model",
                        "available": client.is_configured(),
                        "models": client.get_available_models(),
                        "default_model": client.model_name,
                    }
                },
            })
            return

        elif path == "/api/scanner/status":
            try:
                from testgen.scanner import get_roslyn_status
                self._send_json(get_roslyn_status())
            except Exception as e:
                self._send_json({
                    "available": False,
                    "compiled": False,
                    "dotnet_installed": False,
                    "setup_command": "dotnet build tools/RoslynScanner/RoslynScanner.csproj -c Release",
                    "message": str(e),
                })
            return

        # Static Assets Serving
        root_dir = Path(__file__).resolve().parent
        ui_dir = root_dir / "ui"

        if path in ("/", "/index.html"):
            target_file = ui_dir / "index.html"
            content_type = "text/html; charset=utf-8"
        elif path == "/static/index.css":
            target_file = ui_dir / "index.css"
            content_type = "text/css; charset=utf-8"
        elif path == "/static/app.js":
            target_file = ui_dir / "app.js"
            content_type = "application/javascript; charset=utf-8"
        else:
            self.send_error(404, "Not Found")
            return

        if target_file.exists():
            content = target_file.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
        else:
            self.send_error(404, "File not found")

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        try:
            body = self._read_json_body()
        except Exception as e:
            self._send_error(f"Invalid JSON: {e}", 400)
            return

        # 1. Project Scanner
        if path == "/api/scan":
            raw_path = str(body.get("path", ".")).strip() or "."
            try:
                resolved_target = Path(raw_path).expanduser().resolve()
                if not resolved_target.exists():
                    self._send_error(f"Path does not exist: {raw_path}", 400)
                    return
                if not (resolved_target.is_dir() or resolved_target.is_file()):
                    self._send_error(f"Invalid path type: {raw_path}", 400)
                    return
            except Exception as e:
                self._send_error(f"Invalid path parameter: {e}", 400)
                return

            target_dir = str(resolved_target)
            scanner_engine = str(body.get("scanner") or body.get("engine") or "auto")
            add_log(f"Running scan on '{target_dir}' [Requested: {scanner_engine.upper()}]...", "sys")
            try:
                from testgen.scanner import get_roslyn_status, scan_project
                manifest = scan_project(target_dir, engine=scanner_engine, fallback_to_regex=True)
                actual_engine = manifest.get("scanner_engine", scanner_engine)

                if scanner_engine in ("auto", "roslyn") and actual_engine == "regex":
                    status = get_roslyn_status()
                    add_log(f"Notice: Using built-in Regex scanner ({status.get('message', 'Roslyn unavailable')}).", "warn")
                    add_log(f"To enable Roslyn scanner, run in terminal: {status.get('setup_command')}", "info")
                else:
                    add_log(f"Scanner engine used: {actual_engine.upper()}", "sys")

                out_file = Path("scan_output.json")
                out_file.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

                root = Path(manifest.get("root", os.getcwd()))
                for p in manifest.get("projects", []):
                    p_name = p.get("project_name", "")
                    test_csproj = root / "tests" / f"{p_name}.Tests" / f"{p_name}.Tests.csproj"
                    p["scaffolded"] = test_csproj.exists()
                    p["test_csproj"] = str(test_csproj) if test_csproj.exists() else None

                add_log(f"Scan complete. Found {len(manifest.get('projects', []))} project(s).", "success")
                self._send_json(manifest)
            except Exception as e:
                add_log(f"Scan failed: {e}", "error")
                self._send_error(str(e), 500)
            return

        # 2. Scaffold Test Project
        elif path == "/api/scaffold":
            proj_name = body.get("project_name")
            if not proj_name:
                self._send_error("Missing project_name", 400)
                return

            try:
                manifest_path = Path("scan_output.json")
                if not manifest_path.exists():
                    self._send_error("No scan_output.json found. Run scan first.", 400)
                    return

                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                target_proj = next((p for p in manifest.get("projects", []) if p["project_name"] == proj_name), None)
                if not target_proj:
                    self._send_error(f"Project '{proj_name}' not found in scan manifest.", 404)
                    return

                from testgen.scaffold import scaffold_test_project
                root = manifest["root"]
                all_manifest_projects = [p["csproj"] for p in manifest.get("projects", [])]
                test_csproj = scaffold_test_project(
                    root,
                    target_proj["csproj"],
                    target_proj["project_name"],
                    additional_projects=all_manifest_projects,
                )
                add_log(f"Scaffolded test project: {test_csproj}", "success")
                self._send_json({"test_csproj": str(test_csproj)})
            except Exception as e:
                add_log(f"Scaffolding error: {e}", "error")
                self._send_error(str(e), 500)
            return

        # 3. Single File Test Gen
        elif path == "/api/testgen/single":
            file_name = body.get("file_name")
            if not file_name:
                self._send_error("Missing file_name.", 400)
                return
            if not Path("scan_output.json").exists():
                self._send_error("No scan_output.json found. Run scan first.", 400)
                return

            try:
                req_project_name = str(body.get("project_name") or "")
                provider = str(body.get("provider") or os.environ.get("MODEL_PROVIDER", "custom"))
                model_name = body.get("model") or None
                target_cov = float(body.get("coverage", 90.0))
                max_retries = int(body.get("retries", 4))
            except (TypeError, ValueError) as e:
                self._send_error(f"Invalid numeric parameter: {e}", 400)
                return

            if not GEN_SEMAPHORE.acquire(blocking=False):
                self._send_error("Maximum concurrent test generation jobs reached. Please wait for the current job to finish.", 429)
                return

            job_id = create_job()
            add_log(f"Starting test generation for {file_name} (Project: {req_project_name or 'auto'}, Target: {target_cov}%, Model: {model_name})...", "sys")

            def run_single() -> None:
                try:
                    manifest = json.loads(Path("scan_output.json").read_text(encoding="utf-8"))

                    from testgen.agent_loop import TestGenLoop
                    from testgen.context import ContextBuilder
                    from testgen.scaffold import scaffold_test_project, ensure_referenced_projects_linked

                    builder = ContextBuilder(manifest)
                    file_info, project_info = builder.find_file_and_project(file_name, project_name=req_project_name or None)
                    if not file_info or not project_info:
                        raise FileNotFoundError(f"File '{file_name}' is not present in the scan manifest.")

                    root = manifest["root"]
                    project_name = project_info["project_name"]
                    all_manifest_projects = [p["csproj"] for p in manifest.get("projects", [])]
                    add_log(f"Resolved file to project: {project_name}", "info")
                    test_csproj = Path(root) / "tests" / f"{project_name}.Tests" / f"{project_name}.Tests.csproj"
                    if not test_csproj.exists():
                        test_csproj = scaffold_test_project(
                            root,
                            project_info["csproj"],
                            project_name,
                            additional_projects=all_manifest_projects,
                        )
                    else:
                        added = ensure_referenced_projects_linked(
                            Path(project_info["csproj"]),
                            test_csproj,
                            [Path(p) for p in all_manifest_projects],
                            root=Path(root),
                        )
                        if added:
                            add_log(f"Linked {added} missing project reference(s) into {test_csproj.name}.", "info")

                    loop = TestGenLoop(
                        context_builder=builder,
                        test_csproj=test_csproj,
                        model_name=model_name,
                        target_coverage_pct=target_cov,
                        max_retries=max_retries,
                        provider=provider,
                    )
                    res = loop.process_file(file_info["path"], project_name=project_name)
                    res["passed"] = res.get("status") == "SUCCESS"
                    add_log(
                        f"Finished {file_name}: {res.get('status')} (Coverage: {res.get('coverage_pct')}%)",
                        "success" if res["passed"] else "warn",
                    )
                    finish_job(job_id, res)
                except Exception as ex:
                    add_log(f"Test generation failed: {ex}", "error")
                    finish_job(job_id, {"status": "ERROR", "message": str(ex), "passed": False})
                finally:
                    GEN_SEMAPHORE.release()

            try:
                t = threading.Thread(target=run_single, daemon=True)
                t.start()
            except Exception as ex:
                GEN_SEMAPHORE.release()
                finish_job(job_id, {"status": "ERROR", "message": str(ex), "passed": False})
                self._send_error(f"Failed to start worker thread: {ex}", 500)
                return

            self._send_json({"status": "RUNNING", "job_id": job_id, "message": f"Test generation started for {file_name}"})
            return

        # 4. Batch Test Gen
        elif path == "/api/testgen/batch":
            if not Path("scan_output.json").exists():
                self._send_error("No scan_output.json found. Run scan first.", 400)
                return

            try:
                proj_name = str(body.get("project_name") or "ALL")
                concurrency = max(1, int(body.get("concurrency", 1)))
                resume = bool(body.get("resume", True))
                force = bool(body.get("force", False))
                coverage = float(body.get("coverage", 90.0))
                retries = int(body.get("retries", 4))
                provider = str(body.get("provider") or os.environ.get("MODEL_PROVIDER", "custom"))
                model_name = str(body.get("model") or "")
            except (TypeError, ValueError) as e:
                self._send_error(f"Invalid batch parameter: {e}", 400)
                return

            if not GEN_SEMAPHORE.acquire(blocking=False):
                self._send_error("A test generation job is already active. Please wait for it to complete.", 429)
                return

            cmd = [
                sys.executable,
                "-u",
                "batch_generate.py",
                "--provider", provider,
                "--concurrency", str(concurrency),
                "--coverage", str(coverage),
                "--retries", str(retries),
            ]
            if model_name:
                cmd.extend(["--model", model_name])
            if proj_name != "ALL":
                cmd.extend(["--project", proj_name])
            else:
                cmd.append("--all-projects")
            if resume:
                cmd.append("--resume")
            if force:
                cmd.append("--force")

            job_id = create_job()
            add_log(f"Launching batch test generation for project: {proj_name} (Model: {model_name})...", "sys")

            def run_batch() -> None:
                try:
                    proc = subprocess.Popen(
                        cmd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                    )
                    if proc.stdout:
                        for line in iter(proc.stdout.readline, ""):
                            if line.strip():
                                add_log(line.strip(), "info")
                        proc.stdout.close()
                    rc = proc.wait()
                    add_log(f"Batch generation completed with exit code {rc}.", "success" if rc == 0 else "warn")
                    finish_job(job_id, {
                        "status": "COMPLETED" if rc == 0 else "ERROR",
                        "returncode": rc,
                        "message": "Batch completed." if rc == 0 else f"Batch exited with code {rc} (see console logs).",
                    })
                except Exception as ex:
                    add_log(f"Batch execution failed: {ex}", "error")
                    finish_job(job_id, {"status": "ERROR", "message": str(ex)})
                finally:
                    GEN_SEMAPHORE.release()

            try:
                t = threading.Thread(target=run_batch, daemon=True)
                t.start()
            except Exception as ex:
                GEN_SEMAPHORE.release()
                finish_job(job_id, {"status": "ERROR", "message": str(ex)})
                self._send_error(f"Failed to start batch thread: {ex}", 500)
                return

            self._send_json({"status": "RUNNING", "job_id": job_id, "command": " ".join(cmd)})
            return

        else:
            self._send_error("Endpoint not found", 404)


def run_server(port: int = 5000) -> None:
    socketserver.TCPServer.allow_reuse_address = True
    server = socketserver.ThreadingTCPServer(("127.0.0.1", port), StudioHandler)
    server.daemon_threads = True
    add_log(f"C# TestGen Studio Server listening at http://127.0.0.1:{port}", "sys")
    print("=" * 70)
    print("  C# TESTGEN STUDIO - WEB UI SERVER RUNNING")
    print(f"  URL: http://127.0.0.1:{port}")
    print("=" * 70)
    server.serve_forever()


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="C# TestGen Studio Server")
    parser.add_argument("--port", type=int, default=5000, help="Port to run server on")
    parser.add_argument("pos_port", nargs="?", type=int, default=None, help="Optional positional port")
    cli_args = parser.parse_args()
    p = cli_args.pos_port or cli_args.port
    run_server(p)
