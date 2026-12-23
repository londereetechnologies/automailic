# Automailic

**A self-hosted AI agent for your email and chat that asks before it acts.**

Automailic connects to your mailboxes (IMAP/SMTP, Gmail, Microsoft Graph), reads and organizes
incoming mail, drafts replies, and runs the automations you describe in plain language. Anything
with consequences, such as sending, forwarding or changing configuration, goes through an approval
gate first, so a person stays in control of what leaves the building.

> **Status: alpha.** On `localhost` Automailic trusts the local machine and does not ask you to
> sign in, so **do not expose that mode to a network**. To run it on a server, use server mode
> (the [container image](docs/container-deployment.md) does this): sign-in is enforced on every
> API call. See [SECURITY.md](SECURITY.md) and the
> [deployment runbook](docs/deployment-runbook.md) before a hosted deployment.

## What it does

- **Agentic inbox.** Every thread is a conversation with an agent that can search, summarize,
  draft, file and follow up, with its reasoning and tool calls visible in the timeline.
- **Human approval built in.** Outbound mail and other side effects wait in an approval queue
  with a preview of exactly what will be sent; you approve, edit or deny.
- **Automation programs.** Describe standing rules ("quotes from new customers go to the Quotes
  folder and get a draft reply") and Automailic turns them into readable, testable programs.
- **Search and retrieval.** Hybrid full-text and vector search over your mail, usable by you and
  by the agent.
- **Extensible.** Add skills, connect MCP servers (with OAuth sign-in), or drive Automailic from
  Claude Code through the bundled [bridge plugin](integrations/claude-code/README.md).
- **Bring your own model.** Any OpenAI-compatible or Anthropic endpoint.

Design notes for each area live in [`docs/`](docs/); the roadmap is in
[`tasks/roadmap/`](tasks/roadmap/00-OVERVIEW.md).

## Prerequisites

- Python 3.13+
- Node.js 20+ *(only needed if you want to rebuild the frontend)*

## Quickstart — CLI

Get the CLI working in under two minutes.

```bash
git clone https://github.com/londereetechnologies/automailic.git && cd automailic

# Create and activate a virtual environment
python -m venv .venv && source .venv/bin/activate

# Install the package in editable mode (includes all dependencies)
pip install -e ".[dev]"

# Confirm the CLI is available
automailic --help
```

Start automailic once to create a local workspace and open the web UI:

```bash
automailic
```

`automailic` never prompts in the terminal. It starts the server and opens the browser, where the
config UI collects your model **API base URL**, infers the model from it (`api.openai.com` →
`gpt-5.4-mini`, `api.anthropic.com` → `claude-sonnet-4-6`, otherwise it asks) and takes your
**API key** in a secure form. Secrets are only ever typed into the browser, never into the
terminal or to an agent, and are stored encrypted.

For a terminal chat instead, run `automailic chat` (with the server running). It asks for the
base URL, then opens the same one-time secret page in your browser for the key.

Once the server is running, the commands just open pages in your browser:

```bash
automailic            # open the chat/config UI (starting the server if needed)
automailic plugin     # open the plugin page
automailic serve      # (re)start the server using saved config
```

Other sub-commands are available without re-running setup:

```bash
automailic status                  # show saved config, page URLs, and server state
automailic rules list              # list saved automation rules
automailic rules create --rule-json '{"name": "test", "enabled": false}'
automailic rules update <rule-id> --changes-json '{"enabled": true}'
automailic rules delete <rule-id>
automailic rules test --context-json '{"subject": "Hello"}' --rule-id <rule-id>
```

To save config without starting the server (useful for scripting; the key is still entered in the browser later):

```bash
automailic quickstart --configure-only --agent-base-url https://api.anthropic.com
```

## Quickstart — Web UI

The built frontend assets ship inside the Python package. No separate build step is needed to run the web UI.

```bash
git clone https://github.com/londereetechnologies/automailic.git && cd automailic

python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

# Start the server and configure the model + key in the web UI
automailic quickstart
```

`quickstart` opens your browser to the config UI at
`http://127.0.0.1:3000/ui/config?tenantId=<your-tenant>`, where the secure form
collects the model endpoint, model, and API key.

To restart the server later, or open a specific page:

```bash
automailic serve                    # uses saved config, opens the config UI
automailic serve --no-browser       # same, without opening the browser
automailic mail                     # open the mail page (starts the server if needed)
```

### Available UI pages

There are no "frames" to choose — the running server serves pages, and the URL
(or the matching `automailic` command) decides which one you see.

| Page | URL | Command | Purpose |
|---|---|---|---|
| Config / chat | `/ui/config` | `automailic` | Model endpoint and API key setup, rule management |
| Mail | `/ui/mail` | `automailic mail` | Standalone mail shell |
| Thread panel | `/ui/thread-panel` | — | Per-thread operator panel |
| Plugin | `/ui/plugin` | `automailic plugin` | Email-client plugin page |

### The browser's "not private" warning (local HTTPS)

Automailic always serves HTTPS. On your own computer it uses a certificate from a small local
certificate authority that automailic creates for you. That authority can vouch only for
`localhost`, `127.0.0.1` and `::1`, never for any other website. Until your computer trusts it,
browsers warn once. To fix that for good:

- click **Trust automailic on this computer** in the banner at the top of the app. Your computer
  asks you to confirm (macOS: your password or Touch ID; Windows: an install dialog). Then
  reload the page; or
- run `automailic tls trust` in a terminal. `automailic tls status` shows the state, and
  `automailic tls untrust` undoes it.

One trust covers every automailic workspace you run on this computer. Firefox keeps its own list;
the banner and `automailic tls trust` explain how to add it there. On Linux, the automatic step
covers Chrome, Chromium and Edge (it needs `certutil` from your distribution's NSS tools). A
server that other people reach over the network needs a real certificate instead
(`docs/deployment-runbook.md` §4).

### Supplying the agent API key

Use the terminal wizard (above) or the config UI's secure key form; both write the key into the
encrypted vault. For scripted setups you can instead put the key in
`~/.automailic/sensitive-config.json` (`automailic status` shows the path):

```json
{
  "tenants": {
    "<your-tenant-id>": {
      "agent_runtime": {
        "api_key": "sk-..."
      }
    }
  }
}
```

The next time automailic opens the workspace it imports the key into the vault and removes it
from that file.

### Optional: a decision model for classify steps

Automation `classify` steps run on the assistant's model by default. Connect a small,
fast *decision model* and they run on it instead, for a fraction of the cost, and report how
sure they are, so a step can hold back decisions it isn't sure of (`min_confidence`,
`uncertain`) and a policy `check` can guard replies that go out on their own. Supported:
TypeSafe Jev and other servers with the System One API (simple-jev, Laya), any
OpenAI-compatible model that returns token log-probabilities (e.g. a local Ollama), or a
smaller model on the assistant's own provider. Ask the assistant to "connect a decision
model", or use `POST /api/config/decision` (key: `POST /api/config/decision/secret` or
`AUTOMAILIC_DECISION_API_KEY`). See `docs/automation-program.md` §10.

