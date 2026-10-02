# v1+ Horizon Scope

**Status:** SCOPING / DIRECTION (2026-06-26) · not committed work. The v0 launch bar lives in
[`tasks/roadmap/14-deployment-readiness.md`](../tasks/roadmap/14-deployment-readiness.md). **Nothing
here is v0.** This doc answers "where do we go *after* we can deploy without being a liability,"
turns each open question into a position + a rough effort/risk, and is deliberately tiered so the
launch bar can't absorb it.

Legend — effort: **S** (days) / **M** (weeks) / **L** (months). Risk = chance it destabilizes
shipped, tested code.

---

## A. Packaging, language & distribution

### A1. Why package at all? (Python made it portable, not OS-native)
Today: Python backend + React/Vite UI, shipped via Docker / pip / CLI. Portable for *operators*,
hostile for *end users* — there's no double-click app, it assumes a Python runtime, cold start is
slow, and you can't put a `pip install` in a consumer app store. The advantages of a packaged
artifact are concrete: **(1)** non-technical install (one signed installer, no runtime), **(2)** a
real native window + system tray + notifications + auto-update, **(3)** code-signing/notarization →
a distributable consumer product, **(4)** app-store eligibility, **(5)** a smaller attack surface
than "user has a Python env + our source on disk" (ties back to the secret-security trust boundary —
immutable, signed delivery is a Tier-1 hardening requirement).

### A2. The options, ranked
| Path | What it is | Keeps Python? | Effort | Risk | Verdict |
|---|---|---|---|---|---|
| **Tauri sidecar** | Rust shell wraps the existing React UI in a native window; the Python backend ships as a bundled sidecar binary (frozen via PyInstaller/Nuitka) | ✅ | **M** | **Low** | **Recommended.** Native `.app/.exe/.deb`, small installer, signing, auto-update, tray — without touching the backend. |
| PyInstaller/Nuitka only | Freeze Python into one binary | ✅ | S | Low | Good *interim* (makes the sidecar). Double-clickable but not a real native window/UX. |
| Electron sidecar | Same as Tauri, heavier (bundles Chromium) | ✅ | M | Low | Fallback if Tauri/Rust toolchain is a barrier. Bigger artifact. |
| **All-TypeScript rewrite** | Node/Bun backend + the existing React UI; single language; `bun build --compile` to a binary | ❌ rewrite | **L** | **High** | **Not recommended.** Throws away a mature, tested backend (agent loop, rules, RAG, drivers). Upside (one toolchain, first-class MCP SDK, easy compile) doesn't beat the rewrite risk — revisit *only* if the team becomes TS-only. |
| **Compiled backend (Go/Rust)** | Rewrite the server for a static binary + best runtime perf | ❌ rewrite | **L** | **High** | **Not recommended.** Even larger rewrite; loses the Python AI ecosystem (Anthropic SDK, tokenizers). The always-on server doesn't need it yet. |

**Position:** the Python backend is the moat; do not rewrite it. Get native distribution by
**wrapping, not porting** — Tauri shell + frozen-Python sidecar. This also keeps the *server*
deployment (Docker/Postgres) unchanged; packaging is purely the desktop story.

### A3. App-store barriers (know these before promising "in the store")
- **Mac App Store:** App Sandbox entitlements fight a bundled interpreter + local server; "executes
  downloaded code" (a Python runtime running our scripts) is a review risk. **Better path:** ship a
  **Developer-ID-signed + notarized DMG** *outside* the MAS — avoids the sandbox/IAP friction.
- **Microsoft Store:** MSIX packaging; comparatively smooth.
- **Chrome Web Store** (the Gmail v0 extension): MV3 review; broad host permissions on
  `mail.google.com` get scrutiny; **no remote code** — the panel JS must be *bundled*, not fetched.
  Our "point the shell at any backend" model is fine for the *backend URL* (config/data) but the
  *UI bundle* must ship inside the extension. (This already shapes Lane F in the v0 roadmap.)
- **Google Workspace Marketplace** (a future Gmail *Add-on*, not v0): OAuth verification + a **CASA
  security assessment** for restricted Gmail scopes — weeks of process and real cost. This is why v0
  is a sideloadable extension, not a Marketplace add-on.
