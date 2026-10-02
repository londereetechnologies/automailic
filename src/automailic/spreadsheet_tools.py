"""Agentic spreadsheet query — ``sheet.open`` / ``sheet.profile`` / ``sheet.peek`` /
``sheet.query`` / ``sheet.find``.

Domain 11 / ``docs/agentic-spreadsheets.md``. A spreadsheet is a database with an ad-hoc
schema, multiple tables, and no query language. Dropping its grid into model context is the
worst case for tokens, so these tools let the agent **peek, not dump**:

- ``sheet.open`` — workbook manifest (sheet names, shapes, detected-table counts). No cell data.
- ``sheet.profile`` — a sheet's detected tables: header labels, inferred column types, samples.
- ``sheet.peek`` — a *bounded*, sparse window of rendered cells (A1 range or head/tail/slice).
- ``sheet.query`` — treat a table as a relation: select / where / order_by / limit + aggregation.
- ``sheet.find`` — grep the workbook for a value/regex; returns matching cells + their row.

Values are **rendered, never formulas**: openpyxl is loaded ``data_only=True`` so only Excel's
cached computed values are read (a ``=WEBSERVICE``/macro payload is inert), and we apply a
best-effort ``number_format`` so percentages/dates read as a human sees them. The tools are
read/query only — no editing, no formula evaluation, no network calls for cell contents. Every
response is token-bounded; nothing can return the whole grid.

The service reads attachment bytes through the per-conversation VFS (``vfs.resolve_bytes``), so
the read-only ``/mail`` mount and lazy driver fetch are reused. A parsed workbook is cached per
``(tenant, conversation, file_ref)`` so an open → profile → query sequence parses once.
"""

from __future__ import annotations

import csv
import io
import re
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import PurePosixPath
from typing import Any

from pydantic import Field

from automailic.tool_framework import (
    SKILL_GATED_TAG,
    ToolCategory,
    ToolDefinition,
    ToolExecutionContext,
    ToolRegistry,
    ToolSource,
    ToolValidationError,
)
from automailic.tool_schema import ToolInput
from automailic.vfs import VirtualFileSystem

# --- Resource bounds (safety; see T11.5) -------------------------------------

#: Hard ceiling on cells materialised when parsing one sheet. A hostile workbook
#: declaring millions of rows cannot exhaust memory/context — we stop and flag.
MAX_CELLS_PER_SHEET = 200_000
#: Default cells returned by a single peek/query call. The agent pages with a cursor.
DEFAULT_CELL_BUDGET = 200
MAX_CELL_BUDGET = 1_000
#: Per-cell rendered-text cap (long blobs are truncated with an ellipsis).
MAX_CELL_CHARS = 500
#: Sample values reported per column in a profile.
SAMPLES_PER_COLUMN = 3
#: Default/maximum rows scanned for find / matches returned.
DEFAULT_FIND_LIMIT = 50

_XLSX_EXTS = frozenset({".xlsx", ".xlsm"})
_CSV_EXTS = frozenset({".csv"})
_TSV_EXTS = frozenset({".tsv", ".tab"})
_XLSX_MIMES = frozenset({
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.ms-excel",
})

# Tag so the ``Spreadsheet`` built-in skill's ``activates`` glob can gate these tools.
SPREADSHEET_TOOL_TAG = SKILL_GATED_TAG


class SpreadsheetParseError(ToolValidationError):
    """A workbook could not be parsed (corrupt, unsupported, or oversized)."""


# --- A1 addressing helpers ----------------------------------------------------


def column_letter(index: int) -> str:
    """0-based column index → spreadsheet column letters (0 → 'A', 26 → 'AA')."""
    if index < 0:
        raise ValueError("column index must be non-negative")
    letters = ""
    n = index + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters = chr(ord("A") + rem) + letters
    return letters


def column_index(letters: str) -> int:
    """Column letters → 0-based index ('A' → 0). Inverse of :func:`column_letter`."""
    letters = letters.strip().upper()
    if not letters or not letters.isalpha():
        raise ToolValidationError(f"invalid column reference: {letters!r}")
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - ord("A") + 1)
    return n - 1


def cell_ref(row0: int, col0: int) -> str:
    """0-based (row, col) → A1 cell reference (0,0 → 'A1')."""
    return f"{column_letter(col0)}{row0 + 1}"


_A1_CELL_RE = re.compile(r"^([A-Za-z]+)(\d+)$")
_A1_RANGE_RE = re.compile(r"^([A-Za-z]+\d+):([A-Za-z]+\d+)$")


def parse_a1_cell(ref: str) -> tuple[int, int]:
    """A1 cell ref → 0-based (row, col)."""
    m = _A1_CELL_RE.match(ref.strip())
    if not m:
        raise ToolValidationError(f"invalid A1 cell reference: {ref!r}")
    col = column_index(m.group(1))
    row = int(m.group(2)) - 1
    if row < 0:
        raise ToolValidationError(f"invalid A1 cell reference: {ref!r}")
    return row, col


def parse_a1_range(ref: str) -> tuple[int, int, int, int]:
    """A1 range (``B3:E40``) → 0-based (r0, c0, r1, c1) inclusive, normalised."""
    m = _A1_RANGE_RE.match(ref.strip())
    if not m:
        raise ToolValidationError(f"invalid A1 range: {ref!r} (expected e.g. 'A1:H20')")
    r0, c0 = parse_a1_cell(m.group(1))
    r1, c1 = parse_a1_cell(m.group(2))
    return min(r0, r1), min(c0, c1), max(r0, r1), max(c0, c1)


