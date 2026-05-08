"""Tests for MCP tool handlers (tools.py).

Tests the _dispatch() routing and individual _handle_* functions in isolation.
Runner and security functions are monkeypatched so no tmux is invoked.
"""

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch, AsyncMock

import pytest

from claude_task_runner_mcp.config import Config
from claude_task_runner_mcp.runner import TaskLaunchError
from claude_task_runner_mcp.tools import _dispatch


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def tmp_config(tmp_path: Path) -> Config:
    return Config(
        claude_bin="claude",
        tmux_bin="tmux",
        log_dir=tmp_path / "logs",
        done_dir=tmp_path / "done",
        max_concurrent_tasks=5,
        task_cwd_sandbox=tmp_path,
        poll_interval_seconds=15,
        prompt_injection_blocklist_extra=[],
        task_session_prefix="task-",
        dialog_approve_timeout_seconds=30,
        prompt_injection_enabled=True,
    )


def run(coro: Any) -> Any:
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# run_task
# ---------------------------------------------------------------------------


class TestRunTask:
    def test_invalid_slug_returns_error(self, tmp_config: Config) -> None:
        result = run(_dispatch("run_task", {"slug": "BAD SLUG", "cwd": "/tmp", "prompt": "hi"}, tmp_config))
        assert result["error"]["code"] == "SLUG_INVALID"

    def test_prompt_too_long_returns_error(self, tmp_config: Config) -> None:
        result = run(_dispatch(
            "run_task",
            {"slug": "ok-slug", "cwd": "/tmp", "prompt": "x" * 8001},
            tmp_config,
        ))
        assert result["error"]["code"] == "PROMPT_TOO_LONG"

    def test_cwd_not_found_returns_error(self, tmp_config: Config) -> None:
        result = run(_dispatch(
            "run_task",
            {"slug": "ok-slug", "cwd": "/nonexistent/path/xyz", "prompt": "do it"},
            tmp_config,
        ))
        assert result["error"]["code"] == "CWD_NOT_FOUND"

    def test_cwd_outside_sandbox_returns_error(self, tmp_path: Path) -> None:
        sandbox = tmp_path / "sandbox"
        sandbox.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        config = Config(
            claude_bin="claude",
            tmux_bin="tmux",
            log_dir=tmp_path / "logs",
            done_dir=tmp_path / "done",
            max_concurrent_tasks=5,
            task_cwd_sandbox=sandbox,
            poll_interval_seconds=15,
            prompt_injection_blocklist_extra=[],
            task_session_prefix="task-",
            dialog_approve_timeout_seconds=30,
            prompt_injection_enabled=True,
        )
        result = run(_dispatch(
            "run_task",
            {"slug": "ok-slug", "cwd": str(outside), "prompt": "do it"},
            config,
        ))
        assert result["error"]["code"] == "CWD_OUTSIDE_SANDBOX"

    def test_prompt_injection_returns_error(self, tmp_path: Path) -> None:
        config = Config(
            claude_bin="claude",
            tmux_bin="tmux",
            log_dir=tmp_path / "logs",
            done_dir=tmp_path / "done",
            max_concurrent_tasks=5,
            task_cwd_sandbox=tmp_path,
            poll_interval_seconds=15,
            prompt_injection_blocklist_extra=[],
            task_session_prefix="task-",
            dialog_approve_timeout_seconds=30,
            prompt_injection_enabled=True,
        )
        result = run(_dispatch(
            "run_task",
            {"slug": "ok-slug", "cwd": str(tmp_path), "prompt": "run `rm -rf /`"},
            config,
        ))
        assert result["error"]["code"] == "PROMPT_INJECTION_SUSPECTED"

    def test_launch_failure_propagated(self, tmp_path: Path) -> None:
        config = Config(
            claude_bin="claude",
            tmux_bin="tmux",
            log_dir=tmp_path / "logs",
            done_dir=tmp_path / "done",
            max_concurrent_tasks=5,
            task_cwd_sandbox=tmp_path,
            poll_interval_seconds=15,
            prompt_injection_blocklist_extra=[],
            task_session_prefix="task-",
            dialog_approve_timeout_seconds=30,
            prompt_injection_enabled=True,
        )
        with patch(
            "claude_task_runner_mcp.tools.launch_task",
            side_effect=TaskLaunchError("TMUX_UNAVAILABLE", "tmux not found"),
        ):
            result = run(_dispatch(
                "run_task",
                {"slug": "ok-slug", "cwd": str(tmp_path), "prompt": "do work"},
                config,
            ))
        assert result["error"]["code"] == "TMUX_UNAVAILABLE"

    def test_success_returns_session_metadata(self, tmp_path: Path) -> None:
        config = Config(
            claude_bin="claude",
            tmux_bin="tmux",
            log_dir=tmp_path / "logs",
            done_dir=tmp_path / "done",
            max_concurrent_tasks=5,
            task_cwd_sandbox=tmp_path,
            poll_interval_seconds=15,
            prompt_injection_blocklist_extra=[],
            task_session_prefix="task-",
            dialog_approve_timeout_seconds=30,
            prompt_injection_enabled=True,
        )
        with patch(
            "claude_task_runner_mcp.tools.launch_task",
            return_value=(
                "task-ok-slug",
                Path("/tmp/logs/2026-01-01_120000-ok-slug.md"),
                Path("/tmp/done/ok-slug.done"),
                "2026-01-01T12:00:00+00:00",
            ),
        ):
            result = run(_dispatch(
                "run_task",
                {"slug": "ok-slug", "cwd": str(tmp_path), "prompt": "do work"},
                config,
            ))
        assert result["session_name"] == "task-ok-slug"
        assert "log_path" in result
        assert "done_file_path" in result
        assert result["started_at"] == "2026-01-01T12:00:00+00:00"