- **Cross-cutting:** no secrets in the bundle; the no-remote-code rules (MV3, MAS) conflict with a
  truly "thin shell," so plan on **bundled UI + config-only backend URL** everywhere.

---

## B. Surface parity

### B1. Has the CLI kept up with the web UI? — No.
The CLI (`cli.py`, ~1.2k lines) is an **admin/setup tool**: `rules` (list/create/update/delete/test),
`skills` (list/import), `mcp` (list/add/refresh), `manifest outlook`, plus start/config commands. The
web API exposes **137 routes** — conversations, chat, mail send/reply/forward, drafts, search,
approvals, alerts, attachments. **There is no `automailic chat`, no conversation interaction, no mail
ops from the terminal.** It configures the agent; it can't *drive* it.

**Position (v1, M):** decide the CLI's identity rather than chasing 137-route parity (that would be
feature creep). Two coherent targets, pick one:
- **(a) Operator CLI** — keep it admin/config + add deploy/backup/rotate/audit-tail/healthcheck. The
  "drive the agent" surface stays the UI/plugin. *Lower effort, recommended.*
- **(b) Headless client** — add `chat`, `conversations`, `send` over the same API a plugin uses, for
  power users / scripting / CI. *Higher effort; only if there's demand.*
Either way, build CLI commands as **thin clients of the HTTP API** (post-auth), not a second code
path into the engine — so parity is cheap and never drifts.

---

## C. Extensibility, widgets & rendering (the richest cluster)

A lot of the substrate already exists; v1+ is about **productionizing and standardizing** it.

### C1. Standard way for MCP tools to interact with conversation widgets
**Exists as a design + PoC, not productionized.** Two mechanisms today:
- The **widget-plugin contract** (`frontend/src/widgets/contract.ts`, `docs/widget-plugins.md`,
  T03.W1): third-party UI in a sandboxed (`postMessage`, no `allow-same-origin`) iframe slot, with a
  capability model (`read:conversation`, `tool:invoke`, `ui:resize`, …) and a `WidgetDescriptor`
  whose `props` can be **bound from a tool result**. That last clause *is* the "tool → widget" path.
- The **secure-input mirror pattern** (`FILE_DROP_REQUESTED`/`FILE_DROP_FULFILLED`, secure-input
  events): a tool opens a request → a widget renders → the user fulfils → the agent wakes. This is
  the proven "tool blocks on a widget" interaction.

**Gap → v1 (M):** there is no *declared, MCP-facing* contract that says "this tool result renders as
widget X with these props." Define a **tool-result → widget binding** (a result envelope carrying
`{widget_id, props}` or a registry mapping `tool name → widget`), surfaced in the MCP/tool schema so
an MCP server author can opt a tool into a rich renderer. Reuse the existing capability sandbox.

### C2. Improve tool-call widgets
Today the timeline `tool` item (`frontend/src/timeline/types.ts`) carries
`name/status/args/result/error/requiredPermission/secretRequestIds` and renders a generic
block. v1 improvements (S–M, low risk, additive): collapsible args/result with JSON folding;
status-aware affordances (retry/cancel/approve inline — approve already exists); per-tool icons;
diff view for edit-type tools; latency/token cost badge; and the **registered-renderer hook** from
C1/C5 so a tool can override the generic block.

### C3. Display reasoning streams — Yes, the events already exist.
`AGENT_REASONING` (`agent.reasoning`) and `AGENT_RESPONSE_DELTA` (`chat.agent_delta`, with ordered
`index`) are already emitted (`events.py`). The work is **frontend rendering** (M): a collapsible
"thinking" lane that streams reasoning deltas live and collapses to a summary when the turn
completes — distinct from the answer stream. Backend is ready; this is a UI + SSE-consumption task.
(Be deliberate about whether reasoning is shown to all operators or gated — it can leak prompt/PII.)

### C4. Plugins handling rendering of specific tool calls
This is C1 + C2 generalized: a **renderer registry** keyed by tool name (or a tool-result `render`
hint), where a registered renderer is either a built-in React component (first-party) or a
sandboxed widget plugin (third-party). The capability sandbox already exists; v1 (M) adds the
registry + the resolution order (specific renderer → universal renderer → generic block).

