# Domain 11 — Agentic Spreadsheet Query

**Status:** In progress (started 2026-06-25) · **Priority:** P1 · **Parallel-safe with:** 01–05, 07, 08

Successor to **Domain 06** (which is complete). Domain 06 made the agent able to *read* an
`.xlsx` by flattening it to Markdown (`doc_render.render_xlsx`) — but that **dumps up to
100 rows × 30 cols per sheet** into context, the worst case for tokens. A spreadsheet is a
database with an ad-hoc schema, multiple tables, and no query language. This domain lets the
agent **peek, not dump**: discover a workbook's shape, read table schemas, pull bounded cell
windows, and run relational queries that answer questions server-side (a few rows or one
number), never flattening the grid.

Companion design: `docs/agentic-spreadsheets.md`. Stories: `tasks/user-stories/agentic-spreadsheets.md`.

---

## Aggregated findings

| Severity | Finding | Evidence | Status |
|----------|---------|----------|--------|
| significant | The only spreadsheet path dumps a fixed 100×30 grid as Markdown into model context. | `doc_render.py:65` `render_xlsx`; `attachment_tools.py:196` | ⏳ being superseded by the manifest-by-default representation (T11.6) |
| significant | No way for the agent to *query* a sheet — filter/aggregate must be done by reading the whole grid into context and computing by hand. | (no query tool exists) | ⏳ T11.2 |
| significant | No structural understanding: multi-sheet workbooks and multiple tables within a sheet are opaque; the agent reads everything to find the one relevant block. | `render_xlsx` iterates every sheet | ⏳ T11.1, T11.4 |
| info | Formula/macro safety is implicit (`render_xlsx` already loads `data_only=True`); the new path must preserve it and add resource bounds. | `doc_render.py:68` | ⏳ T11.5 |

---

## Current state & maturity

**Maturity: greenfield, on solid foundations.** `openpyxl` is already a dependency (Domain 06),
the per-conversation VFS (`vfs.py`, `resolve_bytes`) already exposes attachment bytes, and the
skill-gated tool pattern (`file_tools.py`, `search_tools.py`, `builtin_skills.py`) is the exact
mould this domain pours into. The work is a new isolated module plus one bootstrap wire and one
representation flip — no edits to the agent runtime or rules engine.

---

## Key files

- `src/automailic/spreadsheet_tools.py` — **new.** `SpreadsheetService` (parse/detect/query) + the
  five `sheet.*` tool definitions + `register_builtin_spreadsheet_tools`.
- `src/automailic/builtin_skills.py` — new `Spreadsheet` bundle gating `sheet.*`.
- `src/automailic/bootstrap.py` — construct the service, register the tools.
- `src/automailic/vfs.py` — read attachment bytes via `resolve_bytes` (no change expected).
- `src/automailic/attachment_tools.py` / `doc_render.py` — the dump path being demoted (T11.6).
- `tests/test_spreadsheet_tools.py` — **new.** CSV-backed core + a generated `.xlsx` fixture.

---

## Tasks

### T11.1 — Parse + structural model + `sheet.open`/`sheet.profile`
**Spec:** `SpreadsheetService` parses xlsx (openpyxl `read_only`, `data_only`) and csv/tsv into a
cached `WorkbookHandle → SheetSummary → TableRegion → ColumnSchema`. Table-region detection
(connected-component flood-fill over occupied cells), header detection, per-column type inference,
rendered values. `sheet.open` returns the manifest (no cell data); `sheet.profile` returns a
sheet's table schemas + samples.
**Success criteria:** A multi-table sheet reports each table as its own region with headers/types;
the manifest carries no cell data.
**Test plan:** detection + typing over CSV and a generated xlsx.
**Size:** L.

### T11.2 — `sheet.query` (relational)
**Spec:** `select`/`where` (`eq/ne/lt/lte/gt/gte/contains/in/empty`, AND-combined)/`order_by`/
`limit` + aggregation (`count/sum/avg/min/max`, optional `group_by`), type-aware off
`ColumnSchema.dtype`, obeying the per-call cell cap.
**Success criteria:** "sum Amount where Status=Overdue" returns one number without returning rows;
filtered/sorted/limited row sets are bounded.
**Test plan:** filter, sort, limit, sum, group_by over a fixture table.
**Size:** L.

### T11.3 — `sheet.peek` + `sheet.find`
**Spec:** `sheet.peek` returns a sparse rendered window (A1 range or `rows=head/tail/slice` + col
subset) with `{truncated, cursor}`. `sheet.find` greps the workbook (value/regex) → matching cell
coordinates + sheet + containing row.
**Success criteria:** peek never exceeds the cell cap (cursor pages the rest); find locates a value
across sheets without materialising irrelevant ones into the result.
**Test plan:** window capping/cursor; cross-sheet find.
**Size:** M.

