#!/bin/sh
# SessionStart hook for the automailic plugin.
#
# Prints one line such as "automailic: 2 delegated task(s) waiting for Claude Code: …" when
# tasks are queued; Claude Code adds that stdout to the session as context. Prints nothing
# and exits 0 when there are no tasks, no token is configured, or automailic isn't running,
# so it never gets in the way of a session.
#
# $1 is the plugin's automailic_command option (default: automailic). The URL and token come
# from CLAUDE_PLUGIN_OPTION_AUTOMAILIC_URL / _TOKEN (exported to hooks by Claude Code), then
# AUTOMAILIC_URL / AUTOMAILIC_TOKEN, then the client config file.

AUTOMAILIC_BIN="${1:-automailic}"
if [ -z "$AUTOMAILIC_BIN" ]; then
  AUTOMAILIC_BIN=automailic
fi

case "$AUTOMAILIC_BIN" in
  */*) [ -x "$AUTOMAILIC_BIN" ] || exit 0 ;;
  *) command -v "$AUTOMAILIC_BIN" >/dev/null 2>&1 || exit 0 ;;
esac

"$AUTOMAILIC_BIN" bridge tasks list --brief 2>/dev/null
exit 0