### C5. A pseudo-universal record renderer for JSON blobs
**Strongly worth doing (M, low risk) — it's the highest-leverage UI primitive here.** A schema-aware
component that takes an arbitrary JSON blob and renders it well by default: tables for arrays of
objects, key/value cards for records, collapsible trees for nesting, links/emails/dates/money
detected and formatted, big blobs truncated with expand. It becomes the **fallback** for every tool
result that lacks a bespoke renderer (C4 resolution order), instantly upgrading every MCP tool's
output — and the spreadsheet/QuickBooks/search results all benefit. Pair with optional per-tool
**render hints** in the tool schema (`render: table|kv|tree|...`) so authors can nudge without
shipping a widget. Lots of open-source prior art to lean on (see D2) rather than hand-roll.

---

## D. Platform internals

### D1. A functional shell on top of the VFS
The VFS (`vfs.py`) already has the right primitives — `list_dir/stat/read/write/delete`, a read-only
`/mail` tree + versioned `/workspace`, path normalization, byte resolution — and `file_tools.py`
exposes `file.list/stat/read/write/delete`. Memory notes it was "built path-based for a future
virtual shell." **Yes, a shell is buildable (M)** as a thin layer: a `shell.exec`-style tool with
`cwd`, glob, pipe-ish composition, and a small command set (`ls/cat/grep/head/mv/cp/rm`) mapping to
VFS ops — sandboxed to the conversation's VFS, no host escape. **Scope guard:** a *VFS shell*
(file ops over the virtual tree), **not** an OS shell — arbitrary host exec stays a hard no
(security boundary). Optional terminal-style widget (ties to C) for interactive use.

### D2. Self-rolled components → open alternatives
Swap where the open option is battle-tested and the self-roll is incidental; keep where the self-roll
is the moat.

| Self-rolled today | Open alternative | Recommendation |
|---|---|---|
| **HNSW vector index + RRF hybrid** (`rag/`) | `sqlite-vec`, `pgvector`, LanceDB | **Swap (M).** Vector search is not our moat; an engine gives ANN, persistence, and Postgres-parity for free. Keep our chunking/ranking policy on top. |
| **Topic event bus** (in-proc) | Redis pub/sub | **Swap at scale only.** In-proc is correct for single-instance; Redis is the multi-worker story (already in the scaling plan). Keep the interface, change the backend. |
| **HTML email sanitization** (BeautifulSoup allowlist — *built*, T05.A2) | `nh3`/`bleach` (Python), DOMPurify (client) | **Optional upgrade (S).** A real allowlist sanitizer + CSP + sandbox iframes already ship and are wired (compose/reply/draft-edit/inbound). `nh3`/DOMPurify would be a hardened, faster swap — not a prerequisite. The v0 task is *coverage* (G11/Lane H), not building a sanitizer. |
| **JSON record rendering** (none) | `react-json-view`, TanStack Table, RJSF | **Adopt (M)** as the base for C5 rather than from-scratch. |
| Rules engine, agent runtime loop, prompt assembly, persistence Protocol, threading/dedup | — | **Keep.** These *are* the product; they're tested and domain-specific. No open equivalent fits. |
| MCP client, OAuth/auth | official MCP SDK; the in-flight auth work | **Already on the open path.** |

### D3. Managing & persisting tool context — can we do better?
Today tool/agent context is assembled per-turn by the prompt assembler and persisted via
`config_entries` (tool definitions under `tool.definition.*`, scoped overrides under scope keys) and
conversation messages/artifacts; large tool results are compacted to markers with the full payload
in artifacts. It works, but context is **re-derived every turn** and **scattered across config keys
+ messages + artifacts** with no first-class "tool context" object.

**v1 direction (M):** a typed, persisted **ToolContextStore** — a per-conversation (and per-tool)
durable scratch space the agent can read/write across turns (distinct from chat history), with
explicit lifecycle (TTL/compaction) and size budgets. Benefits: stateful tools (a long import, a
multi-step reconciliation) stop re-deriving state; context windows shrink because durable facts live
in the store, not replayed in the transcript; and it composes with the VFS (`/workspace` for files,
ToolContextStore for structured state). **Scope guard:** this is an *internal substrate* change —
keep the tool-author API tiny (`ctx.get/set/scoped`), don't expose a sprawling state API.

