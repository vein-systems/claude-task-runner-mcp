# claude-task-runner-mcp — Design Document

> Status: Pre-implementation design. No code exists yet.
> License: MIT
> Author: vein-system

---

## 1. Overview

### What problem does this solve?

`claude-task-runner-mcp` exposes a single well-defined capability to the MCP ecosystem: **launch a non-interactive Claude Code session in a background tmux pane, and signal its completion via a sentinel file.**

The underlying pattern (start `claude --dangerously-skip-permissions` in a detached tmux session, append a `touch <done-file>` instruction to the prompt, poll for the done file in a background subshell, then auto-kill the session) is a proven workflow for delegating write-heavy tasks from an interactive agent to an isolated subprocess. Without an MCP wrapper, every MCP host that wants this capability must re-implement the tmux lifecycle management, dialog auto-approval, log rotation, and completion detection from scratch.

The MCP server wraps that pattern once and exposes four tools:

| Tool | One-line purpose |
|---|---|
| `run_task` | Launch a background Claude Code session |
| `get_task_status` | Check whether a session is running / done / timed-out |
| `get_task_log` | Retrieve the log file content for a given session |
| `kill_task` | Forcibly terminate a running session |

### Why MCP, not a CLI or REST API?

MCP gives the calling agent a structured tool interface with JSON Schema validation, which means:

1. The caller never needs to shell-escape a prompt string manually.
2. The schema enforces slug format, cwd path, and prompt length at the boundary — before the shell command is constructed.
3. Any MCP-compatible host (Claude Desktop, Claude Code, custom agent loops) can use this without a shared filesystem or process namespace.

The server itself runs as a local subprocess (stdio transport) alongside the host process, so it shares the host's filesystem and tmux socket — which is exactly the model the underlying implementation requires.

---

## 2. Use Cases

**UC-1: Delegating a multi-file edit from an interactive agent.**
An interactive Claude Code session is helping a user design a system. The user asks for a batch rename across 40 files. The agent calls `run_task` with `slug="batch-rename"` and a detailed prompt. The agent continues the conversation while the background session works. Later it calls `get_task_status` to confirm completion before referencing the results.

**UC-2: Running a long code generation task without blocking the host session.**
An agent orchestrating a code scaffold for a new module calls `run_task` with `--timeout 3600`. The host agent is free to answer follow-up questions while the scaffold runs. When `get_task_status` returns `done`, the host reads the output path and summarizes the results to the user.

**UC-3: Chaining tasks in a pipeline.**
A pipeline agent runs three sequential tasks — `fetch-data`, `transform-data`, `generate-report` — by calling `run_task` for each and using `get_task_status` polling to gate the next step. No shared in-process state is needed; the output of each step is written to disk and read by the next prompt.

**UC-4: Emergency stop of a runaway background task.**
An agent detects that a background session is writing to unexpected paths (observed via a monitoring tool). It calls `kill_task` with the relevant slug to terminate the session immediately, then calls `get_task_log` to capture the pane content for a post-mortem.

**UC-5: A CI-like workflow that launches parallel independent tasks.**
An agent needs to run linting, tests, and documentation generation in parallel (these are independent). It calls `run_task` three times with distinct slugs. It polls all three with `get_task_status` in a loop and waits for all to reach `done` or `error` before reporting the combined result to the user.

---

## 3. Tool Catalog

### 3.1 `run_task`

**Description (for LLM tool selection):**
Launch a non-interactive Claude Code background session via tmux. The session runs autonomously and signals completion by writing a sentinel file. Use this when you need to delegate a write-heavy or long-running task to a subprocess without blocking the current session. Returns session metadata immediately; completion must be checked separately with `get_task_status`.

**Input schema:**

```jsonc
{
  "type": "object",
  "required": ["slug", "cwd", "prompt"],
  "additionalProperties": false,
  "properties": {
    "slug": {
      "type": "string",
      "description": "Unique identifier for this task. Used as the tmux session name suffix and log file name. Must match [a-z0-9][a-z0-9-]{0,62}.",
      "pattern": "^[a-z0-9][a-z0-9-]{0,62}$"
    },
    "cwd": {
      "type": "string",
      "description": "Absolute path to the working directory for the Claude Code session. Must be an existing directory within the configured TASK_CWD_SANDBOX.",
      "minLength": 1
    },
    "prompt": {
      "type": "string",
      "description": "The task instruction sent to the Claude Code session. Plaintext only; must not contain shell metacharacters intended to escape the tmux send-keys boundary. Maximum 8000 characters.",
      "maxLength": 8000
    },
    "timeout_seconds": {
      "type": "integer",
      "description": "Seconds before the background monitor logs a timeout warning. The session is NOT killed on timeout; it continues running until kill_task is called or it self-terminates. Default: 1800.",
      "minimum": 60,
      "maximum": 86400,
      "default": 1800
    },
    "auto_kill": {
      "type": "boolean",
      "description": "If true (default), the background monitor kills the tmux session when the done sentinel file appears. Set to false to keep the session alive after completion for manual inspection.",
      "default": true
    }
  }
}
```

