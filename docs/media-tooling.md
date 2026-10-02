# Media Tooling Specification

> **Status: partially implemented (as of 2026-06-25).** Core attachment reading — PDF, Office
> documents, and OCR — is **built** (Domain 06). The rendered-image utilities (e.g. `render_to_image`)
> and the richer interactive-media tooling (live Google Docs/Sheets editing, calendar-invite
> interaction) described here are **DESIGN / planned, not yet implemented**. Treat capability claims
> below as the target tool surface; verify against the registered tool set for what's live today.

## Overview

Every email conversation carries rich media—message bodies, inline images, file attachments, embedded links to collaborative documents, and calendar invitations. The Automailic agent needs a tool stack that lets it perceive, read, and interact with all of this content in the same ways a human would, while also providing programmatic utilities for forced automation (summaries, extractions) and standard email actions (reply, forward, archive, label).

These tools are registered as part of the core tool set available to every conversation agent. They are invoked through the standard tool-call mechanism, subject to rules engine policies and approval gates.

## Design Principles

- The agent should never need to ask the user to "open an attachment and paste the contents." Every media type the user can see, the agent can read.
- Interactive media (Google Docs, Sheets, calendar invites) require interaction tooling, not just read access.
- Tools should return structured data when possible and fall back to rendered representations (images, simplified HTML) when structure is unavailable.
- Forced automation tools (summarize, extract, classify) are internal primitives the system can invoke without exposing the full output to the user unless requested.
- Email action tools mirror what a human can do from their inbox—reply, forward, archive, label, move, flag.

## Message Reading Tools

### `message.get_metadata`

Returns structured metadata for a message in the current conversation.

**Parameters:**
- `message_id` (string) — Canonical Message-ID.

**Returns:**
- From, To, CC, BCC, Reply-To headers (parsed addresses).
- Subject, Date, Message-ID, In-Reply-To, References.
- Content-Type overview (multipart structure summary).
- Attachment count and basic info (filename, MIME type, size).
- Flags (read, starred, flagged, etc.).
- Labels/folders.

### `message.get_body`

Returns the body of a message in a normalized readable format.

**Parameters:**
- `message_id` (string) — Canonical Message-ID.
- `format` (enum: `markdown` | `simplified_html` | `plain_text` | `raw_html`) — Desired output format. Default: `markdown`.
- `include_quoted` (boolean) — Whether to include quoted/previous content. Default: `false`.

**Returns:**
- The message body in the requested format.
- Metadata: detected language, character count, whether content was truncated.

**Normalization behavior:**
- HTML bodies are sanitized and converted to the target format.
- Tracking pixels, style blocks, and scripts are stripped.
- Inline images are replaced with `[image: {alt_text or filename}]` placeholders with references to retrieve them separately.
- Signatures are detected and optionally separated.

### `message.render_to_image`

Renders a message body as a visual image, useful when layout/formatting is semantically important (e.g., designed newsletters, receipts, invoices with spatial structure).

**Parameters:**
- `message_id` (string)
- `viewport_width` (number, optional) — Rendering width in pixels. Default: 800.

**Returns:**
- A rendered image (PNG) of the message body as it would appear in a standard email client.
- OCR text extraction of the rendered output (for searchability).

### `message.get_headers`

Returns the full raw headers of a message for debugging or advanced processing.

**Parameters:**
- `message_id` (string)

**Returns:**
- Raw header block as text.

## Attachment Tools

### `attachment.list`

Lists all attachments on a message (both inline and downloadable).

**Parameters:**
- `message_id` (string)

**Returns:**
- Array of attachment descriptors:
  - `attachment_id` (string)
  - `filename` (string)
  - `mime_type` (string)
  - `size_bytes` (number)
  - `disposition` (enum: `inline` | `attachment`)
  - `content_id` (string, for inline references)
  - `preview_available` (boolean)

### `attachment.get_content`

Extracts the content of an attachment in a format the agent can reason over.

**Parameters:**
- `attachment_id` (string)
- `output_format` (enum: `text` | `markdown` | `structured_json` | `image` | `raw_bytes`) — Default: best available.

**Returns:** Format depends on the attachment type and requested format.

**Extraction behavior by type:**

