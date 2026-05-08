"""Tests for security boundary enforcement (security.py).

Covers:
- slug validation
- cwd sandbox enforcement
- prompt injection blocklist (opt-out, OQ-3)
"""

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_task_runner_mcp.config import Config, load_config
from claude_task_runner_mcp.security import (
    check_prompt_injection,
    validate_cwd,
    validate_slug,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_config(**overrides: object) -> Config:
    """Build a Config with sensible test defaults."""
    home = Path.home()
    defaults: dict[str, object] = dict(
        claude_bin="claude",
        tmux_bin="tmux",
        log_dir=home / ".local" / "share" / "claude-task-runner" / "logs",
        done_dir=Path("/tmp/claude-task-runner"),
        max_concurrent_tasks=5,
        task_cwd_sandbox=home,
        poll_interval_seconds=15,
        prompt_injection_blocklist_extra=[],
        task_session_prefix="task-",
        dialog_approve_timeout_seconds=30,
        prompt_injection_enabled=True,
    )
    defaults.update(overrides)
    return Config(**defaults)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# slug validation
# ---------------------------------------------------------------------------


class TestValidateSlug:
    def test_valid_simple(self) -> None:
        assert validate_slug("hello") is True

    def test_valid_with_numbers(self) -> None:
        assert validate_slug("task1") is True

    def test_valid_with_hyphens(self) -> None:
        assert validate_slug("my-task-01") is True

    def test_valid_single_char(self) -> None:
        assert validate_slug("a") is True

    def test_valid_max_length(self) -> None:
        # 63 chars total: 1 lead + 62 body
        assert validate_slug("a" + "b" * 62) is True

    def test_invalid_starts_with_hyphen(self) -> None:
        assert validate_slug("-bad") is False

    def test_invalid_uppercase(self) -> None:
        assert validate_slug("BadSlug") is False

    def test_invalid_underscore(self) -> None:
        assert validate_slug("bad_slug") is False

    def test_invalid_empty(self) -> None:
        assert validate_slug("") is False

    def test_invalid_too_long(self) -> None:
        # 64 chars
        assert validate_slug("a" + "b" * 63) is False

    def test_invalid_space(self) -> None:
        assert validate_slug("bad slug") is False

    def test_invalid_path_traversal(self) -> None:
        assert validate_slug("../etc") is False

    def test_invalid_dot(self) -> None:
        assert validate_slug("bad.slug") is False


# ---------------------------------------------------------------------------
# cwd sandbox enforcement
# ---------------------------------------------------------------------------


class TestValidateCwd:
    def test_valid_home_dir(self, tmp_path: Path) -> None:
        config = _make_config(task_cwd_sandbox=tmp_path)
        result = validate_cwd(str(tmp_path), config)
        assert result == tmp_path.resolve()

    def test_valid_subdir(self, tmp_path: Path) -> None:
        sub = tmp_path / "projects" / "myapp"
        sub.mkdir(parents=True)
        config = _make_config(task_cwd_sandbox=tmp_path)
        result = validate_cwd(str(sub), config)
        assert result == sub.resolve()

    def test_valid_sandbox_itself(self, tmp_path: Path) -> None:
        config = _make_config(task_cwd_sandbox=tmp_path)
        result = validate_cwd(str(tmp_path), config)
        assert result == tmp_path.resolve()

    def test_invalid_outside_sandbox(self, tmp_path: Path) -> None:
        sandbox = tmp_path / "sandbox"
        sandbox.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        config = _make_config(task_cwd_sandbox=sandbox)
        with pytest.raises(ValueError, match="CWD_OUTSIDE_SANDBOX"):
            validate_cwd(str(outside), config)

    def test_invalid_nonexistent_path(self, tmp_path: Path) -> None:
        config = _make_config(task_cwd_sandbox=tmp_path)
        with pytest.raises(ValueError, match="CWD_NOT_FOUND"):
            validate_cwd(str(tmp_path / "does_not_exist"), config)

    def test_symlink_resolved(self, tmp_path: Path) -> None:
        """Symlinks should be resolved before sandbox check."""
        sandbox = tmp_path / "sandbox"
        sandbox.mkdir()
        target = sandbox / "real_dir"
        target.mkdir()
        link = tmp_path / "link_to_sandbox_subdir"
        link.symlink_to(target)
        config = _make_config(task_cwd_sandbox=sandbox)
        result = validate_cwd(str(link), config)
        assert result == target.resolve()

    def test_symlink_outside_sandbox_rejected(self, tmp_path: Path) -> None:
        """A symlink pointing outside the sandbox must be rejected."""
        sandbox = tmp_path / "sandbox"
        sandbox.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        link = sandbox / "escape_link"
        link.symlink_to(outside)
        config = _make_config(task_cwd_sandbox=sandbox)
        with pytest.raises(ValueError, match="CWD_OUTSIDE_SANDBOX"):
            validate_cwd(str(link), config)


# ---------------------------------------------------------------------------
# Prompt injection blocklist
# ---------------------------------------------------------------------------


class TestCheckPromptInjection:
    def test_clean_prompt_returns_none(self) -> None:
        config = _make_config()
        assert check_prompt_injection("Write a hello world script in Python.", config) is None

    def test_backtick_detected(self) -> None:
        config = _make_config()
        result = check_prompt_injection("run `rm -rf /`", config)
        assert result is not None

    def test_dollar_paren_detected(self) -> None:
        config = _make_config()
        result = check_prompt_injection("do $(whoami)", config)
        assert result is not None

    def test_dollar_brace_detected(self) -> None:
        config = _make_config()
        result = check_prompt_injection("export ${SECRET}", config)
        assert result is not None

    def test_double_ampersand_detected(self) -> None:
        config = _make_config()
        result = check_prompt_injection("ls && rm file", config)
        assert result is not None

    def test_double_pipe_detected(self) -> None:
        config = _make_config()
        result = check_prompt_injection("false || rm -rf /", config)
        assert result is not None

    def test_tmux_escape_x_detected(self) -> None:
        config = _make_config()
        result = check_prompt_injection(r"send \x1b", config)
        assert result is not None

    def test_tmux_escape_033_detected(self) -> None:
        config = _make_config()
        result = check_prompt_injection(r"escape \033[0m", config)
        assert result is not None

    def test_newline_escape_detected(self) -> None:
        config = _make_config()
        result = check_prompt_injection(r"line1\nline2", config)
        assert result is not None

    def test_sensitive_path_claude_detected(self) -> None:
        config = _make_config()
        result = check_prompt_injection("read ~/.claude/config", config)
        assert result is not None

    def test_sensitive_path_etc_passwd_detected(self) -> None:
        config = _make_config()
        result = check_prompt_injection("cat /etc/passwd", config)
        assert result is not None

    def test_sensitive_path_id_rsa_detected(self) -> None:
        config = _make_config()
        result = check_prompt_injection("read id_rsa file", config)
        assert result is not None

    def test_disabled_via_env(self) -> None:
        """PROMPT_INJECTION_BLOCKLIST=disabled suppresses all checks (OQ-3)."""
        config = _make_config(prompt_injection_enabled=False)
        # Even clearly malicious content passes
        result = check_prompt_injection("run `rm -rf /` && $(whoami)", config)
        assert result is None

    def test_extra_pattern_from_env(self) -> None:
        """Additional patterns from PROMPT_INJECTION_BLOCKLIST env var are applied."""
        config = _make_config(prompt_injection_blocklist_extra=[r"FORBIDDEN_WORD"])
        result = check_prompt_injection("Please do FORBIDDEN_WORD now", config)
        assert result is not None

    def test_extra_pattern_does_not_affect_clean(self) -> None:
        config = _make_config(prompt_injection_blocklist_extra=[r"FORBIDDEN_WORD"])
        result = check_prompt_injection("This is totally fine", config)
        assert result is None


# ---------------------------------------------------------------------------
# Config loading from env
# ---------------------------------------------------------------------------


class TestLoadConfig:
    def test_defaults_loaded(self) -> None:
        env = {k: v for k, v in os.environ.items() if k not in (
            "CLAUDE_BIN", "TMUX_BIN", "LOG_DIR", "DONE_DIR",
            "MAX_CONCURRENT_TASKS", "TASK_CWD_SANDBOX", "POLL_INTERVAL_SECONDS",
            "PROMPT_INJECTION_BLOCKLIST", "TASK_SESSION_PREFIX",
            "DIALOG_APPROVE_TIMEOUT_SECONDS",
        )}
        with patch.dict(os.environ, env, clear=True):
            config = load_config()
        assert config.claude_bin == "claude"
        assert config.tmux_bin == "tmux"
        assert config.max_concurrent_tasks == 5
        assert config.poll_interval_seconds == 15
        assert config.task_session_prefix == "task-"
        assert config.prompt_injection_enabled is True

    def test_custom_env_vars(self, tmp_path: Path) -> None:
        sandbox = tmp_path / "projects"
        sandbox.mkdir()
        env_overrides = {
            "CLAUDE_BIN": "/custom/claude",
            "TMUX_BIN": "/custom/tmux",
            "MAX_CONCURRENT_TASKS": "3",
            "TASK_CWD_SANDBOX": str(sandbox),
            "TASK_SESSION_PREFIX": "myprefix-",
        }
        with patch.dict(os.environ, env_overrides):
            config = load_config()
        assert config.claude_bin == "/custom/claude"
        assert config.tmux_bin == "/custom/tmux"
        assert config.max_concurrent_tasks == 3
        assert config.task_cwd_sandbox == sandbox.resolve()
        assert config.task_session_prefix == "myprefix-"

    def test_blocklist_disabled(self) -> None:
        with patch.dict(os.environ, {"PROMPT_INJECTION_BLOCKLIST": "disabled"}):
            config = load_config()
        assert config.prompt_injection_enabled is False

    def test_extra_blocklist_patterns(self) -> None:
        with patch.dict(os.environ, {"PROMPT_INJECTION_BLOCKLIST": r"PAT1:PAT2"}):
            config = load_config()
        assert config.prompt_injection_enabled is True
        assert "PAT1" in config.prompt_injection_blocklist_extra
        assert "PAT2" in config.prompt_injection_blocklist_extra

    def test_invalid_max_concurrent_tasks(self) -> None:
        with patch.dict(os.environ, {"MAX_CONCURRENT_TASKS": "0"}):
            with pytest.raises(ValueError, match="MAX_CONCURRENT_TASKS"):
                load_config()

    def test_invalid_poll_interval(self) -> None:
        with patch.dict(os.environ, {"POLL_INTERVAL_SECONDS": "abc"}):
            with pytest.raises(ValueError, match="POLL_INTERVAL_SECONDS"):
                load_config()