### D4. How are skills & MCP servers added/configured today — and the v1 gap
- **Skills:** prompt-only bundles. Added via `skills import` (CLI) / `skill_import.py`, persisted as
  `skill.definition.*`; activated by the `skills.activate` tool (the one non-admin-gated config tool,
  so mail agents can load mail-action skills). Built-ins in `builtin_skills.py`.
- **MCP servers:** added via `mcp add` (CLI) / `mcp_runtime.py` with a connection pool, schema guard,
  and a sandbox (`mcp_sandbox.py`); config stored per-tenant. There's an **agent-driven setup** path
  (the Gmail OAuth skill on `plugin-gmail-config` is an example) where a skill walks the user through
  configuration via tools.

**v1 gap → (M):** there's **no in-UI management surface** — adding/configuring a skill or MCP server
is CLI- or agent-chat-driven only. v1 adds an **admin UI** (behind the new auth + admin mode) to
list/add/configure/enable/disable skills and MCP servers, see their tools, and edit scoped config —
the same operations the CLI/tools already expose, just surfaced. Also: a **skill/MCP registry**
(install from a catalog) is a natural extension but **defer** it (creep risk) until the manage-UI
exists.

---

## E. Agentic content manipulation: discoverable tools, a VFS shell, document generation

A recent industry pattern: give the agent **CLI-style programs discoverable via `--help`, run in a
filesystem**, composable via pipes/files — instead of (or alongside) JSON-schema tool-calling. The
draw is real and domain-specific for us: **context economy** (probe `--help` on demand instead of
preloading N schemas), **composition without round-trips** (a pipeline beats four tool-call turns),
and **files are the right noun** for attachments and drafts. Models are also far better trained on
bash idioms than on bespoke JSON-tool soup. **Position:** an *addition for the content-manipulation
domain*, not a replacement — discrete actions (send, approve, set a rule) stay structured/auditable.

### E1. The central fork, resolved by leveling
CLI tools want a *real* FS + *real* processes; our VFS is virtual and our trust boundary says
arbitrary host exec is a hard no. So don't answer "real exec or not?" globally — build in levels with
**one identical agent-facing contract** (same `--help`, exit-code/stdout discipline, pipeline syntax)
so a backend swap is invisible (same "keep the interface, swap the backend" play as the event bus):
- **L0 — discoverable catalog, no exec.** A `help`/`man` convention + lazy schema loading over the
  *existing* tools. Captures the `--help` context win at zero new risk. (S)
- **L1 — virtual shell over the VFS** (supersedes/absorbs D1). A fixed command set that are
  first-party functions over the virtual FS, composable through a mini-pipeline, each self-describing
  via `--help`. No real processes. Covers "edit drafts / transform attachments" *as long as the
  transform is a function we ship.* **The sweet spot to build first.** (M)
- **L2 — real sandboxed exec.** Materialize the VFS to a real FS; run a *curated, pinned* `bin/`
  (pandoc, imagemagick, ffmpeg, pdftotext, typst — exactly where this pattern shines) in a locked-down
  sandbox (gVisor/microVM, no net, no vault in env, CPU/mem/time caps); sync results back. Max power,
  max security bill. A door to keep open, not walk through yet. (L)

### E2. Two sub-problems that bite
- **Draft ↔ file binding.** A draft is a structured object (autosave, undo/redo stack, timeline
  events). If a shell command writes raw bytes to `/workspace/draft.md`, file and draft drift. **The
  file is a *view*; the canonical edit must ride the existing draft pipeline** (emit the same events a
  structured edit would). "Shell-edit the draft" is sugar over the draft-edit tool, not a bypass.
- **MCP-as-bin convergence.** MCP servers are *already* sandboxed stdio processes. A "CLI tool with
  `--help`" is argv+stdio+a help convention. L2 may not be a new substrate — it could be "MCP servers
  exposed as a curated `bin/`," reusing the sandbox/pool/schema-guard already built. Decide whether
  this pattern is a new substrate or a new *presentation* of MCP before building either.

