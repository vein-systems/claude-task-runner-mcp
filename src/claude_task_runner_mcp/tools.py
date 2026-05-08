"""MCP tool definitions.

Defines the four tools exposed by the server:
  run_task / get_task_status / get_task_log / kill_task

Each tool handler validates inputs (security layer), calls the runner,
and returns a JSON-serialisable dict.  Errors are propagated as
McpError with the structured error code from DESIGN.md §3.
"""

import asyncio
from typing import Any

from mcp.server import Server
from mcp.types import Tool, TextContent

from .config import Config
from .runner import (
    TaskLaunchError,
    get_log,
    get_status,
    kill_task as runner_kill_task,
    launch_task,
)
from .security import (
    check_prompt_injection,
    validate_cwd,
    validate_slug,
)

# Maximum prompt length (§3.1)
_MAX_PROMPT_LEN = 8000
# Maximum max_bytes for get_task_log (§3.3)
_MAX_LOG_BYTES = 131072


def _error(code: str, detail: str = "") -> dict[str, Any]:
    """Return a structured error response dict."""
    return {"error": {"code": code, "detail": detail}}


def register_tools(server: Server, config: Config) -> None:
    """Register all four MCP tools on *server*."""

    # ------------------------------------------------------------------
    # run_task
    # ------------------------------------------------------------------

    @server.list_tools()  # type: ignore[no-untyped-call,untyped-decorator]
    async def list_tools() -> list[Tool]:
        return [
            Tool(
                name="run_task",
                description=(
                    "Launch a non-interactive Claude Code background session via tmux. "
                    "The session runs autonomously and signals completion by writing a sentinel file. "
                    "Use this when you need to delegate a write-heavy or long-running task to a subprocess "
                    "without blocking the current session. Returns session metadata immediately; "
                    "completion must be checked separately with get_task_status."
                ),
                inputSchema={
                    "type": "object",
                    "required": ["slug", "cwd", "prompt"],
                    "additionalProperties": False,
                    "properties": {
                        "slug": {
                            "type": "string",
                            "description": (
                                "Unique identifier for this task. Used as the tmux session name suffix "
                                "and log file name. Must match [a-z0-9][a-z0-9-]{0,62}."
                            ),
                            "pattern": "^[a-z0-9][a-z0-9-]{0,62}$",
                        },
                        "cwd": {
                            "type": "string",
                            "description": (
                                "Absolute path to the working directory for the Claude Code session. "
                                "Must be an existing directory within the configured TASK_CWD_SANDBOX."
                            ),
                            "minLength": 1,
                        },
                        "prompt": {
                            "type": "string",
                            "description": (
                                "The task instruction sent to the Claude Code session. "
                                "Plaintext only; must not contain shell metacharacters intended to escape "
                                "the tmux send-keys boundary. Maximum 8000 characters."
                            ),
                            "maxLength": _MAX_PROMPT_LEN,
                        },
                        "timeout_seconds": {
                            "type": "integer",
                            "description": (
                                "Seconds before the background monitor logs a timeout warning. "
                                "The session is NOT killed on timeout. Default: 1800."
                            ),
                            "minimum": 60,
                            "maximum": 86400,
                            "default": 1800,
                        },
                        "auto_kill": {
                            "type": "boolean",
                            "description": (
                                "If true (default), the background monitor kills the tmux session "
                                "when the done sentinel file appears."
                            ),
                            "default": True,
                        },
                    },
                },
            ),
            Tool(
                name="get_task_status",
                description=(
                    "Check the current status of a background task session. "
                    "Returns one of: running, done, timed_out, killed, not_found. "
                    "Poll this after calling run_task to determine when the task has completed."
                ),
                inputSchema={
                    "type": "object",
                    "required": ["slug"],
                    "additionalProperties": False,
                    "properties": {
                        "slug": {
                            "type": "string",
                            "pattern": "^[a-z0-9][a-z0-9-]{0,62}$",
                        },
                    },
                },
            ),
            Tool(
                name="get_task_log",
                description=(
                    "Retrieve the contents of the log file for a task session. "
                    "The log contains start metadata, the prompt, the final pane capture, "
                    "and structured completion/timeout/kill entries."
                ),
                inputSchema={
                    "type": "object",
                    "required": ["slug"],
                    "additionalProperties": False,
                    "properties": {
                        "slug": {
                            "type": "string",
                            "pattern": "^[a-z0-9][a-z0-9-]{0,62}$",
                        },
                        "max_bytes": {
                            "type": "integer",
                            "description": (
                                "Maximum bytes to return from the end of the log file. "
                                "Default: 32768. Maximum: 131072."
                            ),
                            "minimum": 1,
                            "maximum": _MAX_LOG_BYTES,
                            "default": 32768,
                        },
                    },
                },
            ),
            Tool(
                name="kill_task",
                description=(
                    "Forcibly terminate a running background task session. "
                    "Captures the current pane content into the log before killing. "
                    "Idempotent: if the session does not exist, returns success with status not_found."
                ),
                inputSchema={
                    "type": "object",
                    "required": ["slug"],
                    "additionalProperties": False,
                    "properties": {
                        "slug": {
                            "type": "string",
                            "pattern": "^[a-z0-9][a-z0-9-]{0,62}$",
                        },
                        "reason": {
                            "type": "string",
                            "description": "Optional human-readable reason for killing, written to the log.",
                            "maxLength": 200,
                        },
                    },
                },
            ),
        ]

    @server.call_tool()  # type: ignore[untyped-decorator]
    async def call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
        result = await _dispatch(name, arguments, config)
        import json
        return [TextContent(type="text", text=json.dumps(result, default=str))]


