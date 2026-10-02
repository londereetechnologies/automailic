"""MCP stdio execution sandbox — command allowlist, shell-injection guard, threat model.

Threat model
------------
MCP stdio servers are OS-level subprocesses: a ``command`` string and optional ``args``
are passed directly to ``MCPServerStdio``, which spawns the binary.  Without validation
this is arbitrary remote code execution — an admin-capable user can register
``command="rm", args=["-rf", "/"]`` or use shell metacharacters to chain extra commands.

Mitigations applied here
~~~~~~~~~~~~~~~~~~~~~~~~~
1. **Shell-metacharacter rejection** — ``command`` (and each element of ``args``) must
   not contain characters that carry meaning to a shell (``|&;<>()$`\\!``).  We never
   pass the string to a shell, but the metacharacter check catches obvious injection
   attempts early and produces a clear diagnostic.

2. **Command allowlist / absolute-path requirement** — only binary names on the
   :data:`STDIO_COMMAND_ALLOWLIST` or absolute filesystem paths (``/usr/bin/node``,
   ``/home/app/.venv/bin/uvx``) are accepted.  The allowlist covers the common MCP
   ecosystem launchers (``node``, ``npx``, ``uvx``, ``python``, ``python3``).  Operators
   who need a custom binary must provide the full absolute path; this makes "what runs"
   auditable without hardcoding every possible interpreter.

3. **Process-group isolation** — stdio servers are spawned in a new process group
   (``start_new_session=True`` / ``os.setsid``).  This prevents a rogue server from
   delivering signals to the Automailic process group and limits orphan-cleanup blast
   radius.

4. **Minimal environment** — by default the child inherits only a stripped-down
   ``PATH``.  Callers may supply explicit env vars; the parent environment (which can
   contain auth tokens, secrets, etc.) is **not** forwarded.

5. **Elevated approval gate** — stdio server registration requires an admin-mode tool
   call (``required_permission="admin"`` on the ``tools.register`` tool).  This is
   enforced at the :mod:`automailic.tool_framework` gate, not here; this module only
   documents the requirement and provides helpers the registration path calls.

Non-mitigations / residual risks
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
* Allowlisted commands (e.g. ``npx``) can themselves download and execute arbitrary
  JS/Python packages.  Runtime sandboxing (seccomp, namespaces, containers) is out of
  scope for this layer; operators should constrain network / filesystem access at the
  OS level for production deployments.
* ``args`` elements are NOT separately allowlisted — an attacker who can register a
  server could still pass a dangerous arg to an allowlisted binary (e.g.
  ``npx --eval "require('child_process').execSync('...')"``).  Shell-metacharacter
  rejection removes the most obvious chaining, but does not prevent all misuse of
  allowlisted binaries.
* Path-traversal in absolute paths (``../../suid-binary``) is normalised by
  :func:`validate_stdio_command` but not checked against a filesystem ACL.

Public API
----------
- :data:`STDIO_COMMAND_ALLOWLIST` — frozenset of approved bare command names.
- :func:`validate_stdio_command` — raise :class:`McpSandboxError` if rejected.
- :func:`validate_stdio_cwd` — require an absolute working directory.
- :func:`safe_env` — return a minimal env dict for child processes.
"""

from __future__ import annotations

import os
import re
from pathlib import PurePosixPath

# ---------------------------------------------------------------------------
# Shell metacharacter detection
# ---------------------------------------------------------------------------

# Characters that carry meaning in a POSIX shell.  We reject them in both the
# command and each argument element so that even if a downstream library ever
# uses shell=True the injection is pre-emptively blocked.
_SHELL_META_RE = re.compile(r"[|&;<>()`$\\\"\'\!{}\[\]\n\r\t]")

# ---------------------------------------------------------------------------
# Allowlist of bare (non-path) command names permitted to launch stdio servers
# ---------------------------------------------------------------------------

#: Approved bare binary names.  Absolute paths bypass this list but still
#: undergo metacharacter and normalisation checks.
STDIO_COMMAND_ALLOWLIST: frozenset[str] = frozenset(
    {
        # Node.js ecosystem — the dominant MCP server runtime
        "node",
        "npx",
        # Python / uv ecosystem
        "python",
        "python3",
        "uv",
        "uvx",
        # Ruby — some MCP servers ship as gems
        "ruby",
        # Deno — alternative JS runtime used by some MCP packages
        "deno",
    }
)


class McpSandboxError(ValueError):
    """Raised when an MCP stdio command or argument fails sandbox validation.

    Callers should surface this as a user-visible error; never swallow it.
    """


