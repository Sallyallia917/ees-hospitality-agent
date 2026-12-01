"""A synchronous SQLite Unit of Work shared by EES domain services.

The active connection is scoped to the current execution context. Services that
participate in this Unit of Work reuse the same connection and must not commit,
rollback, or close it themselves.
"""
from __future__ import annotations

import sqlite3
from contextvars import ContextVar, Token
from pathlib import Path
from typing import Optional


_ACTIVE_CONNECTION: ContextVar[tuple[str, sqlite3.Connection] | None] = ContextVar(
    "ees_active_sqlite_connection", default=None
)


def normalize_database_path(db_path: str | Path) -> str:
    value = str(db_path)
    if value == ":memory:":
        return value
    return str(Path(value).expanduser().resolve())


def get_active_connection(db_path: str | Path) -> Optional[sqlite3.Connection]:
    """Return the active UoW connection only when the database path matches."""
    active = _ACTIVE_CONNECTION.get()
    if active is None:
        return None
    active_path, connection = active
    requested_path = normalize_database_path(db_path)
    if active_path != requested_path:
        raise RuntimeError(
            "unit_of_work_database_mismatch: service database path does not match "
            "the active Unit of Work"
        )
    return connection


class SQLiteUnitOfWork:
    """Own one SQLite transaction across multiple EES services.

    Usage:
        with SQLiteUnitOfWork(db_path) as uow:
            ticket = ticket_service.create_ticket(...)
            task = task_service.create_task(...)
            # Both services use uow.connection; one commit occurs on exit.

    The Unit of Work is synchronous and must not be shared by concurrent tasks.
    File-backed databases are required so separately initialized services point
    to the same durable database. Use a temporary file in integration tests.
    """

    def __init__(self, db_path: str | Path, timeout: float = 10.0):
        if str(db_path) == ":memory:":
            raise ValueError(
                "sqlite_uow_requires_file_database: use a shared file-backed database"
            )
        self.db_path = normalize_database_path(db_path)
        self.timeout = float(timeout)
        self.connection: sqlite3.Connection | None = None
        self._token: Token | None = None
        self._committed = False

    def __enter__(self) -> "SQLiteUnitOfWork":
        if _ACTIVE_CONNECTION.get() is not None:
            raise RuntimeError("nested_unit_of_work_not_supported")
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=self.timeout)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute(f"PRAGMA busy_timeout = {int(self.timeout * 1000)}")
            conn.execute("BEGIN IMMEDIATE")
        except Exception:
            conn.close()
            raise
        self.connection = conn
        self._token = _ACTIVE_CONNECTION.set((self.db_path, conn))
        return self

    def commit(self) -> None:
        if self.connection is None or not self.connection.in_transaction:
            raise RuntimeError("unit_of_work_not_active")
        self.connection.commit()
        self._committed = True

    def rollback(self) -> None:
        if self.connection is None or not self.connection.in_transaction:
            raise RuntimeError("unit_of_work_not_active")
        self.connection.rollback()

    def __exit__(self, exc_type, exc, tb) -> bool:
        conn = self.connection
        try:
            if conn is not None and conn.in_transaction:
                if exc_type is None:
                    conn.commit()
                    self._committed = True
                else:
                    conn.rollback()
        except Exception:
            if conn is not None and conn.in_transaction:
                conn.rollback()
            raise
        finally:
            if self._token is not None:
                _ACTIVE_CONNECTION.reset(self._token)
                self._token = None
            if conn is not None:
                conn.close()
            self.connection = None
        return False
