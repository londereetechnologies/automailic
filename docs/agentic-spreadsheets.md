# Agentic Spreadsheet Query

> **Status: implemented (2026-06-25).** Roadmap Domain 11. The five `sheet.*` tools
> (`src/automailic/spreadsheet_tools.py`), the `Spreadsheet` skill, the bootstrap wiring, and the
> default-representation flip (spreadsheet attachments now preview as a manifest, not the old
> `doc_render.render_xlsx` 100×30 dump) are all **built and green** (`tests/test_spreadsheet_tools.py`).
> The decisions in §2 are the implemented defaults; `.xls`/`.ods` and full `number_format`
> currency rendering remain the deferred items in §8.

## 1. Overview

A spreadsheet is a database with an ad-hoc schema, multiple tables, and no query language.
Dropping it into an agent's context as a flattened grid is the worst case for tokens:
high-volume, low-density, structurally ambiguous. This design gives the agent a small set of
tools that let it **peek, not dump** — discover the shape of a workbook, read the schema of
its tables, pull bounded windows of cells, and run relational queries that answer questions
server-side (returning a few rows or a single number) instead of reading the grid to compute
them itself.

The guiding rule is **progressive disclosure**: the default representation of a spreadsheet
attachment is a *manifest* (shape only, essentially no cell data). The agent drills in with
explicit, individually token-bounded calls. Nothing materialises the grid unless the agent
asks for a bounded window.

We render **values, not formulas** — `openpyxl` is loaded `data_only=True` so we read Excel's
cached computed values, and we apply each cell's `number_format` so the agent sees what a human
sees (`$1,240.00`, `12%`, `2026-06-19`). This is not an Excel editor: no formula authoring, no
styling round-trip, no writes.

### Driving user story

> "A customer emailed a quote request as an `.xlsx` with three sheets — a cover sheet, a
> 4,000-row line-item table, and a small summary block. I want the agent to tell me the total
> quantity of SKU `A-1183` and the grand total, draft a reply, and never read 4,000 rows into
> its context to do it."

