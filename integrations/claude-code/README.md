# automailic for Claude Code

This local marketplace ships one plugin, `automailic`. It connects a Claude Code session to a
running automailic workspace. With it, Claude Code can:

- **work the tasks automailic's agent delegates**, such as a bespoke itinerary PDF, an accessibility
  guide or a custom brochure, and hand the files back into the conversation;
- **read conversations and their files**, with email content wrapped and labelled as untrusted;
- **pull and push files** inside the project directory only;
- **post instructions** to automailic's agent in a conversation (the agent wakes and acts);
- **see pending approvals** (deciding them needs an extra scope that is off by default).

The plugin bundles:

| Component | What it does |
| --- | --- |
| `.mcp.json` | Starts `automailic mcp-serve`, a stdio MCP server that is a thin client of the automailic API. |
| `skills/automailic` | How to work the task queue, message the agent and treat email safely. |
| `skills/automailic-documents` | How to produce client-ready PDF/DOCX deliverables and hand them back. |
| `commands/automailic-tasks.md` | `/automailic:automailic-tasks [task-id]`: pull the queue and work it. |
| `hooks/hooks.json` | SessionStart hook that says "N automailic tasks waiting" (silent otherwise). |

Architecture, security model and the delegation flow are described in
[docs/claude-code-bridge.md](../../docs/claude-code-bridge.md).

## Setup

### 1. Run automailic and register Claude Code

```bash
automailic serve          # or just `automailic`
automailic apps register --name "Claude Code" --write-client-config
```

`--write-client-config` saves the server URL and a scoped app token to
`~/.automailic/claude-code-bridge.json` (mode `0600`). The MCP server and CLI on this machine
read it automatically, so you have nothing to paste. The token is also printed once. automailic
stores only its hash.

You can do the same by chatting: ask the automailic agent to "connect Claude Code". It activates
the *Claude Code bridge* skill and calls `apps.register` (you approve it). The token is never put
in the conversation: the agent either writes the same client config file or gives you a one-time
link that shows the token.

Default scopes: `conversations:read`, `messages:write`, `files:read`, `files:write`, `tasks:work`
and `approvals:read`. Add `--allow-approvals` for `approvals:decide` only if you want Claude Code
to be able to approve or deny actions.

### 2. Install the plugin

```bash
claude plugin marketplace add /path/to/automailic/integrations/claude-code
claude plugin install automailic@automailic-local --scope user
```

When you enable it, Claude Code asks for three options (you can change them later in `/config`):

- `automailic_command`: how to run the CLI. Keep `automailic` if it's on your PATH; otherwise use
  the full path, for example `/path/to/automailic/.venv/bin/automailic`.
- `automailic_url`: leave empty to use the client config file or the saved local server
  (`https://127.0.0.1:3000`, trusted through its self-signed certificate).
- `automailic_token`: leave empty when you used `--write-client-config`. Otherwise paste the app
  token; it is stored in your OS keychain.

To try the plugin for one session without installing it: `claude --plugin-dir /path/to/automailic/integrations/claude-code/plugins/automailic`.

### Alternative: just the MCP server

```bash
claude mcp add --transport stdio --scope user automailic -- /path/to/automailic/.venv/bin/automailic mcp-serve
```

Add `--env AUTOMAILIC_URL=… --env AUTOMAILIC_TOKEN=…` when you didn't write the client config
file. `automailic apps register` prints this command with the right paths filled in
(`--print-mcp-command` prints only that line). Without the plugin the tools are named
`mcp__automailic__<tool>`; with it, `mcp__plugin_automailic_automailic__<tool>`.

### 3. Check it

In Claude Code, run `/mcp`: `automailic` should be connected. Then ask: *"call the automailic
whoami tool"*.

### Optional: live push of new tasks (channels, research preview)

The MCP server declares the `claude/channel` capability. In a session that opted in, new
delegated tasks and approvals-needed arrive as `<channel source="automailic" kind="task" …>`
events instead of waiting for you to ask. During the preview, a custom channel needs the
development flag:

```bash
claude --dangerously-load-development-channels plugin:automailic@automailic-local
# or, for the bare MCP server:
claude --dangerously-load-development-channels server:automailic
```

Channels need claude.ai or Console authentication, and on Team or Enterprise plans an admin must
enable them. Without the flag, the events are dropped silently and everything else works the same.

## Using it

- *"What's waiting for me in automailic?"* runs `list_tasks` and `list_pending_approvals`.
- `/automailic:automailic-tasks` works the whole queue; `/automailic:automailic-tasks task_ab12…` works one task
  (plugin commands are namespaced by the plugin name).
- *"Upload ./brochure.pdf to the Lisbon conversation and ask the agent to attach it to the
  reply"* runs `upload_file` then `send_message`.

### Without MCP (CLI fallback)

```bash
automailic bridge whoami
automailic bridge tasks list [--brief]
automailic bridge tasks claim <task_id>
automailic bridge tasks complete <task_id> --summary "…" --output ./automailic-files/tasks/<task_id>/outputs/file.pdf
automailic bridge tasks fail <task_id> --reason "…"
automailic bridge files list|pull|push <conversation_id> …
automailic bridge send <conversation_id> "message for the agent"
automailic bridge show <conversation_id>
```

## Admin console (optional)

The same connection can make a Claude Code session a read-only console for the workspace. It can
check health and mail flow, read automation programs, explain why an email went where it did,
and search mail. Grant the two opt-in scopes (the owner must be an org admin or the workspace
owner for `admin:read`):

```bash
automailic apps register --name "Claude Code" --allow-search --allow-admin-read --write-client-config --no-show-token
# or, for an existing app:
automailic apps update <app_id> --add-scope mail:search --add-scope admin:read
```

Reconnect with `/mcp`. The `automailic-admin` skill then uses `admin_status`, `get_program`,
`explain_message`, `search_mail` and `read_mail`. For secrets automailic is waiting for, such as the
model key, `request_secret_entry` gives you a one-time link where you type the value into automailic;
Claude never sees it. Without MCP, use `automailic bridge status
[--brief]` and `automailic bridge search "<words>" [--read]`. See `docs/claude-admin-console.md`.

## Headless workers (spawn mode)

automailic can also start Claude Code itself for a delegated task (`mode="spawn"`). It runs
`claude -p` in a private task directory, with only the automailic MCP server loaded, a short-lived
token scoped to that one task, and these pre-approved tools: `Read`, `Write`, `Edit`, `Glob`,
`Grep`, `Skill` and `mcp__automailic__*`. **Bash is off by default.** To let a document skill run
scripts, allow them explicitly:

```bash
automailic apps update <app_id> --allow-tool 'Bash(python3:*)'
```

automailic finds `claude` through the app's `binary_path`, then `CLAUDE_CODE_BIN`, then PATH, and
finally the Claude desktop app's bundled copy.

## Validate

```bash
claude plugin validate ./integrations/claude-code --strict
claude plugin validate ./integrations/claude-code/plugins/automailic --strict
```
