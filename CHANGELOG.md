# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[semantic versioning](https://semver.org/) (pre-1.0: minor versions may break things).

## [Unreleased]

## [0.1.0] - 2026-12-23

First public release.

### Added

- `automailic migrate export / import / resume`: move a workspace between deployments (laptop ↔
  cloud) with one passphrase-encrypted bundle. It carries every config scope, artifacts and
  files, each mailbox's mail-watch cursor (so the new deployment resumes the feed where the old
  one stopped and processes the mail that arrived in between), and, by default, the stored
  credentials, re-encrypted under the target's own root. Export hands the mail off: the old
  deployment stops processing until `migrate resume`. The API offers the same through
  `POST /api/backups/export` (`"scope": "migration"`, optional `"handoff": true`) and
  `POST /api/backups/handoff/resume`. See `docs/migration.md`.
- Sign in with Google on a server deployment: set `AUTOMAILIC_GOOGLE_CLIENT_ID` (a Google OAuth
  "Web application" client) and the sign-in screen offers **Continue with Google**. The server
  accepts only an ID token issued to that client ID, so a Google token minted for any other app
  can't be replayed into the login. See `docs/container-deployment.md` §2a.
- Connect mailboxes by signing in to them: **Add Gmail** / **Add Outlook** in Connections, with no
  app password. One account can hold several mailboxes, and any of their logins opens it. The host
  sets how many each person may connect. Needs `AUTOMAILIC_GOOGLE_CLIENT_SECRET` and/or
  `AUTOMAILIC_ENTRA_CLIENT_SECRET` (Azure: `googleClientSecret`, `entraClientSecret`). See
  `docs/container-deployment.md` §2b.
- Azure template: `accessMode = 'tailscale'` serves Automailic only to devices on your tailnet
  (Tailscale Serve, HTTPS on the `ts.net` name), with no app port open to the internet.
  `googleClientId` sets up Google sign-in, and the Entra IDs are now optional. See
  `docs/customer-hosted.md` §4.6 and `docs/private-cloud-gmail.md`.
- Signing in to a hosted MCP server works from the desktop app, which opens the sign-in in the
  system browser, and no longer depends on the sign-in window reporting back: the UI also asks the
  server how the sign-in ended (`GET /api/mcp/oauth/attempts/{attempt_id}`).

### Fixed

- Opening Connections (or any other connection check) no longer interrupts a mail catch-up. The
  check signs in on a connection of its own; the shared one is replaced only when the login
  changed or it stopped answering.
- After `automailic migrate export`, the old deployment no longer carries out `later:` actions
  (scheduled deletes, archives, moves). They travel in the bundle, and the new deployment runs them.
- Setting up a second mailbox no longer overwrites the first: a different address gets its own
  mailbox, within the person's allowance.
- Setting up a mailbox by asking the assistant now needs the same permission as the settings API.
- An Entra app attached to a mailbox is trusted for sign-in only when a workspace manager owns the
  mailbox (or it is shared). Otherwise a member could have signed in as anyone.
- `/api/me` describes the signed-in person instead of always the workspace owner.
- `/api/auth/oauth/google` no longer accepts a Google access token issued to any app. It accepts
  only tokens issued to the web client (`AUTOMAILIC_GOOGLE_CLIENT_ID`) or the desktop app's
  client (`AUTOMAILIC_DESKTOP_GOOGLE_CLIENT_ID`), and refuses Google when neither is set.
- Azure VM: stopping the service (`systemctl stop/restart automailic`) no longer fails on the
  compose file's required variables.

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
