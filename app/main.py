"""HTTPS-only file service with separate offline scan and preview workers."""

import asyncio
import json
import os
import threading
from contextlib import ExitStack, asynccontextmanager, contextmanager, nullcontext
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
from typing import Annotated, TypeAlias
from urllib.parse import quote, urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.concurrency import contextmanager_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool as offload
from starlette.requests import ClientDisconnect

from . import inline, scan_client, viewer
from .accounts import Account
from .auth import Auth, Session, audit, new_password, valid_csrf
from .library import Library
from .locations import accessible, locations, validate_grants
from .storage import Storage, StorageError

MIB = 1024 * 1024
WEB = Path(__file__).parent / "web"
HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
    "font-src 'self'; img-src 'self' blob:; media-src 'self'; connect-src 'self'; base-uri 'none'; "
    "frame-ancestors 'none'; form-action 'self'; object-src 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Strict-Transport-Security": "max-age=31536000",
    "Permissions-Policy": "camera=(self), microphone=(), geolocation=()",
}


def problem(code: int, message: str) -> JSONResponse:
    return JSONResponse({"detail": message}, status_code=code, headers=HEADERS)


def length(request: Request, limit: int) -> int:
    value = request.headers.get("content-length", "")
    if (
        not value.isascii()
        or not value.isdecimal()
        or len(value) > 12
        or "transfer-encoding" in request.headers
    ):
        raise HTTPException(411, "A valid content length is required.")
    if int(value) > limit:
        raise HTTPException(413, "File or request exceeds the size limit.")
    return int(value)


async def read(request: Request, limit: int) -> bytes:
    expected = length(request, limit)
    async with asyncio.timeout(60):
        body = await request.body()
    if len(body) != expected:
        raise HTTPException(400, "Incomplete request.")
    return body


def parse(raw: bytes | str) -> dict:
    try:
        body = json.loads(raw)
        if isinstance(body, dict):
            json.dumps(body, ensure_ascii=False, allow_nan=False).encode()
            return body
    except (ValueError, RecursionError):
        pass
    raise HTTPException(400, "Invalid request.")


@contextmanager
def capacity(slots: threading.BoundedSemaphore):
    if not slots.acquire(blocking=False):
        raise HTTPException(429, "Service busy. Try again in a moment.")
    try:
        yield
    finally:
        slots.release()


