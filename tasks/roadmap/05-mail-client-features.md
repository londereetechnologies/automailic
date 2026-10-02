# Domain 05 — Mail Client Features

**Status:** Draft · **Priority:** P1 · **Parallel-safe with:** 03, 04, 06

This domain closes the gap between the current agent-only mail surface and a **fully featured
mail client**. The backend already has reply/forward/drafts/folders/labels/flags/unsubscribe;
the missing pieces are the human-facing primitives an agent and an operator both need: outbound
signatures, contacts, calendar, schedule/undo send, folder management, and a real search surface.

This domain owns the **backend tools and driver methods**. The **UI** for these lives in Domain 07
— freeze the tool/endpoint contracts here first.

---

## Aggregated findings (capability matrix gaps)

| Severity | Gap | Evidence |
|----------|-----|----------|
| High | No **outbound signature injection** — every agent-sent email is bare; `OutboundMessage` has no signature field; `signature_policy` only affects ingest. | `email_tools.py:1059`, `email.py:113` |
| High | No **contacts / address book / autocomplete** — agent must be told recipient addresses; no `contacts.*` tools; Graph People/Contacts unused. | (absent) |
| High | No **search surface beyond a driver primitive** — `search_messages` exists per-driver but no agentic search tool/conversation; IMAP search is header-only (`search="basic"`). | `imap_smtp.py:202,580`; `agentic-search.md` (unbuilt) |
| significant | No **compose/forward as first-class user-initiated flow** beyond agent tools (UI side is Domain 07; ensure tools are clean to call directly). | `email_tools.py:208,322` |
| significant | No **schedule send / undo send / outbox queue / send retry** — `OutboundMessage` is fire-and-forget; no `send_at`. | `email.py:113` |
| significant | No **create/delete folder** in the driver protocol or tools. | `email.py` protocol |
| significant | No **calendar / ICS invite handling** — invite emails are plain messages; no accept/decline, no free/busy. | (absent) |
| significant | Reply does not auto-append a quoted `>` attribution block; `_markdown_to_html` is just paragraph-wrapping, not real Markdown. | `email_tools.py:1114,1245` |
| low | No **spam filter onboarding** — spam blocking works via a `ClassifierSpec` (spam class) + rule pair (`run_classifiers` trigger → `tag: spam` routing rule), but no guided prompt exists to generate this bundle for an operator. | `classifier.py`, `rules.py` (`run_classifiers`, `tag` condition) |

---

## Current state & maturity

**Maturity: Partial.** Core read/triage/reply/draft actions are PRESENT and good. The gaps are
the "outbound polish + PIM" features (signatures, contacts, calendar, scheduling) and a real
search experience. Several gaps are agentically important: the agent acts on the user's behalf, so
schedule/undo and signatures are safety/quality features, and contacts/search are accuracy features.

---

## Key files

- `src/automailic/email_tools.py` — compose/reply/forward/draft/move/flag/label/unsubscribe tools
- `src/automailic/email.py` — `EmailDriver` protocol, `OutboundMessage`, `OutboundAttachment`
- `src/automailic/drivers/{graph,gmail,imap_smtp}.py` — provider implementations
- `src/automailic/custom_tools.py` / `tool_framework.py` — tool registration
- `src/automailic/conversation_manager.py` — outbound send path
- (Search ties to `docs/agentic-search.md` design)

---

## Tasks

### Task group A — Outbound quality (Release 2)

#### T05.A1 — Outbound signature injection
**Spec:** Add a configurable per-mailbox signature (text + HTML) and inject it on compose/reply/
forward, with rules able to select/override it. Keep it idempotent (don't double-append on quoted
replies).
**Motivation:** Professional mail requires signatures; agent-sent mail is currently bare.
**Key files:** `email_tools.py`, `email.py` (`OutboundMessage.signature`), config storage, `rules.py` (effect link).
**Success criteria:** Sent mail includes the configured signature in both text and HTML parts; no duplication; rule override works.
**Test plan:** `tests/test_email_tools.py`.
**Size:** M.

#### T05.A2 — Real reply quoting + Markdown rendering
**Spec:** Auto-append a `>`-quoted attribution block on reply (configurable), and replace the
paragraph-wrap `_markdown_to_html` with a real Markdown→HTML renderer (sanitized).
**Motivation:** Replies currently drop the quoted original; HTML is degraded.
**Key files:** `email_tools.py:1114,1245`.
**Success criteria:** Replies contain a correctly attributed quote block; Markdown bodies render
lists/links/emphasis as HTML and pass the existing sanitizer.
**Test plan:** `tests/test_email_tools.py`.
**Size:** M.

