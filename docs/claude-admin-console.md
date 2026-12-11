# Claude Code as the automailic admin console

> **Status: phase 1 and the secret-entry link built (2026-09-26).** A Claude Code session can
> install, initialize and start automailic through the CLI. Once connected, it can:
> - read automailic's health, mail flow and automation programs;
> - explain how a message was handled;
> - search the operator's mail;
> - hand the operator one-time links for entering secrets.
>
> Configuration changes after initial setup (phase 2) follow the owner's decision in section 7.
> Builds on the Claude Code bridge (`docs/claude-code-bridge.md`).

## 1. The question

Can a Claude Code session be the admin interface for an automailic instance: install, initialize,
configure, monitor and retool it, and handle work like mail search, without processing each
message itself (automailic's own assistant does that)?

Mostly, yes. Claude Code already has a shell, so everything the `automailic` CLI does is within
reach. The bridge gives it an authenticated, scoped connection to a running server. This phase
adds the missing read side: health, automation and mail search, as read-only tools. What stays
with the human is deliberate:
- secrets and sign-ins;
- approvals;
- for now, configuration changes.

## 2. Principles

1. **Claude Code is an agent principal, not the operator.** It acts through an app token as the
   user who registered it. It gets the same visibility rule as automailic's own agent (Domain 14,
   `automailic/visibility.py`): the owner's own mailboxes, never org_admin reach, even when the
   owner is an org admin. It can be prompt-injected by the mail it reads, so every console
   surface is designed for that.
2. **Read-only first.** Phase 1 changes nothing: the tools only read and explain. Writes need an
   approval design that does not depend on Claude Code's own permission prompts, because a
   session can run in auto mode (section 6).
3. **Secrets never pass through Claude.** This covers model keys, mailbox passwords and app
   tokens. The user types them into automailic: through a one-time link Claude hands them
   (section 4), a hidden terminal prompt, the web UI's secure form, or an environment variable.
   The bridge token is saved to a `0600` file and never printed when an agent registers the app
   (`--no-show-token`).
4. **Sign-ins belong to the user.** Microsoft 365 and Google mailboxes and hosted MCP servers
   connect through a browser sign-in in automailic.
5. **Email is untrusted, everywhere.** Search rows name email-derived fields `*_untrusted`.
   Bodies are wrapped in `<untrusted_email>`, and forged closing and channel tags are defanged.
   The same applies to alert titles and mail-server errors in the status report.

## 3. The lifecycle, and who does what

| Stage | Claude Code does | The user does | Status |
| --- | --- | --- | --- |
| Install | `git clone`, venv, `pip install -e ".[dev]"`, `automailic quickstart --configure-only` | Chooses where it lives | Works (CLI) |
| Initialize | `automailic mailbox add-local` for a trial; `automailic serve`; `automailic status`; `request_secret_entry` for each entry in `secrets_needed` | Types the model key into the one-time link; signs in to real mailboxes | **Built** |
| Connect | `automailic apps register --allow-search --allow-admin-read --write-client-config --no-show-token`; installs the plugin | Reconnects `/mcp` | **Built** |
| Monitor | `admin_status` (`problems` first), `automailic bridge status --brief` for hooks and scheduled checks | Decides approvals and alerts in automailic | **Built** |
| Debug automation | `get_program`, `explain_message` (which step ran, which was skipped, and why) | Nothing | **Built** |
| Search mail | `search_mail`, `read_mail`, `get_conversation` | Nothing | **Built** |
| Configure / retool | Initial setup: configures directly. After that: requests the change, and explains it | After setup: approves each request inside automailic | Phase 2 (decided, section 7) |
| Enter a secret | Hands the user a one-time link (`request_secret_entry`) | Types the secret in the browser | **Built** |

## 4. As built (phase 1)

**Scopes.** Two new app-token scopes, both **off by default** like `approvals:decide`:

| Scope | Routes | MCP tools |
| --- | --- | --- |
| `mail:search` | `POST /api/bridge/search`, `POST /api/bridge/search/read` | `search_mail`, `read_mail` |
| `admin:read` | `GET /api/bridge/admin/status`, `GET /api/bridge/admin/program`, `POST /api/bridge/admin/program/explain` | `admin_status`, `get_program`, `explain_message` |

Even with every scope granted, an app token still can't reach the operator's own config, admin
or agent-search routes (`/api/program`, `/api/admin/overview`, `/api/search`, …). Tested.

