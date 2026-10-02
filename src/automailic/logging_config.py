"""Logging configuration for the automailic package.

Call ``configure_logging()`` once at process startup (CLI entry points and the
FastAPI application factory both do this).  Subsequent calls are no-ops so it
is safe to call from multiple code paths.
"""

from __future__ import annotations

import logging
import os
import sys

_CONFIGURED = False

_FORMATTER = logging.Formatter(
    fmt="%(asctime)s %(levelname)-8s %(name)s %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)


def configure_logging(level: str | None = None) -> None:
    """Configure the ``automailic`` logger namespace.

    Reads the log level from the ``AUTOMAILIC_LOG_LEVEL`` environment variable
    (default ``"INFO"``).  An explicit *level* argument overrides the env var.

    The function is idempotent: calling it multiple times does not add
    duplicate handlers or change already-applied settings.
    """
    global _CONFIGURED
    if _CONFIGURED:
        return

    resolved_level_name = (level or os.environ.get("AUTOMAILIC_LOG_LEVEL", "INFO")).upper()
    resolved_level = getattr(logging, resolved_level_name, logging.INFO)

    logger = logging.getLogger("automailic")
    # Guard against duplicate handlers in case the caller has already attached
    # one (e.g. via basicConfig or a test fixture).
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(_FORMATTER)
        logger.addHandler(handler)

    logger.setLevel(resolved_level)
    # Ensure propagation to the root logger is disabled so our handler is the
    # sole destination and we do not produce double-logged lines when the root
    # logger is also configured (e.g. by uvicorn).
    logger.propagate = False

    _CONFIGURED = True