#### T05.A3 — Schedule send + outbox queue + retry
**Spec:** Add `send_at` to `OutboundMessage`, an outbox queue with a scheduler that sends at the due
time, and automatic retry with backoff on transient SMTP/Graph failures. Add an "undo send" window
(configurable hold before actual dispatch) — especially valuable in automated mode where drafts are
skipped.
**Motivation:** Safety net for agent-sent mail + reliability for transient failures.
**Key files:** `email.py`, `email_tools.py`, `conversation_manager.py`, scheduler (reuse supervisor infra from Domain 01 if available), `persistence/`.
**Success criteria:** A scheduled message sends at/after `send_at`; an undo within the window
cancels dispatch; a transient failure retries and eventually succeeds or dead-letters with an event.
**Test plan:** `tests/test_email_tools.py` + a scheduler test with a fake clock.
**Size:** L.

### Task group B — PIM (Release 3)

#### T05.B1 — Contacts / address book + autocomplete tool
**Spec:** Build a contacts source: Graph `/me/contacts` + `/me/people` where available, and a local
address book derived from sent/received headers as a fallback. Expose `contacts.search`/
`contacts.resolve` tools so the agent can resolve names→addresses; provide an endpoint for UI
autocomplete (Domain 07).
**Motivation:** Agent currently can't look up recipients; accuracy + UX.
**Key files:** `drivers/graph.py`, `drivers/gmail.py`, new `contacts` module, `email_tools.py`, `api/app.py`.
**Success criteria:** "send to Jane" resolves to the right address via contacts; autocomplete endpoint returns ranked matches.
**Test plan:** `tests/test_contacts.py`.
**Size:** L.

#### T05.B2 — Calendar / ICS invite handling
**Spec:** Parse ICS invite parts on inbound mail and render structured invite data; add
`calendar.respond` (accept/tentative/decline) and `calendar.free_busy` tools for providers that
support it (Graph `/me/calendar`). Respect the scope-boundary memo — integrate provider calendar,
don't reimplement a calendar.
**Motivation:** Invites are a major mail category the agent currently treats as plain text.
**Key files:** new `calendar` module, `drivers/graph.py`, `email_tools.py`, `email_rendering.py` (invite rendering — coordinate Domain 06).
**Success criteria:** An invite email surfaces structured time/organizer/attendees; accept/decline reaches the provider; free/busy returns availability.
**Test plan:** `tests/test_calendar.py` with ICS fixtures.
**Size:** L.

### Task group C — Organization primitives (Release 2)

#### T05.C1 — Create/delete/rename folders
**Spec:** Add folder-management methods to the `EmailDriver` protocol and provider implementations,
plus `email.create_folder`/`email.delete_folder` tools, so the agent can build organizational
structure for rule-based triage.
**Motivation:** Folder-based automation is blocked without folder creation.
**Key files:** `email.py`, `drivers/*`, `email_tools.py`.
**Success criteria:** Agent can create a folder, move mail into it, and delete it; reflected on the provider.
**Test plan:** per-driver tests.
**Size:** M.

#### T05.C2 — Spam filter generation prompt
**Spec:** Add an operator-facing setup prompt that generates a working spam filter by composing
the existing rules + classifier primitives. The prompt walks the operator through two things the
rules engine already supports: (1) a `ClassifierSpec` with a `spam` class and descriptive criteria,
and (2) the two-rule pattern — a trigger rule with `run_classifiers: [<spam_classifier_id>]` that
opts the classifier in, and a routing rule with `match: {tag: spam}` that moves matching messages
to a junk folder. The output is a reviewable, editable rule/classifier bundle the operator can
activate. No new spam subsystem; this is a teaching artifact that demonstrates the
classifier-gated rules pattern.
**Motivation:** Spam filtering is a concrete, relatable use case that maps cleanly onto the rules +
classifier design. Walking an operator through it once teaches the general pattern they'll reuse
for intent-based routing, escalation gating, and other classifier-driven workflows.
**Key files:** `setup_tools.py`, `classifier.py` (`ClassifierSpec`), `rules.py` (`RuleEffects.run_classifiers`, `tag` condition).
**Success criteria:** Running the prompt produces a valid `ClassifierSpec` and two `RuleDefinition`
objects; activating them causes spam-tagged messages to be routed to the junk folder; all three
artifacts validate against their Pydantic models.
**Test plan:** `tests/test_rules_engine.py` (generated rules validate and fire correctly on a context with `tag: spam`).
**Size:** S.

### Task group D — Search backend (Release 2)

#### T05.D1 — Agentic search backend (per `docs/agentic-search.md`)
**Spec:** Implement the search backend the design doc describes: a `search_messages` capability that
spans folders, `search.query`/`search.reveal` tools, and the ephemeral `search` conversation kind,
with hybrid retrieval where available. Improve IMAP body search beyond header-only.
**Motivation:** The inbox is currently unsearchable as a product feature; the design exists.
**Key files:** new `search` service, `drivers/*` (search capability), `email_tools.py`/setup tools, `api/app.py`, `conversation_manager.py`.
**Success criteria:** A search query returns ranked cross-folder results an agent/UI can reveal;
matches the contracts in `agentic-search.md` (or updates that doc).
**Test plan:** `tests/test_search.py`.
**Size:** L. *(Pairs tightly with Domain 07 search UI.)*

