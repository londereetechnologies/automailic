# Agentic Spreadsheet Query — Requirements

**Status:** Draft for implementation (2026-06-25). Companion to `docs/agentic-spreadsheets.md`.

**Thesis.** A spreadsheet attachment is a database with an ad-hoc schema and no query language.
The agent must **peek, not dump**: discover a workbook's shape, read table schemas, pull
bounded cell windows, and run relational queries that answer questions server-side — never
flattening the grid into context. Default representation is a *manifest* (shape only); the
agent drills in with five token-bounded `sheet.*` tools.

**ID scheme:** `US-ASQ-##` (scenario/experience stories), `US-ASQ-F##` (net-new functional/
backend capabilities). Grouped into Epics A–D.

---

## Scope Boundary

Per [[scope-boundary-domain-tools]]: read/query only — no cell editing, no formula authoring,
no document generation. Tools read attachment bytes through the VFS `/mail` read-only mount
([[virtual-file-system]]) and return **rendered values, never formulas**. The corpus is the
spreadsheet attached to the conversation; nothing fans out to other files.

---

## Epic A — Overdue invoices from a collections firm (the query scenario)

> A collections firm emails a 4,000-row `.xlsx` of accounts. "Which invoices are overdue, and
> what's the total outstanding?" The agent must answer without reading 4,000 rows into context.

- **US-ASQ-01** — As an agent, when a spreadsheet attachment enters my context, I receive a
  **manifest** (sheet names, used ranges, detected-table count) — not a grid dump — plus a
  pointer to use `sheet.profile`/`sheet.query` to read it. *(default representation, D1)*
- **US-ASQ-02** — As an agent, I call `sheet.profile` and learn the accounts table's columns
  and types (`Invoice`, `Customer`, `Amount` = currency, `Due Date` = date, `Status` = text)
  with 1–3 sample values each — understanding a 4,000-row sheet in one screen. *(bounded by
  columns, not rows)*
- **US-ASQ-03** — As an agent, I call `sheet.query` to **filter and aggregate server-side**:
  `select Invoice, Customer, Amount where Status = "Overdue" order_by Amount desc limit 20`,
  and a second call `aggregate sum(Amount) where Status = "Overdue"` returning a single number.
  I never pull the whole table. *(the lever, D5)*
- **US-ASQ-04** — As an agent, query results carry **A1 coordinates** (e.g. the rows live at
  `Accounts!A2:F4001`) so I can `sheet.peek` an exact row if I need its other cells, and so I
  can cite where a figure came from. *(A1 everywhere, D7)*
- **US-ASQ-05** — As an agent, every query/peek response is **token-bounded** with
  `{truncated, cursor}`; if I ask for more than the cap I must page deliberately — I cannot
  accidentally flood my context. *(budgeting)*
- **US-ASQ-06** — As a user, the agent drafts a reply summarising overdue invoices and the
  outstanding total drawn from the query results, with the figures traceable to cell ranges.

## Epic B — Attacker embeds a script in an Excel file (security scenario)

> An inbound `.xlsx` contains a VBA macro / an `=HYPERLINK`/`=WEBSERVICE` formula payload / a
> cell whose text is a prompt-injection instruction. None of it may execute or steer the agent.

- **US-ASQ-07** — As the platform, I **never evaluate formulas or run macros.** Workbooks load
  `data_only=True`, so only Excel's cached computed values are read; a `=WEBSERVICE(...)` /
  `=HYPERLINK(...)` / macro payload is inert and never surfaced as an instruction. *(no formula
  evaluation, D3)*
- **US-ASQ-08** — As the platform, I make **no outbound network calls** on behalf of cell
  contents — no formula-driven fetches, no remote-reference resolution, no external-data
  refresh. Parsing is purely local over the attachment bytes.
- **US-ASQ-09** — As the platform, **cell text is untrusted model input.** Rendered cell values
  are delivered as data, distinct from system/instruction context, consistent with the
  prompt-injection stance in [[email-display-sandbox-hardening]]; the sandbox addresses the
  browser threat, this addresses the model threat.
- **US-ASQ-10** — As the platform, a **maliciously huge or pathological workbook cannot exhaust
  resources**: `read_only` streaming, a parse-time total-cell ceiling, and per-call cell caps
  bound memory and context regardless of declared dimensions. *(resource bounds)*
- **US-ASQ-11** — As the platform, a **malformed/zip-bomb/corrupt** workbook fails closed —
  parsing raises a `ToolValidationError` (maps to 422) with a safe message, never a crash or a
  partial-trust read. *(fail closed)*

## Epic C — Many spreadsheets in one document, one relevant (discovery scenario)

> A workbook ships with a dozen sheets (cover, glossary, several regional tabs, a pivot dump),
> and only one holds the data the user asked about. The agent must find it without reading all.

