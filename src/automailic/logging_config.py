"""Logging configuration for the automailic package.

Call ``configure_logging()`` once at process startup (CLI entry points and the
FastAPI application factory both do this).  Subsequent calls are no-ops so it
is safe to call from multiple code paths.

Two output modes:

- **local** (default): human-readable lines on stderr, as before.
- **scrubbed** (``AUTOMAILIC_LOG_EXPORT=scrubbed``): for hosted cells, where stdout/stderr leave
  the cell for the operator's log pipeline (docs/hosted-zero-operator-access.md §5.4, §10). Every
  record becomes one JSON line built from an **allowlist**: level, logger, a message *template*
  (never its arguments), allowlisted ``extra`` fields with numeric or safe-token values, and an
  exception's type and frame locations (never its message). Anything not on the list is dropped,
  so a new log call can't leak a subject, body, address or prompt by accident. Message text with
  no %-style arguments (e.g. an f-string, which may have content baked in) is replaced by a
  short hash, so identical events still group.

``scrub_metrics`` applies the same rule to metric samples before export.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
import traceback
from collections.abc import Mapping
from typing import Any

_CONFIGURED = False

_FORMATTER = logging.Formatter(
    fmt="%(asctime)s %(levelname)-8s %(name)s %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)

LOG_EXPORT_ENV = "AUTOMAILIC_LOG_EXPORT"
LOG_EXPORT_SCRUBBED = "scrubbed"

# ``extra={...}`` fields that may leave a cell. Values must be numbers/bools, or strings that
# pass ``_SAFE_TOKEN`` (identifiers, route templates, error type names — no spaces, no ``@``).
ALLOWED_FIELDS: frozenset[str] = frozenset(
    {
        "request_id",
        "tenant_id",
        "mailbox_id",
        "conversation_id",
        "run_id",
        "method",
        "route",
        "status_code",
        "duration_ms",
        "error_type",
        "queue_depth",
        "lag_seconds",
        "attempt",
        "count",
        "bytes",
        "provider",
        "tool_id",
        "component",
        "outcome",
    }
)

# Metric names (and label names) that may leave a cell; values must be numeric.
ALLOWED_METRICS: frozenset[str] = frozenset(
    {
        "http_requests_total",
        "http_request_duration_ms",
        "agent_runs_total",
        "agent_run_duration_ms",
        "agent_queue_depth",
        "mail_watch_lag_seconds",
        "mail_ingested_total",
        "model_requests_total",
        "model_tokens_total",
        "model_errors_total",
        "store_bytes",
        "errors_total",
    }
)
ALLOWED_METRIC_LABELS: frozenset[str] = frozenset(
    {"tenant_id", "route", "method", "status_code", "outcome", "error_type", "provider", "component"}
)

_SAFE_TOKEN = re.compile(r"^[A-Za-z0-9_.:/{}\-]{1,128}$")
_TEMPLATE_MAX = 200
_RESERVED_RECORD_ATTRS = frozenset(vars(logging.makeLogRecord({})).keys()) | {"message", "asctime"}


def _safe_value(value: Any) -> Any:
    """The value itself if it may leave the cell, else ``None`` (caller drops the field)."""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str) and _SAFE_TOKEN.match(value) and "@" not in value:
        return value
    return None


def _event(record: logging.LogRecord) -> dict[str, str]:
    template = record.msg if isinstance(record.msg, str) else type(record.msg).__name__
    if record.args and len(template) <= _TEMPLATE_MAX:
        # A %-style template is a developer-written constant; its arguments are dropped.
        return {"event": template}
    # No arguments: the text may be an f-string carrying content. Keep only a grouping key.
    return {"event_hash": hashlib.sha256(template.encode("utf-8", "replace")).hexdigest()[:12]}


def _exception(exc_info: Any) -> dict[str, Any] | None:
    if not exc_info or exc_info is True:
        return None
    exc_type, _exc, tb = exc_info
    if exc_type is None:
        return None
    frames = [
        f"{os.path.basename(frame.filename)}:{frame.name}:{frame.lineno}"
        for frame in traceback.extract_tb(tb)[-8:]
    ]
    # Type and locations only: exception *messages* routinely carry addresses and content.
    return {"type": exc_type.__name__, "frames": frames}


class AllowlistJsonFormatter(logging.Formatter):
    """Format a record as one JSON line holding only allowlisted, content-free fields."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": round(record.created, 3),
            "level": record.levelname,
            "logger": record.name if _SAFE_TOKEN.match(record.name) else "unknown",
        }
        payload.update(_event(record))
        fields: dict[str, Any] = {}
        dropped = 0
        for key, value in vars(record).items():
            if key in _RESERVED_RECORD_ATTRS or key.startswith("_"):
                continue
            safe = _safe_value(value) if key in ALLOWED_FIELDS else None
            if safe is None and value is not None:
                dropped += 1
                continue
            fields[key] = safe
        if fields:
            payload["fields"] = fields
        if dropped:
            payload["dropped_fields"] = dropped
        exc = _exception(record.exc_info)
        if exc is not None:
            payload["exception"] = exc
        return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def scrub_metrics(sample: Mapping[str, Any]) -> dict[str, Any]:
    """Keep only allowlisted metrics with numeric values and safe label values.

    ``sample`` maps metric name → number, or name → ``{"value": number, "labels": {...}}``.
    """
    out: dict[str, Any] = {}
    for name, raw in sample.items():
        if name not in ALLOWED_METRICS:
            continue
        if isinstance(raw, Mapping):
            value = raw.get("value")
            labels = {
                label: _safe_value(label_value)
                for label, label_value in (raw.get("labels") or {}).items()
                if label in ALLOWED_METRIC_LABELS and _safe_value(label_value) is not None
            }
        else:
            value, labels = raw, {}
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        out[name] = {"value": value, "labels": labels} if labels else value
    return out