### T11.4 — Skill bundle + bootstrap wiring
**Spec:** New `Spreadsheet` `BuiltinSkillBundle` activating `sheet.*`; construct the service in
`bootstrap.py` and register the tools (`persist=False`), mirroring file/attachment tools.
**Success criteria:** tools are hidden until the skill activates; activate → all five appear.
**Size:** S.

### T11.5 — Safety & resource bounds
**Spec:** Preserve `data_only` (no formula/macro evaluation, never surface formula text); no
outbound network calls for cell contents; parse-time total-cell ceiling + per-call cell caps;
malformed/oversized workbooks fail closed with `ToolValidationError` (422), never crash. Cell text
is treated as untrusted model data (`[[email-display-sandbox-hardening]]`).
**Success criteria:** a workbook with `=WEBSERVICE`/`=HYPERLINK`/macro yields inert cached values
and no network call; a corrupt file returns a clean validation error.
**Test plan:** formula-payload fixture asserts no formula text + no network; corrupt-bytes fixture
asserts clean error.
**Size:** M.

### T11.6 — Demote the dump from the default representation
**Spec:** A spreadsheet attachment's default model preview becomes the `sheet.open` manifest + a
pointer to `sheet.profile`/`sheet.query`; `doc_render.render_xlsx` remains an explicit fallback
only.
**Success criteria:** an inbound `.xlsx` no longer flattens 100×30 cells into context by default.
**Key files:** `attachment_tools.py` (the `is_xlsx` branch), `doc_render.py`.
**Size:** M. *(Sequenced last — depends on T11.1.)*

---

## Cross-domain coordination

- **Domain 06 (Attachments):** complete and owns `attachment_tools.py`/`doc_render.py`. T11.6 edits
  the `is_xlsx` branch there — coordinate so the dump path stays available as a fallback, not deleted.
- **Domain 04 (Rules):** the "has spreadsheet attachment" signal that auto-activates the skill is a
  classifier/rule concern ([[rules-engine-classifier-design]]); expose the skill, let rules opt in.
- **Domain 07 (Frontend):** no UI surface in v1 — this is an agent-facing capability only.

---

## Swarm fan-out plan

Run as **one chat, three agents** (all within `spreadsheet_tools.py` — worktree isolation, integrate
in order):
- **Agent A (parse + structure):** T11.1, T11.5 — the parsing/detection core + safety bounds.
- **Agent B (query surface):** T11.2, T11.3 — `query`/`peek`/`find` over Agent A's model.
- **Agent C (wiring):** T11.4, T11.6 — skill bundle, bootstrap, representation flip (separate files).

**Verification:** `PYTHONPATH=src python -m pytest tests/test_spreadsheet_tools.py`.

---

## Checklist

- [x] T11.1 Parse + structural model + `sheet.open`/`sheet.profile` — `spreadsheet_tools.py`:
  `parse_workbook` (openpyxl `read_only`+`data_only` / csv), `detect_regions` (8-neighbour
  flood-fill → `TableRegion`s), header detection + per-column type inference, rendered values;
  `sheet.open` manifest (no cell data) + `sheet.profile` schemas (`test_spreadsheet_tools.py`).
- [x] T11.2 `sheet.query` (relational) — select / where (`eq/ne/lt/lte/gt/gte/contains/in/empty`) /
  order_by / limit + aggregation (`count/sum/avg/min/max`) + `group_by`, type-aware, cell-capped;
  "sum overdue" returns one number, no rows.
- [x] T11.3 `sheet.peek` + `sheet.find` — sparse capped window (A1 range or `rows=head/tail/5-40`)
  with continuation cursor; cross-sheet grep returning cell coords + region.
- [x] T11.4 Skill bundle + bootstrap wiring — `Spreadsheet` `BuiltinSkillBundle` activating
  `sheet.*`; `SpreadsheetService` built in `bootstrap.py` and tools registered (`persist=False`).
- [x] T11.5 Safety & resource bounds — `data_only` (no formula/macro eval; `=WEBSERVICE`/
  `=HYPERLINK` payloads inert and never surfaced), no network calls, `MAX_CELLS_PER_SHEET`
  ceiling + per-call caps, corrupt workbook → `SpreadsheetParseError` (422). Tests assert the
  formula payload is unreadable and the benign cached value is.
- [x] T11.6 Demote the dump from the default representation — `attachment_tools.py`: the
  `is_xlsx` branch in `attachment.view`/`get_content` now returns a shape-only MANIFEST
  (`_spreadsheet_manifest_text`, reusing `spreadsheet_tools.parse_workbook` via a lazy import to
  break the vfs↔attachment_tools cycle) that lists sheet shapes + each table's columns/types and
  points at the sheet.* tools — no data rows. `render_xlsx` kept as an explicit `full=true`
  fallback (`test_attachment_tools.py`).

**Domain 11 status:** ✅ complete (T11.1–T11.6). Green: `test_spreadsheet_tools.py` (16) +
`test_attachment_tools.py`; full suite 1029 passed, 1 pre-existing unrelated failure
(`test_create_and_delete_folder_tools`), 3 skipped. No new dependencies (openpyxl already
present from Domain 06).
