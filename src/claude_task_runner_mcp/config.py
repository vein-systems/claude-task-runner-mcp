"""Configuration loaded from environment variables.

All configuration is via environment variables; no config file is required.
The server is usable with minimal setup — only CLAUDE_BIN and TMUX_BIN need
pointing at non-PATH locations if the defaults do not apply.
"""

import os
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Config:
    """Immutable configuration snapshot read from the environment at startup."""

    claude_bin: str
    tmux_bin: str
    log_dir: Path
    done_dir: Path
    max_concurrent_tasks: int
    task_cwd_sandbox: Path
    poll_interval_seconds: int
    prompt_injection_blocklist_extra: list[str]
    task_session_prefix: str
    dialog_approve_timeout_seconds: int
    prompt_injection_enabled: bool


def load_config() -> Config:
    """Read configuration from environment variables and apply defaults.

    Returns a fully-resolved Config.  Paths are *not* created here; that
    happens lazily on first use so that importing this module has no
    filesystem side effects.
    """
    home = Path.home()

    log_dir = Path(
        os.environ.get(
            "LOG_DIR",
            str(home / ".local" / "share" / "claude-task-runner" / "logs"),
        )
    )
    done_dir = Path(os.environ.get("DONE_DIR", "/tmp/claude-task-runner"))
    task_cwd_sandbox = Path(
        os.environ.get("TASK_CWD_SANDBOX", str(home))
    ).resolve()

    max_concurrent_tasks_raw = os.environ.get("MAX_CONCURRENT_TASKS", "5")
    try:
        max_concurrent_tasks = int(max_concurrent_tasks_raw)
        if max_concurrent_tasks < 1:
            raise ValueError
    except ValueError:
        raise ValueError(
            f"MAX_CONCURRENT_TASKS must be a positive integer, got: {max_concurrent_tasks_raw!r}"
        )

    poll_interval_raw = os.environ.get("POLL_INTERVAL_SECONDS", "15")
    try:
        poll_interval_seconds = int(poll_interval_raw)
        if poll_interval_seconds < 1:
            raise ValueError
    except ValueError:
        raise ValueError(
            f"POLL_INTERVAL_SECONDS must be a positive integer, got: {poll_interval_raw!r}"
        )

    dialog_timeout_raw = os.environ.get("DIALOG_APPROVE_TIMEOUT_SECONDS", "30")
    try:
        dialog_approve_timeout_seconds = int(dialog_timeout_raw)
        if dialog_approve_timeout_seconds < 1:
            raise ValueError
    except ValueError:
        raise ValueError(
            f"DIALOG_APPROVE_TIMEOUT_SECONDS must be a positive integer, got: {dialog_timeout_raw!r}"
        )

    # Extra blocklist entries from env: colon-separated regex patterns
    blocklist_env = os.environ.get("PROMPT_INJECTION_BLOCKLIST", "")
    prompt_injection_enabled = blocklist_env.strip().lower() != "disabled"
    if prompt_injection_enabled and blocklist_env.strip():
        prompt_injection_blocklist_extra = [
            p for p in blocklist_env.split(":") if p.strip()
        ]
    else:
        prompt_injection_blocklist_extra = []

    return Config(
        claude_bin=os.environ.get("CLAUDE_BIN", "claude"),
        tmux_bin=os.environ.get("TMUX_BIN", "tmux"),
        log_dir=log_dir,
        done_dir=done_dir,
        max_concurrent_tasks=max_concurrent_tasks,
        task_cwd_sandbox=task_cwd_sandbox,
        poll_interval_seconds=poll_interval_seconds,
        prompt_injection_blocklist_extra=prompt_injection_blocklist_extra,
        task_session_prefix=os.environ.get("TASK_SESSION_PREFIX", "task-"),
        dialog_approve_timeout_seconds=dialog_approve_timeout_seconds,
        prompt_injection_enabled=prompt_injection_enabled,
    )
