"""Security boundary enforcement.

Covers:
- slug validation (§5.4)
- cwd sandbox enforcement (§5.2)
- prompt injection blocklist (§5.3, OQ-3 confirmed: opt-out / default-enabled)
"""

import re
from pathlib import Path

from .config import Config

# ---------------------------------------------------------------------------
# Slug validation
# ---------------------------------------------------------------------------

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


def validate_slug(slug: str) -> bool:
    """Return True if *slug* matches the allowed pattern ^[a-z0-9][a-z0-9-]{0,62}$."""
    return bool(_SLUG_RE.match(slug))


# ---------------------------------------------------------------------------
# cwd sandbox enforcement
# ---------------------------------------------------------------------------


def validate_cwd(cwd: str, config: Config) -> Path:
    """Resolve *cwd* and verify it is within the configured sandbox.

    Returns the resolved Path on success.
    Raises ValueError with a descriptive message on failure.
    """
    p = Path(cwd)
    if not p.exists():
        raise ValueError(f"CWD_NOT_FOUND: {cwd!r} does not exist")

    resolved = p.resolve()
    sandbox = config.task_cwd_sandbox

    # Prefix check: resolved must equal sandbox or be inside it
    try:
        resolved.relative_to(sandbox)
    except ValueError:
        raise ValueError(
            f"CWD_OUTSIDE_SANDBOX: {resolved!r} is outside sandbox {sandbox!r}"
        )

    return resolved


# ---------------------------------------------------------------------------
# Prompt injection blocklist (opt-out, default-enabled; OQ-3)
# ---------------------------------------------------------------------------

# Default blocklist patterns cover the categories defined in DESIGN.md §5.3.
# These are intentionally conservative; false positives are acceptable because
# the cost of a miss is higher than the cost of a rejected legitimate prompt.
_DEFAULT_BLOCKLIST_PATTERNS: list[str] = [
    # Shell metacharacters that could escape the tmux send-keys boundary
    r"`",
    r"\$\(",
    r"\$\{",
    r"&&",
    r"\|\|",
    r";\s",
    # tmux send-keys escape sequences
    r"\\x[0-9a-fA-F]{2}",
    r"\\u[0-9a-fA-F]{4}",
    r"\\033",
    # Newline injection in the send-keys stream
    r"\\n",
    r"\\r",
    # References to known-sensitive paths
    r"~/\.claude",
    r"/etc/passwd",
    r"id_rsa",
]


def _build_blocklist(config: Config) -> list[re.Pattern[str]]:
    """Compile the effective blocklist patterns from defaults + env extras."""
    patterns = list(_DEFAULT_BLOCKLIST_PATTERNS)
    patterns.extend(config.prompt_injection_blocklist_extra)
    return [re.compile(p) for p in patterns]


def check_prompt_injection(prompt: str, config: Config) -> str | None:
    """Check *prompt* against the injection blocklist.

    Returns None if the prompt is clean.
    Returns the matched pattern string if a suspicious pattern is found.

    When PROMPT_INJECTION_BLOCKLIST=disabled, always returns None (OQ-3).
    """
    if not config.prompt_injection_enabled:
        return None

    compiled = _build_blocklist(config)
    for pattern in compiled:
        if pattern.search(prompt):
            return pattern.pattern
    return None
