"""Core tmux session lifecycle management.

Handles:
- Session launch with dialog auto-approval sequence (ported from run-task.sh)
- Background asyncio monitor task (done-file polling, timeout warning, auto-kill)
- Log file creation and structured append (OQ-2: timestamp-based naming + latest symlink)
- kill_task (OQ-1: removes done file even for auto_kill=False sessions)
- Status derivation from filesystem + tmux state (§6.3)
- Concurrency counter (§4.2)
"""

import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .config import Config

# ---------------------------------------------------------------------------
# Concurrency counter (in-memory, reset on server restart per §4.2)
# ---------------------------------------------------------------------------

_active_sessions: set[str] = set()


def _register_session(slug: str) -> None:
    _active_sessions.add(slug)


def _unregister_session(slug: str) -> None:
    _active_sessions.discard(slug)


def active_session_count() -> int:
    return len(_active_sessions)


# ---------------------------------------------------------------------------
# tmux helpers
# ---------------------------------------------------------------------------


def _tmux(config: Config, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run a tmux command, with TMUX env unset to allow tmux-in-tmux (§4.3)."""
    env = os.environ.copy()
    env["TMUX"] = ""
    return subprocess.run(
        [config.tmux_bin, *args],
        capture_output=True,
        text=True,
        env=env,
        check=check,
    )


def session_exists(slug: str, config: Config) -> bool:
    """Return True if a tmux session named `{prefix}{slug}` currently exists."""
    session_name = config.task_session_prefix + slug
    result = _tmux(config, "has-session", "-t", session_name, check=False)
    return result.returncode == 0


def capture_pane(slug: str, config: Config) -> str:
    """Capture the current pane content of the session for *slug*."""
    session_name = config.task_session_prefix + slug
    result = _tmux(config, "capture-pane", "-t", session_name, "-p", check=False)
    return result.stdout if result.returncode == 0 else ""


def kill_session(slug: str, config: Config) -> bool:
    """Kill the tmux session for *slug*. Returns True if session was killed."""
    session_name = config.task_session_prefix + slug
    result = _tmux(config, "kill-session", "-t", session_name, check=False)
    return result.returncode == 0


# ---------------------------------------------------------------------------
# Filesystem helpers
# ---------------------------------------------------------------------------


def done_file_path(slug: str, config: Config) -> Path:
    return config.done_dir / f"{slug}.done"


def _make_log_path(slug: str, config: Config) -> Path:
    """Generate a timestamped log path and create the latest symlink (OQ-2)."""
    config.log_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    log_file = config.log_dir / f"{ts}-{slug}.md"
    return log_file


def _update_latest_symlink(slug: str, log_file: Path, config: Config) -> None:
    """Maintain a `latest-{slug}.md` symlink pointing to *log_file* (OQ-2)."""
    symlink = config.log_dir / f"latest-{slug}.md"
    if symlink.is_symlink() or symlink.exists():
        symlink.unlink()
    symlink.symlink_to(log_file)


def find_latest_log(slug: str, config: Config) -> Optional[Path]:
    """Return the path of the latest log file for *slug*, or None if not found."""
    # Prefer the latest symlink
    symlink = config.log_dir / f"latest-{slug}.md"
    if symlink.is_symlink():
        target = symlink.resolve()
        if target.exists():
            return target

    # Fall back to globbing
    if not config.log_dir.exists():
        return None
    candidates = sorted(config.log_dir.glob(f"*-{slug}.md"))
    return candidates[-1] if candidates else None


# ---------------------------------------------------------------------------
# Log writing
# ---------------------------------------------------------------------------


def _write_log_header(
    log_file: Path,
    slug: str,
    cwd: str,
    prompt: str,
    auto_kill: bool,
    timeout_seconds: int,
    started_at: str,
) -> None:
    """Write the structured Markdown header to the log file (§6.2)."""
    auto_kill_str = str(auto_kill).lower()
    content = (
        f"# Task: {slug}\n\n"
        f"- **Started**: {started_at}\n"
        f"- **cwd**: {cwd}\n"
        f"- **mode**: auto_kill={auto_kill_str}\n"
        f"- **timeout**: {timeout_seconds}s\n"
        f"- **prompt**: {prompt}\n\n"
        "---\n\n"
    )
    log_file.write_text(content, encoding="utf-8")


def _append_log(log_file: Path, text: str) -> None:
    with log_file.open("a", encoding="utf-8") as f:
        f.write(text)


def _append_completion(log_file: Path, pane_content: str, ended_at: str) -> None:
    """Append the completion section to the log file (§6.2)."""
    text = (
        "## Pane content at completion\n"
        "```\n"
        f"{pane_content}\n"
        "```\n\n"
        f"- **Ended**: {ended_at} (task complete)\n"
    )
    _append_log(log_file, text)


def _append_timeout(log_file: Path, pane_content: str, timeout_seconds: int, warned_at: str) -> None:
    """Append a timeout warning section to the log file (§6.2)."""
    text = (
        f"## Timeout exceeded ({timeout_seconds}s)\n"
        "```\n"
        f"{pane_content}\n"
        "```\n\n"
        f"- **Warning**: {warned_at} timeout exceeded. Session is still running; kill manually.\n"
    )
    _append_log(log_file, text)


def _append_kill(log_file: Path, pane_content: str, killed_at: str, reason: str) -> None:
    """Append a kill entry to the log file (§6.2)."""
    reason_str = reason if reason else "no reason given"
    text = (
        f"## Killed at {killed_at} — reason: {reason_str}\n"
        "```\n"
        f"{pane_content}\n"
        "```\n"
    )
    _append_log(log_file, text)


# ---------------------------------------------------------------------------
# Dialog auto-approval sequence (ported from run-task.sh)
# ---------------------------------------------------------------------------


def _send_keys(slug: str, config: Config, keys: str, literal: bool = False) -> None:
    """Send keys to the tmux session. Uses -l for literal mode when requested."""
    session_name = config.task_session_prefix + slug
    args = ["send-keys", "-t", session_name]
    if literal:
        args.append("-l")
    args.append(keys)
    _tmux(config, *args, check=False)


def _await_dialog(slug: str, config: Config, pattern: str, timeout: int) -> bool:
    """Poll the pane until *pattern* appears in content, up to *timeout* seconds.

    Returns True if the pattern was found, False on timeout.
    """
    compiled = re.compile(pattern, re.IGNORECASE)
    for _ in range(timeout):
        pane = capture_pane(slug, config)
        if compiled.search(pane):
            return True
        time.sleep(1)
    return False


def _approve_startup_dialogs(slug: str, config: Config) -> None:
    """Send the Enter / Down / Enter sequence to dismiss startup dialogs.

    Mirrors the dialog-approval logic from run-task.sh:
    1. Wait for workspace trust prompt (up to dialog_approve_timeout_seconds)
       then press Enter.
    2. Wait for bypass-permissions prompt (up to 15 s) then press Down + Enter.
    """
    timeout = config.dialog_approve_timeout_seconds

    # Workspace trust dialog
    _await_dialog(slug, config, "trust", timeout)
    _send_keys(slug, config, "Enter")
    time.sleep(2)

    # Bypass-permissions / dangerously-skip dialog
    _await_dialog(slug, config, r"bypass|dangerously|accept", 15)
    _send_keys(slug, config, "Down")
    time.sleep(1)
    _send_keys(slug, config, "Enter")
    time.sleep(3)


def _deliver_prompt(slug: str, config: Config, full_prompt: str) -> None:
    """Deliver the full prompt to the session using literal send-keys.

    Uses the two-stage send from run-task.sh: send text in literal mode,
    pause, then send Enter as a separate keypress.  Retries up to 3 times
    if the input buffer still shows the prompt text (bracketed-paste quirk).
    """
    _send_keys(slug, config, full_prompt, literal=True)
    time.sleep(0.3)
    _send_keys(slug, config, "Enter")

    # Retry logic: check if prompt is stuck in input buffer (last 6 lines)
    for attempt in range(1, 4):
        time.sleep(0.5)
        pane = capture_pane(slug, config)
        lines = pane.splitlines()[-6:]
        stuck = any(
            line.startswith("❯ ") and line[2:].strip()
            for line in lines
        )
        if not stuck:
            break
        _send_keys(slug, config, "Enter")


# ---------------------------------------------------------------------------
# Task launch
# ---------------------------------------------------------------------------


class TaskLaunchError(Exception):
    """Raised when a task cannot be launched, with an error code attribute."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail


def launch_task(
    slug: str,
    cwd: str,
    prompt: str,
    config: Config,
    timeout_seconds: int = 1800,
    auto_kill: bool = True,
) -> tuple[str, Path, Path, str]:
    """Launch a background Claude Code session and start the background monitor.

    Returns (session_name, log_path, done_file_path, started_at_iso).

    Raises TaskLaunchError on failure.

    NOTE: This function calls blocking subprocess and time.sleep — it is
    designed to be called from a thread pool executor from async context
    (see tools.py).  Real tmux interaction is not covered by unit tests;
    the subprocess calls are monkeypatched in tests.
    """
    # --- Pre-flight checks ---
    if shutil.which(config.tmux_bin) is None and not Path(config.tmux_bin).is_file():
        raise TaskLaunchError("TMUX_UNAVAILABLE", f"{config.tmux_bin!r} not found")
    if shutil.which(config.claude_bin) is None and not Path(config.claude_bin).is_file():
        raise TaskLaunchError("CLAUDE_UNAVAILABLE", f"{config.claude_bin!r} not found")

    # Concurrency cap
    if active_session_count() >= config.max_concurrent_tasks:
        raise TaskLaunchError(
            "CONCURRENCY_LIMIT_REACHED",
            f"max {config.max_concurrent_tasks} concurrent tasks",
        )

    # Duplicate session check
    if session_exists(slug, config):
        raise TaskLaunchError(
            "SESSION_ALREADY_RUNNING",
            f"tmux session {config.task_session_prefix + slug!r} already exists",
        )

    # Log directory writable?
    config.log_dir.mkdir(parents=True, exist_ok=True)
    if not os.access(config.log_dir, os.W_OK):
        raise TaskLaunchError("LOG_DIR_UNWRITABLE", str(config.log_dir))

    # Done dir
    config.done_dir.mkdir(parents=True, exist_ok=True)

    # Clean up stale done file from a previous run of same slug
    done_fp = done_file_path(slug, config)
    done_fp.unlink(missing_ok=True)

    # Log file (OQ-2: timestamped filename + latest symlink)
    log_file = _make_log_path(slug, config)
    started_at = datetime.now(timezone.utc).isoformat()
    _write_log_header(log_file, slug, cwd, prompt, auto_kill, timeout_seconds, started_at)
    _update_latest_symlink(slug, log_file, config)

    # Build the full prompt with completion instruction (only for auto_kill mode)
    if auto_kill:
        full_prompt = (
            f"{prompt}\n\n"
            "After all work is complete, as the final step run this Bash command:\n"
            f"touch {done_fp}"
        )
    else:
        full_prompt = prompt

    # Start tmux session
    session_name = config.task_session_prefix + slug
    env = os.environ.copy()
    env["TMUX"] = ""
    result = subprocess.run(
        [
            config.tmux_bin,
            "new-session", "-d",
            "-s", session_name,
            "-c", cwd,
            f"{config.claude_bin} --dangerously-skip-permissions",
        ],
        capture_output=True,
        text=True,
        env=env,
    )
    if result.returncode != 0:
        raise TaskLaunchError(
            "LAUNCH_FAILED",
            f"tmux new-session failed: {result.stderr.strip()}",
        )

    _register_session(slug)

    # Auto-approve startup dialogs
    _approve_startup_dialogs(slug, config)

    # Deliver the prompt
    _deliver_prompt(slug, config, full_prompt)

    # Start background monitor as a daemon thread (mirrors the background
    # subshell in run-task.sh).  daemon=True means the monitor does not
    # prevent process exit if the MCP server is killed.
    monitor_thread = threading.Thread(
        target=_run_monitor,
        args=(slug, log_file, done_fp, auto_kill, timeout_seconds, config),
        daemon=True,
        name=f"monitor-{slug}",
    )
    monitor_thread.start()

    return session_name, log_file, done_fp, started_at


# ---------------------------------------------------------------------------
# Background monitor (runs in thread pool, mirrors run-task.sh subshell)
# ---------------------------------------------------------------------------


def _run_monitor(
    slug: str,
    log_file: Path,
    done_fp: Path,
    auto_kill: bool,
    timeout_seconds: int,
    config: Config,
) -> None:
    """Background monitor thread: poll done file, handle timeout, auto-kill.

    Mirrors the background subshell in run-task.sh.  This function blocks
    the thread it runs on; it is called via run_in_executor.
    """
    elapsed = 0
    interval = config.poll_interval_seconds

    # Initial wait before first poll (mirrors run-task.sh sleep 30)
    time.sleep(30)
    elapsed = 30

    while elapsed < timeout_seconds:
        time.sleep(interval)
        elapsed += interval

        # Check if session still exists
        if not session_exists(slug, config):
            _append_log(
                log_file,
                f"\n- **Ended**: {datetime.now(timezone.utc).isoformat()} (session exited naturally)\n",
            )
            _unregister_session(slug)
            return

        # Auto-kill mode: check for done file
        if auto_kill and done_fp.exists():
            pane = capture_pane(slug, config)
            ended_at = datetime.now(timezone.utc).isoformat()
            _append_completion(log_file, pane, ended_at)
            done_fp.unlink(missing_ok=True)
            kill_session(slug, config)
            _unregister_session(slug)
            return

    # Timeout reached: warn but do NOT kill (per DESIGN.md §3.1)
    if session_exists(slug, config):
        pane = capture_pane(slug, config)
        warned_at = datetime.now(timezone.utc).isoformat()
        _append_timeout(log_file, pane, timeout_seconds, warned_at)
        # Session stays alive; caller must use kill_task if they want to stop it.
        # We still unregister from the active counter so the concurrency cap
        # doesn't block new tasks indefinitely after a timed-out session.
        _unregister_session(slug)


# ---------------------------------------------------------------------------
# kill_task
# ---------------------------------------------------------------------------


def kill_task(slug: str, config: Config, reason: str = "") -> tuple[str, Optional[Path]]:
    """Kill the tmux session for *slug*, capture pane into log, clean done file.

    Returns (status, log_path) where status is 'killed' or 'not_found'.

    OQ-1: done file is removed even for auto_kill=False sessions.
    """
    log_file = find_latest_log(slug, config)

    if not session_exists(slug, config):
        return "not_found", log_file

    # Capture pane before killing
    pane = capture_pane(slug, config)
    killed_at = datetime.now(timezone.utc).isoformat()

    if log_file:
        _append_kill(log_file, pane, killed_at, reason)

    # OQ-1: remove done file regardless of auto_kill setting
    done_fp = done_file_path(slug, config)
    done_fp.unlink(missing_ok=True)

    success = kill_session(slug, config)
    _unregister_session(slug)

    if not success:
        raise TaskLaunchError("KILL_FAILED", f"tmux kill-session failed for {slug!r}")

    return "killed", log_file


# ---------------------------------------------------------------------------
# get_task_status (§6.3)
# ---------------------------------------------------------------------------


def get_status(slug: str, config: Config) -> dict[str, object]:
    """Derive task status from tmux state + log file content (§6.3).

    Priority order:
    1. tmux session exists + done file absent → running
    2. tmux session exists + done file present → running (transitioning)
    3. log contains completion entry → done
    4. log contains timeout entry (no completion) → timed_out
    5. log contains kill entry → killed
    6. none of the above → not_found
    """
    log_file = find_latest_log(slug, config)
    done_fp = done_file_path(slug, config)
    alive = session_exists(slug, config)
    session_name: Optional[str] = config.task_session_prefix + slug if alive else None

    # Read log content for pattern matching
    log_content = ""
    if log_file and log_file.exists():
        try:
            log_content = log_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass

    elapsed: Optional[int] = None
    # Attempt to compute elapsed from log started timestamp
    if log_content:
        m = re.search(r"\*\*Started\*\*:\s*(\S+)", log_content)
        if m:
            try:
                started = datetime.fromisoformat(m.group(1))
                elapsed = int((datetime.now(timezone.utc) - started).total_seconds())
            except (ValueError, OverflowError):
                pass

    if alive:
        return {
            "slug": slug,
            "status": "running",
            "session_name": session_name,
            "elapsed_seconds": elapsed,
            "log_path": str(log_file) if log_file else None,
        }

    if log_content:
        if "## Pane content at completion" in log_content or "(task complete)" in log_content:
            return {
                "slug": slug,
                "status": "done",
                "session_name": None,
                "elapsed_seconds": elapsed,
                "log_path": str(log_file),
            }
        if "## Timeout exceeded" in log_content and "## Pane content at completion" not in log_content:
            return {
                "slug": slug,
                "status": "timed_out",
                "session_name": None,
                "elapsed_seconds": elapsed,
                "log_path": str(log_file),
            }
        if "## Killed at" in log_content:
            return {
                "slug": slug,
                "status": "killed",
                "session_name": None,
                "elapsed_seconds": elapsed,
                "log_path": str(log_file),
            }

    return {
        "slug": slug,
        "status": "not_found",
        "session_name": None,
        "elapsed_seconds": None,
        "log_path": None,
    }


# ---------------------------------------------------------------------------
# get_task_log (§3.3)
# ---------------------------------------------------------------------------


def get_log(slug: str, config: Config, max_bytes: int = 32768) -> dict[str, object]:
    """Read and return the tail of the log file for *slug*.

    Raises TaskLaunchError on LOG_NOT_FOUND or LOG_READ_ERROR.
    """
    log_file = find_latest_log(slug, config)
    if log_file is None or not log_file.exists():
        raise TaskLaunchError("LOG_NOT_FOUND", f"no log file found for slug {slug!r}")

    try:
        file_size = log_file.stat().st_size
        with log_file.open("rb") as f:
            if file_size > max_bytes:
                f.seek(-max_bytes, 2)  # seek from end
                raw = f.read(max_bytes)
                truncated = True
            else:
                raw = f.read()
                truncated = False
        content = raw.decode("utf-8", errors="replace")
    except OSError as exc:
        raise TaskLaunchError("LOG_READ_ERROR", str(exc)) from exc

    return {
        "slug": slug,
        "log_path": str(log_file),
        "content": content,
        "truncated_at_start": truncated,
        "file_size_bytes": file_size,
    }