### Separate workspaces (`AUTOMAILIC_HOME`)

A workspace — `config.json`, `sensitive-config.json` and `data/` (database, key file, sandbox
mail) — lives in `~/.automailic`. Set `AUTOMAILIC_HOME` to run a second, fully separate one, e.g.
for a demo. Give it its own port while your real server runs (the "already running" check only
looks at the port):

```bash
export AUTOMAILIC_HOME=~/.automailic-demo
automailic quickstart --configure-only --port 3100 --tenant-name "Castle & Compass"
```

### Moving to another deployment

To move a workspace, for example from a laptop to an always-on cloud container, export a
passphrase-encrypted bundle and import it on the other side:

```bash
automailic migrate export -o move.acbak   # on the old deployment (stop its server first)
automailic migrate import move.acbak      # on the new one, then (re)start its server
```

The new deployment picks up each mailbox's feed where the old one stopped. Mail that arrived in
between is processed as new mail, and the old deployment stops processing so the two never both
act on a message. See [docs/migration.md](docs/migration.md), which also covers how mail is
caught up after a deployment was offline.

## Local sandbox mailbox (demos, trials, tests)

A directory-backed mailbox (provider `local`) that runs the real ingest pipeline, automation
program and web UI without a Microsoft/Google account. Messages are real `.eml` files under
`<data_dir>/local-mail/<address>/`; mail sent to another sandbox mailbox lands in its Inbox.