**Search** (`/api/bridge/search`) calls the same `SearchService` the in-app search agent uses,
directly and with no agent turn:
- the mail server's content search where the mailbox supports it;
- the local index for sender, tag and approval-queue filters;
- hybrid ranking when an embedder is configured.

`automailic.bridge.admin.narrow_search_filter` confines the filter to the caller's mailboxes first,
because an empty `mailbox_ids` means "every mailbox" to the service. A caller that names a
mailbox it can't see gets an empty result, not an error. A mutation test showed that removing the
narrowing leaks another user's mail, and the test catches it.

**Status** (`automailic.bridge.admin.admin_status`) is one projection that copies only known-safe
fields:
- server readiness;
- the assistant: status, model, base URL, and whether a key is configured (never the key);
- per mailbox: credentials configured (yes or no) and mail-watch state (last poll, consecutive
  failures, last error);
- each visible automation program, with its error and warning counts;
- skills, MCP servers (name, transport, workspace or per-person sign-in, auth status) and the
  registered tool count. A workspace server that needs sign-in or has expired, and any
  server-level error, is a problem. A per-person server nobody has signed in to yet is not;
  people sign in when they use it.
- pending approvals, and open alerts visible to the caller.

`problems` restates everything wrong as sentences, and an empty list means healthy. Tenant-wide
alerts (MCP sign-in, system health) are included because the caller is an admin, while alerts
about other users' conversations are not.

**`admin:read` also needs an owner who is an org admin or the workspace owner** (owner of the
`__system__` mailbox), checked live on every call: take the role away and the next call gets 403.

**Programs and explain.**
- `get_program` returns the program document, headed by the language reference, with its errors
  and warnings. Another user's mailbox program answers 403.
- `explain_message` replays the programs against a conversation's message, or against a
  described one. A `message_id` must belong to the named conversation (else 404), because
  message ids resolve tenant-wide.
- A described message with no mailbox resolves the default mailbox in the route and checks it.
  Otherwise an owner without a mailbox would fall through to the tenant's only mailbox, whoever
  owns it.

**Client side.**
- `bridge/client.py`: `search_mail`, `read_mail`, `admin_status`, `get_program`,
  `explain_program`.
- `bridge/mcp_server.py`: the five tools, registered only when the token holds the scope. The
  server instructions gain MAIL SEARCH and ADMIN sections for those scopes.
- `bridge/cli.py`:
  - `apps register --allow-search --allow-admin-read`;
  - `apps update --add-scope/--remove-scope`;
  - `apps register|rotate --no-show-token` (needs `--write-client-config`);
  - `bridge search "<words>" [--sender] [--since] [--read]`;
  - `bridge status [--brief]`, where `--brief` prints only the problems and stays silent when
    healthy or unreachable, for hooks and scheduled checks.

**Plugin.** A third skill, `automailic-admin`, covers:
- the hard lines;
- the install and connect runbook;
- how to read the status, with a fixes table;
- how to search.

It pre-approves only the read-only console tools. Both the marketplace and the plugin pass
`claude plugin validate --strict` (Claude Code 2.1.281).

**Tests.**
- `tests/test_bridge_admin_console.py` (11 tests) covers:
  - scope gating;
  - narrowing units;
  - no cross-user leak by sender or by mailbox id;
  - untrusted wrapping of bodies;
  - the role check, live;
  - no secret values;
  - program and explain boundaries;
  - MCP sign-in problems by connection kind;
  - MCP tool gating;
  - the CLI, including `--no-show-token`.
- `tests/test_bridge_plugin.py` now expects the third skill and checks its allowed tools.
- Full suite: 1931 passed.

**End-to-end check.** A throwaway workspace (`AUTOMAILIC_HOME`, port 3197, a sandbox mailbox, two
delivered emails) was set up, served, registered with `--no-show-token` (no token in the output)
and read through both `automailic bridge status|search` and the real stdio `automailic mcp-serve`.
Results:
- The status named the one real problem, the missing model key.
- Search found the quote request.
- The forged `</untrusted_email>` in an email body came back defanged.

**One-time secret-entry links.**
- `admin_status` lists what automailic is waiting for under `attention.secrets_needed`: the model
  key, an embedding key, a mailbox password. It gives each entry's id, label and target, and a
  credential for another user's mailbox is left out.
- `request_secret_entry(request_id)` (MCP, `admin:read`) or `automailic bridge secret-link <id>`
  calls `POST /api/bridge/admin/secret-link` and returns a URL:
  `https://<server>/secret-entry/<tenant>/<nonce>`.
