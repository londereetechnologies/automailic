# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[semantic versioning](https://semver.org/) (pre-1.0: minor versions may break things).

## [Unreleased]

### Added

- `automailic migrate export / import / resume`: move a workspace between deployments (laptop ↔
  cloud) with one passphrase-encrypted bundle. It carries every config scope, artifacts and
  files, each mailbox's mail-watch cursor (so the new deployment resumes the feed where the old
  one stopped and processes the mail that arrived in between), and, by default, the stored
  credentials, re-encrypted under the target's own root. Export hands the mail off: the old
  deployment stops processing until `migrate resume`. The API offers the same through
  `POST /api/backups/export` (`"scope": "migration"`, optional `"handoff": true`) and
  `POST /api/backups/handoff/resume`. See `docs/migration.md`.
- Signing in to a hosted MCP server works from the desktop app, which opens the sign-in in the
  system browser, and no longer depends on the sign-in window reporting back: the UI also asks the
  server how the sign-in ended (`GET /api/mcp/oauth/attempts/{attempt_id}`).

### Fixed

- Importing a `full` backup twice no longer fails on event sequence numbers. Events already
  present are skipped.

### Changed

- Fewer dependencies: the server now depends on `pydantic-ai-slim` with only the OpenAI and
  Anthropic clients and MCP, instead of the full `pydantic-ai` with every provider's SDK (162
  packages down to 89). The Postgres driver moved to an extra: install
  `automailic[postgres]` to use `PostgresAsyncPersistenceDriver`. The Docker image includes it.
- Renamed the project from *autocomms* to **Automailic**: the Python package, the CLI, the
  `AUTOMAILIC_*` environment variables, the `~/.automailic` workspace and the Claude Code plugin
  (`automailic@automailic-local`).

### Compatibility

- `AUTOCOMMS_*` environment variables are still honoured.
- Existing `~/.autocomms` workspaces, `autocomms.db` databases, the `autocomms.secret-root`
  keychain entry, the previously trusted local CA, and `autocomms-backup` archives are used in
  place. Nothing is moved or rewritten.
- `autocomms` remains as a deprecated CLI alias until 0.2.

## [0.1.0]

First public release.
