"""Allowlist log/metrics export for hosted cells (docs/hosted-zero-operator-access.md §10).

Nothing leaving a cell may carry subjects, bodies, addresses or prompts.
"""

from __future__ import annotations

import io
import json
import logging
import logging.config
from pathlib import Path

import pytest

import automailic.logging_config as lc
from automailic.logging_config import (
    AllowlistJsonFormatter,
    LOG_EXPORT_ENV,
    configure_logging,
    scrub_metrics,
    scrubbed_handler,
    uvicorn_log_config,
)

SUBJECT = "Q3 layoffs — confidential board memo"
ADDRESS = "ceo@acme-secret.example"
BODY = "Please wire $48,000 to account 1234-5678 before Friday"
PROMPT = "You are the mail agent. Summarize: " + BODY
SENSITIVE = (SUBJECT, ADDRESS, BODY, PROMPT, "acme-secret", "48,000", "layoffs")


@pytest.fixture
def capture():
    stream = io.StringIO()
    logger = logging.getLogger("automailic.test_scrub")
    logger.handlers = [scrubbed_handler(stream)]
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    yield logger, stream
    logger.handlers = []


def _lines(stream: io.StringIO) -> list[dict]:
    return [json.loads(line) for line in stream.getvalue().splitlines() if line]


def _assert_clean(stream: io.StringIO) -> None:
    text = stream.getvalue()
    for secret in SENSITIVE:
        assert secret not in text, f"leaked {secret!r}: {text}"


def test_percent_args_are_dropped_template_kept(capture):
    logger, stream = capture
    logger.info("ingested message %s from %s: %s", SUBJECT, ADDRESS, BODY)
    (line,) = _lines(stream)
    assert line["event"] == "ingested message %s from %s: %s"
    assert line["level"] == "INFO" and line["logger"] == "automailic.test_scrub"
    _assert_clean(stream)


def test_fstring_text_is_hashed(capture):
    logger, stream = capture
    logger.warning(f"draft for {ADDRESS}: {SUBJECT}")
    logger.warning(f"draft for {ADDRESS}: {SUBJECT}")
    first, second = _lines(stream)
    assert "event" not in first and len(first["event_hash"]) == 12
    assert first["event_hash"] == second["event_hash"]  # still groupable
    _assert_clean(stream)


def test_extra_fields_are_allowlisted_and_value_checked(capture):
    logger, stream = capture
    logger.info(
        "request done %s",
        "x",
        extra={
            "status_code": 200,
            "duration_ms": 12.5,
            "route": "/api/conversations/{conversation_id}",
            "tenant_id": "tenant_a",
            "subject": SUBJECT,  # not allowlisted
            "provider": ADDRESS,  # allowlisted name, unsafe value
            "error_type": "free text with spaces",  # unsafe value
            "prompt": PROMPT,
        },
    )
    (line,) = _lines(stream)
    assert line["fields"] == {
        "status_code": 200,
        "duration_ms": 12.5,
        "route": "/api/conversations/{conversation_id}",
        "tenant_id": "tenant_a",
    }
    assert line["dropped_fields"] == 4
    _assert_clean(stream)


def test_exceptions_keep_type_and_frames_not_message(capture):
    logger, stream = capture

    def send_mail():
        raise ValueError(f"SMTP rejected {ADDRESS}: {BODY}")

    try:
        send_mail()
    except ValueError:
        logger.exception("send failed %s", SUBJECT)
    (line,) = _lines(stream)
    assert line["exception"]["type"] == "ValueError"
    assert any(":send_mail:" in frame for frame in line["exception"]["frames"])
    _assert_clean(stream)


def test_non_string_message_is_not_rendered(capture):
    logger, stream = capture
    logger.info({"subject": SUBJECT, "to": ADDRESS})
    (line,) = _lines(stream)
    assert set(line) >= {"event_hash"}
    _assert_clean(stream)


def test_scrub_metrics():
    out = scrub_metrics(
        {
            "agent_runs_total": 7,
            "mail_watch_lag_seconds": {"value": 3.2, "labels": {"tenant_id": "tenant_a", "subject": SUBJECT}},
            "http_requests_total": {"value": 5, "labels": {"route": "/api/search", "status_code": 200, "error_type": SUBJECT}},
            "last_subject_seen": SUBJECT,  # not an allowed metric
            "errors_total": "many",  # non-numeric
            "store_bytes": True,  # bool is not a number here
        }
    )
    assert out == {
        "agent_runs_total": 7,
        "mail_watch_lag_seconds": {"value": 3.2, "labels": {"tenant_id": "tenant_a"}},
        "http_requests_total": {"value": 5, "labels": {"route": "/api/search", "status_code": 200}},
    }