### E3. The first real use case: document generation (template + message → professional doc)
The motivating story ("I have a template and a message, make me a professional document") **wants the
binary half of the vision, not the shell half** — it's a *fixed pipeline* (fill template → render),
so build it as a **rich structured capability** (`document.render(template, content, format)`) whose
*backend* is a sandboxed renderer binary, not as a bash session. Constrained inputs/outputs make it
far easier to secure than an open shell.
- **Who owns presentation vs. prose — the load-bearing decision.** Come down hard on **template owns
  presentation (letterhead/fonts/layout/brand), agent owns prose + slot values**. The business value
  is *consistency* — drop a message, get back something that looks like the company made it, every
  time. Agent latitude is bounded to content and template choice; do **not** let it freelance layout.
  This also makes iteration sane: "more formal / shorter intro" re-runs the fill, not a re-typeset.
- **Render backend — steer off the reflex.** LibreOffice headless works but is heavy/fragile to
  sandbox; reserve it for honoring a *client-supplied `.docx`* you didn't author. For generating from
  our own templates, prefer **HTML/CSS → PDF** (WeasyPrint or headless Chromium — reuses web/Tailwind
  skills) or **Typst** (single binary, fast, scriptable, clean to sandbox).
- **Plugs into what exists.** Templates belong in the **program tier** (we already back up
  `prompt.template.*` + `branding.*`; a `document.template.*` registry rides backup/restore for free).
  Output is outbound + professional, so it **rides the HITL gate as a draft-like loop**: agent builds
  the doc → PDF preview widget → approve or tweak → attach/send. That preview widget is the rendering
  cluster (C5 universal renderer) earning its keep again.

## F. Calendar & PIM — integrate via MCP, don't rebuild

The product doesn't cover the calendar/meetings half of a mail server, and the **user story is to not
build one**: a user attaches a calendar (or mail) **MCP server**, the agent reads mail and creates
events, and the calendar is shown *agentically on request* ("what's on Thursday?") rather than as a
rendered grid. This is **exactly the [scope boundary](../tasks/) working as designed** — calendar is
a vertical tool; integrate or generate, never reimplement. It's a fit, not a gap.

### F1. What already bridges it
`calendar_invites.py` (T05.B2) already parses inbound `text/calendar` into structured `CalendarInvite`
and hits **Graph for free/busy + RSVP** — Graph-only, read/RSVP-oriented, **no event creation, no
view.** So the "read mail → understand a meeting request" half is partly native; the MCP server adds
the "write to *my* chosen calendar" half.

### F2. Design positions
- **Converge on one calendar *capability* interface**, backed by either native Graph or an attached
  MCP server — don't grow two divergent code paths. Native ICS *parsing* stays (it's email-content
  parsing, our domain); *acting* on a calendar (create/move/RSVP/free-busy) goes behind one interface.
  Same native-for-the-big-2, integrate-for-the-long-tail strategy as the mail drivers.
- **Per-user MCP is a likely gap.** MCP config is keyed `(tenant_id, server_id)` — but "*their*
  calendar" needs **per-user** server config + per-user OAuth creds (which ride the secret vault).
  Confirm/extend MCP scoping before this story is real.
- **Event creation is an agent *effect*, not a feature.** "Email says 'Tuesday 3pm' → agent proposes
  /creates the event" rides the rules engine + HITL gate, reusing the existing free-busy/ICS
  primitives. The calendar isn't a screen to build; it's an action the agent can take.
- **Display: agentic floor → widget upgrade, for free.** A calendar MCP returns JSON events; the **C5
  universal renderer** shows them as an agenda/list immediately, and a dedicated **calendar widget**
  (week/month grid, via the widget-plugin slot) is the rich version — *a calendar view without a
  calendar subsystem*, just a renderer over MCP data. Concrete payoff of the C cluster investment.
- **PIM generalizes.** Calendar is the first of a class (contacts, tasks, files, CRM). The
  bring-your-own-MCP pattern makes the agent the unifying layer over mail + whatever PIM the user
  plugs in — a coherent story that stays inside the scope boundary.