def log_export_mode() -> str:
    mode = os.environ.get(LOG_EXPORT_ENV, "").strip().lower()
    return LOG_EXPORT_SCRUBBED if mode == LOG_EXPORT_SCRUBBED else "local"


# Third-party loggers that attach their own stderr handlers (uvicorn) or log request URLs.
_FOREIGN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access", "httpx", "httpcore", "asyncio", "fastapi")


def scrubbed_handler(stream: Any = None) -> logging.Handler:
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(AllowlistJsonFormatter())
    return handler


def uvicorn_log_config(level: str = "info") -> dict[str, Any]:
    """A ``uvicorn.run(log_config=...)`` dict that routes uvicorn through the scrubbed formatter.

    uvicorn applies its own dictConfig at start-up, after ``configure_logging``; in scrubbed mode
    the launcher must pass this so access lines (which carry full URLs) never print raw.
    """
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {"scrubbed": {"()": f"{__name__}.AllowlistJsonFormatter"}},
        "handlers": {"scrubbed": {"class": "logging.StreamHandler", "formatter": "scrubbed", "stream": "ext://sys.stderr"}},
        "loggers": {
            name: {"handlers": ["scrubbed"], "level": level.upper(), "propagate": False}
            for name in ("uvicorn", "uvicorn.error", "uvicorn.access")
        },
    }


def uvicorn_launch_log_config(level: str = "info") -> dict[str, Any]:
    """What a launcher passes as ``uvicorn.run(log_config=...)``: the scrubbed config in scrubbed
    mode, uvicorn's own default otherwise (so local behaviour is unchanged)."""
    if log_export_mode() == LOG_EXPORT_SCRUBBED:
        return uvicorn_log_config(level)
    from uvicorn.config import LOGGING_CONFIG

    return LOGGING_CONFIG


def configure_logging(level: str | None = None) -> None:
    """Configure the ``automailic`` logger namespace.

    Reads the log level from the ``AUTOMAILIC_LOG_LEVEL`` environment variable
    (default ``"INFO"``).  An explicit *level* argument overrides the env var.
    With ``AUTOMAILIC_LOG_EXPORT=scrubbed`` every handler emits allowlisted JSON (module docs).

    The function is idempotent: calling it multiple times does not add
    duplicate handlers or change already-applied settings.
    """
    global _CONFIGURED
    if _CONFIGURED:
        return

    resolved_level_name = (level or os.environ.get("AUTOMAILIC_LOG_LEVEL", "INFO")).upper()
    resolved_level = getattr(logging, resolved_level_name, logging.INFO)
    scrubbed = log_export_mode() == LOG_EXPORT_SCRUBBED

    logger = logging.getLogger("automailic")
    if scrubbed:
        # Replace, don't add: a pre-attached plain handler would print unscrubbed lines.
        logger.handlers.clear()
        logger.addHandler(scrubbed_handler())
        root = logging.getLogger()
        root.handlers.clear()
        root.addHandler(scrubbed_handler())
        for name in _FOREIGN_LOGGERS:
            foreign = logging.getLogger(name)
            foreign.handlers.clear()
            foreign.propagate = True
    # Guard against duplicate handlers in case the caller has already attached
    # one (e.g. via basicConfig or a test fixture).
    elif not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(_FORMATTER)
        logger.addHandler(handler)

    logger.setLevel(resolved_level)
    # Ensure propagation to the root logger is disabled so our handler is the
    # sole destination and we do not produce double-logged lines when the root
    # logger is also configured (e.g. by uvicorn).
    logger.propagate = False

    _CONFIGURED = True
