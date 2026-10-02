# Generated attachments — how a document gets from a tool into a reply

**Status:** as built and tested end to end (Sep 2026) —
`tests/test_demo_quote_workflow_e2e.py` runs the whole path below against real MCP
servers, a real mailbox driver and the real approval gate (only the model is scripted).

Motivating scenario: a Disney-specialist travel agency (`demo/travel_agency/`) whose
agent prices a trip with the agency's own tools, renders a branded proposal PDF with
their design tool, pulls a resort brochure from their shared drive, and replies to the
customer with both attached — after the owner approves, or automatically once they
trust it.

## 1. The one idea: an attachment is a file reference

Every conversation has a virtual file system (`src/automailic/vfs.py`):

| mount | what lives there | writable |
|---|---|---|
| `/mail/<message id>/…` | bodies and attachments of the messages in the thread | no |
| `/workspace/…` | everything generated or collected for this conversation | yes, versioned |

A **`file_ref`** is a path in that tree. Every way a file enters a conversation ends at a
`/workspace` path, and every way a file leaves — a download, an email attachment, a hand-off
to Claude Code — resolves the same ref through one function
(`VirtualFileSystem.resolve_file` / `resolve_bytes`, optionally at a pinned `version`). The
model never carries bytes: it passes short refs.

## 2. How files get into `/workspace`

| source | lands at | how |
|---|---|---|
| **An integrated tool's output** (MCP): a rendered PDF, a page preview, a brochure | `/workspace/<server>/<filename>` | `src/automailic/setup/tooling.py` + `mcp_runtime.extract_tool_output`: `EmbeddedResource` blobs, `ImageContent` and readable `ResourceLink`s are saved as files with provenance (server, tool, arguments, resource URI, run id, PDF page count) and an artifact record. |
| **The customer's own attachments** | `/mail/<id>/<filename>` (read-only) | lazily from the mail driver |
| **Agent-written files** (CSV, Markdown…) | `/workspace/<path>` | `file.write` (skill `builtin.files`) |
| **User uploads** in chat | `/workspace/uploads/<name>` | `POST /api/conversations/{id}/files` |
| **Work delegated to a local Claude Code** | `/workspace/claude-code/<task>/…` | bridge task completion (`docs/claude-code-bridge.md`) |
| **A link a tool returned** (a Figma/Canva export URL, a CMS image) | `/workspace/downloads/<filename>` | `file.fetch(url)` — see §3a. |

Writing the same path again creates a **new version**; earlier versions stay readable, so
"re-render with Coronado Springs instead" supersedes v1 without losing it.

### What the model sees from a tool that returned files

Results with no files pass through unchanged. Results with files are wrapped:

```json
{"content": {"quote_ref": "CC-2027-0048", "pages": 5, "options": [{"name": "Option A — Monorail Magic", "total": 7476.54}]},
 "files": [
   {"file_ref": "/workspace/design/Smith Family - Walt Disney World Proposal (CC-2027-0048).pdf",
    "filename": "Smith Family - Walt Disney World Proposal (CC-2027-0048).pdf",
    "mime_type": "application/pdf", "size_bytes": 191969, "version": 1, "artifact_id": "…", "pages": 5},
   {"file_ref": "/workspace/design/Smith Family - Walt Disney World Proposal (CC-2027-0048)-preview-1.png",
    "mime_type": "image/png", "version": 1, "image": "<delivered to model as tool image #1>"}]}
```

- Filenames come from the resource URI, URL-decoded (spaces, parentheses, apostrophes kept;
  separators, control characters and leading dots removed; capped at 150 characters). An
  unnamed image next to a named document becomes `<document>-preview-<n>.png`.
- Page previews (PNG/JPEG/GIF/WebP, up to 4 per result) are also shown to the model as
  images, so it can check its own document before sending. No base64 ever reaches the
  model's text or the event log.
- If the result is too large to inline, the full content is saved as `<tool>-output.json`
  and `content` becomes a clipped preview pointing at it — `files` is never truncated.

### Why the document is rendered by the customer's tool, not by automailic

Templates, brand and layout belong to the business's design system (Figma, Canva, a
proposal tool). The agent fills slots — client, options, line items, prose — and the
template decides presentation *and the arithmetic of the pricing table*, so the email and
the PDF always quote the same totals. Automailic supplies capture, versioning, approval and
delivery (scope boundary: `tasks/user-stories/quote-automation-functional-requirements.md`).
A native `document.render` for businesses without such a tool is on the v1+ horizon
(`docs/v1-plus-scope.md` §E3) and would plug into exactly this contract; until then the
Claude Code bridge covers one-off documents no template fits.

## 3. Placing files in the reply

```text
email.reply(
  agent_message_id = "3f2a9c1e",
  mode = "send",
  body_html = "<p>Hi Jane, …</p>",
  attachments = [
    {"file_ref": "/workspace/design/Smith Family - Walt Disney World Proposal (CC-2027-0048).pdf"},
    {"file_ref": "/workspace/drive/Polynesian Village Resort - Resort Spotlight.pdf"}])
```

