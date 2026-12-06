"""Хранилище: SQLite в режиме WAL (FR-CORE-014, NFR-004).

Один процесс ядра работает с базой; соединение — на поток, запись сериализуется SQLite (``busy_timeout``).
Операции быстрые и локальные, поэтому API синхронный; тяжёлые пакеты службы при необходимости выносят в поток.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from chebubryator3000.core.errors import StorageError
from chebubryator3000.core.storage.schema import MIGRATIONS

SCHEMA_VERSION = len(MIGRATIONS)


class Database:
    """Тонкая обёртка над ``sqlite3``: миграции, запросы, транзакции."""

    def __init__(self, path: str | Path, *, readonly: bool = False) -> None:
        self.path = Path(path)
        self.readonly = readonly
        self._local = threading.local()
        self._closed = False
        if not readonly:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    # --- соединения ------------------------------------------------------------------------------------------
    def conn(self) -> sqlite3.Connection:
        """Соединение текущего потока (WAL, foreign_keys, row_factory = Row)."""
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            return conn
        try:
            conn = sqlite3.connect(
                self.path,
                timeout=15.0,
                check_same_thread=False,
                isolation_level=None,  # autocommit; транзакции — только явные
            )
        except sqlite3.Error as exc:
            raise StorageError(f"Не открыть базу {self.path}: {exc}") from exc
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 15000")
        if not self.readonly:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
        self._local.conn = conn
        return conn

    def migrate(self) -> int:
        """Применить миграции, которых нет в базе; вернуть номер версии схемы."""
        conn = self.conn()
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version >= SCHEMA_VERSION:
            return version
        with self.transaction():
            for number, statements in enumerate(MIGRATIONS[version:], start=version + 1):
                for sql in statements:
                    conn.execute(sql)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        return SCHEMA_VERSION

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None
        self._closed = True

    # --- запросы ---------------------------------------------------------------------------------------------
    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> sqlite3.Cursor:
        try:
            return self.conn().execute(sql, params)
        except sqlite3.Error as exc:
            raise StorageError(f"{exc} | SQL: {sql[:200]}", details={"sql": sql[:500]}) from exc

    def query(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> list[sqlite3.Row]:
        return list(self.execute(sql, params).fetchall())

    def one(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> sqlite3.Row | None:
        return self.execute(sql, params).fetchone()

    def scalar(self, sql: str, params: tuple[Any, ...] | list[Any] = (), default: Any = None) -> Any:
        row = self.one(sql, params)
        if row is None or row[0] is None:
            return default
        return row[0]

    def executemany(self, sql: str, rows: list[tuple[Any, ...]]) -> None:
        try:
            self.conn().executemany(sql, rows)
        except sqlite3.Error as exc:
            raise StorageError(f"{exc} | SQL: {sql[:200]}") from exc

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """``BEGIN IMMEDIATE … COMMIT``; исключение — откат. Вложенные транзакции не открываются."""
        conn = self.conn()
        if conn.in_transaction:
            yield conn
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")

    # --- ключ-значение -----------------------------------------------------------------------------------------
    def get_setting(self, key: str, default: str | None = None) -> str | None:
        return self.scalar("SELECT value FROM settings WHERE key = ?", (key,), default)

    def set_setting(self, key: str, value: str) -> None:
        self.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def table_names(self) -> set[str]:
        return {r[0] for r in self.query("SELECT name FROM sqlite_master WHERE type IN ('table','trigger')")}


def open_database(path: str | Path, *, migrate: bool = True) -> Database:
    """Открыть базу и применить миграции."""
    db = Database(path)
    if migrate:
        db.migrate()
    return db