### F3. Honest limits
Third-party calendar MCPs vary in reliability/auditability — fine for the long tail, but scheduling
is core enough that **native Google/Graph calendar write** may eventually be warranted for the big-2
(mirrors the mail-driver tiering). Agentic-only display means **no push reminders** (that's the alerts
domain, #13). And free/busy only works if the attached server exposes it.

## G. Generation spaces — surfaces for agent-generated content

The agent constantly produces content (a reply, an event summary, a table, a snippet). Today that
content has a few ad-hoc destinations: the draft widget's propose-and-approve, plain text in the
response, an autonomous send. **Unify them as *generation spaces*: a generated artifact + a declared
*surface intent* + the affordances that surface grants.** Crucially, the surface intent is mostly a
function of the **automation posture that already exists** (manual / assisted / autonomous), plus an
"informational" sidecar — so this isn't a new control axis, it's a projection of one you have.

### G1. The taxonomy
| Space | Surface | Affordances | Maps to |
|---|---|---|---|
| **Send** | none | content goes out directly | autonomous mode |
| **Approval** | proposal card | "can I send this?" approve / deny / edit | assisted mode (today's draft widget) |
| **Draft surface** | editable `DraftEditor` bound to a real draft | edit → send (or save) | manual mode |
| **Inline display** | rendered block in the response | read, **copy** | informational (any mode) |
| **Widget / card** | rich rendered payload, may carry links / actions | view, open link, invoke action | informational + tool results |

**Calendar example:** the event tool *creates the event and returns a web link + content* → a
**widget/card** space (event card whose "edit in your calendar" **is** the link). The editable
surface "just exists" because the generation space *points at the provider's own UI* — nothing new to
build. The same content can also be emitted as **inline display** ("here's the event text to paste").

### G2. The load-bearing move: a typed surface intent
Make tool/agent output carry a declared **surface intent** (`send | approval | draft | inline |
widget`) alongside the content artifact. The frontend renders + attaches affordances by intent; the
backend routes by policy. This **generalizes the two mechanisms already built** — the draft widget (an
approval/draft space) and the secure-input mirror (`FILE_DROP_REQUESTED` → widget → `…_FULFILLED`
wakes the agent) — into one pattern: *a tool opens a generation space → the user acts in it → the
outcome wakes the agent.* The draft "expansion" you want (a draft tool call spawns an **editable**
surface, operator edits, then sends, and the outcome feeds back) is exactly this pattern wired to the
existing draft model.

### G3. Built vs. new
- **Approval / draft spaces** — largely built: `DraftEditor`, the propose-and-approve widget,
  [[drafts-design]] (native reply + autosave + undo/redo), the secure-input-mirror pattern. The
  expansion is wiring "draft tool call → editable surface bound to a real draft → send/edit outcome
  feeds back," not new UI from scratch.
- **Inline display** — new but light (S): a standard markup convention (a fenced / `---`-delimited
  enclosure) the agent emits for copy-ready content, rendered with a copy affordance. No draft object,
  no persistence — the lightest space.
- **Widget / card** — this *is* the rendering cluster (§C): the universal record renderer (C5) is the
  default card; the registry (C4) + widget plugins give rich/interactive cards. **Generation spaces
  are the *why* behind the §C investment.**

### G4. Decisions to settle
- **Agent-chosen vs. policy-chosen intent?** Settle on **both, with policy winning**: the agent
  *proposes* a space; automation mode + scope config can **downgrade** it (assisted mode forces
  approval even if the agent said "send"). This keeps the choice inside the config/authority model
  (§ Domain 10 / Lane G), not at the model's discretion — a generated send never escapes the gate.
- **Inline vs. widget boundary** *(owner call: author-HTML, don't restrict to a catalog).* The agent
  **may emit HTML** for display; safety comes from **sanitize + sandbox**, not from a registered-only
  catalog. Inline = agent-authored HTML, sanitized and rendered in the locked sandbox iframe. Widget =
  *structured payload* via a registered renderer (kept for rich/interactive cards, §C). Both are
  treated as **untrusted** (agent output can carry injected content from mail it read).

### G5. The decided cut (the two concrete things to build)
The taxonomy collapses to **three** real spaces — *send*, *draft surface*, *inline HTML* — because
"approval" is not separate; it **is** the draft surface with a dismiss button.

1. **Inline ` ```html ` block.** When the agent fences an HTML block, it is **sanitized** and
   **rendered in the sandbox iframe**, with **one-click copy** (rich `text/html` so it pastes into a
   reply with formatting; plaintext fallback). This is the "display-ready content / paste-into-a-reply"
   space. **The substrate already exists** (T05.A2 / [[email-display-sandbox-hardening]]: server-side
   allowlist sanitizer `sanitize_html`/`sanitize_for_display`, CSP, locked `sandbox=""` iframe) — so
   the only *new* work is the **timeline render surface + copy affordance**; it reuses the existing
   sanitize-then-sandbox path. Agent HTML is untrusted (prompt-injection → emitted markup), so it gets
   the same treatment as untrusted email; copy is of the **sanitized** output. (An `nh3`/DOMPurify
   swap, D2, is an optional robustness upgrade over the BeautifulSoup sanitizer — *not* a blocker.)
2. **The `reply` tool, rule-determined.** One tool, two behaviors chosen by the rule set / automation
   mode (policy-wins, per G4): **auto-send** (autonomous) **or** open a **draft surface with Send +
   Dismiss** (assisted/manual). Dismiss discards the surface and **feeds the outcome back to the
   agent** (like a deny — the agent learns it was dismissed and can stop or revise), via the
   secure-input-mirror pattern (G2). This absorbs the old "approval" and "manual edit" spaces into one
   tool whose surface is config, not code.

### G6. One sanitization boundary for all agent-authored HTML *(owner call)*
Agent-authored HTML is untrusted **wherever it appears** — generalize the rule beyond the inline
block:
- **Draft-editor agent output** (the "edit with AI" draft agent, [[drafts-design]] /
  [[domain-07-frontend-ux]]): its HTML is **sanitized before it lands in the draft** — which is both
  render-displayed *and* ultimately **sent as email**.
- **Inline ` ```html ` reply blocks**: **sanitized, then rendered** in the sandbox iframe.

Both pass through **one sanitizer** at the agent→HTML boundary. **Sanitize server-side** at the point
HTML enters a persisted/sent artifact (draft body, reply, display block) — because sent email leaves
regardless of the UI — **and** render in the sandboxed iframe client-side (defense in depth). **This
already exists and is wired** (T05.A2: `sanitize_html` is called on agent `body_html` in
`email_tools.py` and on the draft-editor agent's `result.body_html` in `app.py`; CSP + sandbox
iframes per [[email-display-sandbox-hardening]]). The live concern is therefore **coverage, not
absence** — proving *every* agent→HTML path hits the sanitizer with no bypass — which is pulled into
**v0 as G11 / Lane H** (a verify-the-invariant task). The `nh3`/DOMPurify swap (D2) remains an
optional robustness upgrade, not a prerequisite.

---

## Suggested v1+ sequencing (not a commitment)

1. **Rendering cluster first** (C5 universal renderer → C4 registry → C2 widget polish → C3 reasoning
   stream), framed by **generation spaces (§G)** — adopt the typed surface intent (G2) as the spine,
   then the inline-display convention (G3) and widget/card rendering land under it. Highest
   user-visible leverage, additive, low risk, and it makes every existing tool + MCP server look
   better immediately.
2. **Manage-UI** (D4) — needs the v0 auth/admin mode; unlocks self-serve skill/MCP config.
3. **Document generation** (E3) — the first concrete content-manipulation capability; high user value,
   builds on program-tier templates + the HITL draft loop + the C5 preview widget.
4. **Calendar/PIM via MCP** (F) — confirm per-user MCP scoping, converge the calendar capability
   interface, lean on C5/widget for display. Mostly integration, little new core.
5. **Tool-context substrate** (D3) + **L0/L1 discoverable tools & VFS shell** (D1/E1) — internal power
   features; do once the surfaces above are stable. L2 sandboxed exec stays deferred.
6. **Packaging** (A2 Tauri sidecar) — parallelizable any time; gated by code-signing accounts.
7. **Open-component swaps** (D2) — opportunistic; do the sanitizer (security) early, the vector
   engine when RAG scale or Postgres-parity forces it.
8. **CLI identity** (B1) — pick operator-CLI vs headless-client; low urgency.

**Explicitly deferred (anti-creep):** all-TS / compiled-backend rewrite; L2 real sandboxed exec;
Workspace Marketplace add-on + CASA; skill/MCP marketplace; native big-2 calendar write (until MCP
proves insufficient); multi-worker Redis bus (until horizontal scale is real).
