"""One-process session store. A restart invalidates all session and flow cookies."""

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs

from argon2 import PasswordHasher, Type, extract_parameters
from argon2.exceptions import VerifyMismatchError
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import RedirectResponse

from .accounts import Account, Accounts, Grant

COOKIE = "__Host-filebrowser"
LIFETIME = 8 * 3600
IDLE = 1800


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def session_key(request: Request, token: str | None = None) -> str:
    """Bind a cookie to the exact validated host that issued it."""
    if token is None:
        token = request.cookies.get(COOKIE, "")
    return digest(json.dumps([request.headers["host"], token]))


def audit(event: str, actor: str = "", path: str = "") -> None:
    print(
        json.dumps(
            {
                "ts": int(time.time()),
                "event": event,
                "actor": actor,
                "resource": digest(path) if path else "",
            }
        ),
        flush=True,
    )


def subjects(name: str) -> set[str]:
    values = json.loads(os.environ.get(name, "[]"))
    if not isinstance(values, list) or not all(
        isinstance(v, str) and v.strip() and v.isprintable() and len(v) <= 255
        for v in values
    ):
        raise ValueError(f"{name} must be a JSON array of subject identifiers")
    return set(values)


def display_name(claims: dict) -> str:
    for field in ("preferred_username", "name"):
        value = claims.get(field)
        if isinstance(value, str) and value.isprintable() and value.strip():
            return value.strip()[:100]
    return "OpenID user"


@dataclass
class Session:
    user: str
    name: str
    local: bool
    write: bool
    csrf: str
    created: float
    seen: float
    sub: str = ""
    sid: str = ""
    account_id: str = ""
    grants: tuple[Grant, ...] = ()
    global_role: bool = False
    managed_admin: bool = False

    @property
    def owner(self) -> bool:
        return self.local and not self.account_id

    @property
    def admin(self) -> bool:
        return self.owner or self.managed_admin


def new_password(value: object) -> str:
    if not isinstance(value, str) or len(value.strip()) < 15 or len(value) > 512:
        raise HTTPException(400, "Choose a password of 15–512 characters.")
    return value