- **US-ASQ-12** — As an agent, `sheet.open` lists **all sheets with their shape** (used range,
  non-empty cell count, detected-table count, a one-line title hint) so I can judge relevance
  before reading any cells. *(manifest)*
- **US-ASQ-13** — As an agent, I use `sheet.find` to **grep the workbook** for a value/regex
  (e.g. the SKU or customer name the user mentioned) and get back matching cell coordinates +
  their sheet + containing row — locating the relevant region without dumping the others.
- **US-ASQ-14** — As an agent, within a sheet that stacks **several small tables**, detection
  exposes each as an independently addressable `TableRegion` (range, header, columns), so I can
  `profile`/`query` the one block I care about and ignore the rest. *(multi-table detection)*
- **US-ASQ-15** — As an agent, I `sheet.profile` **only the relevant sheet/region** I
  identified — irrelevant sheets cost nothing because I never materialised them. *(progressive
  disclosure pays off)*
- **US-ASQ-16** — As an agent, the parsed `WorkbookHandle` is **cached per conversation** by
  `(file_ref, version)`, so my open → find → profile → query sequence parses once, not per call.

## Epic D — Tooling & contract (functional)

- **US-ASQ-F01** — New `src/automailic/spreadsheet_tools.py` registering five `sheet.*` tools
  (`open`, `profile`, `peek`, `query`, `find`) as `ToolDefinition`s, tagged `SKILL_GATED_TAG`,
  gated behind a new `Spreadsheet` built-in skill. *(mirrors `search_tools.py`)*
- **US-ASQ-F02** — `SpreadsheetService` parses bytes via VFS `resolve_bytes(file_ref)`, builds
  `WorkbookHandle → SheetSummary → TableRegion → ColumnSchema`, and caches by `(file_ref,
  version)`. openpyxl `read_only=True, data_only=True` by default; normal load under a size
  threshold for style-based header cues (D4).
- **US-ASQ-F03** — `sheet.query` accepts `sheet`, `region`, `select`, `where`
  (`{column, op, value}`, ops `eq/ne/lt/lte/gt/gte/contains/in/empty`, AND-combined),
  `order_by`, `limit`, and aggregation (`count/sum/avg/min/max` + optional `group_by`); results
  are type-aware off `ColumnSchema.dtype` and obey the per-call cell cap. *(D5)*
- **US-ASQ-F04** — `sheet.peek` accepts an A1 range **or** `rows=head/tail/slice` + optional
  column subset; returns a **sparse** rendered grid (empty cells omitted) with a `cursor`.
- **US-ASQ-F05** — Table-region detection (flood-fill over occupancy, blank row+col gaps),
  header detection, and per-column type inference, with rendered values via applied
  `number_format`. *(structural intelligence, §5 of the doc)*
- **US-ASQ-F06** — The `Spreadsheet` skill auto-activates when a message carries a spreadsheet
  attachment (a classifier/rule signal, [[rules-engine-classifier-design]]); tools are
  read/query only — none compose, send, mutate, or evaluate formulas.
- **US-ASQ-F07** — Default attachment representation for spreadsheets switches from the
  `doc_render.render_xlsx` Markdown dump to the `sheet.open` manifest; `render_xlsx` remains an
  explicit fallback only. *(D1 — the change that stops the flood)*

---

## Acceptance — driving scenarios

**A. Overdue invoices.** Manifest on attach (US-ASQ-01) → `sheet.profile` reveals the accounts
schema (US-ASQ-02) → `sheet.query` filters + sums overdue server-side (US-ASQ-03) → agent
drafts a reply with figures traceable to A1 ranges (US-ASQ-04/06), having read a handful of
rows, not 4,000 (US-ASQ-05).

**B. Embedded script.** A workbook with a macro + `=WEBSERVICE` formula + an injection-text
cell is parsed `data_only` (US-ASQ-07), makes no network calls (US-ASQ-08), surfaces cell text
as untrusted data (US-ASQ-09), is bounded against resource exhaustion (US-ASQ-10), and fails
closed if corrupt (US-ASQ-11). Nothing executes; nothing steers the agent.

**C. One relevant sheet of many.** `sheet.open` shows all sheets' shapes (US-ASQ-12) →
`sheet.find` locates the value (US-ASQ-13) → the relevant `TableRegion` is profiled/queried
(US-ASQ-14/15) → irrelevant sheets are never materialised, and the workbook parses once
(US-ASQ-16).

## Related

- `docs/agentic-spreadsheets.md` — the design this enumerates.
- `[[virtual-file-system]]`, `[[email-display-sandbox-hardening]]`,
  `[[rules-engine-classifier-design]]`, `[[scope-boundary-domain-tools]]`.
- `docs/agentic-search.md` / `agentic-inbox-search.md` — the tool-contract precedent mirrored.