| File Type | Default Output | Structured Output |
|-----------|---------------|-------------------|
| PDF | Extracted text (markdown) | Pages array with text + optional rendered images |
| Word (.docx) | Extracted text (markdown) | Headings, paragraphs, tables as structured JSON |
| Excel (.xlsx) | Sheet names + cell data (markdown tables) | Sheets → rows → cells as JSON |
| CSV/TSV | Markdown table | Rows as JSON arrays |
| Images (PNG, JPG, etc.) | Vision model description + OCR text | Raw image for multimodal model |
| Audio (MP3, WAV, etc.) | Transcript (via speech-to-text) | Timestamped transcript segments |
| Video (MP4, etc.) | Transcript + keyframe descriptions | Timestamped segments with frame images |
| HTML files | Simplified markdown | DOM-derived structure |
| Plain text | Raw text | Raw text |
| Archives (ZIP, etc.) | File listing | File listing with metadata |
| Calendar (.ics) | Structured event details | iCal parsed to JSON |
| vCard (.vcf) | Structured contact details | vCard parsed to JSON |
| Unknown/binary | Hex dump header + MIME type info | Error: unsupported |

### `attachment.preview`

Returns a lightweight preview without full extraction (useful for deciding whether to read the full content).

**Parameters:**
- `attachment_id` (string)
- `max_pages` (number, optional) — For documents, limit preview to first N pages. Default: 1.

**Returns:**
- A brief preview: first page text, thumbnail image, or summary metadata.
- Enough for the agent to decide whether full extraction is needed.

### `attachment.download_url`

Generates a time-limited URL for downloading the raw attachment (for passing to external tools or returning to the user).

**Parameters:**
- `attachment_id` (string)
- `ttl_seconds` (number, optional) — Default: 3600.

**Returns:**
- Signed URL for direct download.

## Interactive Media Tools

### `interactive.detect`

Identifies interactive or collaborative resources referenced in a message (links to Google Docs, Sheets, Notion pages, Figma files, calendar invites, etc.).

**Parameters:**
- `message_id` (string)

**Returns:**
- Array of detected interactive resources:
  - `resource_id` (string)
  - `type` (enum: `google_doc` | `google_sheet` | `google_slides` | `notion_page` | `figma_file` | `calendar_event` | `form` | `other`)
  - `url` (string)
  - `title` (string, if detectable)
  - `access_status` (enum: `accessible` | `auth_required` | `unknown`)

### `interactive.read`

Reads the content of an interactive resource.

**Parameters:**
- `resource_id` (string) — From `interactive.detect` results.
- `format` (enum: `markdown` | `structured_json` | `image`)

**Returns:**
- The current content of the resource in the requested format.
- For documents: full text content.
- For spreadsheets: all sheets with cell data.
- For calendar events: structured event details (time, location, attendees, description).

**Authentication:** Uses OAuth tokens from the user's configured integrations. If access requires auth the agent doesn't have, it requests credentials through a secure-input widget or reports the resource as inaccessible.

### `interactive.act`

Performs an action on an interactive resource (e.g., accept a calendar invite, add a comment to a Google Doc, update a cell in a Sheet).

**Parameters:**
- `resource_id` (string)
- `action` (string) — Action name (provider-specific).
- `params` (object) — Action parameters.

**Supported actions by type:**

| Resource Type | Actions |
|---------------|---------|
| Calendar event | `accept`, `decline`, `tentative`, `propose_new_time` |
| Google Doc | `comment`, `suggest_edit` |
| Google Sheet | `read_range`, `write_range`, `add_row` |
| Form | `submit` (with field values) |
| Notion page | `comment`, `update_property` |

**Policy:** Interactive actions that modify external state are subject to the same approval gates as email sends. The rules engine can auto-approve or require confirmation.

## Email Action Tools

### `email.reply`

Composes and sends (or drafts) a reply to a message in the conversation.

**Parameters:**
- `message_id` (string) — The message being replied to.
- `body` (string) — Reply body (markdown, converted to HTML for sending).
- `reply_all` (boolean) — Default: `false`.
- `mode` (enum: `send` | `draft`) — Whether to send immediately or save as a draft artifact. Default depends on automation mode.
- `attachments` (array, optional) — Attachment references or inline content to attach.

**Returns:**
- If sent: confirmation with new Message-ID.
- If drafted: draft artifact ID (appears in thread panel for user review).

### `email.forward`

Forwards a message to new recipients.

**Parameters:**
- `message_id` (string) — The message to forward.
- `to` (array of strings) — Recipient addresses.
- `body` (string, optional) — Additional body text prepended to the forwarded content.
- `mode` (enum: `send` | `draft`)

**Returns:**
- Confirmation or draft artifact ID.

### `email.compose`

Creates a new outbound message (not a reply or forward—a new thread).

