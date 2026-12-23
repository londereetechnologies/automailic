# Moving a workspace between deployments

> Status: **built** (CLI + API). No button in the web UI yet.
> Code: `src/automailic/security/backup.py` (`kind=migration`),
> `src/automailic/ingest/supervisor.py` (`hand_off` / `resume_after_handoff`),
> `automailic migrate …` in `src/automailic/cli.py`. Tests: `tests/test_migration.py`.

A workspace can move from one deployment to another, for example from a laptop that sleeps to a
cloud container that is always on, and back again. The new deployment picks up the mail feed at
the point where the old one stopped. Mail that arrived in between is processed as new mail. It
is not skipped, and it is not processed twice.

## The short version

On the deployment you are leaving (stop its server first):

```bash
automailic migrate export -o move.acbak
```

Copy `move.acbak` to the new deployment, then run:

```bash
automailic migrate import move.acbak
```

Then start or restart the new deployment's server. In a container, run the import with
`docker compose exec automailic automailic migrate import /data/move.acbak` and then
`docker compose restart`.

Both commands ask for the bundle passphrase on the terminal. Without a terminal, they read it
from `--passphrase-file` or from `AUTOMAILIC_MIGRATION_PASSPHRASE`. They never take it as an
argument, so it does not end up in your shell history. Export requires at least 12 characters,
because the bundle can hold your mail credentials.

## What travels

| In the bundle | Notes |
|---|---|
| Users, mailboxes, conversations, messages, events | Everything the `full` backup has |
| Automation programs, skills, prompts, branding, settings | Every config scope: tenant, mailbox, user |
| Mailbox views, groups and memberships, artifacts, files (with their bytes) | |
| Each mailbox's **mail-watch cursor** and last poll time | So the new deployment resumes the feed where the old one stopped |
| What the program's **`later:` steps** are still waiting to do | The new deployment carries them out when they are due |
| **Stored credentials** (mail passwords and OAuth tokens, model and MCP keys) | Included by default. Use `--no-secrets` to leave them out |

| Never in the bundle | Why |
|---|---|
| The vault key (`security.dek.*`) | It only works under the old host's root. The target encrypts the imported credentials under its own root |
| Secrets the old deployment took from **environment variables** | The deployment owns those (`docs/secret-security.md` §3.4). Export lists them by name so you can set them on the target |
| Push subscriptions (Graph webhooks) | They point at the old host's URL. The target creates its own |
| In-flight sign-in forms, secret links, browser sessions | They belonged to the old host's pages |
| The search index | Rebuilt from the restored content |

The bundle uses the same container as backups: AES-256-GCM under a key derived from your
passphrase with Scrypt. It is useless without the passphrase. Treat it like a password manager
export anyway, and delete it once the move is done. The CLI writes it owner-only (`0600`).

Every record is moved to the importing deployment's tenant, so the two deployments do not need
the same tenant id. Importing the same bundle twice changes nothing.

## Handoff: never two deployments on one mailbox

If two deployments watch the same mailbox, both act on each new message: two drafts, two
auto-replies, two moves. So by default, `migrate export` **hands off** first:

1. It records a handoff marker (`deployment.handoff`) in the old deployment's database.
2. While the marker is set, that deployment's mail watcher polls nothing, ignores push
   notifications, and replays no interrupted agent turns. This holds across restarts.
3. It carries out no more `later:` actions (delete in 5 days, archive in 4 hours). The ones still
   waiting go into the bundle, and the new deployment runs them. If the mail moves back later,
   the ones the other deployment already dealt with are dropped, not run a second time.
4. The bundle is built *after* the marker is set, so the cursors it carries are final.

The CLI refuses to hand off while the server is running, so that no poll or agent turn is half
done when the bundle is cut. Through the API (`POST /api/backups/export` with
`"scope": "migration", "handoff": true`), the running server sets the marker and waits for any
poll round in progress to finish before it builds the bundle. **One caveat for the API path:**
an agent turn that is already running in the background still finishes on the old deployment.

Other commands:

- `automailic migrate export --keep-running` exports a copy without handing off, for example to
  test a cloud deployment. Don't leave both deployments running against the same mailbox.
- `automailic migrate resume` (or `POST /api/backups/handoff/resume`) takes the mail back if you
  abandon the move. If you already imported the bundle elsewhere, stop that deployment first.
- `automailic status` shows `mail_handoff: …` while a deployment is handed off.

Importing a bundle clears any handoff marker on the importing deployment. So moving back
(laptop → cloud → laptop) is the same two commands in the other direction.

## Catching up after downtime

This applies to migrations and also to an ordinary laptop that was shut for the weekend. Each
mailbox's watch keeps a durable cursor (`mail_watch_state`): an IMAP UID high-water mark, a
Gmail `historyId` or a Graph `deltaLink`. On start, the watcher asks the provider for
everything since that cursor and processes it as live mail, so programs run and the agent wakes.
The same happens after a migration, with the cursor carried in the bundle.

If the deployment was off for longer than the provider keeps its change history, the cursor
expires. The watcher then starts a fresh feed and processes every inbox message received since
the last good poll, minus one hour of margin for clock skew. It lists up to 500 messages and
logs a warning if more may have been missed. Messages it has already stored are deduplicated.

Work that a shutdown cut off is also resumed on start: agent turns that were woken but never ran
are replayed, and so is arrival work (copy, mark, move, `later:`). Runs that died mid-turn are
marked failed so they don't pin a conversation.

A brand-new mailbox, with no cursor, is different. Its first start only *backfills* the most
recent mail for search and history, and runs no automation on it. Without the carried cursor, a
migrated mailbox would be treated as brand new, and mail that arrived during the move would
be stored but never acted on. That is why the cursor travels in the bundle.

## Things to know

- **OAuth app registrations.** Gmail and Microsoft tokens are tied to the OAuth client that
  issued them. If the new deployment uses a different client ID (for example its own Entra app
  registration), the imported tokens are refused and the mailbox shows "needs sign-in". Sign in
  once more and the watch resumes from the carried cursor.
- **Stale mail after a long outage.** Mail caught up after downtime is processed like new mail,
  including any auto-reply steps in your program. If that matters, add a date condition to
  those steps.
- **Phones.** Nothing here assumes a server. A future mobile deployment would import the same
  bundle, but how it would run the watch loop in the background is still open.
