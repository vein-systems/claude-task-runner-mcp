"""Tests for core runner logic (runner.py).

All tmux subprocess calls are monkeypatched so no real tmux session is
created.  The test suite verifies:
- Log file creation (OQ-2: timestamped name + latest symlink)
- Log content format (§6.2)
- get_status derivation logic (§6.3)
- get_log tail / truncation
- kill_task done-file cleanup (OQ-1)
- Concurrency counter bookkeeping
"""

import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from claude_task_runner_mcp.config import Config
from claude_task_runner_mcp import runner as runner_mod
from claude_task_runner_mcp.runner import (
    TaskLaunchError,
    _append_completion,
    _append_kill,
    _append_timeout,
    _make_log_path,
    _update_latest_symlink,
    _write_log_header,
    done_file_path,
    find_latest_log,
    get_log,
    get_status,
    kill_task,
    session_exists,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def tmp_config(tmp_path: Path) -> Config:
    """Config pointing all paths into a temporary directory."""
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


# ---------------------------------------------------------------------------
# Log file creation (OQ-2)
# ---------------------------------------------------------------------------


class TestLogFile:
    def test_log_path_is_timestamped(self, tmp_config: Config) -> None:
        path = _make_log_path("my-slug", tmp_config)
        assert "my-slug" in path.name
        # Should be under log_dir
        assert path.parent == tmp_config.log_dir

    def test_log_path_has_date_prefix(self, tmp_config: Config) -> None:
        path = _make_log_path("test", tmp_config)
        # Name should start with YYYY-MM-DD_HHMMSS format
        import re
        assert re.match(r"\d{4}-\d{2}-\d{2}_\d{6}-test\.md", path.name)

    def test_latest_symlink_created(self, tmp_config: Config) -> None:
        log_file = _make_log_path("my-slug", tmp_config)
        log_file.write_text("content", encoding="utf-8")
        _update_latest_symlink("my-slug", log_file, tmp_config)
        symlink = tmp_config.log_dir / "latest-my-slug.md"
        assert symlink.is_symlink()
        assert symlink.resolve() == log_file.resolve()

    def test_latest_symlink_updated(self, tmp_config: Config) -> None:
        """Second run updates the symlink to the newer log."""
        log1 = _make_log_path("my-slug", tmp_config)
        log1.write_text("run 1", encoding="utf-8")
        _update_latest_symlink("my-slug", log1, tmp_config)

        import time
        time.sleep(0.01)  # ensure different timestamp

        log2 = _make_log_path("my-slug", tmp_config)
        log2.write_text("run 2", encoding="utf-8")
        _update_latest_symlink("my-slug", log2, tmp_config)

        symlink = tmp_config.log_dir / "latest-my-slug.md"
        assert symlink.resolve() == log2.resolve()

    def test_write_log_header_content(self, tmp_config: Config) -> None:
        log_file = _make_log_path("test-slug", tmp_config)
        _write_log_header(
            log_file,
            slug="test-slug",
            cwd="/tmp/work",
            prompt="Do the thing",
            auto_kill=True,
            timeout_seconds=900,
            started_at="2026-01-01T00:00:00+00:00",
        )
        content = log_file.read_text(encoding="utf-8")
        assert "# Task: test-slug" in content
        assert "auto_kill=true" in content
        assert "900s" in content
        assert "Do the thing" in content
        assert "2026-01-01T00:00:00+00:00" in content

    def test_append_completion(self, tmp_config: Config) -> None:
        log_file = _make_log_path("slug", tmp_config)
        log_file.write_text("# header\n", encoding="utf-8")
        _append_completion(log_file, pane_content="some output", ended_at="2026-01-02T00:00:00Z")
        content = log_file.read_text(encoding="utf-8")
        assert "## Pane content at completion" in content
        assert "task complete" in content
        assert "some output" in content

    def test_append_timeout(self, tmp_config: Config) -> None:
        log_file = _make_log_path("slug", tmp_config)
        log_file.write_text("# header\n", encoding="utf-8")
        _append_timeout(log_file, pane_content="running...", timeout_seconds=1800, warned_at="2026-01-02T00:30:00Z")
        content = log_file.read_text(encoding="utf-8")
        assert "## Timeout exceeded (1800s)" in content
        assert "running..." in content

    def test_append_kill(self, tmp_config: Config) -> None:
        log_file = _make_log_path("slug", tmp_config)
        log_file.write_text("# header\n", encoding="utf-8")
        _append_kill(log_file, pane_content="mid run", killed_at="2026-01-02T01:00:00Z", reason="emergency")
        content = log_file.read_text(encoding="utf-8")
        assert "## Killed at" in content
        assert "emergency" in content
        assert "mid run" in content


# ---------------------------------------------------------------------------
# find_latest_log
# ---------------------------------------------------------------------------


class TestFindLatestLog:
    def test_returns_none_when_no_logs(self, tmp_config: Config) -> None:
        tmp_config.log_dir.mkdir(parents=True, exist_ok=True)
        assert find_latest_log("no-such-slug", tmp_config) is None

    def test_finds_via_symlink(self, tmp_config: Config) -> None:
        log_file = _make_log_path("my-slug", tmp_config)
        log_file.write_text("x", encoding="utf-8")
        _update_latest_symlink("my-slug", log_file, tmp_config)
        result = find_latest_log("my-slug", tmp_config)
        assert result is not None
        assert result.resolve() == log_file.resolve()

    def test_falls_back_to_glob(self, tmp_config: Path) -> None:
        # No symlink, but a matching file exists
        tmp_config.log_dir.mkdir(parents=True, exist_ok=True)  # type: ignore[attr-defined]
        log_file = tmp_config.log_dir / "2026-01-01_120000-my-slug.md"  # type: ignore[attr-defined]
        log_file.write_text("x", encoding="utf-8")
        result = find_latest_log("my-slug", tmp_config)  # type: ignore[arg-type]
        assert result == log_file


# ---------------------------------------------------------------------------
# session_exists (tmux mocked)
# ---------------------------------------------------------------------------


class TestSessionExists:
    def test_returns_true_when_session_found(self, tmp_config: Config) -> None:
        mock_result = MagicMock()
        mock_result.returncode = 0
        with patch("claude_task_runner_mcp.runner.subprocess.run", return_value=mock_result):
            assert session_exists("my-task", tmp_config) is True

    def test_returns_false_when_session_not_found(self, tmp_config: Config) -> None:
        mock_result = MagicMock()
        mock_result.returncode = 1
        with patch("claude_task_runner_mcp.runner.subprocess.run", return_value=mock_result):
            assert session_exists("my-task", tmp_config) is False


# ---------------------------------------------------------------------------
# get_status (§6.3 priority order)
# ---------------------------------------------------------------------------


class TestGetStatus:
    def test_running_when_session_alive(self, tmp_config: Config) -> None:
        # Session exists, no done file, no log
        with patch("claude_task_runner_mcp.runner.session_exists", return_value=True):
            result = get_status("my-slug", tmp_config)
        assert result["status"] == "running"
        assert result["session_name"] == "task-my-slug"

    def test_not_found_when_no_session_no_log(self, tmp_config: Config) -> None:
        with patch("claude_task_runner_mcp.runner.session_exists", return_value=False):
            result = get_status("unknown-slug", tmp_config)
        assert result["status"] == "not_found"

    def test_done_from_log(self, tmp_config: Config) -> None:
        log_file = _make_log_path("done-slug", tmp_config)
        log_file.write_text(
            "## Pane content at completion\n```\n...\n```\n- **Ended**: 2026-01-02 (task complete)\n",
            encoding="utf-8",
        )
        _update_latest_symlink("done-slug", log_file, tmp_config)
        with patch("claude_task_runner_mcp.runner.session_exists", return_value=False):
            result = get_status("done-slug", tmp_config)
        assert result["status"] == "done"
        assert result["log_path"] == str(log_file)

    def test_timed_out_from_log(self, tmp_config: Config) -> None:
        log_file = _make_log_path("timeout-slug", tmp_config)
        log_file.write_text(
            "## Timeout exceeded (1800s)\n```\n...\n```\n",
            encoding="utf-8",
        )
        _update_latest_symlink("timeout-slug", log_file, tmp_config)
        with patch("claude_task_runner_mcp.runner.session_exists", return_value=False):
            result = get_status("timeout-slug", tmp_config)
        assert result["status"] == "timed_out"

    def test_killed_from_log(self, tmp_config: Config) -> None:
        log_file = _make_log_path("killed-slug", tmp_config)
        log_file.write_text(
            "## Killed at 2026-01-02 — reason: user request\n",
            encoding="utf-8",
        )
        _update_latest_symlink("killed-slug", log_file, tmp_config)
        with patch("claude_task_runner_mcp.runner.session_exists", return_value=False):
            result = get_status("killed-slug", tmp_config)
        assert result["status"] == "killed"

    def test_completion_takes_precedence_over_timeout(self, tmp_config: Config) -> None:
        """A log that has both timeout and completion entries should report done."""
        log_file = _make_log_path("both-slug", tmp_config)
        log_file.write_text(
            "## Timeout exceeded (1800s)\n...\n## Pane content at completion\n...\n(task complete)\n",
            encoding="utf-8",
        )
        _update_latest_symlink("both-slug", log_file, tmp_config)
        with patch("claude_task_runner_mcp.runner.session_exists", return_value=False):
            result = get_status("both-slug", tmp_config)
        assert result["status"] == "done"


# ---------------------------------------------------------------------------
# get_log
# ---------------------------------------------------------------------------


class TestGetLog:
    def test_returns_full_content_when_small(self, tmp_config: Config) -> None:
        log_file = _make_log_path("log-slug", tmp_config)
        log_file.write_text("hello world", encoding="utf-8")
        _update_latest_symlink("log-slug", log_file, tmp_config)
        result = get_log("log-slug", tmp_config)
        assert result["content"] == "hello world"
        assert result["truncated_at_start"] is False

    def test_truncates_large_file(self, tmp_config: Config) -> None:
        log_file = _make_log_path("big-slug", tmp_config)
        # Write 100 bytes, request only 50
        log_file.write_bytes(b"A" * 100)
        _update_latest_symlink("big-slug", log_file, tmp_config)
        result = get_log("big-slug", tmp_config, max_bytes=50)
        assert result["truncated_at_start"] is True
        assert len(result["content"]) == 50  # type: ignore[arg-type]
        assert result["file_size_bytes"] == 100

    def test_raises_log_not_found(self, tmp_config: Config) -> None:
        tmp_config.log_dir.mkdir(parents=True, exist_ok=True)
        with pytest.raises(TaskLaunchError) as exc_info:
            get_log("no-such-slug", tmp_config)
        assert exc_info.value.code == "LOG_NOT_FOUND"


# ---------------------------------------------------------------------------
# kill_task (OQ-1: done file cleanup)
# ---------------------------------------------------------------------------


class TestKillTask:
    def test_kill_removes_done_file(self, tmp_config: Config) -> None:
        """OQ-1: done file is removed even for auto_kill=False sessions."""
        # Prepare: create a done file and a log file
        tmp_config.done_dir.mkdir(parents=True, exist_ok=True)
        done_fp = done_file_path("kill-slug", tmp_config)
        done_fp.write_text("done", encoding="utf-8")

        log_file = _make_log_path("kill-slug", tmp_config)
        log_file.write_text("# log\n", encoding="utf-8")
        _update_latest_symlink("kill-slug", log_file, tmp_config)

        mock_ok = MagicMock(returncode=0, stdout="", stderr="")
        with patch("claude_task_runner_mcp.runner.subprocess.run", return_value=mock_ok):
            status, _ = kill_task("kill-slug", tmp_config, reason="test cleanup")

        assert status == "killed"
        assert not done_fp.exists()

    def test_kill_returns_not_found_when_no_session(self, tmp_config: Config) -> None:
        mock_not_found = MagicMock(returncode=1, stdout="", stderr="")
        with patch("claude_task_runner_mcp.runner.subprocess.run", return_value=mock_not_found):
            status, _ = kill_task("no-session", tmp_config)
        assert status == "not_found"

    def test_kill_appends_to_log(self, tmp_config: Config) -> None:
        log_file = _make_log_path("killlog-slug", tmp_config)
        log_file.write_text("# header\n", encoding="utf-8")
        _update_latest_symlink("killlog-slug", log_file, tmp_config)

        def fake_run(args: list[str], **kwargs: Any) -> MagicMock:
            m = MagicMock()
            if "has-session" in args:
                m.returncode = 0
            elif "capture-pane" in args:
                m.returncode = 0
                m.stdout = "pane content here"
            else:
                m.returncode = 0
            return m

        with patch("claude_task_runner_mcp.runner.subprocess.run", side_effect=fake_run):
            kill_task("killlog-slug", tmp_config, reason="test reason")

        content = log_file.read_text(encoding="utf-8")
        assert "## Killed at" in content
        assert "test reason" in content

    def test_kill_raises_on_tmux_failure(self, tmp_config: Config) -> None:
        log_file = _make_log_path("err-slug", tmp_config)
        log_file.write_text("# header\n", encoding="utf-8")
        _update_latest_symlink("err-slug", log_file, tmp_config)

        def fake_run(args: list[str], **kwargs: Any) -> MagicMock:
            m = MagicMock()
            if "has-session" in args:
                m.returncode = 0
            elif "capture-pane" in args:
                m.returncode = 0
                m.stdout = ""
            else:
                # kill-session fails
                m.returncode = 1
            return m

        with patch("claude_task_runner_mcp.runner.subprocess.run", side_effect=fake_run):
            with pytest.raises(TaskLaunchError) as exc_info:
                kill_task("err-slug", tmp_config)
        assert exc_info.value.code == "KILL_FAILED"


# ---------------------------------------------------------------------------
# Concurrency counter
# ---------------------------------------------------------------------------


class TestConcurrencyCounter:
    def setup_method(self) -> None:
        # Clear active sessions before each test
        runner_mod._active_sessions.clear()

    def test_register_increments(self) -> None:
        runner_mod._register_session("a")
        assert runner_mod.active_session_count() == 1

    def test_unregister_decrements(self) -> None:
        runner_mod._register_session("b")
        runner_mod._unregister_session("b")
        assert runner_mod.active_session_count() == 0

    def test_unregister_nonexistent_is_noop(self) -> None:
        runner_mod._unregister_session("nonexistent")
        assert runner_mod.active_session_count() == 0

    def test_multiple_sessions(self) -> None:
        runner_mod._register_session("x")
        runner_mod._register_session("y")
        runner_mod._register_session("z")
        assert runner_mod.active_session_count() == 3
        runner_mod._unregister_session("y")
        assert runner_mod.active_session_count() == 2
