#!/bin/sh
# Dev launcher for the local Automailic backend (used by .claude/launch.json).
# Runs from the repo root regardless of the caller's cwd and puts src/ on the path
# so no editable install is required.
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT" || exit 1
export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
exec "$ROOT/.venv/bin/python" -m automailic serve --no-browser "$@"