**Parameters:**
- `to` (array of strings)
- `cc` (array of strings, optional)
- `subject` (string)
- `body` (string)
- `attachments` (array, optional)
- `mode` (enum: `send` | `draft`)

**Returns:**
- Confirmation or draft artifact ID.

### `email.archive`

Archives a message (moves to archive folder or removes inbox label).

**Parameters:**
- `message_id` (string)

### `email.move`

Moves a message to a specified folder.

**Parameters:**
- `message_id` (string)
- `folder` (string) — Target folder name or ID.

### `email.label`

Adds or removes labels/tags on a message.

**Parameters:**
- `message_id` (string)
- `add` (array of strings, optional)
- `remove` (array of strings, optional)

### `email.flag`

Sets or clears flags on a message.

**Parameters:**
- `message_id` (string)
- `flags` (object) — `{ read?: boolean, starred?: boolean, flagged?: boolean, spam?: boolean }`

### `email.delete`

Moves a message to trash.

**Parameters:**
- `message_id` (string)
- `permanent` (boolean) — Default: `false`. If true, permanently deletes (requires elevated approval).

## Forced Automation Tools

These tools are internal primitives used by the system for automated processing. They run without user-visible tool-call widgets unless the user requests transparency.

### `auto.summarize`

Generates a summary of a message or conversation segment for use in context assembly, notifications, or rule evaluation.

**Parameters:**
- `target` (enum: `message` | `conversation` | `attachment`)
- `target_id` (string)
- `style` (enum: `one_line` | `brief` | `detailed`) — Default: `brief`.
- `focus` (string, optional) — What aspect to focus the summary on (e.g., "action items", "financial figures", "scheduling").

**Returns:**
- Summary text in the requested style.
- Extracted entities (people, dates, amounts, action items) if applicable.

### `auto.extract`

Extracts structured data from a message or attachment.

**Parameters:**
- `target` (enum: `message` | `attachment`)
- `target_id` (string)
- `schema` (object) — JSON schema describing the desired output structure.
- `instructions` (string, optional) — Additional extraction guidance.

**Returns:**
- Structured data conforming to the provided schema.
- Confidence scores per field.
- Source references (which part of the content each field was extracted from).

### `auto.classify`

Classifies a message or attachment according to provided categories.

**Parameters:**
- `target` (enum: `message` | `attachment`)
- `target_id` (string)
- `categories` (array of strings) — Category labels.
- `multi_label` (boolean) — Whether multiple categories can apply. Default: `false`.

**Returns:**
- Selected category (or categories if multi-label).
- Confidence score.
- Brief justification.

### `auto.detect_intent`

Analyzes a message to detect the sender's intent and expected response.

**Parameters:**
- `message_id` (string)

**Returns:**
- Primary intent (e.g., "requesting meeting", "asking question", "providing information", "making complaint").
- Expected response type (e.g., "reply needed", "no response needed", "action needed").
- Urgency assessment.
- Detected deadlines or time constraints.

## Multimodal Model Integration

For media types that benefit from vision or audio capabilities (images, PDFs rendered as images, charts, diagrams):

- The tool layer transparently invokes multimodal models when the primary model lacks vision/audio capabilities.
- The model routing layer (defined in the execution spec) handles dispatching to appropriate models.
- Results are returned as text descriptions that the primary model can reason over.
- When the primary model IS multimodal, raw images/audio can be passed directly as tool results.

## Capability Detection

Not all email drivers or integrations support all operations. The tool layer performs capability checking:

- Before invoking an interactive action, the system checks whether the required integration (Google, Microsoft, etc.) is configured and authenticated.
- Unsupported operations return a clear error with guidance on what configuration is needed.
- The agent can call `capabilities.check` to proactively determine what's available before attempting actions.

### `capabilities.check`

**Parameters:**
- `category` (enum: `email_actions` | `attachments` | `interactive` | `automation`)

**Returns:**
- List of available tools in the category with their current status (available, requires_auth, unavailable).
- For unavailable tools, a reason and setup instructions.

## Security and Policy

- Attachment content extraction happens server-side; raw files are never sent to the model unless necessary for multimodal processing.
- Interactive resource access uses scoped OAuth tokens—the agent cannot access resources the user hasn't granted access to.
- Email actions (send, forward, delete) are subject to automation mode and rules engine policies.
- Permanent deletion requires explicit elevated approval regardless of automation mode.
- Extracted data and summaries from forced automation tools are stored as conversation events and are auditable.
- Large attachments (configurable threshold) require explicit fetch rather than automatic extraction to manage costs.