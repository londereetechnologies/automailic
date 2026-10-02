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
from automailic.persistence.postgres_async import PostgresAsyncPersistenceDriver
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