This decomposes into: `sheet.open` (learn there are three sheets and where the table is) →
`sheet.profile` (learn the line-item table's columns and types) → `sheet.query` (sum
`Qty` where `SKU = A-1183`; read the summary block's grand-total cell). Three small calls; no
grid dump.

## 2. Design decisions (proposed)

| # | Decision | Choice |
|---|----------|--------|
| D1 | Default representation | **Manifest, not grid.** A spreadsheet attachment's default model preview becomes the `sheet.open` manifest + a pointer to the query tools. The `render_xlsx` Markdown dump is retired from the default attachment path. This single change stops the flood. |
| D2 | Disclosure model | **Progressive, agent-driven.** Five tools, each individually token-bounded; the agent composes them. No tool can return the whole grid. |
| D3 | Cell values | **Rendered, not formulas.** `data_only=True` + `number_format` applied. Formulas are never surfaced. |
| D4 | Load strategy | **`read_only` + heuristics by default; styled load under a size threshold.** `read_only=True` streams large files cheaply but loses styles/merged cells (weaker header detection). For files under a byte/cell threshold we do a normal load to use bold/fill/border/merge cues. |
| D5 | Table as relation | **`sheet.query` supports `select`/`where`/`order_by`/`limit` *and* aggregation (`count`/`sum`/`avg`/`min`/`max` + `group_by`).** Aggregation is the whole point — answering without reading rows — so it ships in the query tool, not a later phase. |
| D6 | Tool shape | **Five tools under a `sheet.*` namespace**, gated behind a new `Spreadsheet` built-in skill, auto-activated when a message carries a spreadsheet attachment. |
| D7 | Addressing | **A1 everywhere.** Every response carries column letters + row numbers + sheet-qualified ranges so the agent can navigate and re-query precisely. |
| D8 | Formats | **xlsx/xlsm (openpyxl) + csv/tsv (builtin `csv`, one implicit table) in scope.** `.xls`/`.ods` deferred. |

## 3. Tool surface

All five tools take a `file_ref` (a VFS path, e.g. `/mail/<agent_message_id>/quote.xlsx`) and
return rendered values with A1 coordinates. Every response is token-bounded and carries
`{truncated: bool, cursor: str | null}` for continuation.

| Tool | Purpose | Returns |
|------|---------|---------|
| `sheet.open` | Entry point — workbook manifest. | Sheet names; per sheet: used range (`A1:H214`), non-empty cell count, number of detected tables, a one-line title hint. **No cell data.** |
| `sheet.profile` | "Show me the columns" for a sheet. Bounded by *columns*, not rows. | Per detected table: range, header labels, column types, row count, 1–3 sample values per column. Understands a 10k-row sheet in one screen. |
| `sheet.peek` | Read the literal cells of a *bounded window*. | Sparse rendered grid for an A1 range or `rows=head/tail/slice` + optional column subset. Empty cells omitted; hard cell cap + cursor. The escape hatch. |
| `sheet.query` | Treat a table as a relation. | `select` columns, `where` predicates, `order_by`, `limit`, plus aggregation (`count`/`sum`/`avg`/`min`/`max`, optional `group_by`). Returns a small result set or a single number. |
| `sheet.find` | grep for the workbook. | Cells matching a value/regex (+ scope) with coordinates and their containing row. Locates the region in messy or multi-table sheets, then peek/query there. |

Typical flow: `open` → `profile` → `query` (answers most questions in one call) → `peek` only
when raw cells are needed; `find` when the sheet has no clean table structure.

### Token budgeting (applies to every tool)

- **Per-call cell cap** (proposed default ~200 cells) and **per-cell char cap** (truncate long
  text with `…`).
- **Empty cells omitted.** Output is sparse; a row is `{ "A": "...", "C": "..." }`, not padded.
- **Column cap** with an `N more columns` note rather than silent truncation.
- **`cursor`** lets the agent page a large window deliberately — paging is always an explicit
  choice, never an accident.

## 4. Architecture

### 4.1 Data flow

```
Agent has a spreadsheet attachment in its context (default = sheet.open manifest)
                         │
        sheet.open / profile / peek / query / find  (loaded via the Spreadsheet skill)
                         ▼
                 SpreadsheetService
                         │
       resolve_bytes(file_ref) via VFS ──► WorkbookHandle (parsed once, cached
                         │                   per conversation by (file_ref, version))
                         ▼
       openpyxl (data_only, read_only*) / csv  ──► SheetSummary[]
                         │                              └─ TableRegion[] ─ ColumnSchema[]
                         ▼
       Tool result = manifest | schema | sparse window | query result | matches
                         │
              (* normal load under the D4 size threshold for style-based header cues)
```

### 4.2 Backend contracts

**New module `src/automailic/spreadsheet_tools.py`**, mirroring `search_tools.py`: pydantic
`ToolInput` schemas → `ToolDefinition`s registered into the `ToolRegistry`, tagged
`SKILL_GATED_TAG` so the `Spreadsheet` skill bundle's `activates` glob can gate them.

**Parsed handle (the cached relation model):**

```python
# spreadsheet_tools.py
@dataclass(slots=True)
class ColumnSchema:
    header: str | None          # detected header label, if any
    column: str                 # A1 column letter ("C")
    dtype: str                  # int|float|currency|percent|date|datetime|bool|text|empty
    null_count: int
    samples: list[str]          # 1-3 rendered sample values

@dataclass(slots=True)
class TableRegion:
    region_id: str              # stable within a sheet ("t0", "t1", ...)
    a1_range: str               # "A3:H4012"
    header_rows: list[int]
    columns: list[ColumnSchema]
    row_count: int              # data rows (excludes header)

@dataclass(slots=True)
class SheetSummary:
    name: str
    used_range: str             # "A1:H4012"
    non_empty_cells: int
    tables: list[TableRegion]
    title_hint: str | None      # first non-empty cell / detected caption

@dataclass(slots=True)
class WorkbookHandle:
    file_ref: str
    version: str | None         # VFS version/etag — cache key
    sheets: list[SheetSummary]
```

**`SpreadsheetService`** owns parse + cache + query. It pulls bytes through the existing VFS
`resolve_bytes(file_ref)` (`vfs.py`), so the `/mail` read-only mount and lazy driver fetch are
reused — no new attachment plumbing. The handle is cached on the conversation keyed by
`(file_ref, version)`; `sheet.open` parses only the cheap manifest (openpyxl `read_only`
exposes dimensions without materialising cells), while `profile`/`query`/`peek` materialise a
region on demand via `iter_rows`.

**Query semantics (`sheet.query`):** the chosen `TableRegion`'s header row supplies field
names; predicates and aggregations are type-aware off `ColumnSchema.dtype`. `where` is a small
predicate list (`{column, op, value}` with `eq/ne/lt/lte/gt/gte/contains/in/empty`), combined
with `AND` (an `OR` group is a future nicety). The result set obeys the same per-call cell cap.

### 4.3 The default-representation change (D1)

Today spreadsheet attachments reach the model through `attachment_tools.py`, which calls
`doc_render.render_xlsx` and inlines the Markdown dump. We change the default so a spreadsheet
attachment's preview is the `sheet.open` manifest plus a one-line instruction ("use
`sheet.profile`/`sheet.query` to read this workbook"). `render_xlsx` stays available as an
explicit fallback but is no longer the default context payload. This is the change that stops
the flood regardless of how far the rest of the tooling lands.

## 5. Structural intelligence

What makes this more than a CSV reader:

- **Table-region detection.** Build occupancy from the used range; flood-fill connected
  non-empty blocks separated by fully-empty row+column gaps. Handles the common "several small
  tables stacked in one sheet" case, each addressable independently as a `TableRegion`.
- **Header detection.** Choose the top row(s) that are mostly distinct strings while the rows
  below show consistent per-column types. Under the D4 styled-load threshold, bold/fill/border
  and merged-cell cues strengthen the choice.
- **Type inference.** Sample the first *K* non-empty values per column → dominant `dtype` +
  `null_count`, so query predicates and aggregations behave correctly (numeric `sum`, date
  ordering, etc.).
- **Rendered values.** Apply `cell.number_format` to the cached value so currency, percent,
  and dates read as a human sees them, not as raw floats/serials.

## 6. Security & guardrails

- **Same threat surface as any attachment.** Bytes come through the VFS read-only `/mail`
  mount; nothing is written back. Spreadsheets carry no script-execution risk in our pipeline
  (we never open them in a browser), but cell *text* is untrusted model input — see
  `[[email-display-sandbox-hardening]]` for the prompt-injection stance; the same "treat cell
  contents as untrusted" rule applies, and the token caps also bound a hostile
  many-thousand-row file.
- **Resource bounds.** `read_only` streaming + per-call cell caps + a parse-time total-cell
  ceiling prevent a maliciously huge workbook from exhausting memory or context.
- **No formula evaluation.** `data_only=True` reads cached values only; we never compute
  formulas, so a formula payload is inert.

## 7. Phasing

- **Phase 0 (contract):** handle/region/column dataclasses + tool I/O schemas; CSV-backed core
  so tests need no binary fixtures, plus one small `.xlsx` fixture. Tests for region detection
  + type inference.
- **Phase 1:** `sheet.open` + `sheet.peek` over xlsx/csv via VFS; flip the default model
  representation to the manifest (D1). *The flood stops here.*
- **Phase 2:** `sheet.profile` (detection/typing) + `sheet.query` (filter/sort/limit +
  aggregation/group).
- **Phase 3:** `sheet.find`, full `number_format` rendering, robust multi-table handling, and
  `.xls`/`.ods` support.

## 8. Future (explicitly deferred)

- `.xls` (xlrd) and `.ods` (odfpy) ingestion.
- `OR` predicate groups and joins across tables/sheets.
- Writing/editing cells (out of scope — this is read/query only; document *generation* remains
  an integrated tool per the scope boundary).
- Charts/pivot tables (read their cached source ranges only, if at all).

## 9. Related

- `[[virtual-file-system]]` — `resolve_bytes`/`file_ref` plumbing the service rides on.
- `docs/agentic-search.md` — the tool-contract precedent this mirrors (skill-gated, ephemeral,
  stable I/O schema).
- `[[rules-engine-classifier-design]]` — where a "has spreadsheet attachment" signal would
  auto-activate the `Spreadsheet` skill.
- `[[scope-boundary-domain-tools]]` — why this is read/query only, not an editor.
- `doc_render.py:65` `render_xlsx` — the dump path being demoted from the default.