---

## Cross-domain coordination

- **Domain 07 (Frontend):** owns compose/forward/search/contacts UI. **Freeze the tool + endpoint
  contracts (T05.A*, T05.B1, T05.D1) before 07 starts.**
- **Domain 06 (Attachments/rendering):** calendar invite rendering and HTML rendering overlap
  `email_rendering.py` — agree ownership of that file.
- **Domain 01 (Ingestion):** schedule-send (T05.A3) can reuse the supervisor/scheduler infra; align.
- **Domain 04 (Rules):** signatures tie to rule effects; the spam generation prompt (T05.C2) must produce idiomatic rule YAML — align effect names and schema with Domain 04 before building the prompt.
- **Domain 08 (Docs):** update `media-tooling.md`, `email-server-integration.md`, `agentic-search.md`
  to match what lands here.

---

## Swarm fan-out plan

Run as **one chat, four agents** (mostly disjoint feature areas):
- **Agent A (outbound):** T05.A1, T05.A2, T05.A3 — `email_tools.py`/`email.py` outbound path.
- **Agent B (PIM):** T05.B1, T05.B2 — contacts + calendar (new modules, low collision).
- **Agent C (organization):** T05.C1, T05.C2 — folders + spam filter generation prompt.
- **Agent D (search):** T05.D1 — search backend.

Agents A and C both touch `email_tools.py`/`email.py` — **worktree isolation**; integrate A then C.
B and D are largely new modules and can run freely in parallel.

**Verification:** `PYTHONPATH=src python -m pytest tests/test_email_tools.py tests/test_*_driver.py tests/test_search.py tests/test_contacts.py tests/test_calendar.py`.

---

## Checklist

- [x] T05.A1 Outbound signatures — per-mailbox `signature` config (`signatures.py`, `signatures.set`/`signatures.get` setup tools); idempotent inject on compose/reply/forward; per-call `signature` override (false/dict) so rules can suppress/override via `tool_argument_defaults` (`test_email_tools.py`, `apply_signature`)
- [x] T05.A2 Reply quoting + Markdown — real Markdown→HTML + allowlist sanitizer (`html_email.py`, new `markdown` dep; replaces the bypassable regex strip — backend half of the rich-HTML reply editor); `>`-quoted attribution block on reply with `include_quoted` opt-out (`test_html_email.py`, `test_email_tools.py`)
- [ ] T05.A3 Schedule/undo send + retry — **deferred** (per product call: lean on provider-native deferred delivery later rather than rolling a local outbox/scheduler now)
- [x] T05.B1 Contacts + autocomplete — `contacts.py` `ContactService` merges provider contacts (Graph `/me/people`, `DriverCapabilities.contacts`) with a local header-derived address book (no stored dataset); `contacts.search`/`contacts.resolve` tools + `GET /api/contacts/autocomplete` (`test_contacts.py`, `test_graph_driver.py`)
- [x] T05.B2 Calendar / ICS invites — `calendar_invites.py` ICS/VEVENT parser; `calendar.parse_invite`/`calendar.free_busy`/`calendar.respond` tools; Graph `getSchedule` + event RSVP, `DriverCapabilities.calendar`. **Agentic tools own calendar mutations; UI stays read-only (Domain 07).** (`test_calendar.py`, `test_graph_driver.py`)
- [x] T05.C1 Folder management — `create_folder`/`delete_folder`/`rename_folder` on the driver protocol + Graph (mailFolders), Gmail (labels), IMAP (CREATE/DELETE/RENAME); `email.create_folder`/`email.delete_folder` tools (per-driver tests)
- [x] ~~T05.C2 Spam filter generation prompt~~ — **descoped**: spam filtering already ships as the tutorial automation (classifier + rule pair), and as a *client* we lean on the mail server/client's own spam filter rather than building one. No new work.
- [x] T05.D1 Search backend — **mailserver-backed agentic search wired up.** Two agentic tools: `search.query` (ordered result list — content queries run the provider's own search via `driver.search_messages`: Graph/Gmail `full`, IMAP `basic`, covering the whole mailbox, with local-index fallback + operational/tag predicates kept local) and `search.retrieve` (RAG read — pulls the actual bodies of the top matches for the agent to extract from). `search.reveal` unchanged. **Also fixed a real gap: search tools were never registered in `bootstrap_tenant` — now wired into `RuntimeServices` + bootstrap, so they exist in the running app.** (`test_search_provider.py` + existing 5 search suites). Real semantic/vector retrieval (embeddings) remains **Domain 09** — `search.retrieve` is its drop-in seam. ⚠️ Not yet user-tested.

**Domain 05 status:** ✅ closed out (backend tools + contracts). A3 deferred, C2 descoped; all UI deferred to Domain 07 (see cross-domain notes). Full suite green (973 passed).
