"""Persistence driver exports."""

from automailic.persistence.base import (
    AsyncPersistenceDriver,
    InvalidStateError,
    LockContentionError,
    PersistenceConflictError,
    PersistenceDriver,
    PersistenceError,
    PersistenceNotFoundError,
    PersistenceTimeoutError,
    ThreadedAsyncPersistenceDriver,
    ensure_async_persistence,
)
from automailic.persistence.sqlite import SQLitePersistenceDriver

__all__ = [
    "AsyncPersistenceDriver",
    "InvalidStateError",
    "LockContentionError",
    "PersistenceConflictError",
    "PersistenceDriver",
    "PersistenceError",
    "PersistenceNotFoundError",
    "PersistenceTimeoutError",
    "PostgresAsyncPersistenceDriver",
    "SQLitePersistenceDriver",
    "ThreadedAsyncPersistenceDriver",
    "ensure_async_persistence",
]


def __getattr__(name: str):
    # Loaded on first use: the Postgres driver needs psycopg, which only the "postgres" extra
    # installs (pip install "automailic[postgres]"). SQLite-only installs never import it.
    if name == "PostgresAsyncPersistenceDriver":
        from automailic.persistence.postgres_async import PostgresAsyncPersistenceDriver

        return PostgresAsyncPersistenceDriver
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