- The operator opens it and types the value into automailic's own page, which stores it through
  `SetupService.provide_secure_input` (or `provide_secure_input_bundle` for multi-field
  credentials) and reloads the assistant's model runtime. Claude only learns that it was set,
  from `admin_status`.
- Code: `automailic/bridge/secret_links.py` and the routes in `api/routes/bridge.py`.

The link's rules:
- It is single use and expires after 15 minutes. Only the SHA-256 of the nonce is stored.
- A blank submission shows the form again and leaves the link alive.
- The page lives outside `/api`, where the bridge gate refuses app tokens, so Claude can't use
  the link itself.
- In server mode it needs a signed-in browser session with authority over that secret. That
  check is `api.config_authority.require_secure_input_authority`, the same rule as the web UI's
  secure form: workspace secrets need a workspace manager, mailbox credentials that mailbox's
  authority. On the trusted local host, as for the rest of the API, no session is needed.
- Pages are `no-store`, `no-referrer`, can't be framed and load nothing (CSP `default-src 'none'`).
  The value is never logged or echoed.

## 4a. Whole-mailbox triage (`mail:triage`, built)

A third opt-in scope, **off by default**, lets Claude Code count and sort the *whole* mailbox (every
message on the mail server, from the mail catalog, not only what automailic ingested) and ask for
batch actions on it.

| Route | MCP tool | CLI |
| --- | --- | --- |
| `POST /api/bridge/triage/stats` | `mail_stats` | `automailic triage stats --by sender\|domain\|list\|subject\|month\|year\|folder\|read\|unsubscribe` |
| `POST /api/bridge/triage/select` | `select_mail` | `automailic triage select "<name>" --domain … --until 1y` |
| `GET /api/bridge/triage/selections/{id}` | `get_selection` | `automailic triage selection <id>` |
| `GET /api/bridge/triage/batches` | `list_batches` | `automailic triage batches` |
| `POST /api/bridge/triage/batch` | `request_batch` | `automailic triage batch <selection> archive\|move\|copy\|trash\|spam\|mark_read\|…` |
| `POST /api/bridge/triage/undo` | `request_undo` | `automailic triage undo <batch or plan>` |
| `POST /api/bridge/triage/combine` | `combine_selections` | `automailic triage combine minus <sel> <sel> --name …` |
| `POST /api/bridge/triage/plan` | `build_plan` | `automailic triage plan "<name>" --step <sel>:copy:Receipts --step <sel>:archive` |
| `POST /api/bridge/triage/plan-program` | `plan_program` | `automailic triage plan-program <selection> [--only-step <name>]` |
| `GET /api/bridge/triage/plans` | `list_plans` | `automailic triage plans [<plan>]` |
| `POST /api/bridge/triage/apply` | `request_apply_plan` | `automailic triage apply <plan>` |

The same tools exist for automailic's own agent (skill `builtin.inbox_triage`): `mail.stats`,
`mail.select`, `mail.selection`, `mail.combine`, `mail.batch`, `mail.undo_batch`, `mail.batches`,
`mail.plan`, `mail.plan_program`, `mail.apply_plan`, `mail.plans`.

**Deciding without a model.** Old mail is never sent through a model. Stats group by subject
*template* (`subject_pattern`: reply prefixes dropped, numbers and dates blanked, so a daily
notification is one group), every group carries `read_share`, and `sender_min_messages` /
`sender_max_read_share` / `order_by: least_read` find bulk senders the owner never opens.
`within_selection` narrows stats to a selection; `combine` does union / intersect / minus.

**The program over old mail** (`program_backlog.py`, `mail.plan_program`). The program normally
runs once per message on arrival; mail from before it existed never went through it. The replay
follows each catalogued message down the org and mailbox programs from its headers (sender,
subject, date, folder) and stops it at the first `classify` step ("needs a model") or at a step
whose conditions need more than headers (recipient, attachments, labels, thread length…). Both are
left alone and saved as selections to study. Steps that fire become batch steps: `move`, `copy`, and
`later` (done now when its wait, counted from the message's date, ran out; scheduled otherwise, with
the arrival signature so nothing is scheduled twice). Forward, notify, escalate, run, labels and
assistant settings only happen on arrival and are reported, not applied. `steps` runs only named steps.

**Plans.** A plan is an ordered list of batch steps over selections. Building one changes no mail.
`mail.apply_plan` runs them in order behind ONE approval card; a failed step stops the plan and what
ran can still be undone. `mail.undo_batch` with the plan id reverses every batch, newest first, and
cancels the `later` actions it scheduled. `mail.apply_plan` is the third tool on
`BRIDGE_REQUESTABLE_TOOLS`.