def create_app(
    root: Path = Path("/files"),
    state: Path = Path("/auth"),
    shares: Path = Path("/shares"),
) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    origin = os.environ["APP_URL"].rstrip("/")
    target = urlsplit(origin)
    if (
        not target.hostname
        or target.username is not None
        or target.port == 0
        or not origin.isascii()
        or "\\" in origin
        or origin != "https://" + target.netloc
    ):
        raise ValueError("APP_URL must be a single HTTPS origin")
    auth = Auth(state, origin)
    lan_host = None
    if lan_ip := os.getenv("LAN_LOGIN_IP"):
        address = IPv4Address(lan_ip)
        if not any(
            address in IPv4Network(network)
            for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
        ):
            raise ValueError("LAN_LOGIN_IP must be a private IPv4 address.")
        if auth.mode != "oidc":
            lan_host = f"{address}:5555"
    roots = locations(root, state, shares)
    max_upload = int(os.environ.get("MAX_UPLOAD_MIB", "1024")) * MIB
    if not MIB <= max_upload <= 102400 * MIB:
        raise ValueError("Set MAX_UPLOAD_MIB between 1 and 102400")
    remote_slots = threading.BoundedSemaphore(16)
    scanner = threading.BoundedSemaphore(1)
    uploads = threading.BoundedSemaphore(4)
    auth.register_oidc(app)
    reserved: dict[int, int] = {}

    @asynccontextmanager
    async def reserve(storage: Storage, size: int):
        # Called on the single event loop. Count all pending writes against
        # free space, even if several requests arrive at the same time.
        free = (await offload(storage.usage))["free"]
        device = storage.device
        total = reserved.get(device, 0) + size
        if total + 256 * MIB > free:
            raise HTTPException(507, "Insufficient space.")
        reserved[device] = total
        try:
            yield
        finally:
            reserved[device] -= size
            if not reserved[device]:
                del reserved[device]

    def recheck(request: Request) -> None:
        if auth.current(request) is not request.state.session:
            raise HTTPException(401, "Please sign in again.")

    async def selected_library(request: Request):
        # Bound remote operations through the end of a streamed response. Leave
        # worker threads available for local files and sign-in during NAS outages.
        access = request.state.location
        location = access.location
        remote = location.id != "local"
        with (
            capacity(remote_slots) if remote else nullcontext(),
            capacity(location.slots) if remote else nullcontext(),
        ):
            library = await offload(access.open)
            recheck(request)
            yield library

    SelectedLibrary: TypeAlias = Annotated[Library, Depends(selected_library)]

    async def authorize(request: Request) -> None:
        path = request.scope["path"]
        if path == "/healthz":
            return
        hosts = request.headers.getlist("host")
        if (
            request.scope["scheme"] != "https"
            or len(hosts) != 1
            or hosts[0] not in (target.netloc, lan_host)
            or request.scope.get("root_path")
        ):
            raise HTTPException(400, "Invalid origin.")
        # Only the canonical origin handles the provider callbacks and OAuth flow.
        request.state.mode = auth.mode if hosts[0] == target.netloc else "local"
        if hosts[0] != target.netloc and path.startswith("/auth/"):
            raise HTTPException(404, "Unknown route.")
        if path == "/auth/logout/backchannel" and request.method == "POST":
            request.state.body = await read(request, 32768)
            return
        if path.startswith("/web/") or path in ("/", "/auth/oidc", "/auth/callback"):
            return
        session = auth.current(request)
        request.state.session = session
        if session is None and path not in ("/api/login", "/api/session"):
            raise HTTPException(401, "Please sign in again.")
        admin_route = path.startswith("/api/admin/")
        if admin_route:
            if not session or not session.admin:
                raise HTTPException(403, "Administrator access required.")
        elif path not in ("/api/session", "/api/login", "/api/password", "/api/logout"):
            chosen = request.query_params.getlist("location")
            if not session or len(chosen) > 1:
                raise HTTPException(400, "Unknown storage location.")
            loc = accessible(roots, session).get(chosen[0] if chosen else "local")
            if not loc:
                raise HTTPException(400, "Unknown storage location.")
            request.state.location = loc
        if request.method != "POST":
            return
        if path == "/api/session":
            raise HTTPException(405, "Use GET for this request.")
        if (
            request.headers.getlist("origin") != ["https://" + hosts[0]]
            or request.headers.get("x-filebrowser") != "1"
            or (
                path != "/api/login"
                and (not session or not valid_csrf(request, session))
            )
        ):
            raise HTTPException(403, "Refresh this page and try again.")
        if (
            not admin_route
            and path not in ("/api/login", "/api/logout", "/api/password", "/api/star")
            and (
                not session or not session.write or not request.state.location.writable
            )
        ):
            raise HTTPException(403, "Write access required.")
        if path != "/api/upload" and not path.startswith("/api/scan/"):
            if (
                request.headers.get("content-type", "").split(";")[0]
                != "application/json"
            ):
                raise HTTPException(415, "Use JSON for this request.")
            request.state.fields = parse(
                await read(request, 262144 if admin_route else 16384)
            )

    @app.middleware("http")
    async def security(request: Request, call_next):
        try:
            await authorize(request)
            response = await call_next(request)
        except HTTPException as exc:
            return problem(exc.status_code, exc.detail)
        except (StorageError, scan_client.WorkerError) as exc:
            return problem(exc.status, exc.message)
        except (ClientDisconnect, TimeoutError):
            return problem(408, "Request timed out.")
        except Exception as exc:  # noqa: BLE001 - never log sensitive request details
            audit("failed." + type(exc).__name__)
            return problem(500, "Unable to complete this operation.")
        response.headers.update(HEADERS)
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return problem(400, "Invalid parameters.")

    @app.get("/healthz")
    def health():
        return {"ok": True}

    @app.get("/")
    def index():
        return FileResponse(WEB / "index.html")

    @app.get("/api/session")
    def profile(request: Request):
        s = request.state.session
        if not s:
            return {"mode": request.state.mode}
        locations = [loc.profile(s) for loc in accessible(roots, s).values()]
        return {
            "mode": request.state.mode,
            "name": s.name,
            "admin": s.admin,
            "local": s.local,
            "write": any(loc["writable"] for loc in locations),
            "csrf": s.csrf,
            "maxUpload": max_upload,
            "locations": locations,
        }

    @app.post("/api/login")
    def login(request: Request, response: Response):
        auth.local(request, response, request.state.fields)
        return {"ok": True}

    @app.post("/api/password")
    def change_password(request: Request, response: Response):
        auth.local(request, response, request.state.fields, change=True)
        return {"ok": True}

    @app.post("/api/logout")
    def logout(request: Request, response: Response):
        return auth.logout(request, response)

    local_only = {key for key, root in roots.items() if root.local_only}

    def visible_account(actor: Session, account: Account) -> bool:
        # A password reset must not turn a local account into a way to reach
        # private storage that the acting OpenID administrator cannot access.
        if actor.local:
            return True
        if account.admin and not account.issuer and local_only:
            return False
        return all(grant.location not in local_only for grant in account.grants)

    def editable_account(actor: Session, fields: dict) -> Account:
        account = auth.accounts.existing(fields)
        if not visible_account(actor, account):
            raise HTTPException(403, "This account has local-only access.")
        return account

    @app.get("/api/admin/users")
    def users(request: Request):
        session = request.state.session
        accounts = auth.accounts.users()
        recheck(request)
        return {
            "canManageLocalAdmins": session.local or not local_only,
            "users": [
                account.public()
                for account in accounts
                if visible_account(session, account)
            ],
            "locations": [
                {**access.profile(session), "localOnly": access.location.local_only}
                for access in accessible(roots, session).values()
            ],
        }

    @app.post("/api/admin/users")
    def save_user(request: Request):
        fields = request.state.fields
        required = {"username", "enabled", "grants"}
        editing = "id" in fields
        if editing:
            required.update({"id", "revision"})
        else:
            required.add("password")
        if not required <= fields.keys() or fields.keys() - required - {
            "password",
            "admin",
        }:
            raise HTTPException(400, "Invalid user settings.")
        session = request.state.session
        previous = editable_account(session, fields) if editing else None
        admin = fields.get("admin", previous.admin if previous else False)
        if type(admin) is not bool:
            raise HTTPException(400, "Invalid account role.")
        oidc = bool(previous and previous.issuer)
        if admin and not oidc and not session.local and local_only:
            raise HTTPException(
                403, "Local administrators have access to local-only shares."
            )
        if oidc and "password" in fields:
            raise HTTPException(400, "OpenID accounts cannot have local passwords.")
        grants = validate_grants(
            fields["grants"],
            roots,
            previous.grants if previous else (),
            oidc=oidc or not session.local,
        )
        with auth.credential_check():
            recheck(request)
            if previous and "password" not in fields:
                hashed = previous.password_hash
            else:
                hashed = auth.hasher.hash(new_password(fields.get("password")))
            key = auth.accounts.create_or_update(
                fields["username"],
                fields["enabled"],
                hashed,
                grants,
                previous,
                admin=admin,
            )
            auth.revoke_account(key)
        actor = request.state.session.user
        if admin != bool(previous and previous.admin):
            audit("user.promoted" if admin else "user.demoted", actor, key)
        if not previous:
            audit("user.created", actor, key)
        else:
            if "password" in fields:
                audit("user.password_reset", actor, key)
            if previous.enabled != fields["enabled"]:
                audit(
                    "user.enabled" if fields["enabled"] else "user.disabled", actor, key
                )
            if grants != previous.grants:
                audit("user.permissions", actor, key)
        return {"ok": True}

    @app.post("/api/admin/users/delete")
    def delete_user(request: Request):
        fields = request.state.fields
        if fields.keys() != {"id", "revision"}:
            raise HTTPException(400, "Select the account to delete.")
        with auth.credential_check():
            recheck(request)
            previous = editable_account(request.state.session, fields)
            auth.accounts.delete(previous)
            auth.revoke_account(previous.id)
        audit("user.deleted", request.state.session.user, previous.id)
        return {"ok": True}

    @app.get("/api/files")
    def files(
        request: Request,
        library: SelectedLibrary,
        path: str = "",
        q: str = "",
        section: str = "files",
    ):
        storage = library.storage
        user = request.state.session.user
        if section in {"recent", "starred", "scans"}:
            listing = library.view(user, section)
        elif section == "files":
            listing = storage.list(path, q)
            starred = library.stars(user)
            for entry in listing["entries"]:
                entry["starred"] = entry["path"] in starred
        else:
            raise HTTPException(400, "Unknown collection.")
        usage = storage.usage()
        recheck(request)
        return {**listing, "usage": usage}

    @app.api_route("/api/preview", methods=["GET", "HEAD"])
    def preview(request: Request, path: str, library: SelectedLibrary):
        return inline.serve(
            request,
            path,
            library,
            lambda: auth.current(request) is request.state.session,
        )

    @app.get("/api/view")
    def view(
        request: Request,
        path: str,
        op: str,
        library: SelectedLibrary,
        stack: Annotated[ExitStack, Depends(viewer.resources)],
        page: int = 1,
        start: float = 0,
        sheet: int = 1,
        column: int = 1,
    ):
        return viewer.serve(
            request,
            path,
            library,
            stack,
            lambda: auth.current(request) is request.state.session,
            op,
            page,
            start,
            sheet,
            column,
        )

    @app.get("/api/download")
    def download(request: Request, path: str, library: SelectedLibrary):
        user = request.state.session.user
        stream = library.storage.open_file(path)
        try:
            size = os.fstat(stream.fileno()).st_size
            recheck(request)
            library.record(user, path)
        except Exception:
            stream.close()
            raise

        async def chunks():
            try:
                while chunk := await offload(stream.read, MIB):
                    if auth.current(request) is not request.state.session:
                        return
                    yield chunk
            finally:
                await offload(stream.close)

        audit("download", user, request.state.location.id + "/" + path)
        return StreamingResponse(
            chunks(),
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": "attachment; filename*=UTF-8''"
                + quote(path.rsplit("/", 1)[-1]),
                "Content-Length": str(size),
            },
        )

    @app.post("/api/upload")
    async def upload(request: Request, path: str, library: SelectedLibrary):
        size = length(request, max_upload)
        with capacity(uploads):
            storage = library.storage
            async with (
                reserve(storage, size),
                contextmanager_in_threadpool(
                    storage.writer(path, before_publish=lambda: recheck(request))
                ) as handle,
            ):
                async with asyncio.timeout(1800):
                    async for chunk in request.stream():
                        size -= len(chunk)
                        if size < 0:
                            raise HTTPException(413, "Unexpected file size.")
                        await offload(handle.write, chunk)
                if size:
                    raise HTTPException(400, "Incomplete upload.")
                recheck(request)
            user = request.state.session.user
            await offload(library.record, user, path)
            audit("upload", user, request.state.location.id + "/" + path)
        return {"ok": True}

    @app.post("/api/{operation}")
    def modify(request: Request, operation: str, library: SelectedLibrary):
        fields = request.state.fields
        storage = library.storage
        user = request.state.session.user
        path = fields.get("path")
        if not isinstance(path, str):
            raise HTTPException(400, "Specify a path.")
        if operation == "star" and isinstance(fields.get("starred"), bool):
            library.star(user, path, fields["starred"])
        elif operation == "mkdir":
            storage.create_folder(path)
        elif operation == "move" and isinstance(fields.get("destination"), str):
            storage.move(path, fields["destination"])
            library.move(path, fields["destination"])
        elif operation == "delete":
            storage.delete(path)
            library.delete(path)
        else:
            raise HTTPException(400, "Invalid operation.")
        audit(operation, user, request.state.location.id + "/" + path)
        return {"ok": True}

    @app.post("/api/scan/{operation}")
    async def scan(
        request: Request,
        operation: str,
        library: SelectedLibrary,
        path: str = "",
    ):
        with capacity(scanner):
            storage = library.storage
            opts = parse(request.headers.get("x-scan-options", "{}"))
            preview = operation in ("detect", "render")
            data = await read(
                request, scan_client.MAX_PAGE if preview else scan_client.MAX_DOCUMENT
            )
            scan_client.validate(operation, len(data), opts)
            if not preview:
                extension = ".pdf" if operation == "pdf" else ".jpg"
                if not path.lower().endswith(extension):
                    raise HTTPException(400, "Choose a matching file extension.")
            result = await offload(scan_client.process, operation, data, opts)
            if preview:
                return Response(
                    result,
                    media_type="application/json"
                    if operation == "detect"
                    else "image/jpeg",
                )

            def publish():
                with storage.writer(
                    path, before_publish=lambda: recheck(request)
                ) as handle:
                    handle.write(result)
                library.record(request.state.session.user, path, scan=True)

            recheck(request)
            async with reserve(storage, len(result)):
                await offload(publish)
            audit(
                "scan." + operation,
                request.state.session.user,
                request.state.location.id + "/" + path,
            )
            return {"ok": True}

    app.mount("/web", StaticFiles(directory=WEB), name="web")
    return app