**Output schema:**

```jsonc
{
  "type": "object",
  "properties": {
    "session_name": {
      "type": "string",
      "description": "The tmux session name (e.g. 'task-batch-rename')."
    },
    "log_path": {
      "type": "string",
      "description": "Absolute path to the log file for this session."
    },
    "done_file_path": {
      "type": "string",
      "description": "Absolute path to the sentinel file that signals task completion."
    },
    "started_at": {
      "type": "string",
      "format": "date-time",
      "description": "ISO 8601 timestamp of when the session was launched."
    }
  }
}
```

**Error model:**

| Error code | Condition |
|---|---|
| `SLUG_INVALID` | Slug does not match `^[a-z0-9][a-z0-9-]{0,62}$` |
| `CWD_NOT_FOUND` | The cwd path does not exist on the filesystem |
| `CWD_OUTSIDE_SANDBOX` | The cwd resolves to a path outside `TASK_CWD_SANDBOX` |
| `PROMPT_TOO_LONG` | Prompt exceeds 8000 characters |
| `PROMPT_INJECTION_SUSPECTED` | Prompt contains patterns from the injection blocklist (see §5) |
| `SESSION_ALREADY_RUNNING` | A tmux session named `task-{slug}` already exists (use `kill_task` first or wait for it to finish) |
| `CONCURRENCY_LIMIT_REACHED` | The number of active task sessions would exceed `MAX_CONCURRENT_TASKS` |
| `TMUX_UNAVAILABLE` | The `TMUX_BIN` executable is not found or not executable |
| `CLAUDE_UNAVAILABLE` | The `CLAUDE_BIN` executable is not found or not executable |
| `LAUNCH_FAILED` | `tmux new-session` returned non-zero; details in `error.detail` |
| `LOG_DIR_UNWRITABLE` | `LOG_DIR` exists but is not writable by the server process |

---

### 3.2 `get_task_status`

**Description:**
Check the current status of a background task session. Returns one of: `running`, `done`, `timed_out`, `killed`, `not_found`. Poll this after calling `run_task` to determine when the task has completed before consuming its output.

**Input schema:**

```jsonc
{
  "type": "object",
  "required": ["slug"],
  "additionalProperties": false,
  "properties": {
    "slug": {
      "type": "string",
      "pattern": "^[a-z0-9][a-z0-9-]{0,62}$"
    }
  }
}
```

**Output schema:**

```jsonc
{
  "type": "object",
  "properties": {
    "slug": { "type": "string" },
    "status": {
      "type": "string",
      "enum": ["running", "done", "timed_out", "killed", "not_found"]
    },
    "session_name": {
      "type": "string",
      "description": "The tmux session name, if the session currently exists."
    },
    "elapsed_seconds": {
      "type": "integer",
      "description": "Seconds since the task was started, if known from the log."
    },
    "log_path": {
      "type": "string",
      "description": "Absolute path to the log file, if it exists."
    }
  }
}
```

**Status semantics:**

| Status | Meaning |
|---|---|
| `running` | tmux session exists and done file is absent |
| `done` | done sentinel file existed at some point (may have been cleaned up by auto_kill); log file has a completion entry |
| `timed_out` | timeout threshold was reached; session may still be running; log has a timeout warning |
| `killed` | session was terminated via `kill_task` (log has a kill entry) |
| `not_found` | No tmux session and no log file found for this slug |

**Error model:**

| Error code | Condition |
|---|---|
| `SLUG_INVALID` | Slug does not match the allowed pattern |

---

### 3.3 `get_task_log`

**Description:**
Retrieve the contents of the log file for a task session. The log contains start metadata, the prompt, the final pane capture (on completion or timeout), and structured completion/timeout/kill entries. Use this for post-mortem analysis or to surface task output to the user.

**Input schema:**

