"""One-process session store. A restart invalidates all session and flow cookies."""

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs

from argon2 import PasswordHasher, Type, extract_parameters
from argon2.exceptions import VerifyMismatchError
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import RedirectResponse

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
        if self.mode != "local":
            from openid_tool import config_from_env

            self.provider = config_from_env()
            self.writers = subjects("OIDC_WRITERS")
            self.readers = subjects("OIDC_READERS")
            if (
                self.provider is None
                or not (self.writers or self.readers)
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
    ) -> None:
        key = secrets.token_urlsafe(32)
        identity = (
            ["oidc", self.provider.issuer, self.provider.client_id, sub]
            if sub
            else ["local", self.username]
        )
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

    def local(
        self, request: Request, response: Response, fields: dict, change: bool = False
    ):
        if self.mode == "oidc" or (change and not request.state.session.local):
            raise HTTPException(403, "Local sign-in unavailable.")
        self.throttle(request)
        password = fields.get("password")
        name = self.username if change else fields.get("username")
        if not isinstance(password, str) or not 1 <= len(password) <= 512:
            raise HTTPException(400, "Enter a valid password.")
        if not self.verify_lock.acquire(blocking=False):
            raise HTTPException(429, "Sign-in busy. Try again shortly.")
        try:
            try:
                hashed = self.file.read_text().strip()
                self.hasher.verify(hashed, password)
                if name != self.username:
                    raise VerifyMismatchError
            except VerifyMismatchError:
                audit("login.failed")
                raise HTTPException(401, "Incorrect username or password.") from None
            if change:
                new = fields.get("newPassword")
                if (
                    not isinstance(new, str)
                    or not 15 <= len(new.strip()) <= 512
                    or password == new
                ):
                    raise HTTPException(
                        400, "Choose a different password of 15–512 characters."
                    )
                temp = self.file.with_name("hash-" + secrets.token_hex(12))
                with temp.open("x") as output:
                    os.fchmod(output.fileno(), 0o600)
                    output.write(self.hasher.hash(new))
                    output.flush()
                    os.fsync(output.fileno())
                temp.replace(self.file)
                with self.lock:
                    self.sessions = {
                        k: s for k, s in self.sessions.items() if not s.local
                    }
                audit("password.changed", request.state.session.user)
            self.issue(request, response, self.username, True)
        finally:
            self.verify_lock.release()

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
                sub = claims["sub"]
                if link is not None or sub not in (self.writers | self.readers):
                    raise OIDCError
                response = RedirectResponse("/", 303)
                label = claims.get("preferred_username")
                if (
                    not isinstance(label, str)
                    or not label.isprintable()
                    or not label.strip()
                ):
                    label = "OpenID user"
                self.issue(
                    request,
                    response,
                    label,
                    sub in self.writers,
                    sub,
                    claims.get("sid", ""),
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