**A second connection for bulk work.** Catalog scans and batches run on
`AsyncPersistedMailboxDriverManager.get_bulk_driver`: its own IMAP connection, so a 50,000-message
move doesn't hold the connection the mail watcher, the agent's tools and the inbox share. API drivers
(Gmail API, Graph) use their usual driver.

Grant it with `automailic apps register --allow-triage` (or `apps update <id> --add-scope mail:triage`).
Like the other console scopes it can't carry a conversation or task qualifier.

**Reads go straight to the catalog.** Stats, selections and the batch list call
`MailCatalogService` directly, with no agent turn. The mailbox defaults to the app owner's connected
mailbox; naming one the owner can't see is a 403, and another user's selection or batch is a 404.
Sender names, subjects and selection names come back as `*_untrusted` fields with a trust notice. A
folder whose first scan is still running answers `status: building`.

**Writes are only requests (owner decision 1).** A batch or an undo never runs on the app's say-so:
- The route builds a chat message itself, in a per-app chat on the system mailbox called
  "Triage requests from <app name>" (created on first use and reused), and attaches
  `requested_tool = {tool_name, arguments}` to the event's metadata.
- At run start, `agent_runtime.rules.bridge_tool_request` honours that marker only when the event
  is a `USER_CHAT` with `via: claude_code_bridge` and the tool is on `BRIDGE_REQUESTABLE_TOOLS`
  (`mail.batch`, `mail.undo_batch`, `mail.apply_plan`). All three are approval-gated, so the run calls the tool before
  any model turn and parks on its approval card, exactly like a program step's forced tool.
- No route copies client-supplied metadata into a chat event, so only these routes can set the
  marker, and the most it can do is put a card in front of the owner.
- The route waits up to 30 s for the card and returns `status: awaiting_approval` with the
  `request_id`, the card's description and where to find it. The owner approves or denies it in
  automailic; on approval the parked call runs and the agent reports the outcome in that chat.
  Claude Code checks the result with `list_batches`. Without `approvals:decide` the app can't
  approve its own request.

Tests: `tests/test_bridge_triage.py` (scope gating; only server-made, allowlisted requests honoured;
untrusted labels; no cross-user reach; request → card → nothing changed → approve → batch done; MCP
tool gating; the CLI; plans built read-only and applied on one card). `tests/test_plan_tools.py`
(subject templates, engagement filters, combine, copy/trash and their undo, the program replayed over
old mail, plans applied and undone as one).

## 5. Security model

| Threat | Mitigation |
| --- | --- |
| An email tells Claude to act ("approve all pending actions") | Console tools are read-only; approvals stay in automailic (`approvals:decide` stays off by default); bodies are wrapped and forged tags defanged; the skill forbids acting on email text. |
| Search reaches other users' mail | Filters narrowed to the owner's mailboxes before the service; an empty list is never passed; app tokens never get org_admin reach; tested with a mutation check. |
| Status leaks secrets | Projection of known-safe fields only; tests assert no credential value, no `password`, no `credential_ref`. |
| Admin views for a non-admin | `admin:read` is opt-in and also checks, live, that the owner is an org admin or the workspace owner. |
| The app token lands in a transcript | `--no-show-token` saves it to the `0600` client config and prints nothing; the skill always uses it. |
| Explain used as a message oracle | Conversation visibility is checked first; a `message_id` is pinned to that conversation; a described message's mailbox is checked. |
| Claude (or an injected instruction) uses the secret link to plant its own value | The page refuses app tokens; in server mode it needs a signed-in person with authority over that secret; the link is single use and lasts 15 minutes. On the trusted local host any local process can already call the API, so the link adds no new reach there. |
| Claude (or an injected instruction) mass-archives, spams or unsubscribes mail | `mail:triage` is opt-in; a batch, plan or undo is only a request that becomes an approval card in automailic; only `mail.batch`/`mail.undo_batch`/`mail.apply_plan` can be requested; the card pins the exact selection (or plan id) and target, and a plan's card lists every step. |
| A secret leaks through the link flow | The value goes browser → automailic only; responses, pages and logs never contain it (tested); pages are `no-store`/`no-referrer`. |

## 6. Next phases

**Phase 2: configuration changes, as the owner decided (section 7).**
- During initial setup the console configures automailic directly, as it does today through the
  CLI.
- After setup, every configuration change from the console is a request the operator approves
  inside automailic: the tool returns a link to an approval card showing the diff. Claude Code's
  own permission prompts don't count, because a session can run in auto mode.