1. **Pinned at proposal time.** When the call is made, each `file_ref` is resolved to its
   current version and content hash and the stored arguments are rewritten to
   `{"file_ref", "version", "sha256"}` (`/mail` refs are pinned by hash). At send time the
   pinned version must still exist and its hash must match, or the send fails and nothing
   goes out. What the owner reviewed is exactly what is sent, even if the quote is
   re-rendered while the approval waits.
2. **Approval preview.** With `replies: draft`, an explicit send is held for approval. The
   blocked call carries a structured preview built by the same code path that later builds
   the real message (`email_tools/approval.py`, `compose._prepare_*`):
   ```json
   {"kind": "email", "action": "reply", "to": ["jane.smith@example.com"],
    "subject": "Re: Quote request: Disney World trip for our family (July 2027)",
    "body_html": "<p>Hi Jane, …</p>",
    "attachments": [{"filename": "Smith Family - Walt Disney World Proposal (CC-2027-0048).pdf",
                     "mime_type": "application/pdf", "size_bytes": 191969, "pages": 5,
                     "file_ref": "/workspace/design/…", "version": 1, "sha256": "…"}, …]}
   ```
   The approval request reads "Send reply to Jane Smith — 2 attachments". The timeline
   renders it as a card: recipients, subject, the sanitized body in the sandboxed email
   frame, one chip per attachment with **Preview** (PDF/images open inline) and
   **Download**, and "Exactly these file versions will be sent."
3. **Approve → send.** The call resumes with the pinned arguments; the driver builds a real
   MIME message (Gmail/IMAP/local via `build_mime_message`, Graph via `fileAttachment`) and
   the `email.sent` event lists the attachments.
4. **Deny or change.** Deny, or tell the agent in the thread what to change; it re-runs the
   design tool (a new version) and proposes a new reply.
5. **Fully automatic** (`replies: send`) skips step 2 — same resolution and pinning.

Drafts follow the same contract. An agent draft stores each attachment's bytes *and* its
ref/version/hash; the draft editor shows stored attachments as chips (Preview/Download via
`GET /api/drafts/{id}/attachments/{attachment_id}`); `PUT /api/drafts/{id}` keeps stored
files when `attachments` is omitted, and a list is the complete set (`{"id": …}` keeps a
stored file without re-uploading it). `email.update_draft` accepts attachments too.

## 3a. Links → files (`file.fetch`)

Many hosted tools hand back a link instead of the bytes (design exports, CMS assets).
`file.fetch(url)` downloads it into `/workspace/downloads/` (versioned, with provenance:
source and final URL, content type, sha256) and returns the usual `file_ref`.

- **Anti-exfiltration rule.** A fetch runs without approval only if the exact URL first
  appeared in an *integrated tool's result* in this conversation (never in the agent's own
  arguments — so an injected email can't launder `https://evil/?data=…` through an echoing
  tool or a redirect), or its host is on the tenant allowlist `file.fetch.allowed_hosts`.
  Everything else waits for approval with the full URL on the card.
- **SSRF guard.** http(s) only, no userinfo; every hop (max 5 redirects) must resolve to
  public addresses unless the `host:port` is in `file.fetch.allowed_private_hosts`; the
  connected address is re-checked; 30 s, 25 MB, no executables, no proxy/netrc credentials.

## 3b. Files → another tool's input

Where a tool expects a file's bytes (a JSON-schema string with `contentEncoding: base64`,
`format: byte|binary|base64`, or a `*_base64` name), the model is told it may pass
`{"file_ref": "/workspace/…"}` instead. Automailic pins the ref to `{version, sha256}` before
the approval gate, substitutes the base64 only when executing (re-verifying the hash), and
keeps bytes out of events, prompts and stored arguments. Used by the demo to file the proposal
into the client's Drive folder (`drive.save_file`) and to publish into the hosted CMS
(`cms.publish_document`).

**Files sent to an outside tool ask first** (owner decision, Sep 2026; as built). A call sends
files out when at least one `{"file_ref"}` input is resolved for a tool that isn't built in — an
MCP server's tool, an integration or a custom tool (`tool_framework.sends_files_out`; built-ins
such as `file.*` keep files inside automailic, and email sending has its own gate). Such a call
waits for a person **unless an explicit operator policy allows it**:

| policy | where it lives | effect on a call that carries files |
|---|---|---|
| a live workflow / program step / program tool policy lists the tool in `auto_approve_tools` | the automation program (`workflow.activate`, `program.*`) | allowed in the conversations it applies to — a catch-all glob (`*`, `*.*`) or a blanket `approval: auto` does **not** count |
| the tool's durable operator override makes it run without asking | `tool.approval_override.<tool_id>` (`apply_approval_default`, change-set `approval_defaults`, `mcp.set_file_policy` with `tool`) | allowed |
| the server's "send files without asking" policy | `mcp.file_policy.<server_id>` (`mcp.set_file_policy`, `automailic mcp set-file-policy`) — **off by default** | allowed; the server's tools that change something still ask for their own reasons |