```bash
automailic mailbox add-local --address quotes@castleandcompass.example --display-name "Castle & Compass Quotes"
automailic serve --no-browser        # the mail watcher picks new Inbox mail up within ~1 s

# A customer writes in (Jane becomes a sandbox mailbox too, so replies reach her):
automailic mail compose-test --from "Jane Smith <jane@example.com>" --to quotes@castleandcompass.example \
  --subject "Quote request: Highlands, 7 nights" --body "Two adults, mid-May." --attach brief.pdf
automailic mail deliver --to quotes@castleandcompass.example request.eml   # or '-' for stdin; --fresh re-sends a fixture as new mail
automailic mail list --address jane@example.com                           # did the reply (and its PDFs) arrive?
automailic mail compose-test --from jane@example.com --reply-latest --body "Booked, thanks!"
```

From Python: `automailic.drivers.local` has `deliver_local_message(root, to_address, raw_bytes_or_EmailMessage)`,
`compose_local_message(...)`, `LocalMailStore(root).send(...)` and `provision_local_mailbox(runtime, tenant_id, ...)`.

## Frontend development

The Vite dev server hot-reloads the React source. It expects the API server to be running on port 3000.

```bash
# Terminal 1 — Python API backend
automailic serve --no-browser

# Terminal 2 — Vite dev server
cd frontend
npm install
npm run dev          # http://localhost:5173 by default
```

To rebuild the bundled assets into the Python package:

```bash
cd frontend
npm run build        # outputs to src/automailic/web/static/ui/
```

## Running tests

```bash
PYTHONPATH=src pytest
```

## Docker

```bash
cp docker/automailic.env.example .env   # set the master key, Entra sign-in app and owner email
docker compose up -d --build
```

The container configures itself from `AUTOMAILIC_*` environment variables and keeps all state on
the `/data` volume. It runs unprivileged and always requires sign-in. It serves HTTPS itself, or
plain HTTP behind a TLS-terminating proxy (`AUTOMAILIC_TLS_TERMINATED_BY_PROXY=1`). See
[docs/container-deployment.md](docs/container-deployment.md) for settings, migrating an existing
workspace, and Azure.

## Upgrading from autocomms

Automailic was previously called *autocomms*. Existing installs keep working without changes:

- `AUTOCOMMS_*` environment variables are still read (the `AUTOMAILIC_*` name wins if both are set).
- An existing `~/.autocomms` workspace, its database, the OS-keychain key, the local certificate
  authority you already trusted and older backup archives are found and used where they are.
- The `autocomms` command remains as a deprecated alias for `automailic` until 0.2.

After pulling, reinstall (`pip install -e ".[dev]"`) and restart the server with `automailic serve`
(or `python -m automailic serve`). If you use the Claude Code plugin, reinstall it as
`automailic@automailic-local` (see [integrations/claude-code](integrations/claude-code/README.md)).

## Contributing

Contributions are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for the workflow (tests, the
frontend bundle, keeping docs in sync) and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md). Please report
security issues privately as described in [SECURITY.md](SECURITY.md).

## Project layout

```
src/automailic/
  cli.py                  # Typer CLI (the automailic command)
  api/                    # FastAPI application and routes
  agent_runtime/          # Agent execution layer
  conversation_manager/   # Per-conversation agent wakes and state
  program/                # Automation programs (parse, compile, render)
  drivers/                # Mail drivers (IMAP/SMTP, Gmail, Graph, local sandbox)
  ingest/                 # Mail-watch ingestion
  persistence/            # SQLite and Postgres drivers
  rag/                    # Hybrid search index
  security/               # Secret vault, key providers, backups
  bridge/                 # Claude Code bridge (MCP server, delegated tasks)
  web/                    # Templates and the bundled frontend build
frontend/                 # React/TypeScript/Tailwind source
integrations/claude-code/ # Claude Code plugin and marketplace
demo/travel_agency/       # End-to-end demo with mock MCP servers
docs/                     # Design and architecture notes
tasks/                    # Roadmap, implementation plans and user stories
```

## License

[MIT](LICENSE)