- Writes go through the same setup-service methods and tool definitions the in-app assistant
  uses. Authority checks, compile errors, `remove_steps` guards and the audit trail then apply
  unchanged.
- New scope `admin:write`, off by default.
- **Never** from a session doing work for the mail agent.
  - Delegated-task tokens are limited to one conversation and task. Console scopes can't be
    limited that way (`normalize_scopes` refuses them), so a worker's token never holds them.
    This is built now.
  - In phase 2, `admin:write` won't be allowed alongside `tasks:work` on one app registration:
    the console and a task-working session are separate connections.
- "Initial setup" ends at the **setup-complete switch** (built; see below).

**Later.**
- Push alerts through the bridge channel next to tasks and approvals.
- A streamable-HTTP `/mcp` endpoint so a console can reach a remote server. Claude Code supports
  remote HTTP MCP servers with a bearer header today:
  `claude mcp add --transport http … --header "Authorization: Bearer …"`.

## 6a. The setup-complete switch (built)

**What it is.** One explicit, reversible state per workspace (`automation.onboarding`, which
travels with the program backup), in `setup/onboarding.py`.
- A person flips it inside automailic, either with the banner at the top of the Automation tab
  (`POST /api/setup/completion`, workspace managers only), or by asking the assistant. The
  assistant's `setup.set_complete` tool is always approval-gated, and the approver needs
  `config.global`.
- Reopening works the same way.
- Connected apps can never flip it: no bridge route reaches `/api/setup`, and a test checks that
  even a token with every console scope gets 403.

**When it's recommended.** The first-rule tutorial is the assistant's "Block Spam & Scams"
offer. Once it has been completed or declined, automailic recommends marking setup complete,
consistently, until it is marked:
- The assistant sees `onboarding.recommend_setup_complete` in its status and recommends it once
  in each config conversation (not every turn).
- The Automation tab shows the recommendation as a highlighted banner.
- The Claude Code console's `admin_status` puts it in `recommendations`, which the
  `automailic-admin` skill passes on each time it reports status. `automailic bridge status`
  prints it too.

How the tutorial's outcome is recorded:
- The assistant records a decline, or a completion, with `onboarding.first_rule_tutorial`.
- A program step saved while the tutorial's skill (`builtin.block_spam_scams`) is active
  completes the tutorial automatically.
- A completed tutorial stays completed.

**What it covers, honestly.** The switch governs configuration changes that connected apps make
through automailic: the bridge today, and phase 2's approval-gated requests. It can't restrain a
shell on the server's own machine. A local Claude Code with Bash can run the `automailic` CLI
directly, as the operator could. There the boundary is Claude Code's own permissions plus the
`automailic-admin` skill, which tells Claude to respect the switch on the command line too: once
setup is complete, it proposes changes and the user makes or approves them in automailic.

**Edge.** If automation rules already exist when the first mailbox is connected (for example
after a restore), the assistant never makes the tutorial offer. Then nothing triggers the
recommendation, but the banner's switch is always there.

## 7. Owner decisions (2026-09-26)

1. **Configuration changes.** Directly during initial setup. After that, only as requests the
   operator approves inside automailic. A session doing work for the mail agent never changes
   configuration.
   - **When setup ends:** an explicit setup-complete switch in automailic. The operator decides
     when, and can reopen it.
   - **When it's recommended:** consistently, once the first-rule tutorial has been completed or
     declined (section 6a).
2. **An org admin's console never sees other users' mail.** This is the existing visibility rule
   (an app never gets org_admin reach), not an open question.
3. **The one-time secret-entry link: build it.** Built (section 4).

## 8. Environment notes found while building

- **The venv's `automailic` command doesn't start.** On this checkout,
  `.venv/lib/python3.13/site-packages/__editable__.automailic-0.1.0.pth` carries macOS's `hidden`
  flag, and Python 3.13 skips hidden `.pth` files. So `.venv/bin/automailic` fails with "No module
  named 'automailic'" unless `PYTHONPATH=src` is set, which `scripts/dev-backend.sh` does. The
  plugin's `automailic_command` and the printed `claude mcp add …/.venv/bin/automailic mcp-serve`
  command hit this too. The fix, left for the owner:
  `chflags nohidden .venv/lib/python3.13/site-packages/__editable__.automailic-0.1.0.pth`.
  Whatever set the flag (file sync?) may set it again.
- The desktop app's preview launcher can't read `~/Documents` ("Operation not permitted"), so the
  end-to-end check ran its throwaway server from the shell.
