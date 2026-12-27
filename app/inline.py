"""Authenticated, single-range media previews over a pinned file descriptor."""

import os
import re
from collections.abc import Callable
from typing import BinaryIO
from urllib.parse import quote

from anyio import CancelScope
from fastapi import HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool as offload
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from .auth import audit
from .library import Library

_CHUNK = 256 * 1024
_MIME = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "jfif": "image/jpeg",
    "gif": "image/gif",
    "bmp": "image/bmp",
    "webp": "image/webp",
    "avif": "image/avif",
    "ico": "image/vnd.microsoft.icon",
    "mp3": "audio/mpeg",
    "wav": "audio/wav",
    "oga": "audio/ogg",
    "ogg": "audio/ogg",
    "opus": "audio/ogg",
    "m4a": "audio/mp4",
    "aac": "audio/aac",
    "flac": "audio/flac",
    "weba": "audio/webm",
    "mp4": "video/mp4",
    "m4v": "video/mp4",
    "mov": "video/quicktime",
    "webm": "video/webm",
    "ogv": "video/ogg",
    "mkv": "video/x-matroska",
}
_UNSUPPORTED = "Preview unavailable for this file. Download it instead."


def _matches(mime: str, head: bytes) -> bool:
    """Check container signatures only. The browser handles codec support."""
    match mime:
        case "image/png":
            return head.startswith(b"\x89PNG\r\n\x1a\n")
        case "image/jpeg":
            return head.startswith(b"\xff\xd8\xff")
        case "image/gif":
            return head.startswith((b"GIF87a", b"GIF89a"))
        case "image/bmp":
            return head.startswith(b"BM") and head[6:10] == b"\0" * 4
        case "image/vnd.microsoft.icon":
            return (
                head.startswith(b"\0\0\1\0") and int.from_bytes(head[4:6], "little") > 0
            )
        case "image/webp":
            return head.startswith(b"RIFF") and head[8:12] == b"WEBP"
        case "audio/wav":
            return (
                head.startswith((b"RIFF", b"RF64", b"BW64", b"RIFX"))
                and head[8:12] == b"WAVE"
            )
        case "audio/ogg" | "video/ogg":
            return head.startswith(b"OggS\0")
        case "audio/flac":
            return head.startswith(b"fLaC")
        case "audio/webm" | "video/webm" | "video/x-matroska":
            return head.startswith(b"\x1aE\xdf\xa3")
        case "audio/mpeg" | "audio/aac":
            if head.startswith((b"ID3\x02", b"ID3\x03", b"ID3\x04")):
                return True
            if mime == "audio/aac":
                return head.startswith(b"ADIF") or (
                    len(head) >= 2 and head[0] == 255 and head[1] & 0xF6 == 0xF0
                )
            # MPEG-1, 2 or 2.5 Layer III, with or without CRC protection.
            return (
                len(head) >= 2
                and head[0] == 255
                and head[1] & 0xFE in (0xFA, 0xF2, 0xE2)
            )
        case "audio/mp4" | "video/mp4" | "video/quicktime" | "image/avif":
            box = head[4:8]
            if mime == "video/quicktime" and box in (b"moov", b"wide", b"mdat"):
                return head.startswith(b"\0")
            if box != b"ftyp" or len(head) < 16:
                return False
            end = int.from_bytes(head[:4], "big")
            if not 16 <= end <= len(head) or end % 4:
                return False
            # AVIF and HEIC also use ISO base media containers. Exclude the
            # minor version at bytes 12..15 when checking compatible brands.
            brands = {head[i : i + 4] for i in range(8, end, 4) if i != 12}
            if brands & {b"avif", b"avis"}:
                return mime == "image/avif"
            return mime != "image/avif" and not brands & {
                b"heic",
                b"heix",
                b"hevc",
                b"hevx",
                b"mif1",
                b"msf1",
            }
        case _:
            return False


def _range(request: Request, size: int) -> tuple[int, int, int]:
    """Return status, inclusive start and exclusive stop. Ignore Range on HEAD."""
    values = request.headers.getlist("range")
    # We do not send validators, so an If-Range condition cannot be verified.
    if request.method != "GET" or not values or "if-range" in request.headers:
        return 200, 0, size
    invalid = HTTPException(
        416,
        "Requested byte range is unavailable.",
        headers={"Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"},
    )
    match = re.fullmatch(
        r"bytes=([0-9]{0,20})-([0-9]{0,20})", values[0].strip(), re.IGNORECASE
    )
    if len(values) != 1 or not match:
        raise invalid
    first, last = match.groups()
    if first:
        start = int(first)
        stop = min(int(last) + 1, size) if last else size
    elif last:
        start, stop = max(0, size - int(last)), size
    else:
        raise invalid
    if start >= stop:
        raise invalid
    return 206, start, stop


class _MediaStream(StreamingResponse):
    def __init__(
        self,
        stream: BinaryIO,
        length: int,
        authorized: Callable[[], bool],
        status: int,
        headers: dict[str, str],
    ):
        self.stream = stream

        async def chunks():
            remaining = length
            while remaining:
                chunk = await offload(stream.read, min(remaining, _CHUNK))
                if not chunk or not authorized():
                    return
                remaining -= len(chunk)
                yield chunk

        super().__init__(chunks(), status_code=status, headers=headers)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # A disconnect may interrupt send() before iteration even starts.
        try:
            await super().__call__(scope, receive, send)
        finally:
            with CancelScope(shield=True):
                await offload(self.stream.close)


def serve(
    request: Request, path: str, library: Library, authorized: Callable[[], bool]
) -> Response:
    name = path.rsplit("/", 1)[-1]
    mime = _MIME.get(name.rpartition(".")[2].lower()) if "." in name else None
    if not mime:
        raise HTTPException(415, _UNSUPPORTED)
    stream = library.storage.open_file(path)
    try:
        size = os.fstat(stream.fileno()).st_size
        head = os.pread(stream.fileno(), 512, 0)
        if not authorized():
            raise HTTPException(401, "Please sign in again.")
        if not _matches(mime, head):
            raise HTTPException(415, _UNSUPPORTED)
        status, start, stop = _range(request, size)
        headers = {
            "Accept-Ranges": "bytes",
            "Content-Type": mime,
            "Content-Disposition": "inline; filename*=UTF-8''" + quote(name, safe=""),
            "Content-Length": str(stop - start),
        }
        if request.method == "HEAD":
            stream.close()
            return Response(headers=headers)
        if status == 206:
            headers["Content-Range"] = f"bytes {start}-{stop - 1}/{size}"
        stream.seek(start)
        if start == 0:
            # Players request additional nonzero ranges whenever the user seeks.
            library.record(request.state.session.user, path)
        if not authorized():
            raise HTTPException(401, "Please sign in again.")
        audit(
            "preview",
            request.state.session.user,
            request.state.location.id + "/" + path,
        )
        return _MediaStream(stream, stop - start, authorized, status, headers)
    except BaseException:
        stream.close()
        raise