def _check_metacharacters(value: str, *, label: str) -> None:
    """Raise :class:`McpSandboxError` if *value* contains shell metacharacters."""
    match = _SHELL_META_RE.search(value)
    if match:
        raise McpSandboxError(
            f"MCP stdio {label} contains a shell metacharacter "
            f"({match.group()!r}) which is not permitted. "
            f"Provide a safe command/argument with no shell-special characters."
        )


def validate_stdio_command(command: str, args: list[str] | None = None) -> str:
    """Validate *command* (and optionally *args*) for stdio MCP server launch.

    Performs three checks in order:
    1. Shell metacharacter rejection (command and every arg element).
    2. For bare names: membership of :data:`STDIO_COMMAND_ALLOWLIST`.
    3. For paths (containing ``/``): must be absolute after normalisation.

    Args:
        command: The binary name or path to launch.
        args: Optional list of argument strings.  Each element is checked for
            metacharacters but not individually allowlisted.

    Returns:
        The command string unchanged (callers can chain: ``cmd = validate_stdio_command(cmd)``).

    Raises:
        McpSandboxError: if any validation check fails.
    """
    if not command or not command.strip():
        raise McpSandboxError("MCP stdio command must not be empty.")

    command = command.strip()

    # 1. Check command for shell metacharacters.
    _check_metacharacters(command, label="command")

    # 2. Allowlist / absolute-path requirement.
    if "/" in command or "\\" in command:
        # Treat as a filesystem path — must be absolute.
        normalised = str(PurePosixPath(command))
        if not normalised.startswith("/"):
            raise McpSandboxError(
                f"MCP stdio command {command!r} looks like a relative path. "
                "Use an absolute path (e.g. /usr/bin/node) or a bare command "
                f"name from the approved list: {sorted(STDIO_COMMAND_ALLOWLIST)!r}."
            )
    else:
        # Bare command name — must be on the allowlist.
        if command not in STDIO_COMMAND_ALLOWLIST:
            raise McpSandboxError(
                f"MCP stdio command {command!r} is not on the approved command list. "
                f"Allowed commands: {sorted(STDIO_COMMAND_ALLOWLIST)!r}. "
                "To use a custom binary provide its absolute path (e.g. /usr/bin/my-mcp-server)."
            )

    # 3. Check each argument for shell metacharacters.
    for index, arg in enumerate(args or []):
        _check_metacharacters(arg, label=f"arg[{index}] ({arg!r})")

    return command


def validate_stdio_cwd(cwd: str) -> str:
    """Validate the working directory for a stdio MCP server; return it normalised.

    The directory must be absolute (``~`` is expanded) so what runs where stays auditable
    and never depends on the Automailic process's own cwd. It is never passed through a
    shell, so only control characters are rejected — a directory name may legitimately
    contain spaces or parentheses. Existence is checked at spawn time (a missing directory
    surfaces as a connection error).

    Raises:
        McpSandboxError: if *cwd* is empty, relative, or contains control characters.
    """
    if not isinstance(cwd, str) or not cwd.strip():
        raise McpSandboxError("MCP stdio cwd must not be empty.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cwd):
        raise McpSandboxError("MCP stdio cwd contains a control character, which is not permitted.")
    expanded = os.path.expanduser(cwd.strip())
    if not os.path.isabs(expanded):
        raise McpSandboxError(
            f"MCP stdio cwd {cwd!r} is a relative path. Use an absolute directory path."
        )
    return os.path.normpath(expanded)


# ---------------------------------------------------------------------------
# Minimal environment for child processes
# ---------------------------------------------------------------------------

#: Env vars forwarded from the parent when building a minimal child environment.
#: Intentionally narrow — callers layer extra vars on top.
_FORWARDED_ENV_VARS: tuple[str, ...] = ("HOME", "TMPDIR", "TMP", "TEMP", "LANG", "LC_ALL")

#: Minimal PATH suitable for most Unix-like systems; includes common brew / nix paths.
_MINIMAL_PATH = "/usr/local/bin:/usr/bin:/bin:/opt/homebrew/bin:/opt/homebrew/sbin"


def safe_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return a minimal environment dict for spawning an MCP stdio child process.

    The parent's environment is **not** inherited; only a small set of non-sensitive
    vars (``HOME``, ``TMPDIR``, locale) are forwarded, plus a hard-coded minimal
    ``PATH``.  Caller-supplied *extra* vars (e.g. resolved secrets) are merged last.

    Args:
        extra: Additional env vars to merge in (e.g. API keys required by the server).
            These take precedence over the forwarded defaults.

    Returns:
        A ``dict[str, str]`` ready to pass as ``env=...`` to subprocess constructors.
    """
    env: dict[str, str] = {"PATH": _MINIMAL_PATH}
    for key in _FORWARDED_ENV_VARS:
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    if extra:
        env.update(extra)
    return env