# --- Cell value rendering + type inference -----------------------------------


def render_value(value: Any, number_format: str | None = None) -> str:
    """Render a cell's *value* (never a formula) the way a human reads it.

    Best-effort number formatting: percentages are scaled and suffixed; dates use ISO.
    Full currency formatting is deliberately minimal in v1 (see design D3 / Phase 3).
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, datetime):
        # Midnight datetimes are almost always date-only cells.
        if value.hour == value.minute == value.second == 0 and value.microsecond == 0:
            return value.date().isoformat()
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (int, float)):
        fmt = number_format or ""
        if "%" in fmt:
            scaled = value * 100
            rendered = f"{scaled:g}"
            return f"{rendered}%"
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        return f"{value:g}" if isinstance(value, float) else str(value)
    text = str(value)
    if len(text) > MAX_CELL_CHARS:
        return text[: MAX_CELL_CHARS - 1] + "…"
    return text


_INT_RE = re.compile(r"^[+-]?\d+$")
_FLOAT_RE = re.compile(r"^[+-]?(\d+\.\d*|\.\d+|\d+)([eE][+-]?\d+)?$")
_CURRENCY_RE = re.compile(r"^[\$£€]\s?[+-]?[\d,]+(\.\d+)?$|^[+-]?[\d,]+(\.\d+)?\s?[\$£€]$")
_PERCENT_RE = re.compile(r"^[+-]?\d+(\.\d+)?\s?%$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}")


def coerce_scalar(value: Any) -> Any:
    """Best-effort coercion of a (possibly string, e.g. from CSV) value to a typed scalar.

    Used for type inference and query comparisons. Leaves already-typed values untouched.
    """
    if value is None or isinstance(value, (bool, int, float, datetime, date)):
        return value
    text = str(value).strip()
    if text == "":
        return None
    if _INT_RE.match(text):
        try:
            return int(text)
        except ValueError:
            return text
    if _FLOAT_RE.match(text):
        try:
            return float(text)
        except ValueError:
            return text
    if _DATE_RE.match(text):
        try:
            return date.fromisoformat(text)
        except ValueError:
            return text
    return text


def infer_dtype(value: Any) -> str:
    """Classify a single typed/raw value into a dtype token."""
    if value is None or (isinstance(value, str) and value.strip() == ""):
        return "empty"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, datetime):
        if value.hour == value.minute == value.second == 0:
            return "date"
        return "datetime"
    if isinstance(value, date):
        return "date"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    text = str(value).strip()
    low = text.lower()
    if low in {"true", "false", "yes", "no"}:
        return "bool"
    if _PERCENT_RE.match(text):
        return "percent"
    if _CURRENCY_RE.match(text):
        return "currency"
    if _INT_RE.match(text):
        return "int"
    if _FLOAT_RE.match(text):
        return "float"
    if _DATETIME_RE.match(text):
        return "datetime"
    if _DATE_RE.match(text):
        return "date"
    return "text"


_NUMERIC_DTYPES = frozenset({"int", "float", "currency", "percent"})


def _dominant_dtype(values: list[Any]) -> str:
    counts: dict[str, int] = {}
    for v in values:
        dt = infer_dtype(v)
        if dt == "empty":
            continue
        counts[dt] = counts.get(dt, 0) + 1
    if not counts:
        return "empty"
    # Collapse the numeric family if it dominates and the rest is just text noise.
    numeric = sum(c for dt, c in counts.items() if dt in _NUMERIC_DTYPES)
    non_numeric = sum(c for dt, c in counts.items() if dt not in _NUMERIC_DTYPES)
    if numeric and numeric >= non_numeric:
        # Prefer the most specific numeric label present.
        for label in ("currency", "percent", "float", "int"):
            if counts.get(label):
                return label
    return max(counts.items(), key=lambda kv: kv[1])[0]


# --- Parsed model -------------------------------------------------------------


@dataclass(slots=True)
class ColumnSchema:
    header: str | None
    column: str  # A1 column letter, absolute within the sheet
    dtype: str
    null_count: int
    samples: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "header": self.header,
            "column": self.column,
            "dtype": self.dtype,
            "null_count": self.null_count,
            "samples": self.samples,
        }


@dataclass(slots=True)
class TableRegion:
    region_id: str
    a1_range: str
    header_row: int | None  # absolute 0-based sheet row of the header, if detected
    columns: list[ColumnSchema]
    row_count: int  # data rows (excludes header)
    # Absolute bounding box (0-based, inclusive).
    r0: int
    c0: int
    r1: int
    c1: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "region_id": self.region_id,
            "a1_range": self.a1_range,
            "header_row": None if self.header_row is None else self.header_row + 1,
            "row_count": self.row_count,
            "columns": [c.to_dict() for c in self.columns],
        }


@dataclass(slots=True)
class ParsedSheet:
    name: str
    # Dense-ish grid of typed cell values; rows trimmed of trailing empties.
    rows: list[list[Any]]
    number_formats: dict[tuple[int, int], str] = field(default_factory=dict)
    truncated: bool = False
    regions: list[TableRegion] = field(default_factory=list)

    @property
    def n_rows(self) -> int:
        return len(self.rows)

    @property
    def n_cols(self) -> int:
        return max((len(r) for r in self.rows), default=0)

    def value_at(self, row0: int, col0: int) -> Any:
        if 0 <= row0 < len(self.rows):
            row = self.rows[row0]
            if 0 <= col0 < len(row):
                return row[col0]
        return None

    def used_range(self) -> str | None:
        if self.n_rows == 0 or self.n_cols == 0:
            return None
        return f"A1:{cell_ref(self.n_rows - 1, self.n_cols - 1)}"

    def non_empty_cells(self) -> int:
        return sum(1 for row in self.rows for v in row if not _is_blank(v))


@dataclass(slots=True)
class ParsedWorkbook:
    file_ref: str
    sheets: list[ParsedSheet]

    def sheet(self, name: str | None) -> ParsedSheet:
        if name is None:
            if not self.sheets:
                raise ToolValidationError("workbook has no sheets")
            return self.sheets[0]
        for s in self.sheets:
            if s.name == name:
                return s
        available = ", ".join(s.name for s in self.sheets)
        raise ToolValidationError(f"no such sheet: {name!r} (available: {available})")


def _is_blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and value.strip() == "")


# --- Parsing ------------------------------------------------------------------


def _trim_rows(rows: list[list[Any]]) -> list[list[Any]]:
    """Drop trailing wholly-empty rows and right-trim trailing empty cells."""
    trimmed: list[list[Any]] = []
    for row in rows:
        last = -1
        for i, v in enumerate(row):
            if not _is_blank(v):
                last = i
        trimmed.append(list(row[: last + 1]) if last >= 0 else [])
    while trimmed and not trimmed[-1]:
        trimmed.pop()
    return trimmed


def parse_workbook(file_ref: str, filename: str, mime_type: str, data: bytes) -> ParsedWorkbook:
    """Parse spreadsheet bytes into a :class:`ParsedWorkbook` (no formula evaluation)."""
    ext = PurePosixPath(filename or file_ref).suffix.lower()
    mime = (mime_type or "").lower()
    if ext in _XLSX_EXTS or mime in _XLSX_MIMES:
        sheets = _parse_xlsx(data)
    elif ext in _CSV_EXTS or ext in _TSV_EXTS or mime.startswith("text/") or "csv" in mime:
        delimiter = "\t" if (ext in _TSV_EXTS or "tab" in mime) else None
        sheets = _parse_csv(data, delimiter=delimiter)
    else:
        raise SpreadsheetParseError(
            f"unsupported spreadsheet format: {filename!r} ({mime_type!r}). "
            "Supported: .xlsx/.xlsm, .csv/.tsv."
        )
    for sheet in sheets:
        sheet.regions = detect_regions(sheet)
    return ParsedWorkbook(file_ref=file_ref, sheets=sheets)


def _parse_xlsx(data: bytes) -> list[ParsedSheet]:
    try:
        from openpyxl import load_workbook  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - openpyxl is a core dep
        raise SpreadsheetParseError("openpyxl is required to read .xlsx files") from exc
    try:
        # data_only=True → cached computed values only; formulas/macros are never evaluated.
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 - openpyxl raises a zoo of errors on bad input
        raise SpreadsheetParseError(f"could not open workbook: {exc}") from exc
    sheets: list[ParsedSheet] = []
    try:
        for ws in workbook.worksheets:
            rows: list[list[Any]] = []
            number_formats: dict[tuple[int, int], str] = {}
            cell_count = 0
            truncated = False
            for r, row in enumerate(ws.iter_rows()):
                values: list[Any] = []
                for c, cell in enumerate(row):
                    values.append(cell.value)
                    fmt = getattr(cell, "number_format", None)
                    if fmt and fmt != "General":
                        number_formats[(r, c)] = fmt
                    cell_count += 1
                    if cell_count > MAX_CELLS_PER_SHEET:
                        truncated = True
                        break
                rows.append(values)
                if truncated:
                    break
            sheets.append(
                ParsedSheet(
                    name=ws.title,
                    rows=_trim_rows(rows),
                    number_formats=number_formats,
                    truncated=truncated,
                )
            )
    finally:
        workbook.close()
    return sheets


def _parse_csv(data: bytes, *, delimiter: str | None) -> list[ParsedSheet]:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("latin-1", errors="replace")
    if delimiter is None:
        sample = text[:4096]
        try:
            delimiter = csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
        except csv.Error:
            delimiter = ","
    rows: list[list[Any]] = []
    cell_count = 0
    truncated = False
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    for raw in reader:
        rows.append([coerce_scalar(v) for v in raw])
        cell_count += len(raw)
        if cell_count > MAX_CELLS_PER_SHEET:
            truncated = True
            break
    return [ParsedSheet(name="Sheet1", rows=_trim_rows(rows), truncated=truncated)]


# --- Structural detection -----------------------------------------------------


def detect_regions(sheet: ParsedSheet) -> list[TableRegion]:
    """Connected-component flood-fill over occupied cells → independently addressable tables.

    8-neighbour adjacency means tables separated by at least one fully-empty row *and* column
    gap fall into distinct components. Standalone cells (titles/captions) are not promoted to
    table regions — a region needs at least two rows (a header + data, or two data rows).
    """
    occupied: set[tuple[int, int]] = {
        (r, c)
        for r, row in enumerate(sheet.rows)
        for c, v in enumerate(row)
        if not _is_blank(v)
    }
    if not occupied:
        return []
    seen: set[tuple[int, int]] = set()
    components: list[set[tuple[int, int]]] = []
    neighbours = [(-1, -1), (-1, 0), (-1, 1), (0, -1), (0, 1), (1, -1), (1, 0), (1, 1)]
    for start in occupied:
        if start in seen:
            continue
        comp: set[tuple[int, int]] = set()
        queue = deque([start])
        seen.add(start)
        while queue:
            r, c = queue.popleft()
            comp.add((r, c))
            for dr, dc in neighbours:
                nb = (r + dr, c + dc)
                if nb in occupied and nb not in seen:
                    seen.add(nb)
                    queue.append(nb)
        components.append(comp)

    components.sort(key=lambda comp: (min(r for r, _ in comp), min(c for _, c in comp)))
    regions: list[TableRegion] = []
    idx = 0
    for comp in components:
        r0 = min(r for r, _ in comp)
        r1 = max(r for r, _ in comp)
        c0 = min(c for _, c in comp)
        c1 = max(c for _, c in comp)
        if (r1 - r0) < 1:  # single-row blocks are captions/titles, not tables
            continue
        region = _build_region(sheet, f"t{idx}", r0, c0, r1, c1)
        regions.append(region)
        idx += 1
    return regions


def _looks_like_header(sheet: ParsedSheet, row0: int, c0: int, c1: int) -> bool:
    cells = [sheet.value_at(row0, c) for c in range(c0, c1 + 1)]
    non_empty = [v for v in cells if not _is_blank(v)]
    if not non_empty:
        return False
    texty = sum(1 for v in non_empty if infer_dtype(v) == "text")
    return texty >= max(1, len(non_empty) // 2)


def _build_region(sheet: ParsedSheet, region_id: str, r0: int, c0: int, r1: int, c1: int) -> TableRegion:
    header_row = r0 if _looks_like_header(sheet, r0, c0, c1) else None
    data_start = (header_row + 1) if header_row is not None else r0
    data_rows = max(0, r1 - data_start + 1)
    columns: list[ColumnSchema] = []
    for c in range(c0, c1 + 1):
        header_val = sheet.value_at(header_row, c) if header_row is not None else None
        header = None if _is_blank(header_val) else str(header_val).strip()
        col_values = [sheet.value_at(r, c) for r in range(data_start, r1 + 1)]
        null_count = sum(1 for v in col_values if _is_blank(v))
        dtype = _dominant_dtype(col_values)
        samples: list[str] = []
        for r, v in zip(range(data_start, r1 + 1), col_values):
            if _is_blank(v):
                continue
            samples.append(render_value(v, sheet.number_formats.get((r, c))))
            if len(samples) >= SAMPLES_PER_COLUMN:
                break
        columns.append(
            ColumnSchema(
                header=header,
                column=column_letter(c),
                dtype=dtype,
                null_count=null_count,
                samples=samples,
            )
        )
    return TableRegion(
        region_id=region_id,
        a1_range=f"{cell_ref(r0, c0)}:{cell_ref(r1, c1)}",
        header_row=header_row,
        columns=columns,
        row_count=data_rows,
        r0=r0,
        c0=c0,
        r1=r1,
        c1=c1,
    )


def _title_hint(sheet: ParsedSheet) -> str | None:
    """First short standalone text cell above/outside the tables — a caption hint."""
    region_rows = {r for reg in sheet.regions for r in range(reg.r0, reg.r1 + 1)}
    for r, row in enumerate(sheet.rows):
        if r in region_rows:
            continue
        for v in row:
            if not _is_blank(v) and infer_dtype(v) == "text":
                text = str(v).strip()
                if 0 < len(text) <= 120:
                    return text
    return None


# --- Query engine -------------------------------------------------------------

_OPS = {"eq", "ne", "lt", "lte", "gt", "gte", "contains", "in", "empty", "not_empty"}
_AGG_FNS = {"count", "sum", "avg", "min", "max"}


def _region_records(sheet: ParsedSheet, region: TableRegion) -> tuple[list[str], list[dict[str, Any]]]:
    """Materialise a region as field-labelled records (typed values)."""
    labels: list[str] = []
    for offset, c in enumerate(range(region.c0, region.c1 + 1)):
        col = region.columns[offset]
        labels.append(col.header or column_letter(c))
    data_start = (region.header_row + 1) if region.header_row is not None else region.r0
    records: list[dict[str, Any]] = []
    for r in range(data_start, region.r1 + 1):
        rec: dict[str, Any] = {"__row__": r}
        all_blank = True
        for offset, c in enumerate(range(region.c0, region.c1 + 1)):
            v = coerce_scalar(sheet.value_at(r, c))
            rec[labels[offset]] = v
            if not _is_blank(v):
                all_blank = False
        if not all_blank:
            records.append(rec)
    return labels, records


def _compare(op: str, left: Any, right: Any) -> bool:
    if op == "empty":
        return _is_blank(left)
    if op == "not_empty":
        return not _is_blank(left)
    if op == "contains":
        return right is not None and str(right).lower() in str(left or "").lower()
    if op == "in":
        candidates = right if isinstance(right, (list, tuple)) else [right]
        return any(_compare("eq", left, cand) for cand in candidates)
    lc = coerce_scalar(left)
    rc = coerce_scalar(right)
    # Numeric comparison when both sides are numbers; else string compare.
    if isinstance(lc, (int, float)) and not isinstance(lc, bool):
        try:
            rc = float(rc) if not isinstance(rc, (int, float)) else rc
            lc = float(lc)
        except (TypeError, ValueError):
            lc, rc = str(left).lower(), str(right).lower()
    elif isinstance(lc, (date, datetime)) and isinstance(rc, str):
        coerced = coerce_scalar(rc)
        rc = coerced if isinstance(coerced, (date, datetime)) else str(rc)
    else:
        if op in {"eq", "ne"}:
            lc, rc = str(left or "").strip().lower(), str(right or "").strip().lower()
    try:
        if op == "eq":
            return lc == rc
        if op == "ne":
            return lc != rc
        if op == "lt":
            return lc < rc
        if op == "lte":
            return lc <= rc
        if op == "gt":
            return lc > rc
        if op == "gte":
            return lc >= rc
    except TypeError:
        return False
    raise ToolValidationError(f"unknown operator: {op!r}")


def _numeric(value: Any) -> float | None:
    c = coerce_scalar(value)
    if isinstance(c, bool):
        return None
    if isinstance(c, (int, float)):
        return float(c)
    return None


# --- Service ------------------------------------------------------------------


class SpreadsheetService:
    """Parse, cache, and query spreadsheet attachments behind the ``sheet.*`` tools."""

    def __init__(self, vfs: VirtualFileSystem, *, cache_size: int = 8) -> None:
        self._vfs = vfs
        self._cache: OrderedDict[tuple[str, str, str], ParsedWorkbook] = OrderedDict()
        self._cache_size = cache_size

    async def _load(self, file_ref: str, context: ToolExecutionContext) -> ParsedWorkbook:
        key = (context.tenant_id, context.conversation_id, file_ref)
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            return cached
        filename, mime_type, data = await self._vfs.resolve_bytes(
            context.tenant_id, context.conversation_id, file_ref
        )
        workbook = parse_workbook(file_ref, filename, mime_type, data)
        self._cache[key] = workbook
        self._cache.move_to_end(key)
        while len(self._cache) > self._cache_size:
            self._cache.popitem(last=False)
        return workbook

    # -- sheet.open ------------------------------------------------------------

    async def sheet_open(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        file_ref = _require_str(args, "file_ref")
        workbook = await self._load(file_ref, context)
        sheets = []
        for sheet in workbook.sheets:
            sheets.append({
                "name": sheet.name,
                "used_range": sheet.used_range(),
                "non_empty_cells": sheet.non_empty_cells(),
                "table_count": len(sheet.regions),
                "title_hint": _title_hint(sheet),
                "truncated": sheet.truncated,
            })
        return {
            "file_ref": file_ref,
            "sheets": sheets,
            "hint": (
                "This is a shape-only manifest — no cell data. Use sheet.profile to read a "
                "sheet's table columns/types, sheet.query to filter/aggregate, sheet.peek for a "
                "bounded cell window, and sheet.find to locate a value."
            ),
        }

    # -- sheet.profile ---------------------------------------------------------

    async def sheet_profile(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        file_ref = _require_str(args, "file_ref")
        workbook = await self._load(file_ref, context)
        sheet = workbook.sheet(args.get("sheet"))
        regions = sheet.regions
        region_id = args.get("region")
        if region_id:
            regions = [r for r in regions if r.region_id == region_id]
            if not regions:
                raise ToolValidationError(f"no such region {region_id!r} in sheet {sheet.name!r}")
        return {
            "file_ref": file_ref,
            "sheet": sheet.name,
            "used_range": sheet.used_range(),
            "title_hint": _title_hint(sheet),
            "tables": [r.to_dict() for r in regions],
            "truncated": sheet.truncated,
        }

    # -- sheet.peek ------------------------------------------------------------

    async def sheet_peek(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        file_ref = _require_str(args, "file_ref")
        workbook = await self._load(file_ref, context)
        sheet = workbook.sheet(args.get("sheet"))
        budget = _clamp_budget(args.get("max_cells"))

        r0, c0, r1, c1 = self._resolve_window(sheet, args)
        cols = list(range(c0, c1 + 1))
        col_filter = args.get("columns")
        if col_filter:
            wanted = {column_index(str(x)) if str(x).isalpha() else _col_by_header(sheet, r0, str(x)) for x in col_filter}
            cols = [c for c in cols if c in wanted]

        cursor = int(args.get("cursor") or 0)
        out_rows: list[dict[str, Any]] = []
        emitted = 0
        truncated = False
        r = r0 + cursor
        while r <= r1:
            cells: dict[str, str] = {}
            for c in cols:
                v = sheet.value_at(r, c)
                if _is_blank(v):
                    continue
                if emitted >= budget:
                    truncated = True
                    break
                cells[column_letter(c)] = render_value(v, sheet.number_formats.get((r, c)))
                emitted += 1
            if cells:
                out_rows.append({"row": r + 1, "cells": cells})
            if truncated:
                break
            r += 1
        next_cursor = (r - r0) if truncated else None
        return {
            "file_ref": file_ref,
            "sheet": sheet.name,
            "range": f"{cell_ref(r0, c0)}:{cell_ref(r1, c1)}",
            "rows": out_rows,
            "truncated": truncated,
            "cursor": next_cursor,
        }

    # -- sheet.query -----------------------------------------------------------

    async def sheet_query(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        file_ref = _require_str(args, "file_ref")
        workbook = await self._load(file_ref, context)
        sheet = workbook.sheet(args.get("sheet"))
        region = self._resolve_region(sheet, args.get("region"))
        labels, records = _region_records(sheet, region)
        label_set = set(labels)

        # WHERE (AND-combined predicates).
        for pred in args.get("where") or []:
            col = _pred_field(pred, label_set, labels)
            op = str(pred.get("op", "eq"))
            if op not in _OPS:
                raise ToolValidationError(f"unknown operator {op!r}; allowed: {sorted(_OPS)}")
            value = pred.get("value")
            records = [rec for rec in records if _compare(op, rec.get(col), value)]

        aggregates = args.get("aggregate") or []
        group_by = args.get("group_by") or []
        if aggregates:
            return {
                "file_ref": file_ref,
                "sheet": sheet.name,
                "region": region.region_id,
                "matched_rows": len(records),
                **_run_aggregates(records, aggregates, group_by, label_set, labels),
            }

        # ORDER BY.
        order = args.get("order_by")
        if order:
            ocol = _pred_field(order, label_set, labels)
            descending = str(order.get("dir", "asc")).lower() == "desc"
            records.sort(key=lambda rec: _sort_key(rec.get(ocol)), reverse=descending)

        limit = _clamp_limit(args.get("limit"))
        select = args.get("select")
        if select:
            select = [_resolve_field(str(s), label_set, labels) for s in select]
        total = len(records)
        page = records[:limit]
        rows_out = []
        for rec in page:
            fields = select or labels
            rendered = {f: render_value(rec.get(f)) for f in fields}
            rows_out.append({"row": rec["__row__"] + 1, "fields": rendered})
        return {
            "file_ref": file_ref,
            "sheet": sheet.name,
            "region": region.region_id,
            "columns": select or labels,
            "matched_rows": total,
            "returned_rows": len(rows_out),
            "truncated": total > len(rows_out),
            "rows": rows_out,
        }

    # -- sheet.find ------------------------------------------------------------

    async def sheet_find(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        file_ref = _require_str(args, "file_ref")
        query = _require_str(args, "query")
        workbook = await self._load(file_ref, context)
        use_regex = bool(args.get("regex"))
        case_sensitive = bool(args.get("case_sensitive"))
        limit = min(int(args.get("limit") or DEFAULT_FIND_LIMIT), MAX_CELL_BUDGET)
        sheet_filter = args.get("sheet")

        if use_regex:
            try:
                pattern = re.compile(query, 0 if case_sensitive else re.IGNORECASE)
            except re.error as exc:
                raise ToolValidationError(f"invalid regex: {exc}") from exc

            def matches(text: str) -> bool:
                return pattern.search(text) is not None
        else:
            needle = query if case_sensitive else query.lower()

            def matches(text: str) -> bool:
                hay = text if case_sensitive else text.lower()
                return needle in hay

        results: list[dict[str, Any]] = []
        truncated = False
        for sheet in workbook.sheets:
            if sheet_filter and sheet.name != sheet_filter:
                continue
            for r, row in enumerate(sheet.rows):
                for c, v in enumerate(row):
                    if _is_blank(v):
                        continue
                    rendered = render_value(v, sheet.number_formats.get((r, c)))
                    if matches(rendered):
                        if len(results) >= limit:
                            truncated = True
                            break
                        results.append({
                            "sheet": sheet.name,
                            "cell": cell_ref(r, c),
                            "value": rendered,
                            "region": _region_for(sheet, r, c),
                        })
                if truncated:
                    break
            if truncated:
                break
        return {
            "file_ref": file_ref,
            "query": query,
            "matches": results,
            "match_count": len(results),
            "truncated": truncated,
        }

    # -- window / region resolution -------------------------------------------

    def _resolve_window(self, sheet: ParsedSheet, args: dict[str, Any]) -> tuple[int, int, int, int]:
        if sheet.n_rows == 0:
            return 0, 0, 0, 0
        rng = args.get("range")
        if rng:
            r0, c0, r1, c1 = parse_a1_range(str(rng))
            return (r0, c0, min(r1, sheet.n_rows - 1), min(c1, sheet.n_cols - 1))
        last_r = sheet.n_rows - 1
        last_c = sheet.n_cols - 1
        rows_spec = str(args.get("rows") or "").strip().lower()
        n = int(args.get("max_rows") or 0)
        if rows_spec.startswith("head") or (not rows_spec and not args.get("range")):
            count = n or 20
            return 0, 0, min(count - 1, last_r), last_c
        if rows_spec.startswith("tail"):
            count = n or 20
            return max(0, last_r - count + 1), 0, last_r, last_c
        m = re.match(r"^(\d+)-(\d+)$", rows_spec)
        if m:
            a, b = int(m.group(1)) - 1, int(m.group(2)) - 1
            return max(0, min(a, b)), 0, min(max(a, b), last_r), last_c
        return 0, 0, last_r, last_c

    def _resolve_region(self, sheet: ParsedSheet, region_id: str | None) -> TableRegion:
        if not sheet.regions:
            raise ToolValidationError(
                f"no tabular region detected in sheet {sheet.name!r}; use sheet.peek to read cells directly"
            )
        if region_id:
            for r in sheet.regions:
                if r.region_id == region_id:
                    return r
            raise ToolValidationError(f"no such region {region_id!r} in sheet {sheet.name!r}")
        # Default to the largest region (most data rows).
        return max(sheet.regions, key=lambda r: r.row_count)


# --- helpers over fields ------------------------------------------------------


def _resolve_field(name: str, label_set: set[str], labels: list[str]) -> str:
    if name in label_set:
        return name
    # Case-insensitive header match.
    low = name.lower()
    for label in labels:
        if label.lower() == low:
            return label
    # Column-letter reference into the region's positional labels.
    if name.isalpha():
        try:
            idx = column_index(name)
        except ToolValidationError:
            idx = -1
        if 0 <= idx < len(labels):
            return labels[idx]
    raise ToolValidationError(f"unknown column {name!r}; available: {labels}")


def _pred_field(pred: dict[str, Any], label_set: set[str], labels: list[str]) -> str:
    col = pred.get("column") or pred.get("field")
    if not col:
        raise ToolValidationError("predicate requires a 'column'")
    return _resolve_field(str(col), label_set, labels)


def _col_by_header(sheet: ParsedSheet, header_row: int, name: str) -> int:
    for c, v in enumerate(sheet.rows[header_row] if header_row < sheet.n_rows else []):
        if not _is_blank(v) and str(v).strip().lower() == name.lower():
            return c
    return -1


def _region_for(sheet: ParsedSheet, r: int, c: int) -> str | None:
    for reg in sheet.regions:
        if reg.r0 <= r <= reg.r1 and reg.c0 <= c <= reg.c1:
            return reg.region_id
    return None


def _sort_key(value: Any) -> tuple[int, Any]:
    """Sort key that keeps blanks last and compares numbers/dates/strings sanely."""
    c = coerce_scalar(value)
    if c is None:
        return (3, "")
    if isinstance(c, bool):
        return (1, int(c))
    if isinstance(c, (int, float)):
        return (0, float(c))
    if isinstance(c, datetime):
        return (1, c.timestamp())
    if isinstance(c, date):
        return (1, datetime(c.year, c.month, c.day).timestamp())
    return (2, str(c).lower())


def _run_aggregates(
    records: list[dict[str, Any]],
    aggregates: list[dict[str, Any]],
    group_by: list[Any],
    label_set: set[str],
    labels: list[str],
) -> dict[str, Any]:
    group_cols = [_resolve_field(str(g), label_set, labels) for g in group_by]

    def compute(rows: list[dict[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for spec in aggregates:
            fn = str(spec.get("fn", "count")).lower()
            if fn not in _AGG_FNS:
                raise ToolValidationError(f"unknown aggregate {fn!r}; allowed: {sorted(_AGG_FNS)}")
            col = spec.get("column")
            key = f"{fn}({col})" if col else fn
            if fn == "count":
                out[key] = len(rows) if not col else sum(
                    1 for rec in rows if not _is_blank(rec.get(_resolve_field(str(col), label_set, labels)))
                )
                continue
            field_name = _resolve_field(str(col), label_set, labels) if col else None
            if field_name is None:
                raise ToolValidationError(f"aggregate {fn} requires a 'column'")
            nums = [n for rec in rows if (n := _numeric(rec.get(field_name))) is not None]
            if not nums:
                out[key] = None
            elif fn == "sum":
                out[key] = round(sum(nums), 10)
            elif fn == "avg":
                out[key] = round(sum(nums) / len(nums), 10)
            elif fn == "min":
                out[key] = min(nums)
            elif fn == "max":
                out[key] = max(nums)
        return out

    if not group_cols:
        return {"aggregates": compute(records)}
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for rec in records:
        gkey = tuple(render_value(rec.get(g)) for g in group_cols)
        groups.setdefault(gkey, []).append(rec)
    grouped = [
        {"group": dict(zip(group_cols, gkey)), **compute(rows)}
        for gkey, rows in groups.items()
    ]
    return {"group_by": group_cols, "groups": grouped}


def _require_str(args: dict[str, Any], key: str) -> str:
    value = args.get(key)
    if not value or not isinstance(value, str):
        raise ToolValidationError(f"{key} is required")
    return value


def _clamp_budget(raw: Any) -> int:
    try:
        n = int(raw) if raw is not None else DEFAULT_CELL_BUDGET
    except (TypeError, ValueError):
        n = DEFAULT_CELL_BUDGET
    return max(1, min(n, MAX_CELL_BUDGET))


def _clamp_limit(raw: Any) -> int:
    try:
        n = int(raw) if raw is not None else 50
    except (TypeError, ValueError):
        n = 50
    return max(1, min(n, MAX_CELL_BUDGET))


# --- Tool input schemas -------------------------------------------------------


class SheetOpenInput(ToolInput):
    file_ref: str = Field(description="VFS path to a spreadsheet, e.g. '/mail/<id>/accounts.xlsx'.")


class SheetProfileInput(ToolInput):
    file_ref: str = Field(description="VFS path to the spreadsheet.")
    sheet: str | None = Field(default=None, description="Sheet name (default: the first sheet).")
    region: str | None = Field(default=None, description="Limit to one detected table region id (e.g. 't0').")


class SheetPeekInput(ToolInput):
    file_ref: str = Field(description="VFS path to the spreadsheet.")
    sheet: str | None = Field(default=None, description="Sheet name (default: the first sheet).")
    range: str | None = Field(default=None, description="A1 range to read, e.g. 'A1:H20'.")
    rows: str | None = Field(default=None, description="Row window: 'head', 'tail', or '5-40' (1-based). Default head.")
    max_rows: int | None = Field(default=None, description="Rows for head/tail (default 20).")
    columns: list[str] | None = Field(default=None, description="Subset of columns by letter ('C') or header label.")
    max_cells: int | None = Field(default=None, description=f"Cell budget (default {DEFAULT_CELL_BUDGET}, max {MAX_CELL_BUDGET}).")
    cursor: int | None = Field(default=None, description="Continuation cursor returned by a prior truncated peek.")


class SheetQueryInput(ToolInput):
    file_ref: str = Field(description="VFS path to the spreadsheet.")
    sheet: str | None = Field(default=None, description="Sheet name (default: the first sheet).")
    region: str | None = Field(default=None, description="Table region id (default: the largest detected table).")
    select: list[str] | None = Field(default=None, description="Columns to return (header label or letter). Default: all.")
    where: list[dict[str, Any]] | None = Field(
        default=None,
        description="AND-combined predicates: [{column, op, value}]. op ∈ eq/ne/lt/lte/gt/gte/contains/in/empty/not_empty.",
    )
    order_by: dict[str, Any] | None = Field(default=None, description="{column, dir: asc|desc}.")
    limit: int | None = Field(default=None, description="Max rows to return (default 50).")
    aggregate: list[dict[str, Any]] | None = Field(
        default=None,
        description="Aggregations: [{fn, column}]. fn ∈ count/sum/avg/min/max. Returns numbers instead of rows.",
    )
    group_by: list[str] | None = Field(default=None, description="Group aggregates by these columns.")


class SheetFindInput(ToolInput):
    file_ref: str = Field(description="VFS path to the spreadsheet.")
    query: str = Field(description="Text (substring) or regex to find in rendered cell values.")
    regex: bool | None = Field(default=None, description="Treat query as a regular expression.")
    case_sensitive: bool | None = Field(default=None, description="Case-sensitive match (default false).")
    sheet: str | None = Field(default=None, description="Limit the search to one sheet.")
    limit: int | None = Field(default=None, description=f"Max matches (default {DEFAULT_FIND_LIMIT}).")


# --- Registration -------------------------------------------------------------


async def register_builtin_spreadsheet_tools(
    tool_registry: ToolRegistry,
    tenant_id: str,
    service: SpreadsheetService,
    *,
    persist: bool = False,
) -> list[ToolDefinition]:
    definitions_and_executors = [
        (
            ToolDefinition(
                id="builtin_sheet_open",
                tenant_id=tenant_id,
                name="sheet.open",
                description=(
                    "Open a spreadsheet attachment and return a shape-only MANIFEST — sheet names, "
                    "used ranges, non-empty cell counts, and detected-table counts. No cell data. "
                    "Start here, then drill in with sheet.profile / sheet.query / sheet.peek / sheet.find."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.MEDIA_READING,
                tags=[SPREADSHEET_TOOL_TAG],
            ),
            service.sheet_open,
            SheetOpenInput,
        ),
        (
            ToolDefinition(
                id="builtin_sheet_profile",
                tenant_id=tenant_id,
                name="sheet.profile",
                description=(
                    "Describe a sheet's detected tables: for each, its A1 range, header labels, "
                    "inferred column types, row count, and a few sample values per column. Bounded "
                    "by columns, not rows — understand a huge sheet without reading its rows."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.MEDIA_READING,
                tags=[SPREADSHEET_TOOL_TAG],
            ),
            service.sheet_profile,
            SheetProfileInput,
        ),
        (
            ToolDefinition(
                id="builtin_sheet_peek",
                tenant_id=tenant_id,
                name="sheet.peek",
                description=(
                    "Read a BOUNDED, sparse window of rendered cells (values, never formulas) from a "
                    "sheet — by A1 range or rows=head/tail/'5-40', optionally a column subset. Empty "
                    "cells are omitted; the response is capped and returns a cursor to page the rest."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.MEDIA_READING,
                tags=[SPREADSHEET_TOOL_TAG],
            ),
            service.sheet_peek,
            SheetPeekInput,
        ),
        (
            ToolDefinition(
                id="builtin_sheet_query",
                tenant_id=tenant_id,
                name="sheet.query",
                description=(
                    "Query a detected table like a relation: select columns, filter with where "
                    "predicates, order_by, limit, and/or aggregate (count/sum/avg/min/max with "
                    "optional group_by). Answer questions server-side — a few rows or one number — "
                    "without reading the whole table into context."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.MEDIA_READING,
                tags=[SPREADSHEET_TOOL_TAG],
            ),
            service.sheet_query,
            SheetQueryInput,
        ),
        (
            ToolDefinition(
                id="builtin_sheet_find",
                tenant_id=tenant_id,
                name="sheet.find",
                description=(
                    "Grep the workbook for a value or regex across all sheets; returns matching cell "
                    "coordinates, the rendered value, and the containing table region. Use it to "
                    "locate the relevant area before profiling or querying it."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.MEDIA_READING,
                tags=[SPREADSHEET_TOOL_TAG],
            ),
            service.sheet_find,
            SheetFindInput,
        ),
    ]
    registered: list[ToolDefinition] = []
    for definition, executor, input_model in definitions_and_executors:
        registered.append(
            await tool_registry.register_tool(
                definition, executor=executor, input_model=input_model, persist=persist
            )
        )
    return registered