What a server declares about itself — `readOnlyHint`, `requires_approval=False`,
`side_effects=False` — never counts as permission to receive files. The rule is one pure
function, `tool_framework.file_send_approval`, applied last in `ToolRegistry.invoke_tool` (after
the tool's default, its resolver and the program's rules, so nothing can lift the wait again)
and reused by the Connections screen. The policies are read through
`ToolRegistry.file_send_policy` (installed by `setup/file_policy.py`); an unreadable policy asks.
A server policy is granted for one destination (the stdio command, or the remote origin): if
the server id is pointed elsewhere it lapses back to "ask", and unregistering the server drops
it. Calls without a file ref, plain base64 the model wrote, and built-in tools are unaffected.

The card says which files leave and where they go, in plain words, with the usual file chips
(and a card from the tool's own `approval_preview` hook, if it has one, is kept):

```json
{"kind": "summary",
 "title": "Send Smith Family proposal.pdf to Drive (on this computer)",
 "summary": ["Sends Smith Family proposal.pdf (version 1, 187.5 KB) to Drive (on this computer)",
             "Asking because files are leaving automailic: no workflow or admin policy lets this tool receive them on its own."],
 "details": [{"label": "title", "value": "…"}],
 "attachments": [{"filename": "Smith Family proposal.pdf", "file_ref": "/workspace/…", "version": 1, "sha256": "…", …}]}
```

The destination is the server's display name plus where it runs — "(on this computer)" for a
local server, else its host (`Castle & Compass Content Hub (127.0.0.1:8765)`); several files
read "Send 2 files to …". The second line appears only when the files are the reason it asks.

**Setting the policy** is a workspace manager's decision, approved first: the admin tool
`mcp.set_file_policy {server_id, send_files: "ask"|"auto", tool?}` (admin-tagged, unlocked by the
Integrations skill; `requires_approval`, `required_permission: "admin"`; the conversation's owner
must be an org_admin or the workspace owner — checked before the card and again at execution)
posts a card such as "Let Castle & Compass Content Hub receive files without asking" that
recommends keeping it off. With `tool`, `auto` makes that tool run without asking, files
included (the durable override above); `ask` removes that override. The CLI equivalent is
`automailic mcp set-file-policy <server_id> ask|auto [--tool <tool>]`. The Connections screen
shows, for each tool that takes files, "Asks before sending files" or "Sends files without
asking — allowed by admin policy for this server / this tool", and the workflows or steps that
flip it (`docs/connections.md`).

## 3c. Hosted tools that need a sign-in (OAuth)

Hosted MCP servers (Figma, Canva, Google Drive, a hosted CMS) use OAuth. A server that
answers `401 WWW-Authenticate: Bearer …` is marked `needs_sign_in`; the assistant calls
`mcp.sign_in`, the operator clicks **Sign in to …** and approves on the provider's own page,
and the tools come online — tokens are encrypted and refreshed automatically, and an expired
sign-in raises a **Reconnect** alert. Details: `docs/mcp-oauth.md`.

## 4. Who decides what needs approval

| setting | effect |
|---|---|
| workflow step `replies: draft` | outbound replies wait for approval (default) |
| workflow step `replies: send` | replies are sent without asking |
| workflow step `assistant: on-arrival` | the workflow starts when a matching email arrives |
| `auto_approve_tools: [...]` on the workflow step | internal writes the procedure needs (render a document, log to the CRM, save a memory) run without asking — only in conversations that step started |
| MCP tool annotation `readOnlyHint: true` | lookups never ask — unless the call gives the tool a file (§3b) |
| everything else an MCP server offers | asks (operator overrides survive tool refreshes and restarts) |
| `mcp.set_file_policy` (server or tool) | files may go to that server's / tool's calls without asking (off by default, §3b) |

The owner never edits these by hand: they describe the process, the setup assistant
proposes a *workflow* (`workflow.propose`: skill + program steps), and one approval card
("Turn on workflow: …", same preview mechanism with `kind: "summary"`) switches it on
(`workflow.activate`). `workflow.pause` / `workflow.rollback` undo it.

## 5. Safety properties

- Attachments resolve server-side from the conversation's own tree; an agent cannot attach
  another conversation's files.
- Every file response carries `X-Content-Type-Options: nosniff` and
  `Content-Security-Policy: sandbox; default-src 'none'`; inline display is allowed only for
  PDFs and non-SVG raster images — everything else downloads.
- Email bodies the agent writes go through the one HTML sanitizer
  (`html_email.sanitize_html`) before they are previewed or sent.
- The approval preview is size-capped (the quoted original is dropped first, then the body
  is truncated with a marker) so it always fits the event.
