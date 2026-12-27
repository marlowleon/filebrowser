"""Managed accounts in private application state, separate from the bootstrap admin."""

import json
import re
import secrets
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path

from fastapi import HTTPException

_USERNAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_CONFLICT = "This account has changed. Reopen Users and try again."
_USERS = """
    SELECT id, username, enabled, revision, grants, password_hash, '' AS issuer, '' AS subject, admin
      FROM accounts
    UNION ALL
    SELECT id, username, enabled, revision, grants, '' AS password_hash, issuer, subject, admin
      FROM oidc_accounts
"""


@dataclass(frozen=True)
class Grant:
    location: str
    path: str
    writable: bool
    identity: str

    def public(self) -> dict:
        return {"location": self.location, "path": self.path, "writable": self.writable}


@dataclass(frozen=True)
class Account:
    id: str
    username: str
    enabled: bool
    revision: int
    grants: tuple[Grant, ...]
    password_hash: str = field(repr=False)
    issuer: str = ""
    subject: str = ""
    admin: bool = False

    def public(self) -> dict:
        info = {
            "id": self.id,
            "username": self.username,
            "enabled": self.enabled,
            "admin": self.admin,
            "revision": self.revision,
            "grants": [grant.public() for grant in self.grants],
        }
        if self.issuer:
            info["oidc"] = {"issuer": self.issuer, "subject": self.subject}
        return info


def _account(row: sqlite3.Row) -> Account:
    return Account(
        row["id"],
        row["username"],
        bool(row["enabled"]),
        row["revision"],
        tuple(Grant(**item) for item in json.loads(row["grants"])),
        row["password_hash"],
        row["issuer"],
        row["subject"],
        row["admin"] == 1,
    )