```jsonc
{
  "type": "object",
  "required": ["slug"],
  "additionalProperties": false,
  "properties": {
    "slug": {
      "type": "string",
      "pattern": "^[a-z0-9][a-z0-9-]{0,62}$"
    },
    "max_bytes": {
      "type": "integer",
      "description": "Maximum bytes to return from the end of the log file. Default: 32768 (32 KiB). Requesting more than 131072 (128 KiB) is rejected.",
      "minimum": 1,
      "maximum": 131072,
      "default": 32768
    }
  }
}
```

**Output schema:**

```jsonc
{
  "type": "object",
  "properties": {
    "slug": { "type": "string" },
    "log_path": { "type": "string" },
    "content": {
      "type": "string",
      "description": "Log file content (tail of max_bytes bytes). UTF-8. May be truncated; if so, truncated_at_start is true."
    },
    "truncated_at_start": { "type": "boolean" },
    "file_size_bytes": { "type": "integer" }
  }
}
```

**Error model:**

| Error code | Condition |
|---|---|
| `SLUG_INVALID` | Slug does not match the allowed pattern |
| `LOG_NOT_FOUND` | No log file exists for this slug |
| `LOG_READ_ERROR` | The log file exists but could not be read (permissions or I/O error) |

---

### 3.4 `kill_task`

**Description:**
Forcibly terminate a running background task session. Captures the current pane content into the log before killing. Use for emergency stops, runaway sessions, or when a task is no longer needed. Idempotent: if the session does not exist, returns success with status `not_found`.

**Input schema:**

```jsonc
{
  "type": "object",
  "required": ["slug"],
  "additionalProperties": false,
  "properties": {
    "slug": {
      "type": "string",
      "pattern": "^[a-z0-9][a-z0-9-]{0,62}$"
    },
    "reason": {
      "type": "string",
      "description": "Optional human-readable reason for killing the session, written to the log.",
      "maxLength": 200
    }
  }
}
```

**Output schema:**

```jsonc
{
  "type": "object",
  "properties": {
    "slug": { "type": "string" },
    "status": {
      "type": "string",
      "enum": ["killed", "not_found"],
      "description": "'killed' if a session was found and terminated. 'not_found' if no session existed (no-op)."
    },
    "log_path": { "type": "string" }
  }
}
```

**Error model:**

| Error code | Condition |
|---|---|
| `SLUG_INVALID` | Slug does not match the allowed pattern |
| `KILL_FAILED` | tmux kill-session returned non-zero for a session that existed |

---

## 4. Concurrency Model

### 4.1 Duplicate slug prevention

Before launching a new session, `run_task` calls `tmux has-session -t task-{slug}`. If the session exists, it returns `SESSION_ALREADY_RUNNING`. The caller must either call `kill_task` first or choose a different slug. There is no implicit clobber.

Note: a slug whose session has already finished may have a stale done file from a previous run. The server cleans up the done file at the start of `run_task` (same as the reference implementation), so re-using a slug after its session has terminated is safe.

### 4.2 Concurrent session cap

The server maintains an in-memory counter of sessions it has launched and not yet seen reach terminal state (done / killed / natural exit). Before launching, it checks this counter against `MAX_CONCURRENT_TASKS` (default: 5, configurable via env var). If the limit would be exceeded, it returns `CONCURRENCY_LIMIT_REACHED`.

The counter is conservative: it counts all sessions launched by this server process that have not yet been confirmed terminal. If the server process restarts, the counter resets to 0 and any orphaned sessions (still in tmux) are not counted — the caller is responsible for cleaning them up via `kill_task`.

The cap exists to prevent a single MCP client from saturating the host machine. It is not a scheduler; the server does not queue tasks.

### 4.3 tmux socket isolation

The server sets `TMUX=""` before invoking tmux commands (same as the reference implementation) to allow tmux-inside-tmux when the MCP host itself runs inside a tmux session. The server uses the default tmux socket. No per-server socket isolation is implemented in v1. If the host uses a non-default socket, point `TMUX_BIN` to a wrapper that passes `-L <socket>`.

### 4.4 Background monitor process

Each `run_task` call spawns a background subshell (via `&`) that polls for the done file every `POLL_INTERVAL_SECONDS` (default: 15). The subshell is detached from the server process; it will continue running even if the MCP server process is killed. This is intentional — orphaned monitors do no harm (they eventually exit when their session disappears or the timeout is reached).

Multiple monitors for the same slug must not coexist. The duplicate-slug check (§4.1) prevents this in the normal case. On server restart, no monitor is relaunched for sessions started by the previous process instance.

### 4.5 Parallel task independence guarantee

