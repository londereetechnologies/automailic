# Implementation Plan — Unified Mail Timeline UI

Maps the requirements in `tasks/user-stories/unified-mail-timeline-ui.md` (US-UMT-*) to an ordered, **parallelizable** build plan suited to a swarm of Sonnet agents. Backend contracts land first so frontend agents can build against stable APIs.

- **Companion spec:** [[email-representation-design]] (`tasks/email-representation-design.md`) — how an email is represented in the timeline UI, the model's context, and the inspection tools. WS8 (timeline renderer) and WS9 (message widget) build against it.
- **Test convention:** `PYTHONPATH=src .venv/bin/python -m pytest -q` (see [[dev-workflow]]). Frontend: `cd frontend && npm run check`.
- **Grounding (do not rebuild):** event timeline + `/api/conversations/{id}/events`, rules engine effects (`assign_prompt`/`prompt_overlay`/`assign_skill`), approval flow + `/approve` `/deny`, secure-input widget, mailbox drivers + `/api/mail/*` read endpoints, ingest that appends `email.received`.
- **Key backend files:** `api/app.py`, `conversation_manager.py`, `rules.py`, `agent_runtime.py`, `prompt_assembly.py`, `drivers/`, `email_tools.py`, `setup_tools.py`.
- **Key frontend files:** `frontend/src/pages/MailPage.tsx` (rewrite target), `pages/ConfigPage.tsx` (folds into the unified surface), `lib/api.ts`, `lib/types.ts`, `components/*`.

---

## Shared contracts (define FIRST — blocks everything)

Workstream **0** produces the TypeScript types + OpenAPI-shaped request/response stubs that all other agents code against. Until these are merged, frontend agents mock to these shapes.

- `EventRecord` discriminated union by `type` (the Epic-A widget registry keys).
- `ConversationSummary` (thread grouping: participant, subject, count, unread/flag/important, badges, summary, `is_mail`, `folder`, cursor fields).
- `FolderNode` (id, name, parent, unread, total, children).
- Mail send/reply/forward request + response shapes.
- Pagination/diff envelope: `{ items, next_cursor, since }`.

---

## Phase 1 — Backend contracts (parallel; land before Phase 3)

### WS1 — Folder tree + unread counts — *US-UMT-F01*
- Extend `GET /api/mail/{mailbox_id}/folders` to return `FolderNode[]` (hierarchy + unread/total); add driver method(s) with graceful degradation where a provider lacks counts.
- Tests: tree shaping from a fake driver; degradation when counts unavailable.

### WS2 — Conversation list: folder filter + cursor pagination + diff + non-mail filter — *US-UMT-F03*
- Extend `GET /api/conversations`: `folder`, `cursor`, `limit` (≈50), `since` (diff mode), `kind=mail|chat` filter. Return grouped thread summaries.
- Tests: pagination cursor stability, `since` returns only deltas, `kind=chat` excludes mail-keyed.

### WS3 — Lazy conversation materialization — *US-UMT-F02*
- Add get-or-materialize from mailbox/thread/`provider_message_id`; ensure inbound append-or-create matches ingest; **no** agentic work on materialize (rules-gated; default after first user turn).
- Tests: open never-seen thread → conversation with one `email.received`; multi-message thread with no agent work renders as plain mail.

### WS4 — Manual send / reply / forward — *US-UMT-F04*
- `POST /api/mail/{mailbox_id}/send|reply|forward` via driver; emit `email.sent`/`email.forwarded` into the thread conversation; **no** approval gate for user-authored; agent-authored continues through approval.
- Tests: reply threads correctly + emits event; failure → `email.send_failed`.

### WS5 — `assign_model` rule effect — *US-UMT-F05*
- Add `assign_model`/`model_overlay` to rules effects (+ merge semantics) and honor in `agent_runtime` run assembly.
- Tests: rule selects model; precedence/merge with other effects; default unchanged when unset.

### WS6 — Unify the agent; drop the phantom setup split — *US-UMT-10*
- Remove `setup` label/`conversation_type` hardcoding in `POST /api/conversations`; make non-mail conversations uniform.
- Replace setup-only prompt path with **config-awareness injected into the single agent's** system prompt / invisible initial turn (revises the earlier `SETUP_PROMPT_PREAMBLE` setup-agent approach). Ensure `SetupService` tools are available in non-mail conversations.
- Tests: new non-mail conversation has no `setup` label; agent prompt includes current config state; Chats filter returns it.