class Accounts:
    def __init__(self, directory: Path, admin: str):
        self.db = directory / "accounts.db"
        self.admin = admin
        with suppress(FileExistsError):
            self.db.touch(mode=0o600, exist_ok=False)
        info = self.db.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o077:
            raise ValueError("Use a private accounts database file.")
        with self._connection() as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS accounts (
                   id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                   password_hash TEXT NOT NULL, enabled INTEGER NOT NULL,
                   revision INTEGER NOT NULL, grants TEXT NOT NULL
                )"""
            )
            # A separate namespace keeps provider labels out of password lookup
            # and permits a rollback without changing the local account schema.
            conn.execute(
                """CREATE TABLE IF NOT EXISTS oidc_accounts (
                   id TEXT PRIMARY KEY, issuer TEXT NOT NULL, client_id TEXT NOT NULL,
                   subject TEXT NOT NULL, username TEXT NOT NULL, enabled INTEGER NOT NULL,
                   revision INTEGER NOT NULL, grants TEXT NOT NULL,
                   UNIQUE (issuer, client_id, subject)
                )"""
            )
            # The same migration applies to new databases and existing deployments.
            # Every pre-existing account and first OpenID sign-in starts as a user.
            conn.execute("BEGIN IMMEDIATE")
            for table in ("accounts", "oidc_accounts"):
                columns = conn.execute(f"PRAGMA table_info({table})")
                if "admin" not in {column["name"] for column in columns}:
                    conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN admin INTEGER NOT NULL "
                        "DEFAULT 0 CHECK (admin IN (0, 1))"
                    )
        if admin and self.find(admin):
            raise ValueError("LOCAL_USERNAME conflicts with a managed account.")

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        try:
            with closing(sqlite3.connect(self.db)) as conn, conn:
                conn.row_factory = sqlite3.Row
                yield conn
        except sqlite3.IntegrityError:
            raise HTTPException(409, "That username is already in use.") from None
        except sqlite3.Error:
            raise HTTPException(503, "Account storage unavailable.") from None

    def users(self) -> list[Account]:
        with self._connection() as conn:
            return [
                _account(row) for row in conn.execute(_USERS + " ORDER BY username")
            ]

    def find(self, username: str) -> Account | None:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT *, '' AS issuer, '' AS subject FROM accounts WHERE username=?",
                (username,),
            ).fetchone()
            return _account(row) if row else None

    def openid(
        self, issuer: str, client_id: str, subject: str, label: str, *, register: bool
    ) -> tuple[Account | None, bool]:
        """Resolve an already verified identity. A repeat sign-in never resets grants."""
        identity = (issuer, client_id, subject)
        with self._connection() as conn:
            created = False
            if register:
                created = (
                    conn.execute(
                        """INSERT INTO oidc_accounts
                       (id, issuer, client_id, subject, username, enabled, revision, grants)
                       VALUES (?, ?, ?, ?, ?, 1, 1, '[]')
                       ON CONFLICT (issuer, client_id, subject) DO NOTHING""",
                        ("oidc-" + secrets.token_hex(16), *identity, label),
                    ).rowcount
                    == 1
                )
            row = conn.execute(
                """SELECT *, '' AS password_hash FROM oidc_accounts
                   WHERE issuer=? AND client_id=? AND subject=?""",
                identity,
            ).fetchone()
            return (_account(row) if row else None), created

    def existing(self, fields: dict) -> Account:
        key, revision = fields.get("id"), fields.get("revision")
        if not isinstance(key, str) or type(revision) is not int:
            raise HTTPException(400, "Select an account and its current revision.")
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM (" + _USERS + ") WHERE id=?", (key,)
            ).fetchone()
        if not row or revision != row["revision"]:
            raise HTTPException(409, _CONFLICT)
        return _account(row)

    def create_or_update(
        self,
        username: str,
        enabled: bool,
        password_hash: str,
        grants: tuple[Grant, ...],
        previous: Account | None,
        *,
        admin: bool,
    ) -> str:
        if previous and previous.username != username:
            raise HTTPException(400, "Usernames cannot be changed.")
        if type(enabled) is not bool or type(admin) is not bool:
            raise HTTPException(400, "Invalid account settings.")
        data = json.dumps([asdict(grant) for grant in grants])
        if previous and previous.issuer:
            if password_hash:
                raise HTTPException(400, "OpenID accounts cannot have local passwords.")
            with self._connection() as conn:
                changed = conn.execute(
                    """UPDATE oidc_accounts SET enabled=?, grants=?, admin=?, revision=revision+1
                       WHERE id=? AND revision=?""",
                    (enabled, data, admin, previous.id, previous.revision),
                )
                if changed.rowcount != 1:
                    raise HTTPException(409, _CONFLICT)
                return previous.id
        if not isinstance(username, str) or not _USERNAME.fullmatch(username):
            raise HTTPException(
                400,
                "Use a username of 1–64 letters, digits, dots, underscores or hyphens, starting with a letter or digit.",
            )
        if self.admin and username.casefold() == self.admin.casefold():
            raise HTTPException(409, "That username is already in use.")
        if not password_hash:
            raise HTTPException(400, "Invalid account settings.")
        with self._connection() as conn:
            if previous is None:
                key = secrets.token_hex(16)
                conn.execute(
                    """INSERT INTO accounts (id,username,password_hash,enabled,revision,grants,admin)
                       VALUES (?,?,?,?,1,?,?)""",
                    (key, username, password_hash, enabled, data, admin),
                )
                return key
            changed = conn.execute(
                """UPDATE accounts SET enabled=?, password_hash=?, grants=?, admin=?, revision=revision+1
                   WHERE id=? AND revision=?""",
                (enabled, password_hash, data, admin, previous.id, previous.revision),
            )
            if changed.rowcount != 1:
                raise HTTPException(409, _CONFLICT)
            return previous.id

    def delete(self, previous: Account) -> None:
        with self._connection() as conn:
            if (
                conn.execute(
                    "DELETE FROM oidc_accounts WHERE id=? AND revision=?"
                    if previous.issuer
                    else "DELETE FROM accounts WHERE id=? AND revision=?",
                    (previous.id, previous.revision),
                ).rowcount
                != 1
            ):
                raise HTTPException(409, _CONFLICT)