async def _dispatch(name: str, arguments: dict[str, Any], config: Config) -> dict[str, Any]:
    """Route tool calls to the appropriate handler."""
    if name == "run_task":
        return await _handle_run_task(arguments, config)
    elif name == "get_task_status":
        return await _handle_get_task_status(arguments, config)
    elif name == "get_task_log":
        return await _handle_get_task_log(arguments, config)
    elif name == "kill_task":
        return await _handle_kill_task(arguments, config)
    else:
        return _error("UNKNOWN_TOOL", f"No tool named {name!r}")


# ---------------------------------------------------------------------------
# Individual handlers
# ---------------------------------------------------------------------------


async def _handle_run_task(arguments: dict[str, Any], config: Config) -> dict[str, Any]:
    slug = arguments.get("slug", "")
    cwd = arguments.get("cwd", "")
    prompt = arguments.get("prompt", "")
    timeout_seconds = int(arguments.get("timeout_seconds", 1800))
    auto_kill = bool(arguments.get("auto_kill", True))

    # Validate slug
    if not validate_slug(slug):
        return _error("SLUG_INVALID", f"{slug!r} does not match ^[a-z0-9][a-z0-9-]{{0,62}}$")

    # Validate prompt length
    if len(prompt) > _MAX_PROMPT_LEN:
        return _error("PROMPT_TOO_LONG", f"prompt is {len(prompt)} chars, max {_MAX_PROMPT_LEN}")

    # Prompt injection check
    matched = check_prompt_injection(prompt, config)
    if matched is not None:
        return _error("PROMPT_INJECTION_SUSPECTED", f"matched pattern: {matched!r}")

    # Validate cwd
    try:
        resolved_cwd = validate_cwd(cwd, config)
    except ValueError as exc:
        code = str(exc).split(":")[0]
        return _error(code, str(exc))

    # Launch (blocking I/O; run in thread pool)
    loop = asyncio.get_running_loop()
    try:
        session_name, log_path, done_fp, started_at = await loop.run_in_executor(
            None,
            launch_task,
            slug,
            str(resolved_cwd),
            prompt,
            config,
            timeout_seconds,
            auto_kill,
        )
    except TaskLaunchError as exc:
        return _error(exc.code, exc.detail)

    return {
        "session_name": session_name,
        "log_path": str(log_path),
        "done_file_path": str(done_fp),
        "started_at": started_at,
    }


async def _handle_get_task_status(arguments: dict[str, Any], config: Config) -> dict[str, Any]:
    slug = arguments.get("slug", "")
    if not validate_slug(slug):
        return _error("SLUG_INVALID", f"{slug!r} does not match the allowed pattern")

    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(None, get_status, slug, config)
    return result


async def _handle_get_task_log(arguments: dict[str, Any], config: Config) -> dict[str, Any]:
    slug = arguments.get("slug", "")
    max_bytes = int(arguments.get("max_bytes", 32768))

    if not validate_slug(slug):
        return _error("SLUG_INVALID", f"{slug!r} does not match the allowed pattern")

    if max_bytes > _MAX_LOG_BYTES:
        return _error(
            "INVALID_ARGUMENT",
            f"max_bytes {max_bytes} exceeds maximum {_MAX_LOG_BYTES}",
        )

    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(None, get_log, slug, config, max_bytes)
    except TaskLaunchError as exc:
        return _error(exc.code, exc.detail)

    return result


async def _handle_kill_task(arguments: dict[str, Any], config: Config) -> dict[str, Any]:
    slug = arguments.get("slug", "")
    reason = str(arguments.get("reason", ""))

    if not validate_slug(slug):
        return _error("SLUG_INVALID", f"{slug!r} does not match the allowed pattern")

    loop = asyncio.get_running_loop()
    try:
        status, log_path = await loop.run_in_executor(
            None, runner_kill_task, slug, config, reason
        )
    except TaskLaunchError as exc:
        return _error(exc.code, exc.detail)

    return {
        "slug": slug,
        "status": status,
        "log_path": str(log_path) if log_path else None,
    }
