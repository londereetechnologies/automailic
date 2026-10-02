# Domain 06 — Attachment & Media Processing

**Status:** Draft · **Priority:** P1 · **Parallel-safe with:** 01–05, 08

The agent can read plaintext, CSV/JSON/XML, and images, but **business document formats are
stubbed**: PDF text, XLSX, DOCX, and OCR all return note-strings instead of content. For an agent
acting on real business mail (contracts, invoices, statements), this is a hard capability gap.
This domain is highly isolated — it owns `attachment_tools.py` and the rendering pipeline.

---

## Aggregated findings

| Severity | Finding | Evidence |
|----------|---------|----------|
| significant | PDF text extraction is a stub returning `content: None` + "not yet implemented in v1". | `attachment_tools.py:332-347,305,342` |
| significant | XLSX + DOCX rendering absent — three `TODO(attachments)` markers; falls through to "unsupported format". | `attachment_tools.py:155,196,327` |
| significant | Image OCR returns "requires OCR (not yet available in v1)". | `attachment_tools.py:275-282,156,281` |
| significant | `except Exception: pass` around Pillow PDF open hides failures and silently routes to the text-stub path. | `attachment_tools.py:315` |
| significant | Remote inline-image fetch (`fetch_remote_images` effect) is not wired into the ingest pipeline. | `rules.py:180`, `email_rendering.py` |
| info | No `message.render_to_image` tool (documented in `media-tooling.md`); current equivalent is `message.inspect_body` inline-image interleaving. | `docs/media-tooling.md` |

---

## Current state & maturity

**Maturity: Partial.** The attachment tool framework, image viewing (Pillow), and text/CSV/JSON/XML
rendering are PRESENT and working. PDF/Office/OCR are explicit v1 stubs that degrade gracefully but
produce no usable content. The fix is well-bounded: integrate mature libraries behind the existing
tool interfaces.

---

## Key files

- `src/automailic/attachment_tools.py` — attachment view/get tools + renderers
- `src/automailic/email_rendering.py` — inline image resolution, body part assembly
- `src/automailic/artifacts.py` — artifact/attachment storage (if used for caching)
- `pyproject.toml` — new dependencies (pypdf/pdfminer, openpyxl, python-docx, an OCR lib)

---

## Tasks

### T06.1 — PDF text extraction
**Spec:** Replace the stub with real text extraction (pypdf or pdfminer.six). Return extracted text
for the text mode; keep the existing image mode (Ghostscript) for visual rendering. Handle
encrypted/empty/scanned PDFs gracefully (scanned → hand to OCR in T06.4).
**Motivation:** Contracts/invoices are overwhelmingly PDF; the agent can't read them today.
**Key files:** `attachment_tools.py:295-347`, `pyproject.toml`.
**Success criteria:** A text PDF returns extracted text (not a note); a scanned PDF is detected and
routed to OCR or flagged; no silent failure.
**Test plan:** `tests/test_attachment_tools.py` with sample PDFs (text + scanned).
**Size:** M.

### T06.2 — XLSX rendering
**Spec:** Render `.xlsx` via openpyxl into a model-friendly representation (per-sheet tables /
Markdown / CSV-ish), with row/cell caps for large sheets and an index for long workbooks.
**Motivation:** Invoices/financial data arrive as spreadsheets.
**Key files:** `attachment_tools.py:155,196,327`, `pyproject.toml`.
**Success criteria:** An `.xlsx` attachment returns readable tabular content with sane truncation; oversized sheets are summarized, not dumped.
**Test plan:** `tests/test_attachment_tools.py` with sample workbooks.
**Size:** M.

### T06.3 — DOCX rendering
**Spec:** Render `.docx` via python-docx into Markdown/plaintext (headings, lists, tables, basic
formatting).
**Motivation:** Word docs are a common business attachment.
**Key files:** `attachment_tools.py`, `pyproject.toml`.
**Success criteria:** A `.docx` returns structured text preserving headings/lists/tables.
**Test plan:** `tests/test_attachment_tools.py` with sample docs.
**Size:** M.

### T06.4 — Image/scanned-PDF OCR
**Spec:** Add OCR (Tesseract via pytesseract, or a hosted OCR) for image attachments and scanned
PDFs; build a queryable index for long attachments (the `TODO(ocr)` note). Make OCR optional/
configurable (it adds a heavy dependency).
**Motivation:** Many invoices/receipts are scanned images; agent currently gets dimensions only.
**Key files:** `attachment_tools.py:275-282`, `pyproject.toml`, config flag.
**Success criteria:** An image/scanned PDF returns extracted text when OCR is enabled; clean
"OCR disabled" message when not; long docs are chunk-indexed.
**Test plan:** `tests/test_attachment_tools.py` with sample scans (skip if OCR dep absent).
**Size:** L.