@pytest.fixture
def fresh_logging(monkeypatch):
    saved = {
        name: (logging.getLogger(name).handlers[:], logging.getLogger(name).propagate)
        for name in ("automailic", "", "uvicorn", "uvicorn.access", "uvicorn.error")
    }
    original = lc._CONFIGURED
    lc._CONFIGURED = False
    yield monkeypatch
    lc._CONFIGURED = original
    for name, (handlers, propagate) in saved.items():
        logging.getLogger(name).handlers = handlers
        logging.getLogger(name).propagate = propagate


def test_configure_logging_scrubbed_mode_replaces_every_handler(fresh_logging):
    fresh_logging.setenv(LOG_EXPORT_ENV, "scrubbed")
    plain = logging.StreamHandler(io.StringIO())
    logging.getLogger("automailic").addHandler(plain)
    logging.getLogger("uvicorn.access").addHandler(logging.StreamHandler(io.StringIO()))
    configure_logging()
    for name in ("automailic", ""):
        handlers = logging.getLogger(name).handlers
        assert handlers and all(isinstance(h.formatter, AllowlistJsonFormatter) for h in handlers)
    assert plain not in logging.getLogger("automailic").handlers
    assert logging.getLogger("uvicorn.access").handlers == []
    assert logging.getLogger("uvicorn.access").propagate is True


def test_configure_logging_local_mode_unchanged(fresh_logging):
    fresh_logging.delenv(LOG_EXPORT_ENV, raising=False)
    logging.getLogger("automailic").handlers.clear()
    configure_logging()
    (handler,) = logging.getLogger("automailic").handlers
    assert not isinstance(handler.formatter, AllowlistJsonFormatter)


def test_uvicorn_log_config_scrubs_access_lines(fresh_logging):
    stream = io.StringIO()
    logging.config.dictConfig(uvicorn_log_config())
    access = logging.getLogger("uvicorn.access")
    for handler in access.handlers:
        handler.setStream(stream)
    # uvicorn's own access-log call shape: client, method, full path (with query), version, status.
    access.info('%s - "%s %s HTTP/%s" %d', "10.0.0.5:5555", "GET", f"/api/search?q={SUBJECT}&from={ADDRESS}", "1.1", 200)
    (line,) = _lines(stream)
    assert line["logger"] == "uvicorn.access"
    _assert_clean(stream)


def test_uvicorn_forced_shutdown_event_survives_as_one_line(fresh_logging):
    """An upgrade's forced cancel must stay visible: template kept, traceback reduced to frames."""
    import asyncio

    stream = io.StringIO()
    logging.config.dictConfig(uvicorn_log_config())
    error_logger = logging.getLogger("uvicorn.error")
    for handler in error_logger.handlers:
        handler.setStream(stream)
    # uvicorn's own call shape on timeout_graceful_shutdown.
    error_logger.error("Cancel %s running task(s), timeout graceful shutdown exceeded", 2)
    try:
        raise asyncio.CancelledError()
    except asyncio.CancelledError:
        error_logger.exception("Exception in ASGI application\n")
    first, second = _lines(stream)
    assert first["event"] == "Cancel %s running task(s), timeout graceful shutdown exceeded"
    assert second["exception"]["type"] == "CancelledError"


def test_launch_log_config_is_scrubbed_only_in_scrubbed_mode(monkeypatch):
    from uvicorn.config import LOGGING_CONFIG

    from automailic.logging_config import uvicorn_launch_log_config

    monkeypatch.delenv(LOG_EXPORT_ENV, raising=False)
    assert uvicorn_launch_log_config("info") is LOGGING_CONFIG  # local: uvicorn's default
    monkeypatch.setenv(LOG_EXPORT_ENV, "scrubbed")
    assert uvicorn_launch_log_config("info")["formatters"]["scrubbed"]["()"].endswith("AllowlistJsonFormatter")


def test_cli_launch_uses_the_helper():
    import automailic.cli as cli_module

    assert "log_config=uvicorn_launch_log_config(log_level)" in Path(cli_module.__file__).read_text()