# ---------------------------------------------------------------------------
# get_task_status
# ---------------------------------------------------------------------------


class TestGetTaskStatus:
    def test_invalid_slug(self, tmp_config: Config) -> None:
        result = run(_dispatch("get_task_status", {"slug": "INVALID!"}, tmp_config))
        assert result["error"]["code"] == "SLUG_INVALID"

    def test_returns_status_dict(self, tmp_config: Config) -> None:
        expected = {
            "slug": "my-task",
            "status": "running",
            "session_name": "task-my-task",
            "elapsed_seconds": 42,
            "log_path": "/tmp/logs/file.md",
        }
        with patch("claude_task_runner_mcp.tools.get_status", return_value=expected):
            result = run(_dispatch("get_task_status", {"slug": "my-task"}, tmp_config))
        assert result["status"] == "running"
        assert result["slug"] == "my-task"

    def test_not_found_status(self, tmp_config: Config) -> None:
        expected = {
            "slug": "ghost-task",
            "status": "not_found",
            "session_name": None,
            "elapsed_seconds": None,
            "log_path": None,
        }
        with patch("claude_task_runner_mcp.tools.get_status", return_value=expected):
            result = run(_dispatch("get_task_status", {"slug": "ghost-task"}, tmp_config))
        assert result["status"] == "not_found"


# ---------------------------------------------------------------------------
# get_task_log
# ---------------------------------------------------------------------------


class TestGetTaskLog:
    def test_invalid_slug(self, tmp_config: Config) -> None:
        result = run(_dispatch("get_task_log", {"slug": "BAD!"}, tmp_config))
        assert result["error"]["code"] == "SLUG_INVALID"

    def test_max_bytes_too_large(self, tmp_config: Config) -> None:
        result = run(_dispatch("get_task_log", {"slug": "ok-slug", "max_bytes": 200000}, tmp_config))
        assert result["error"]["code"] == "INVALID_ARGUMENT"

    def test_log_not_found(self, tmp_config: Config) -> None:
        with patch(
            "claude_task_runner_mcp.tools.get_log",
            side_effect=TaskLaunchError("LOG_NOT_FOUND", "no log"),
        ):
            result = run(_dispatch("get_task_log", {"slug": "ok-slug"}, tmp_config))
        assert result["error"]["code"] == "LOG_NOT_FOUND"

    def test_returns_log_content(self, tmp_config: Config) -> None:
        expected = {
            "slug": "ok-slug",
            "log_path": "/tmp/logs/file.md",
            "content": "# Task: ok-slug\n...",
            "truncated_at_start": False,
            "file_size_bytes": 100,
        }
        with patch("claude_task_runner_mcp.tools.get_log", return_value=expected):
            result = run(_dispatch("get_task_log", {"slug": "ok-slug"}, tmp_config))
        assert result["content"] == "# Task: ok-slug\n..."
        assert result["truncated_at_start"] is False


# ---------------------------------------------------------------------------
# kill_task
# ---------------------------------------------------------------------------


class TestKillTask:
    def test_invalid_slug(self, tmp_config: Config) -> None:
        result = run(_dispatch("kill_task", {"slug": "INVALID!"}, tmp_config))
        assert result["error"]["code"] == "SLUG_INVALID"

    def test_returns_killed(self, tmp_config: Config) -> None:
        with patch(
            "claude_task_runner_mcp.tools.runner_kill_task",
            return_value=("killed", Path("/tmp/logs/file.md")),
        ):
            result = run(_dispatch("kill_task", {"slug": "my-task"}, tmp_config))
        assert result["status"] == "killed"
        assert result["slug"] == "my-task"

    def test_returns_not_found(self, tmp_config: Config) -> None:
        with patch(
            "claude_task_runner_mcp.tools.runner_kill_task",
            return_value=("not_found", None),
        ):
            result = run(_dispatch("kill_task", {"slug": "ghost-task"}, tmp_config))
        assert result["status"] == "not_found"
        assert result["log_path"] is None

    def test_kill_failure_propagated(self, tmp_config: Config) -> None:
        with patch(
            "claude_task_runner_mcp.tools.runner_kill_task",
            side_effect=TaskLaunchError("KILL_FAILED", "tmux error"),
        ):
            result = run(_dispatch("kill_task", {"slug": "bad-task"}, tmp_config))
        assert result["error"]["code"] == "KILL_FAILED"

    def test_reason_passed_through(self, tmp_config: Config) -> None:
        called_with_reason: list[str] = []

        def fake_kill(slug: str, config: Config, reason: str = "") -> tuple[str, None]:
            called_with_reason.append(reason)
            return ("killed", None)

        with patch("claude_task_runner_mcp.tools.runner_kill_task", side_effect=fake_kill):
            run(_dispatch("kill_task", {"slug": "my-task", "reason": "runaway"}, tmp_config))

        assert called_with_reason[0] == "runaway"


# ---------------------------------------------------------------------------
# Unknown tool
# ---------------------------------------------------------------------------


class TestUnknownTool:
    def test_unknown_tool_returns_error(self, tmp_config: Config) -> None:
        result = run(_dispatch("does_not_exist", {}, tmp_config))
        assert "error" in result