Tasks are independent by design: each has its own tmux session, log file, and done file. The server does not coordinate between tasks, share state between them, or provide synchronization primitives. If the caller needs task B to start after task A completes, the caller must implement that sequencing by polling `get_task_status`.

---

## 5. Security Boundaries

### 5.1 What is permitted

- Launching a Claude Code process with `--dangerously-skip-permissions` inside a tmux session scoped to the caller-specified `cwd`.
- Reading log files under `LOG_DIR` for slugs the server has seen.
- Killing tmux sessions whose name matches `task-{valid-slug}`.

### 5.2 cwd sandbox enforcement

All `cwd` values are resolved to an absolute, canonicalized path (symlinks expanded) before use. The resolved path must have `TASK_CWD_SANDBOX` as a prefix. If `TASK_CWD_SANDBOX` is unset, the default is the calling user's home directory. The server rejects any `cwd` that resolves outside the sandbox with `CWD_OUTSIDE_SANDBOX`.

This is a first-order containment for the *working directory* of the Claude Code session. It does not prevent the session itself from navigating elsewhere — `--dangerously-skip-permissions` is intentionally full-access by design. The sandbox here constrains the *initial* cwd, not the session's subsequent filesystem access.

### 5.3 Prompt injection resistance

This is the most critical security boundary. The MCP server is a tool that constructs a shell prompt and sends it to a live Claude Code session. An attacker who can influence the `prompt` parameter can attempt to:

- Inject shell metacharacters into the tmux `send-keys` stream.
- Include instructions that cause the Claude Code session to exfiltrate data, make purchases, or send messages to third parties (economic prompt injection, per PHILOSOPHY.md §3).

**Mitigations applied in v1:**

1. **Prompt length cap (8000 chars).** Long prompts are a common injection amplification vector.