### T06.5 — Fix swallowed PDF-open exception
**Spec:** Replace `except Exception: pass` at `attachment_tools.py:315` with logging + an explicit
fallback decision, so Pillow/Ghostscript failures are visible rather than silently routed to the
text stub.
**Motivation:** Hidden failures make PDF problems undebuggable.
**Key files:** `attachment_tools.py:315`, `logging_config.py`.
**Success criteria:** A failed PDF image-open is logged with context and produces a clear result, not a silent stub.
**Test plan:** `tests/test_attachment_tools.py` — force a Pillow error, assert log + clear outcome.
**Size:** S.

### T06.6 — Wire remote inline-image fetch
**Spec:** Implement the `fetch_remote_images`/`remote_image_max_bytes` path in the rendering
pipeline (off by default to avoid tracking-pixel leakage), with size caps and the existing SSRF
guard reused from unsubscribe.
**Motivation:** The rule effect exists but isn't wired; needed for faithful rendering when opted in.
**Key files:** `email_rendering.py`, `rules.py:180`, reuse SSRF guard from `email_tools.py`.
**Success criteria:** With the effect on, remote images are fetched within the byte cap and never
to private hosts; with it off (default), they are not fetched.
**Test plan:** `tests/test_email_rendering.py` — opt-in/opt-out + SSRF rejection.
**Size:** M.

---

## Cross-domain coordination

- **Domain 04 (Rules):** `signature_policy` (T04.5) and remote-image effects also live near
  `unique_content.py`/`email_rendering.py`; agree which domain edits the rendering pipeline. Recommend
  **Domain 06 owns `email_rendering.py`**, Domain 04 owns `unique_content.py`.
- **Domain 05 (Mail features):** calendar ICS invite rendering (T05.B2) wants a renderer here;
  expose a rendering hook rather than letting 05 edit `email_rendering.py` directly.
- **Domain 07 (Frontend):** attachment list/download/inline-image UI consumes these renderers; freeze
  the attachment-content response shape.
- **Domain 08 (Docs):** `media-tooling.md` describes `render_to_image` and OCR — reconcile after this lands.

---

## Swarm fan-out plan

Run as **one chat, three agents** (all within `attachment_tools.py` — coordinate by renderer):
- **Agent A (documents):** T06.1, T06.2, T06.3 — PDF/XLSX/DOCX text renderers.
- **Agent B (OCR + robustness):** T06.4, T06.5 — OCR path + exception fix.
- **Agent C (rendering pipeline):** T06.6 — `email_rendering.py` remote images (separate file, runs free).

A and B both edit `attachment_tools.py` — **worktree isolation**, integrate A then B. C is independent.

**Verification:** `PYTHONPATH=src python -m pytest tests/test_attachment_tools.py tests/test_email_rendering.py`.

---

## Checklist

- [x] T06.1 PDF text extraction — `doc_render.extract_pdf_text` (pypdf, defensive); `_view_pdf` text mode returns real text, detects encrypted/empty/scanned and routes scanned → OCR or a clear flag (`test_doc_render.py`, `test_attachment_tools.py`)
- [x] T06.2 XLSX rendering — `doc_render.render_xlsx` (openpyxl) → per-sheet Markdown tables + workbook index, row/col caps; wired into `attachment.view` + `get_content`
- [x] T06.3 DOCX rendering — `doc_render.render_docx` (python-docx) → Markdown preserving headings/lists/tables in document order
- [x] T06.4 OCR (image + scanned PDF) — `doc_render.ocr_image` (pytesseract, opt-in via `ocr` extra + `AUTOMAILIC_OCR_ENABLED`/constructor flag); image text-mode + scanned PDFs OCR when enabled, clean "OCR disabled" message otherwise; degrades to None (never raises) when Tesseract absent
- [x] T06.5 Fix swallowed PDF exception — `except Exception: pass` around Pillow/Ghostscript replaced with logging + explicit text fallback; malformed PDFs return a clear unreadable result (`test_attachment_tools.py::test_attachment_view_pdf_garbage_is_unreadable_not_crash`)
- [x] T06.6 Wire remote inline-image fetch — already gated by `fetch_remote_images` effect in `conversation_manager._fetch_remote_image`; **added the missing SSRF guard** (new shared `net_guard.py`: `is_safe_remote_url` resolves the host and rejects private/loopback/link-local; `email_tools` unsubscribe guard now reuses it) + disabled redirect-following so a 302 can't escape the check (`test_net_guard.py`, `test_remote_image_fetch.py`)

**Domain 06 status:** ✅ complete. New deps: `pypdf`, `openpyxl`, `python-docx` (core); `pytesseract` (optional `ocr` extra, needs the Tesseract binary). Full suite green (997 passed).