class Auth:
    def __init__(self, directory: Path, origin: str):
        self.origin = origin
        self.mode = os.environ["AUTH_MODE"]
        if self.mode not in {"local", "oidc", "both"}:
            raise ValueError("Set AUTH_MODE to local, oidc or both")
        self.sessions: dict[str, Session] = {}
        self.attempts: deque[tuple[float, str]] = deque()
        self.lock = threading.Lock()
        self.verify_lock = threading.Lock()
        self.hasher = PasswordHasher()
        self.username = os.environ.get("LOCAL_USERNAME", "admin")
        self.file = directory / "hash"
        if self.mode != "oidc":
            params = extract_parameters(self.file.read_text().strip())
            if (
                params.type != Type.ID
                or params.memory_cost < 19456
                or params.time_cost < 2
                or not self.username.strip()
                or not self.username.isprintable()
            ):
                raise ValueError("Check local login configuration")
        # Keep the original administrator's name reserved even in OpenID-only mode.
        self.accounts = Accounts(directory, self.username)
        if self.mode != "local":
            from openid_tool import config_from_env

            self.provider = config_from_env()
            registration = os.getenv("OIDC_AUTO_REGISTER", "false")
            if registration not in {"true", "false"}:
                raise ValueError("Set OIDC_AUTO_REGISTER to true or false")
            self.auto_register = registration == "true"
            self.writers = subjects("OIDC_WRITERS")
            self.readers = subjects("OIDC_READERS")
            if (
                self.provider is None
                or (
                    self.mode == "oidc"
                    and not (self.writers or self.readers or self.auto_register)
                )
                or self.writers.intersection(self.readers)
            ):
                raise ValueError(
                    "Check provider settings and disjoint subject allowlists"
                )

    def throttle(self, request: Request) -> None:
        now = time.monotonic()
        peer = request.client.host if request.client else ""
        with self.lock:
            while self.attempts and self.attempts[0][0] <= now - 60:
                self.attempts.popleft()
            if (
                len(self.attempts) >= 60
                or sum(ip == peer for _, ip in self.attempts) >= 10
            ):
                raise HTTPException(
                    429, "Too many sign-in attempts. Try again in one minute."
                )
            self.attempts.append((now, peer))

    def current(self, request: Request) -> Session | None:
        key = session_key(request)
        now = time.monotonic()
        with self.lock:
            sess = self.sessions.get(key)
            if sess and (now - sess.seen >= IDLE or now - sess.created >= LIFETIME):
                del self.sessions[key]
                return None
            if sess:
                sess.seen = now
            return sess

    def issue(
        self,
        request: Request,
        response: Response,
        name: str,
        write: bool,
        sub: str = "",
        sid: str = "",
        account: Account | None = None,
    ) -> None:
        key = secrets.token_urlsafe(32)
        identity = (
            ["oidc", self.provider.issuer, self.provider.client_id, sub]
            if sub
            else ["local", self.username]
        )
        if account:
            identity = ["managed", account.id]
            write = account.admin or any(grant.writable for grant in account.grants)
        now = time.monotonic()
        session = Session(
            digest(json.dumps(identity)),
            name[:100],
            not sub,
            write,
            secrets.token_urlsafe(32),
            now,
            now,
            sub,
            sid,
            account.id if account else "",
            account.grants if account else (),
            global_role=bool(sub)
            and account is None
            and (sub in self.writers or sub in self.readers),
            managed_admin=bool(account and account.admin),
        )
        with self.lock:
            self.sessions.pop(session_key(request), None)
            while len(self.sessions) >= 1024:
                del self.sessions[next(iter(self.sessions))]
            self.sessions[session_key(request, key)] = session
        response.set_cookie(
            COOKIE, key, secure=True, httponly=True, samesite="lax", max_age=LIFETIME
        )
        audit("login.local" if not sub else "login.oidc", session.user)

    @contextmanager
    def credential_check(self):
        # Serialize Argon2 work and permission updates with session issuance.
        if not self.verify_lock.acquire(blocking=False):
            raise HTTPException(429, "Sign-in busy. Try again shortly.")
        try:
            yield
        finally:
            self.verify_lock.release()

    def revoke_account(self, key: str) -> None:
        # The bootstrap admin has no managed account ID. Environment-defined
        # OpenID roles also lack an ID and have their own logout mechanism.
        with self.lock:
            self.sessions = {
                k: s
                for k, s in self.sessions.items()
                if s.account_id != key or (not key and not s.owner)
            }

    def local(
        self, request: Request, response: Response, fields: dict, change: bool = False
    ):
        current = request.state.session
        if self.mode == "oidc" or (change and (not current or not current.local)):
            raise HTTPException(403, "Local sign-in unavailable.")
        self.throttle(request)
        password = fields.get("password")
        name = fields.get("username")
        if change:
            name = self.username if current.owner else current.name
        if not isinstance(password, str) or not 1 <= len(password) <= 512:
            raise HTTPException(400, "Enter a valid password.")
        with self.credential_check():
            if change and self.current(request) is not current:
                raise HTTPException(401, "Please sign in again.")
            account = self.accounts.find(name) if isinstance(name, str) else None
            if change and (account.id if account else "") != current.account_id:
                raise HTTPException(401, "Please sign in again.")
            # Do the same password work for unknown or disabled accounts.
            hashed = account.password_hash if account else self.file.read_text().strip()
            try:
                self.hasher.verify(hashed, password)
                if (account and not account.enabled) or (
                    not account and name != self.username
                ):
                    raise VerifyMismatchError
            except VerifyMismatchError:
                audit("login.failed")
                raise HTTPException(401, "Incorrect username or password.") from None
            if change:
                new = new_password(fields.get("newPassword"))
                if new == password:
                    raise HTTPException(400, "Choose a different password.")
                new_hash = self.hasher.hash(new)
                if account:
                    self.accounts.create_or_update(
                        account.username,
                        True,
                        new_hash,
                        account.grants,
                        account,
                        admin=account.admin,
                    )
                else:
                    temp = self.file.with_name("hash-" + secrets.token_hex(12))
                    with temp.open("x") as output:
                        os.fchmod(output.fileno(), 0o600)
                        output.write(new_hash)
                        output.flush()
                        os.fsync(output.fileno())
                    temp.replace(self.file)
                self.revoke_account(current.account_id)
                audit("password.changed", current.user)
            self.issue(
                request,
                response,
                account.username if account else self.username,
                True,
                account=account,
            )

    def logout(self, request: Request, response: Response) -> dict:
        with self.lock:
            self.sessions.pop(session_key(request), None)
        response.delete_cookie(COOKIE, secure=True, httponly=True, samesite="lax")
        session = request.state.session
        audit("logout", session.user)
        if not session.local:
            from openid_tool import OIDCError

            try:
                return {"url": self.provider.logout_url(self.origin + "/") or "/"}
            except OIDCError:
                pass
        return {"url": "/"}

    def register_oidc(self, app: FastAPI) -> None:
        if self.mode == "local":
            return
        from openid_tool import OIDCError

        replay: dict[str, int] = {}

        @app.get("/auth/oidc")
        def begin(request: Request):
            self.throttle(request)
            try:
                return self.provider.begin()
            except OIDCError:
                return RedirectResponse("/?signin=failed", 303)

        @app.get("/auth/callback")
        def callback(request: Request):
            self.throttle(request)
            try:
                claims, link = self.provider.finish(request)
                sub = claims.get("sub")
                if (
                    link is not None
                    or not isinstance(sub, str)
                    or not sub.isascii()
                    or not sub.isprintable()
                    or not sub.strip()
                    or len(sub) > 255
                ):
                    raise OIDCError
                listed = sub in self.writers or sub in self.readers
                label = display_name(claims)
                response = RedirectResponse("/", 303)
                # Complete external verification before taking this lock. Keep
                # lookup and session issuance atomic with admin revocations.
                with self.verify_lock:
                    account, created = self.accounts.openid(
                        self.provider.issuer,
                        self.provider.client_id,
                        sub,
                        label,
                        register=self.auto_register and not listed,
                    )
                    if account:
                        if not account.enabled:
                            raise OIDCError
                        if created:
                            audit("oidc.registered", path=account.id)
                    elif not listed:
                        raise OIDCError
                    self.issue(
                        request,
                        response,
                        account.username if account else label,
                        sub in self.writers,
                        sub,
                        claims.get("sid", ""),
                        account,
                    )
            except OIDCError:
                audit("oidc.denied")
                response = RedirectResponse("/?signin=failed", 303)
            return self.provider.clear_flow(response)

        @app.post("/auth/logout/backchannel")
        def backchannel(request: Request):
            self.throttle(request)
            try:
                if (
                    request.headers.get("content-type", "").split(";")[0]
                    != "application/x-www-form-urlencoded"
                ):
                    raise ValueError
                params = parse_qs(
                    request.state.body.decode("ascii"),
                    strict_parsing=True,
                    keep_blank_values=True,
                    max_num_fields=1,
                )
                claims = self.provider.validate_logout_token(params["logout_token"][0])
            except (OIDCError, ValueError, KeyError):
                raise HTTPException(400, "Invalid logout request.") from None
            now = time.time()
            event = digest(claims["jti"])
            with self.lock:
                for key in [k for k, exp in replay.items() if exp < now]:
                    del replay[key]
                if event not in replay:
                    if len(replay) >= 4096:
                        raise HTTPException(429, "Retry later.")
                    replay[event] = claims["exp"] + 30
                    self.sessions = {
                        k: s
                        for k, s in self.sessions.items()
                        if s.local
                        or claims.get("sub", s.sub) != s.sub
                        or claims.get("sid", s.sid) != s.sid
                    }
            return Response(status_code=200)


def valid_csrf(request: Request, session: Session) -> bool:
    token = request.headers.get("x-csrf-token", "")
    return token.isascii() and hmac.compare_digest(token, session.csrf)