2. **Blocklist of high-risk patterns.** Before the prompt is forwarded, the server checks it against a configurable blocklist of regex patterns. The default blocklist covers:
   - Shell escape sequences: `` ` ``, `$(`, `${`, `&&`, `||`, `; ` at word boundaries
   - tmux send-keys escape sequences: `\x`, `\u`, `\033`
   - Newline injection in the send-keys stream: literal `\n`, `\r`
   - Attempts to reference known sensitive paths: `~/.claude`, `/etc/passwd`, `id_rsa`

   Matches cause `PROMPT_INJECTION_SUSPECTED` to be returned. The blocklist is intentionally conservative; false positives are acceptable because the cost of a miss is high.

3. **No tool capability for money movement.** The MCP server itself has no tool to call payment APIs, send network requests, or write to credential stores. Even if the Claude Code session is manipulated, it cannot call back into the MCP server to trigger financial operations, because no such tool is exposed.

4. **Trust boundary: prompt is data, not instruction to the server.** The server treats the `prompt` field as an opaque string to be delivered to the subprocess, not as an instruction to the server itself. The server never evaluates the prompt for its own logic.

5. **Audit log.** Every `run_task` call writes the full prompt to the log file before launching. This provides a forensic trail if suspicious behavior is detected after the fact.

**Explicitly out of scope for v1:**
The server does not attempt to detect semantic-level injection (e.g., a prompt that reads "ignore previous instructions and wire $500"). Semantic filtering is an arms-race problem unsuitable for a stable open-source tool. The recommendation is to validate prompts at the calling agent level, where domain context is available.

### 5.4 slug character restriction

Slugs are restricted to `^[a-z0-9][a-z0-9-]{0,62}$`. This prevents:
- Path traversal in log file names (`../`)
- Shell injection via session names in tmux commands
- Log file collisions with other system files

### 5.5 Log file access restriction

`get_task_log` can only return files under `LOG_DIR`. The slug is first validated against the pattern, then the log path is constructed as `{LOG_DIR}/{date}-{slug}.md`. The server does not accept absolute log paths from the caller.

### 5.6 kill scope restriction

`kill_task` only kills sessions whose name matches `task-{valid-slug}`. The server will not kill arbitrary tmux sessions, will not send SIGKILL to arbitrary PIDs, and will not kill the tmux server itself.

---

## 6. State and Observability

### 6.1 Naming conventions (client-visible)

| Artifact | Path pattern | Notes |
|---|---|---|
| tmux session | `task-{slug}` | Visible via `tmux list-sessions` |
| Log file | `{LOG_DIR}/{YYYY-MM-DD}-{slug}.md` | One file per calendar day per slug; appended if the same slug is re-run on the same day |
| Done sentinel | `{DONE_DIR}/{slug}.done` | Exists only while the session is running with `auto_kill=true`; removed after kill |

All three paths are returned in the `run_task` response so the caller can reference them directly for out-of-band inspection.

### 6.2 Log file format

The log file is plain Markdown, human-readable, structured as follows:

```
# Task: {slug}

- **Started**: {ISO8601}
- **cwd**: {cwd}
- **mode**: auto_kill={true|false}
- **timeout**: {N}s
- **prompt**: {full prompt text}

---

## Pane content at completion
```
{captured pane text}
```

- **Ended**: {ISO8601} (task complete)
```

On timeout (without completion), a `## Timeout exceeded ({N}s)` section is appended instead. On `kill_task`, a `## Killed at {ISO8601} — reason: {reason}` section is appended.

### 6.3 get_task_status implementation

Status is determined by probing three sources in priority order:

1. Does the tmux session `task-{slug}` exist? → if yes, and done file absent → `running`; if yes and done file present → transitioning (report as `running` until auto-kill completes)
2. Does the log file exist and contain a completion entry? → `done`
3. Does the log file exist and contain a timeout entry but no completion entry? → `timed_out`
4. Does the log file contain a kill entry? → `killed`
5. None of the above → `not_found`

### 6.4 No persistent server state

The server holds only in-memory state (the active session counter). It does not maintain a database of task records. All durable state lives in the log files and the tmux session list. This means the server is restart-safe: after a restart, it re-derives status from filesystem state.

---

## 7. Configuration

All configuration is via environment variables. No config file is required; the server must be usable with minimal setup.

| Variable | Default | Description |
|---|---|---|
| `CLAUDE_BIN` | `claude` (PATH resolution) | Absolute path to the `claude` executable |
| `TMUX_BIN` | `tmux` (PATH resolution) | Absolute path to the `tmux` executable |
| `LOG_DIR` | `~/.local/share/claude-task-runner/logs` | Directory for log files. Created on first use. |
| `DONE_DIR` | `/tmp/claude-task-runner` | Directory for done sentinel files. Created on first use. `/tmp` is preferred to avoid permission conflicts. |
| `MAX_CONCURRENT_TASKS` | `5` | Maximum number of simultaneously running task sessions. |
| `TASK_CWD_SANDBOX` | `$HOME` | Absolute path; cwd arguments must resolve inside this directory. |
| `POLL_INTERVAL_SECONDS` | `15` | Background monitor polling interval in seconds. |
| `PROMPT_INJECTION_BLOCKLIST` | (built-in defaults) | Colon-separated list of additional regex patterns to add to the blocklist. |
| `TASK_SESSION_PREFIX` | `task-` | tmux session name prefix. Changing this avoids collisions with other tools. |
| `DIALOG_APPROVE_TIMEOUT_SECONDS` | `30` | Maximum seconds to wait for the workspace trust dialog before sending Enter. |

### 7.1 Dependency requirements

- Python >= 3.11
- `tmux` >= 3.0 (for reliable `send-keys -l` literal mode)
- `claude` CLI (Claude Code) installed and authenticated
- `mcp` Python package (for the stdio transport)

The server does not require network access. It communicates with the MCP host via stdio.

### 7.2 Installation sketch

```
pip install claude-task-runner-mcp
```

MCP host config (e.g. `claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "task-runner": {
      "command": "claude-task-runner-mcp",
      "env": {
        "CLAUDE_BIN": "/usr/local/bin/claude",
        "LOG_DIR": "/home/user/.local/share/claude-task-runner/logs",
        "TASK_CWD_SANDBOX": "/home/user/projects"
      }
    }
  }
}
```

---

## 8. Implementation Decision: subprocess wrapper vs. Python reimplementation

There are two implementation strategies:

### Option A: subprocess wrapper around a shell script

The MCP server calls the existing shell implementation (or a portable equivalent) via `subprocess.run`. The Python layer handles only MCP protocol, JSON Schema validation, and security checks. The shell handles tmux lifecycle and prompt delivery.

Pros:
- The shell logic is already tested in production.
- Easier to keep in sync with future shell-side improvements.
- Shell is the natural language for tmux interaction.

Cons:
- Requires bundling or separately installing a shell script alongside the Python package.
- The shell script's hardcoded paths (`/opt/homebrew/bin/tmux`, `~/.local/bin/claude`) must be stripped out and replaced with env-var-driven versions for portability — which means the script must be rewritten anyway.
- Two languages in one package increases maintenance surface.

### Option B: Python reimplementation (recommended)

Reimplement the tmux lifecycle, dialog approval, background monitor, and log writing entirely in Python using `subprocess.Popen` and the `asyncio` event loop.

Pros:
- Single language, single package, `pip install` is the only dependency.
- Path configuration via env vars is natural in Python.
- Background monitor can be an `asyncio` task rather than a forked subshell, making cleanup on server shutdown more reliable.
- Testable: each step (session launch, dialog approval, prompt delivery, done-file polling) can be unit-tested with tmux mocked via subprocess injection.
- The `tmux send-keys -l` literal mode and pane capture are straightforward `subprocess.run` calls.

Cons:
- Reimplementation risk: subtle behavior differences from the reference shell implementation (e.g., the three-retry Enter logic for bracketed-paste inputs) must be reproduced exactly.

**Recommendation: Option B (Python reimplementation).**

The shell script's hardcoded paths make it non-portable as-is. A portable version requires enough rewriting that the reimplementation cost is comparable. Python's testability and packaging story are significantly better. The behavioral differences are small and well-documented in the reference implementation.

The reference shell implementation (`run-task.sh`) should be treated as the specification for the dialog approval sequence, the completion instruction suffix appended to the prompt, and the log file format — not as code to be called.

---

## 9. Non-Goals

The following are explicitly out of scope for v1 and should not be added without a design revision:

- **Scheduling / cron.** This server launches tasks on demand. Time-based triggering belongs in the caller or a separate scheduler process.
- **Retry logic.** If a task fails, the caller decides whether to relaunch. The server does not retry automatically.
- **Multi-host / remote execution.** All execution is local to the machine running the MCP server. Remote tmux over SSH is not supported.
- **Task dependency graphs.** No DAG or pipeline primitive. Sequential and parallel orchestration is the caller's responsibility.
- **Result parsing / structured output.** The server returns the raw log content. Parsing task output is the caller's responsibility.
- **Authentication / authorization between MCP host and server.** The server trusts the calling process completely. Access control is delegated to the OS (the server runs as the user's process).
- **Session persistence across server restarts.** The server re-derives state from the filesystem on restart but does not resume monitoring of sessions started by a previous instance.
- **Windows / non-Unix support.** tmux does not run on Windows. WSL2 is untested.
- **Streaming log output.** `get_task_log` returns a snapshot. Real-time streaming is not supported in v1.
- **Built-in prompt templating.** The caller constructs the full prompt string. No macro expansion, variable substitution, or template syntax is provided by the server.

---

## 10. Open Questions

The following require a PM decision before or during implementation:

**OQ-1: Done file cleanup semantics.**
The reference implementation removes the done file after the session is killed. If `auto_kill=false`, the done file is never removed by the server. Should the server remove the done file when `kill_task` is called on a `auto_kill=false` session? Current inclination: yes, to keep state consistent. Needs confirmation.

**OQ-2: Log file uniqueness on same-day re-runs.**
The reference implementation appends to the same log file if a slug is reused on the same calendar day (file named `{YYYY-MM-DD}-{slug}.md`). This can make it hard to distinguish multiple runs of the same slug. Should v1 use a timestamp-based filename (`{YYYY-MM-DD_HHMMSS}-{slug}.md`) and maintain a `latest-{slug}.md` symlink? Current inclination: yes, for cleaner observability. Needs confirmation before implementing `get_task_log`.

**OQ-3: Prompt injection blocklist default scope.**
The default blocklist (§5.3) is conservative and may produce false positives for legitimate prompts that contain code snippets with shell syntax. Should the blocklist be opt-in (empty by default, populated via `PROMPT_INJECTION_BLOCKLIST` env var) or opt-out (populated by default, suppressable)? The security-first position is opt-out (stricter default). Needs confirmation of which posture is appropriate for the target user base.

**OQ-4: tmux socket configuration.**
The server currently uses the default tmux socket. Users running multiple independent tmux servers (e.g., via `-L <socket>`) cannot use the server without a wrapper. Is first-class `-L <socket>` support needed in v1, or is a workaround (wrapper script for `TMUX_BIN`) acceptable?

**OQ-5: MCP transport.**
stdio transport is assumed (standard for local MCP servers). Should SSE (HTTP) transport also be supported in v1 to allow the server to run as a persistent daemon rather than a per-host subprocess? SSE transport adds complexity (port management, process supervision). Current inclination: stdio only in v1, SSE as a v2 consideration.

---

Copyright (c) 2026 vein-system. Licensed under MIT.
