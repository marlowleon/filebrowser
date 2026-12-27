"""Bounded personal views over the shared filesystem."""

import sqlite3
import stat
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from copy import copy
from pathlib import Path

from app.storage import Storage, StorageError

_LIMITS = {"recent": 100, "scans": 500, "starred": 500}
# Match whole path components literally, including %, _ and case differences.
_SUBTREE = "(path = :source OR instr(path, :source || '/') = 1)"


class Library:
    def __init__(self, db: Path, storage: Storage):
        if db.resolve().is_relative_to(storage.root.resolve()):
            raise ValueError("Keep the library database outside file storage.")
        db.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with suppress(FileExistsError):
            db.touch(mode=0o600, exist_ok=False)
        info = db.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Use a dedicated library database file.")
        self._prefix = ""
        self.db = db
        self.storage = storage
        with self._connection() as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS library (
                       user_id TEXT NOT NULL, section TEXT NOT NULL,
                       path TEXT NOT NULL, touched INTEGER NOT NULL,
                       PRIMARY KEY (user_id, section, path)
                   )"""
            )

    def subfolder(self, path: str, identity: str) -> "Library":
        # Keep one canonical metadata path so admin moves/deletes and scoped
        # views stay consistent. Storage independently bounds all file I/O.
        scoped = copy(self)
        scoped.storage = self.storage.subfolder(path, identity)
        scoped._prefix = path + "/"
        return scoped

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        try:
            with closing(sqlite3.connect(self.db)) as conn, conn:
                yield conn
        except sqlite3.Error:
            raise StorageError(503, "Personal library unavailable.") from None

    @staticmethod
    def _remember(conn: sqlite3.Connection, user: str, path: str, section: str) -> None:
        conn.execute(
            "INSERT OR REPLACE INTO library VALUES (?, ?, ?, ?)",
            (user, section, path, time.time_ns()),
        )
        expired = conn.execute(
            """DELETE FROM library WHERE rowid IN (
                   SELECT rowid FROM library WHERE user_id = ? AND section = ?
                   ORDER BY touched DESC, rowid DESC LIMIT -1 OFFSET ?
               )""",
            (user, section, _LIMITS[section]),
        )
        if expired.rowcount and section == "starred":
            # Roll back this transaction instead of silently dropping a favorite.
            raise StorageError(409, "Remove a star before adding another.")

    def record(self, user: str, path: str, scan: bool = False) -> None:
        if self.storage.entry(path)["kind"] != "file":
            raise StorageError(400, "Choose a file.")
        with self._connection() as conn:
            self._remember(conn, user, self._prefix + path, "recent")
            if scan:
                self._remember(conn, user, self._prefix + path, "scans")

    def star(self, user: str, path: str, starred: bool) -> None:
        with self._connection() as conn:
            if starred:
                self.storage.entry(path)
                self._remember(conn, user, self._prefix + path, "starred")
            else:
                conn.execute(
                    """DELETE FROM library
                       WHERE user_id = ? AND section = 'starred' AND path = ?""",
                    (user, self._prefix + path),
                )

    def stars(self, user: str) -> set[str]:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT path FROM library WHERE user_id = ? AND section = 'starred'",
                (user,),
            )
            return {
                row[0].removeprefix(self._prefix)
                for row in rows
                if row[0].startswith(self._prefix)
            }

    def view(self, user: str, section: str) -> dict:
        if section not in _LIMITS:
            raise StorageError(400, "Invalid library section.")
        with self._connection() as conn:
            rows = conn.execute(
                """SELECT item.path, star.path IS NOT NULL FROM library item
                   LEFT JOIN library star ON star.user_id = item.user_id
                       AND star.path = item.path AND star.section = 'starred'
                   WHERE item.user_id = ? AND item.section = ?
                   ORDER BY item.touched DESC, item.rowid DESC""",
                (user, section),
            ).fetchall()

        entries: list[dict] = []
        deadline = time.monotonic() + 3
        for path, starred in rows:
            if not path.startswith(self._prefix):
                continue
            path = path.removeprefix(self._prefix)
            if time.monotonic() > deadline:
                return {"entries": entries, "truncated": True}
            try:
                entry = self.storage.entry(path)
            except StorageError as exc:
                if exc.status in (400, 403, 404):
                    continue  # An external writer may have removed or changed it.
                raise
            if section == "starred" or entry["kind"] == "file":
                entries.append({**entry, "starred": bool(starred)})
        return {"entries": entries, "truncated": False}

    def move(self, path: str, destination: str) -> None:
        """Follow a successful storage move for all users in one transaction."""
        path = self._prefix + path
        destination = self._prefix + destination
        with self._connection() as conn:
            # Clear any obsolete metadata left by an external deletion.
            conn.execute(
                "DELETE FROM library WHERE " + _SUBTREE, {"source": destination}
            )
            conn.execute(
                """UPDATE library SET path = :destination || substr(path, length(:source) + 1)
                   WHERE """
                + _SUBTREE,
                {"source": path, "destination": destination},
            )

    def delete(self, path: str) -> None:
        with self._connection() as conn:
            conn.execute(
                "DELETE FROM library WHERE " + _SUBTREE, {"source": self._prefix + path}
            )
