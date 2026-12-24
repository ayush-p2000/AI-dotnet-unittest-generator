"""
Compact, High-Signal Logger & Audit Trail for C# TestGen CLI
============================================================
- Console: single-line timestamped progress and crisp error summaries (no ASCII walls).
- Log file: concise timestamped session log in TESTGEN_LOG_DIR, Documents/Logs, or `.testgen_logs/`.
- Audit dir: full raw prompts, generated C# code, and eval JSONs written per iteration.
"""

import json
import logging
import os
import re
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
if sys.stderr and hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

_logger: Optional[logging.Logger] = None
_log_file_path: Optional[Path] = None
_interaction_log_file_path: Optional[Path] = None
_audit_dir: Optional[Path] = None
_active_logs_dir: Optional[Path] = None
_current_session_name: str = "testgen"


def _is_dir_writable(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".write_probe.tmp"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except Exception:
        return False


def get_logs_directory() -> Path:
    """Returns a writable logs directory (TESTGEN_LOG_DIR, Documents/Logs, local, or temp)."""
    global _active_logs_dir
    if _active_logs_dir and _is_dir_writable(_active_logs_dir):
        return _active_logs_dir

    candidates: List[Path] = []
    env_dir = os.environ.get("TESTGEN_LOG_DIR")
    if env_dir:
        candidates.append(Path(env_dir))

    user_profile = os.environ.get("USERPROFILE")
    docs_dir = (Path(user_profile) / "Documents") if user_profile else (Path.home() / "Documents")
    candidates.extend([
        docs_dir / "Logs",
        Path.cwd() / ".testgen_logs",
        Path(tempfile.gettempdir()) / "testgen_logs",
    ])
    for cand in candidates:
        if _is_dir_writable(cand):
            _active_logs_dir = cand
            return cand
    return Path(tempfile.gettempdir())


def get_audit_directory(session_name: Optional[str] = None) -> Path:
    """Returns directory for storing full prompt/code/eval audit artifacts."""
    global _audit_dir, _current_session_name
    sess = session_name or _current_session_name
    sanitized = re.sub(r'[\\/\s]+', "_", sess)
    audit_base = get_logs_directory() / "audit" / sanitized
    try:
        audit_base.mkdir(parents=True, exist_ok=True)
        _audit_dir = audit_base
        return audit_base
    except Exception:
        fallback = Path(tempfile.gettempdir()) / "testgen_logs" / "audit" / sanitized
        fallback.mkdir(parents=True, exist_ok=True)
        _audit_dir = fallback
        return fallback


def setup_logger(
    session_name: str = "testgen",
    log_level: int = logging.INFO,
    custom_log_dir: Optional[Path] = None,
) -> logging.Logger:
    """Initializes the compact console + timestamped file logger."""
    global _logger, _log_file_path, _interaction_log_file_path, _current_session_name, _active_logs_dir

    _current_session_name = session_name
    if custom_log_dir is not None and _is_dir_writable(custom_log_dir):
        _active_logs_dir = custom_log_dir

    logs_dir = custom_log_dir if (custom_log_dir and _is_dir_writable(custom_log_dir)) else get_logs_directory()
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    sanitized_session = re.sub(r'[\\/\s]+', "_", session_name)
    _log_file_path = logs_dir / f"{sanitized_session}_{timestamp}.log"
    _interaction_log_file_path = logs_dir / f"{sanitized_session}_interactions_{timestamp}.log"

    logger = logging.getLogger("testgen")
    logger.setLevel(log_level)
    for h in list(logger.handlers):
        try:
            h.close()
        except Exception:
            pass
    logger.handlers.clear()
    logger.propagate = False

    file_fmt = logging.Formatter("[%(asctime)s.%(msecs)03d] [%(levelname)-5s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    console_fmt = logging.Formatter("[%(asctime)s] [%(levelname)-5s] %(message)s", datefmt="%H:%M:%S")

    try:
        fh = logging.FileHandler(str(_log_file_path), mode="a", encoding="utf-8")
        fh.setLevel(log_level)
        fh.setFormatter(file_fmt)
        logger.addHandler(fh)
    except Exception as e:
        print(f"[WARN] Could not open log file '{_log_file_path}': {e}", file=sys.stderr)

    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(log_level)
    ch.setFormatter(console_fmt)
    logger.addHandler(ch)

    _logger = logger
    audit_dir = get_audit_directory(sanitized_session)
    logger.info(
        f"session={session_name} log={_log_file_path} "
        f"interactions={_interaction_log_file_path} audit={audit_dir}"
    )
    return logger


def get_logger() -> logging.Logger:
    global _logger
    if _logger is None:
        return setup_logger()
    return _logger


def get_current_log_file() -> Optional[Path]:
    return _log_file_path


def get_current_interaction_log_file() -> Optional[Path]:
    return _interaction_log_file_path


def log_model_interaction(
    agent: str,
    target: str,
    system_prompt: str,
    user_prompt: str,
    raw_response: str,
    outcome: str,
    model: str = "",
    elapsed_sec: float = 0.0,
    finish_reason: Optional[str] = None,
    usage: Optional[Dict[str, Optional[int]]] = None,
    attempt: str = "",
    error: str = "",
) -> Optional[Path]:
    """
    Appends a full, human-readable model <-> agent interaction record to a dedicated
    `*_interactions_*.log` file beside the main session log (never logs API keys/headers).
    """
    global _interaction_log_file_path
    try:
        if _interaction_log_file_path is None:
            logs_dir = get_logs_directory()
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            sanitized_session = re.sub(r'[\\/\s]+', "_", _current_session_name)
            _interaction_log_file_path = logs_dir / f"{sanitized_session}_interactions_{timestamp}.log"
        _interaction_log_file_path.parent.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        usage_str = json.dumps(usage, sort_keys=True) if usage is not None else "null"
        header = (
            f"{'=' * 80}\n"
            f"[{ts}] AGENT={agent} TARGET={target}"
            + (f" ATTEMPT={attempt}" if attempt else "")
            + "\n"
            f"MODEL={model or 'unknown'} ELAPSED={elapsed_sec:.2f}s "
            f"FINISH_REASON={finish_reason or 'null'} USAGE={usage_str}\n"
            f"PROMPT_CHARS={len(system_prompt or '') + len(user_prompt or '')} "
            f"RESPONSE_CHARS={len(raw_response or '')} OUTCOME={outcome}\n"
        )
        if error:
            header += f"ERROR={error}\n"
        entry = (
            header
            + f"{'-' * 34} SYSTEM PROMPT {'-' * 33}\n{(system_prompt or '').rstrip()}\n"
            + f"{'-' * 35} USER PROMPT {'-' * 34}\n{(user_prompt or '').rstrip()}\n"
            + f"{'-' * 34} MODEL RESPONSE {'-' * 32}\n{(raw_response or '').rstrip()}\n\n"
        )
        with _interaction_log_file_path.open("a", encoding="utf-8", errors="replace") as fh:
            fh.write(entry)
        return _interaction_log_file_path
    except Exception:
        return None


def format_line_ranges(lines: List[int]) -> str:
    if not lines:
        return "none"
    sorted_lines = sorted(set(lines))
    ranges: List[str] = []
    start = prev = sorted_lines[0]
    for line in sorted_lines[1:]:
        if line == prev + 1:
            prev = line
        else:
            ranges.append(str(start) if start == prev else f"{start}-{prev}")
            start = prev = line
    ranges.append(str(start) if start == prev else f"{start}-{prev}")
    return ", ".join(ranges)


def format_progress_bar(pct: float, width: int = 20) -> str:
    clamped = max(0.0, min(100.0, pct))
    filled = int(round(width * (clamped / 100.0)))
    return f"[{'#' * filled}{'-' * (width - filled)}] {clamped:.1f}%"


def log_banner(title: str, subtitle: Optional[str] = None, width: int = 76) -> None:
    logger = get_logger()
    msg = f"=== {title.upper()} ==="
    if subtitle:
        msg += f" | {subtitle}"
    logger.info(msg)


def _compact_error_line(text: str, max_len: int = 220) -> str:
    first = " | ".join(ln.strip() for ln in (text or "").splitlines() if ln.strip())
    return first[:max_len] + ("..." if len(first) > max_len else "")


def log_prompt_details(
    target_file: str,
    iteration: int,
    model_name: str,
    provider: str,
    system_prompt: str,
    user_prompt: str,
    est_tokens: int,
    session_name: Optional[str] = None,
) -> None:
    """Logs one concise prompt summary line and saves full untruncated prompt to audit dir."""
    logger = get_logger()
    stem = Path(target_file).stem
    prompt_file = get_audit_directory(session_name) / f"{stem}_iter_{iteration}_prompt.txt"
    try:
        prompt_file.write_text(
            f"MODEL: {provider.upper()} ({model_name})\n"
            f"TARGET: {target_file} | ITER: {iteration} | EST_TOKENS: {est_tokens}\n\n"
            f"=== SYSTEM PROMPT ===\n{system_prompt}\n\n"
            f"=== USER PROMPT ===\n{user_prompt}\n",
            encoding="utf-8",
        )
    except Exception as e:
        logger.debug(f"prompt audit write failed: {e}")

    logger.info(
        f"[PROMPT] {target_file} iter={iteration} model={model_name} "
        f"tokens~{est_tokens} chars={len(system_prompt) + len(user_prompt)} audit={prompt_file.name}"
    )


def log_ai_result_details(
    target_file: str,
    iteration: int,
    model_name: str,
    provider: str,
    generated_code: str,
    elapsed_sec: float,
    raw_response: Optional[str] = None,
    usage: Optional[Dict[str, Any]] = None,
    session_name: Optional[str] = None,
) -> None:
    """Logs concise AI response metrics and saves full generated code to audit dir."""
    logger = get_logger()
    stem = Path(target_file).stem
    code_file = get_audit_directory(session_name) / f"{stem}_iter_{iteration}_tests.cs"
    try:
        code_file.write_text(
            f"// {provider}: {model_name} | {elapsed_sec:.2f}s | {target_file} iter={iteration}\n\n"
            + generated_code,
            encoding="utf-8",
        )
    except Exception as e:
        logger.debug(f"code audit write failed: {e}")

    test_methods = re.findall(
        r"\[(?:Fact|Theory)\](?:\s*\[[^\]]+\])*\s*public\s+(?:async\s+Task|void)\s+([A-Za-z0-9_]+)",
        generated_code,
    )
    tok_info = ""
    if usage:
        tok_info = f" tok={usage.get('prompt_tokens', '?')}+{usage.get('completion_tokens', '?')}"
    logger.info(
        f"[LLM OK] {target_file} iter={iteration} {elapsed_sec:.1f}s "
        f"lines={len(generated_code.splitlines())} tests={len(test_methods)}{tok_info} audit={code_file.name}"
    )
    if not test_methods and generated_code.strip():
        logger.warning(f"[LLM WARN] {target_file} iter={iteration}: 0 [Fact]/[Theory] methods detected")


def log_critic_evaluation(
    target_file: str,
    iteration: int,
    eval_result: Dict[str, Any],
    target_coverage_pct: float = 90.0,
    session_name: Optional[str] = None,
) -> None:
    """Logs concise one-line Critic summary + exact error lines when failing, saving full JSON to audit dir."""
    logger = get_logger()
    stem = Path(target_file).stem
    status = eval_result.get("status", "UNKNOWN")
    passed = bool(eval_result.get("passed", False))
    target_met = bool(eval_result.get("target_met", False))
    cov_pct = float(eval_result.get("coverage_pct", 0.0))
    total_lines = int(eval_result.get("total_lines", 0))
    covered_lines = int(eval_result.get("covered_lines", 0))
    uncovered = eval_result.get("uncovered_lines") or []
    tc = eval_result.get("test_counts") or {}
    compile_errors = eval_result.get("compile_errors") or []
    test_failures = eval_result.get("test_failures") or []

    cov_str = f"{cov_pct:.1f}% ({covered_lines}/{total_lines})" if total_lines > 0 else f"{cov_pct:.1f}%"
    tests_str = f"{tc.get('passed', 0)}/{tc.get('total', 0)} pass"
    if tc.get("failed", 0):
        tests_str += f", {tc['failed']} fail"
    uncov_str = f" unhit={format_line_ranges(uncovered[:20])}" if uncovered and not target_met else ""

    level_fn = logger.info if (target_met or status == "LOW_COVERAGE") else logger.warning
    level_fn(
        f"[CRITIC] {target_file} iter={iteration} status={status} "
        f"cov={cov_str} target>={target_coverage_pct:.0f}% tests=[{tests_str}]{uncov_str}"
    )

    for err in compile_errors[:10]:
        logger.error(f"  [BUILD] {_compact_error_line(err)}")
    if len(compile_errors) > 10:
        logger.error(f"  [BUILD] ... (+{len(compile_errors) - 10} more compile error(s) in audit JSON)")

    for fail in test_failures[:5]:
        logger.error(f"  [FAIL ] {_compact_error_line(fail)}")
    if len(test_failures) > 5:
        logger.error(f"  [FAIL ] ... (+{len(test_failures) - 5} more failure(s) in audit JSON)")

    try:
        eval_file = get_audit_directory(session_name) / f"{stem}_iter_{iteration}_eval.json"
        eval_file.write_text(
            json.dumps(
                {
                    "target_file": target_file,
                    "iteration": iteration,
                    "timestamp": datetime.now().isoformat(),
                    "status": status,
                    "passed": passed,
                    "target_met": target_met,
                    "coverage_pct": cov_pct,
                    "target_coverage_pct": target_coverage_pct,
                    "total_lines": total_lines,
                    "covered_lines": covered_lines,
                    "uncovered_lines": uncovered,
                    "test_counts": tc,
                    "compile_errors": compile_errors,
                    "test_failures": test_failures,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    except Exception as e:
        logger.debug(f"eval audit write failed: {e}")


def log_file_final_summary(
    target_file: str,
    test_file_path: str,
    status: str,
    initial_cov: float,
    final_cov: float,
    iterations_used: int,
    duration_sec: float,
    target_coverage_pct: float = 90.0,
) -> None:
    """Logs one compact final result line per file."""
    logger = get_logger()
    delta = final_cov - initial_cov
    logger.info(
        f"[DONE  ] {target_file} status={status} cov={initial_cov:.1f}%->{final_cov:.1f}% "
        f"({delta:+.1f}%, target>={target_coverage_pct:.0f}%) iters={iterations_used} "
        f"time={duration_sec:.1f}s out={test_file_path}"
    )