---

## Phase 2 — CLI entry points (independent; parallel with Phase 1) — *Epic G*

### WS7 — CLI surface
- `automailic` (bare): start server if needed, open web UI, **no prompts ever**, never re-prompt saved values.
- `automailic chat`: terminal chat client against the unified agent; the **only** path that may prompt for API base URL/key, and only when unconfigured at startup or on an auth/URL API error.
- Remove provider prompting from the bare/web path; keep `serve`, `mail`, `plugin`.
- Verify the live `status_code: 404 / claude-sonnet-4-6` provider error feeds the "API error → terminal re-prompt" path (and sanity-check the Anthropic base-URL/model mapping while here).
- Tests: update `tests/test_cli.py` — bare opens web without prompting; `chat` is terminal; re-prompt only on unconfigured/error.

---

## Phase 3 — Frontend (after Phase 1 contracts; internally parallel)

Single rewrite of `MailPage.tsx` into the unified shell; ConfigPage's chat folds in as the Chats/zero-state surface. Full-width layout — **no** narrow phone-frame.

### WS8 — Timeline renderer + widget registry — *US-UMT-01, A*
- `ConversationTimeline` consuming `/events`; widget registry dispatch; noise suppression; agent-only-vs-mail-only visual modes; typing indicator; error widget.

### WS9 — Message widget + draft/reply/forward — *US-UMT-02, 08, 09*
- MessageWidget (headers, sanitized HTML + image-block toggle, plain-text toggle, attachments, collapse, action bar). Inline draft editor (recipients add/remove, subject, body, attachments, quoted-content collapse). Direct send vs "Ask agent to draft". Depends on WS4.

### WS10 — Bubble / tool / approval / draft-from-agent widgets — *US-UMT-03*
- Chat bubbles (readable contrast, markdown), ToolWidget, ApprovalWidget (wired to `/approve` `/deny`), agent DraftWidget (edit/approve-send/discard).

### WS11 — Left panel (Mail/Chats tabs, folder tree, account selector) — *US-UMT-04*
- Tabbed left panel; folder tree + unread (WS1); Chats list (WS2 `kind=chat`); account selector; selection mirrored to URL.

### WS12 — Conversation list (grouping, infinite scroll, diff poll, multiselect) — *US-UMT-05*
- Grouped rows + badges; cursor infinite scroll + lazy load (WS2); diff polling; selection-toggle column + shift-click + bulk actions.

### WS13 — Inline thread focus + gradient stubs — *US-UMT-06*
- Open-in-place; top/bottom gradient stubs from neighbor rows; click-stub/Esc to close at prior scroll; mark-viewed/clear-unread.

### WS14 — Agent input + zero states + onboarding inline — *US-UMT-11, 12*
- Bottom agent input on every open timeline (distinct from reply editor). Zero state: agent chat takes over with no mailbox; inline secure-input provider/key capture (WS6); friendly empty states; post-connect transition with no reload.

---

## Dependency order

```
WS0 (contracts) ─┬─> WS1 WS2 WS3 WS4 WS5 WS6   (Phase 1, parallel)
                 └─> WS7 (CLI, independent)
Phase 1 ─> WS8..WS14 (Phase 3 frontend)
  WS9→WS4 · WS10→approval API · WS11→WS1/WS2 · WS12→WS2 · WS14→WS6
```

## Suggested agent assignment

- **Backend agents (parallel):** A=WS1+WS3, B=WS2, C=WS4, D=WS5+WS6.
- **CLI agent:** E=WS7.
- **Frontend agents (after Phase 1):** F=WS8+WS10 (renderer+agent widgets), G=WS9 (message+draft), H=WS11+WS12 (left panel+list), I=WS13+WS14 (focus+zero states).
- WS0 done by the orchestrator (or one agent) and merged before fan-out.

## Definition of done (per workstream)

- Backend: new/changed endpoints have pytest coverage; `pytest -q` green; request/response match WS0 contracts.
- Frontend: `npm run check` clean; renders against a seeded local runtime; matches the acceptance criteria of its stories; no narrow phone-frame; readable contrast.
- Cross-cutting: a multi-message mail thread with zero agent activity reads like a normal mail client; an inbound email never auto-runs the agent unless a rule opts it in.
