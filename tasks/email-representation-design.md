# Design — Email Representation

How an email is represented across three surfaces: the **chat/timeline UI**, the **model's context** (the user turn that stands in for an email-arrival event), and the **tools** the agent uses to inspect a message. This is the spec the message-representation parts of the Unified Mail Timeline plan build against.

- **Companion plan:** [[unified-mail-timeline-implementation-plan]] (`tasks/unified-mail-timeline-implementation-plan.md`) — WS8 (timeline renderer) and WS9 (message widget) consume this. That plan references this doc; this doc references it.
- **Test convention:** `PYTHONPATH=src .venv/bin/python -m pytest -q` (see [[dev-workflow]]).
- **Key files touched:** `events.py`, `domain.py` (`MessageRecord`), `prompt_assembly.py` (`_project_event`, `ProjectedMessage`), `email_tools.py`, `rules.py` (`RuleEffects`), `agent_runtime.py` (model-family render), plus a **new** `email_rendering.py` module.

---

## 1. Goals & principles

1. An email turn must read to the model as an **inbound arrival event**, never as the operator typing.
2. The agent references messages by a **short, stable, agent-friendly id** already present in its context — it should never have to enumerate message ids programmatically.
3. The agent sees **only new information** by default; quoted history it already holds is stripped, but always recoverable via a tool (UI-parity expand).
4. **One rendering pipeline** is the single source of truth for email → markdown / simplified-HTML / image, shared by the timeline projector and the body-inspection tools.
5. The **event timeline stays clean** — model-family quirks (e.g. OpenAI's image-in-tool-result restriction) live only in the timeline→model-inputs rendering layer.
6. Attachments behave like a **read-only repository**: listed in metadata, inspected on demand like files in a code/project chat.

---

## 2. Agent-friendly message id

Message-IDs (RFC 2822) are long and globally unique; the agent only ever has a few dozen messages in context. We assign each message a short id:

```
agent_message_id = sha1(canonical_message_id).hexdigest()[:8]
```

- **Deterministic** from the canonical `message_id` (the RFC header, or the synthetic id from `make_synthetic_message_id` when absent). Same message → same agent id everywhere (UI, context, tool args).
- **No new storage** for the forward direction. Resolution back to a `MessageRecord` is a scan of the conversation's messages, computing each one's agent id and matching — a few dozen entries, trivial.
- **Collision handling:** within a single conversation's context, an 8-hex collision is astronomically unlikely. At projection time, if two in-context messages collide, lengthen both until distinct. (Detect-and-lengthen, not pad-everyone.)
- Every tool that selects a message takes `agent_message_id`. `_resolve_message` (in `email_tools.py`) is updated to resolve agent ids → `MessageRecord` → provider id.

---

## 3. The email turn

### 3.1 Framing

`_project_event` renders an `email.received` (and captured `email.sent` / `email.forwarded`) as a turn whose content opens with an explicit arrival banner, so the model never confuses it with a user message. Roughly:

```
[INBOUND EMAIL · id 3f9a1c8e]
From: Dana Ruiz <dana@acme.example>
To: ops@us.example
Subject: Re: Pallet 4471 customs hold
Date: 2026-06-17T14:02:00Z
Attachments: bol_4471.pdf (82 KB), dock_photo.jpg (inline)

<rendered body>
```

Captured outbound projects with an `[OUTBOUND EMAIL · id …]` banner on the assistant side and is itself a diff ancestor (see §4).

### 3.2 Curated metadata, not raw headers

Email headers carry a lot of noise (routing, DKIM, X-* clutter). The agent-facing metadata block is **curated**: sender, recipients, subject, date, agent id, attachment manifest. Raw headers are **not** surfaced by default; `message.get_headers` remains available for the rare case the agent explicitly needs them, but it is not part of the projected turn.

### 3.3 Multimodal content parts

`ProjectedMessage.content` changes from `str` to `str | list[ContentPart]`, where a part is:

```python
class ContentPart(BaseModel):
    type: Literal["text", "image"]
    text: str | None = None          # for type="text"
    image_data_url: str | None = None  # for type="image"
    token_estimate: int = 0
```

Inline images interleave with the surrounding text, preserving the `<img>` tag text around the image so the model knows where it sits (per the agreed structure):

```
{type: text, text: "...summary table below<img src='dock_photo.jpg'>"}
{type: image, image_data_url: "data:image/jpeg;base64,..."}
{type: text, text: "</img>...regards, Dana"}
```

`_render_turns` and the context-window estimator are updated to walk parts. Plain-text turns keep using a bare `str` for back-compat.

---

## 4. Unique-content extraction (ingest-time)

**Computed once, at ingest**, and stored on `MessageRecord`:

```python
# MessageRecord additions
unique_body: str | None        # new content only (rendered markdown)
full_body_ref: str | None      # pointer/handle to the complete rendered body
agent_message_id: str          # cached for convenience (still derivable)
```

The UI and the model always agree because both read the stored split.

### 4.1 The rule

> Strip quoted text **only when it duplicates a message already in context** (a stored ancestor). Otherwise keep it.

This makes the captured/uncaptured-outbound behavior fall out for free:

- Outbound we **captured** (sent via our tools → `email.sent` event → `MessageRecord`) is an ancestor → its quote in the next inbound reply is stripped.
- Outbound we **did not capture** (user sent it from their own client) is not an ancestor → its quoted block in the reply is *kept*, because it's genuinely new information to the agent.

### 4.2 Algorithm (layered)

0. **Provider-native** — if a driver can return just the new part (gate behind a `DriverCapabilities` flag), use it.
1. **Ancestor diff** (general case). For inbound `M` with `in_reply_to`/`references` → ancestors `A₁…Aₙ` we hold:
   - Normalize `M` and each ancestor: strip `>` prefixes, collapse whitespace, markdown-normalize, (signature handling per §7).
   - Line-shingle into ordered normalized-line hashes.
   - Find the boundary where `M`'s tail becomes an in-order match against an ancestor — anchored by the attribution line (`On … wrote:`, `-----Original Message-----`, the `From:/Sent:` block) and confirmed by Jaccard overlap of the following lines against that ancestor above a threshold.
   - Tail overlaps a known ancestor → strip it. Tail overlaps **nothing we hold** → keep it.
2. **Heuristic fallback** (no ancestor — late thread join, forward, first message). Use the quote-marker boundary but **keep** the history (we have it nowhere else); it becomes the collapsed/expandable history of the first message.

### 4.3 First message vs subsequent

- **First message in a conversation:** project the full thread body up to the budget (§5.4). UI collapses the history; the model gets it inline to the cap and can fetch more via `inspect_body`.
- **Subsequent messages:** project `unique_body` only. The agent can still call `inspect_body` to see that message's full body including the stripped history (UI-parity).

### 4.4 Prior art

Vendor the heuristics rather than reinvent: Mailgun **talon**, GitHub **email_reply_parser**, **quotequail**.

---

## 5. Body rendering pipeline (`email_rendering.py`)

One module, shared by the projector and `message.get_body` / `inspect_body`.

### 5.1 Format selection

Per message body, choose:

1. **Markdown** — default.
2. **Simplified HTML** — when nested tables or otherwise unresolvable structure is detected. (All HTML structure kept; styling that doesn't affect word meaning stripped.) Parse with **bs4 (lxml backend)**; markdown via **markdownify**; images via **Pillow**.
3. **Whole-message-as-image** — when the simplified-HTML token count would exceed the image-plus-alt-text-markdown token count (webpage-style mail: small image assets arranged with text in tables). The text is embedded as markdown in the image's alt text so hyperlinks/words aren't lost.

### 5.2 Tables

Classify before converting. Rectangular, `<th>`-bearing, no row/colspan, no nesting → GFM table. Everything else is almost always a **layout** table (image grids, positioning) → linearize to plain flow, no gridlines. Irregular *data* tables → keep that subtree as a simplified-HTML island inside the markdown. (Most markdown-table pain is treating layout tables as data tables.)

### 5.3 Format-specific slicing

Slices are **character offsets into the rendered body in a specific format**. Markdown / simplified-HTML / image produce different lengths, so offsets are format-scoped. A truncated body advertises both its total length and the slice shown:

```
[body truncated — showing chars 0–25000 of 41872 (markdown)]
```

`inspect_body(agent_message_id, format, offset, length)` fetches any other slice in any supported format.

### 5.4 Budget

- Rules-engine controlled (§9), **default 25 000 characters**.
- Applies to the **first message's full history** and to a **subsequent message's unique body** alike — anything over budget is truncated with the slice advertisement above.

---

## 6. Inline images

**Status: LIVE end-to-end.** Built at ingest in `conversation_manager._build_body_content_parts`, stored on `MessageRecord.body_content_parts`, replayed by the projector, and turned into multimodal model inputs by `model_inputs.render_user_prompt`. Resolution: `data:` images carry their own bytes; `cid:` images resolve via the driver (`AttachmentDescriptor.content_id` → `get_attachment`, threaded through `ingest_message(attachment_fetcher=…)` from `api/app.py`); remote `https` images are fetched only when the `fetch_remote_images` rule effect opts in (default off — fetching leaks an "email opened" signal), bounded by `remote_image_max_bytes`. `email_rendering.build_email_body_parts` interleaves text/image ContentParts, preserving each `<img>` tag before its image part (via `to_markdown_keeping_images`). End-to-end coverage: `test_inline_images_resolved_at_ingest_and_land_in_projected_turn`.

- **Inline a fixed number**, prioritized by size — **default 10**, modifiable by the rules engine.
- **Non-rendered inline images still appear as `<img>` tags** in the text so the agent knows they exist; each is inspectable on demand by `inspect_body` / an image-view tool.
- **Token estimation:** assume 4 chars/token for text and a pixels→token ratio for images, used both to compare HTML-vs-image (§5.1) and to bound the vision budget.
- **Large images are shrunk** to a reasonable size before inlining; a large image is treated as a **standalone document image** (e.g. "a photo of a signed document I need to file"), *not* as a web-page asset eligible for whole-message-as-image collapse.

---

## 7. Signatures

Stripping is desirable but non-trivial, and signatures sometimes carry useful content (sender address — valuable in informal logistics threads — titles, disclaimers).

- **v1:** keep signatures. `# TODO(signatures): detect + strip/compress signature blocks (talon-style); preserve address/contact lines.`
- Rules can control whether signatures are **stripped / compressed / kept** (§9). Door left open for finer policy as it's fleshed out.

---

## 8. Attachments

Treated as a **read-only repository** — listed in metadata, inspected on demand.

### 8.1 Manifest

Non-image attachments appear in the curated metadata header: **filename + size** (+ page count when known). The `cid:` stub of the filename is **not** surfaced by default; any attachment-selecting tool makes that text **optional**.

### 8.2 Inspection tool

`attachment.view(agent_message_id, attachment_ref, pages?, mode?)`:

- Output is **templated** to make clear *which file's* contents are shown.
- **Multi-page** docs report total page count and accept a **page slice** (e.g. `pages: "2-4"`).
- `mode`: render pages to **image** (vision) or extract **text**, where applicable.

### 8.3 Format support

- **v1:** everything **PIL/Pillow** supports (PNG/JPEG/**TIFF**/…), **PDF**, and most **plain-text** formats (which mostly "just work").
- `# TODO(attachments): xlsx + docx rendering.`
- `# TODO(ocr): OCR + queryable index for long attachments that are expensive to page through.`

---

## 9. Rules-engine effects

Add to `RuleEffects` (`rules.py`), merged alongside the existing effects (`assign_model`, etc.):

| Effect | Type | Default | Merge |
| --- | --- | --- | --- |
| `body_char_budget` | `int \| None` | 25 000 | most-specific / min across overlays |
| `inline_image_limit` | `int \| None` | 10 | most-specific / min across overlays |
| `signature_policy` | `Literal["keep","strip","compress"] \| None` | `keep` | most-specific wins |

Door left open for more email-representation knobs (format preference, etc.) as they're fleshed out.

---

## 10. Model-family rendering layer

The timeline stores events with images attached to tool results directly. Converting timeline → model inputs is **model-family aware**:

- **OpenAI-type models** (the current `AgentRuntimeProvider.OPENAI_COMPATIBLE` path, and OpenAI-compatible backends): a tool call that would return an image instead returns the text **`"see next user turn"`**, and the image is emitted in a **user turn placed after the whole batch of tool results** (OpenAI rejects user turns until every tool call in the batch has a result). The **timeline never encodes this hack** — it's applied only at render time.
- **Anthropic-native models** carry images in tool results directly (no indirection). Modeled as a model-family **capability flag**; default today is the OpenAI behavior since the runtime routes through the OpenAI-compatible provider.

**Implemented (WS-ER-F + tool-result wiring):**
- `model_inputs.render_user_prompt` renders projected turns (incl. inline-image `ContentPart`s) into a pydantic-ai multimodal user prompt; `render_tool_result_batch` is the pure-function reference for a future custom (non-pydantic-ai) message-list runner.
- **Image-returning tools work end-to-end via pydantic-ai's native handling.** A tool result carrying `data:image/*;base64,…` URLs (e.g. `attachment.view` image mode) is detected in `tool_framework.invoke_tool`: the base64 is pulled out and delivered to the model as `BinaryContent` through `ToolReturn`, and pydantic-ai applies the per-family rendering (Anthropic in-result; OpenAI following-user-turn). The base64 is replaced with a compact `<image …>` marker in the stored result and the event log, so events stay under the 64 KB cap. The transient data URLs ride on `ToolInvocationOutcome.model_image_data_urls` (`exclude=True`, never persisted).

---

## 11. UI rendering

- **Mail client:** the email body is **shown by default but collapsible**; the first message's quoted history is **collapsed/expandable**.
- **Plugin (user already sees the message in their own client):** the email shows as a **collapsed timeline event** — `Message from {sender}` plus subject *or* a generated summary.
  - **v1:** summary is a **stub** (subject only). `# TODO(plugin-summary): optional forced-tool-call summary; fleshed out via user testing.`

---

## 12. Schema & code change summary

- **`events.py`** — `_project_event` no longer the only projector; `EmailReceivedPayload` gains nothing new (curated header derives from existing fields + manifest). Captured `email.sent` / `email.forwarded` become projectable turns.
- **`domain.py`** — `MessageRecord` gains `unique_body`, `full_body_ref`, `agent_message_id`.
- **`prompt_assembly.py`** — `ProjectedMessage.content: str | list[ContentPart]`; new `ContentPart`; `_project_event` emits arrival framing + curated header + unique/first-message body; `_render_turns` + token estimator walk parts.
- **`email_rendering.py`** (new) — format selection, table classifier, markdown/simplified-HTML/image conversion, slicing, inline-image selection + token estimation, image shrinking.
- **`email_tools.py`** — `_resolve_message` accepts `agent_message_id`; add `inspect_body`; extend `attachment.view` with page slicing + mode; de-emphasize raw-header surface.
- **`rules.py`** — `body_char_budget`, `inline_image_limit`, `signature_policy` effects + merge.
- **`agent_runtime.py`** — model-family-aware input rendering (OpenAI image-in-tool-result indirection); model-family capability flag.

---

## 14. Fan-out plan & work queue

Workstreams are partitioned by **file ownership** so the parallel wave never edits the same file twice.

### Wave 1 — foundational, parallel, disjoint files (sonnet) — ✅ DONE (suite green, 321 passed)

| WS | Owns (files) | Scope |
| --- | --- | --- |
| **WS-ER-A — Rendering core** | `email_rendering.py` (new), `tests/test_email_rendering.py` (new) | `ContentPart` model; format selection (markdown → simplified-HTML → whole-message-image decision + token estimation); data-vs-layout table classifier; HTML conversion via **bs4/lxml + markdownify**; per-format char slicing + truncation advertisement; inline-image selection (top-N by size) + interleaved parts; image shrink + rasterization via **Pillow**. |
| **WS-ER-B — Rules effects** | `rules.py`, its tests | Add `body_char_budget` (25000), `inline_image_limit` (10), `signature_policy` (keep/strip/compress, default keep) to `RuleEffects` + `_merge_effects` (priority-wins like `assign_model`; `TODO` for min-clamp). |
| **WS-ER-C — Domain + agent ids** | `domain.py`, `message_ids.py` (new), tests | `MessageRecord` gains `unique_body`, `full_body_ref`, `agent_message_id`; new `agent_message_id(message_id)` = `sha1[:8]` and `resolve_agent_message_id(records, agent_id)` with detect-and-lengthen. |

`ContentPart` lives in `email_rendering.py`; later projection imports it from there.

### Wave 2 — integration (after Wave 1)

| WS | Owns | Depends | Status |
| --- | --- | --- | --- |
| **WS-ER-D — Turn projection** | `prompt_assembly.py` | A, C — arrival framing, curated header, multimodal `content`, project captured outbound, walk parts in render + estimator. The inbound body is sourced from `MessageRecord.unique_body` (WS-ER-G: full kept history for the first message, stripped content for replies) and rendered up to `body_char_budget`; falls back to the payload snippet when no stored body exists. | ✅ DONE |
| **WS-ER-E — Inspection tools** | `email_tools.py`, `attachment_tools.py` | A, C — agent-id resolution in `_resolve_message`, `inspect_body`, `attachment.view` page-slice + mode, de-emphasize raw headers. | ✅ DONE |
| **WS-ER-F — Model-family render** | `agent_runtime.py` | D — OpenAI image-in-tool-result indirection ("see next user turn" + trailing user turn). | NEXT |

> WS-ER-A revised to use the real libs (bs4/lxml + markdownify + Pillow) after Pillow/bs4/markdownify/lxml were added to `pyproject.toml`. Suite green at 356 passed.

### Work queue — ✅ DONE

- **WS-ER-G — Ingest-time unique content / ancestor diff** — ✅ DONE (opus). New `unique_content.py` (hand-rolled shingle + attribution-boundary diff, no `talon`/`quotequail` dep); wired into `conversation_manager.ingest_message` to set `unique_body`/`full_body_ref`/`agent_message_id` on `MessageRecord`. `full_body_ref` = `"{provider}:{provider_message_id}"` (driver re-fetch; `inspect_body` already does this). Under-strips on ambiguity; uncaptured-outbound quotes kept. `signature_policy` default `keep`, `TODO(signatures)` hook.
- **WS-ER-H — Anthropic-native runtime path** — ✅ DONE (sonnet). `AgentRuntimeProvider.ANTHROPIC` + `claude-sonnet-4-6` default; `_build_model` returns `(AnthropicModel, ANTHROPIC_FAMILY)` so image tool results pass through directly. OpenAI path unchanged.

**Status: all workstreams landed. Full suite 392 passed, 1 skipped.**

### Dependency order

```
Wave 1:  WS-ER-A   WS-ER-B   WS-ER-C        (parallel, disjoint files)
            └─────────┬─────────┘
Wave 2:        WS-ER-D ─> WS-ER-F            WS-ER-E
                                  │
Queue:   WS-ER-G (opus, ancestor diff) ── WS-ER-H (anthropic-native)
```

---

## 13. Open TODOs (tracked in code)

- `TODO(signatures)` — detect + strip/compress, preserve contact lines.
- `TODO(attachments)` — xlsx + docx rendering.
- `TODO(ocr)` — OCR + queryable index for long attachments.
- `TODO(plugin-summary)` — optional forced-tool-call summary.
- `TODO(unique-content)` — provider-native unique-part capability per driver.
