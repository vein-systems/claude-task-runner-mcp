# claude-task-runner-mcp

MCP server that launches non-interactive Claude Code sessions via tmux and signals completion with a sentinel file.

## Install

```bash
pip install claude-task-runner-mcp
```

**Requirements:** Python >= 3.11, tmux >= 3.0, Claude Code CLI authenticated.

## Quick start

Add to your MCP host config (e.g. `~/.config/claude/claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "task-runner": {
      "command": "claude-task-runner-mcp",
      "env": {
        "CLAUDE_BIN": "/usr/local/bin/claude",
        "TASK_CWD_SANDBOX": "/home/user/projects"
      }
    }
  }
}
```

Then call the tools from any MCP-compatible host:

```
run_task(slug="batch-rename", cwd="/home/user/projects/myapp", prompt="Rename all *.ts files to *.tsx")
get_task_status(slug="batch-rename")
get_task_log(slug="batch-rename")
kill_task(slug="batch-rename", reason="no longer needed")
```

## Tools

| Tool | Purpose |
|---|---|
| `run_task` | Launch a background Claude Code session |
| `get_task_status` | Check status: `running` / `done` / `timed_out` / `killed` / `not_found` |
| `get_task_log` | Retrieve log file content (tail, up to 128 KiB) |
| `kill_task` | Forcibly terminate a session (idempotent) |

## Configuration

All configuration via environment variables. No config file required.

| Variable | Default | Description |
|---|---|---|
| `CLAUDE_BIN` | `claude` | Path to the `claude` executable |
| `TMUX_BIN` | `tmux` | Path to the `tmux` executable |
| `LOG_DIR` | `~/.local/share/claude-task-runner/logs` | Directory for log files |
| `DONE_DIR` | `/tmp/claude-task-runner` | Directory for done sentinel files |
| `MAX_CONCURRENT_TASKS` | `5` | Max simultaneously running sessions |
| `TASK_CWD_SANDBOX` | `$HOME` | `cwd` arguments must resolve inside this directory |
| `POLL_INTERVAL_SECONDS` | `15` | Background monitor polling interval |
| `PROMPT_INJECTION_BLOCKLIST` | (built-in defaults) | Colon-separated extra regex patterns, or `disabled` to suppress all checks |
| `TASK_SESSION_PREFIX` | `task-` | tmux session name prefix |
| `DIALOG_APPROVE_TIMEOUT_SECONDS` | `30` | Timeout for workspace trust dialog approval |

## tmux socket isolation (OQ-4 workaround)

v1 uses the default tmux socket. If your environment uses a non-default socket (e.g. `tmux -L mysocket`), point `TMUX_BIN` at a wrapper script:

```bash
#!/bin/sh
exec /usr/bin/tmux -L mysocket "$@"
```

## Prompt injection protection

The server checks prompts against a conservative blocklist by default (shell metacharacters, tmux escape sequences, sensitive path references). Set `PROMPT_INJECTION_BLOCKLIST=disabled` to opt out.

## Security model

- `cwd` is resolved and must be inside `TASK_CWD_SANDBOX`.
- `kill_task` only kills sessions named `task-{slug}`; never arbitrary tmux sessions.
- Log files are only readable under `LOG_DIR`.
- The server has no tools for money movement, network requests, or credential stores.

## License

MIT. Copyright (c) 2026 vein-system.
