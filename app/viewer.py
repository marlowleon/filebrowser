"""Read-only, location-scoped document and media previews."""

import json
import os
import re
import socket
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from io import BufferedReader
from pathlib import PurePosixPath

from fastapi import HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from . import office
from .auth import audit
from .library import Library
from .scan_client import check_peer

SOCKET = "/run/preview/worker.sock"
BLOCK = 32768
_VIDEO = frozenset(
    [
        "mp4",
        "mov",
        "m4v",
        "3gp",
        "3g2",
        "mkv",
        "webm",
        "avi",
        "wmv",
        "flv",
        "mpg",
        "mpeg",
        "m2ts",
        "mts",
        "vob",
        "ogv",
        "hevc",
        "h265",
        "h264",
        "mjpeg",
    ]
)
_AUDIO = frozenset(
    [
        "mp3",
        "aac",
        "m4a",
        "mp2",
        "ac3",
        "eac3",
        "dts",
        "wma",
        "flac",
        "wav",
        "aiff",
        "aif",
        "ape",
        "wv",
        "amr",
        "caf",
        "ogg",
        "oga",
        "opus",
        "weba",
    ]
)
_TYPES = {
    "video": "video/webm",
    "audio": "audio/mpeg",
    "heic": "image/jpeg",
    "pdf": "image/jpeg",
}
_ERRORS = {
    400: "Invalid preview request.",
    413: "This file is too large to convert for preview.",
    422: "Unable to open this file. It may be damaged, unsupported or password protected.",
    429: "The preview service is busy. Try again in a moment.",
    503: "The preview service is unavailable. Try again in a moment.",
}


def resources() -> Iterator[ExitStack]:
    # FastAPI finalizes the dependency even if a stream is abandoned before
    # its first chunk. Closing the socket also cancels the worker's encoder.
    with ExitStack() as stack:
        yield stack


def _worker(
    stack: ExitStack,
    fd: int,
    op: str,
    page: int,
    start: float,
    sheet: int = 1,
    column: int = 1,
):
    conn = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
    conn.settimeout(2)
    conn.connect(SOCKET)
    check_peer(conn)
    fields = {"op": op, "page": page, "start": start}
    if op in office.EXCEL:
        fields.update(sheet=sheet, column=column)
    data = json.dumps(fields, allow_nan=False)
    message = data.encode() + b"\n"
    if socket.send_fds(conn, [message], [fd]) != len(message):
        raise ValueError
    conn.shutdown(socket.SHUT_WR)
    conn.settimeout(22)
    reader = stack.enter_context(conn.makefile("rb"))
    line = reader.readline(1025)
    if len(line) > 1024 or not line.endswith(b"\n"):
        raise ValueError
    header = json.loads(line)
    if not isinstance(header, dict) or type(header.get("status")) is not int:
        raise ValueError
    status = header["status"]
    if status in _ERRORS:
        raise HTTPException(status, _ERRORS[status])
    if status != 200:
        raise ValueError
    return header, reader


def _info(header: dict) -> JSONResponse:
    duration = header.get("duration")
    if (
        not isinstance(duration, (int, float))
        or isinstance(duration, bool)
        or not 0 <= duration <= 604800
    ):
        raise ValueError
    result: dict[str, str | float] = {"duration": duration}
    for key in ("audio", "video"):
        name = header.get(key)
        if not isinstance(name, str) or not re.fullmatch("[a-zA-Z0-9_.-]{0,64}", name):
            raise ValueError
        result[key] = name
    return JSONResponse(result)


def _stream(reader: BufferedReader, authorized: Callable[[], bool]):
    try:
        while authorized() and (chunk := reader.read1(256 * 1024)):
            if not authorized():
                return
            yield chunk
    except OSError:
        return


def _grid(reader: BufferedReader, sheet: int, page: int, column: int) -> Response:
    """Only return a bounded grid of strings and navigation metadata."""
    data = reader.read(office.GRID_LIMIT + 1)
    if len(data) > office.GRID_LIMIT:
        raise ValueError
    grid = json.loads(data)
    if not isinstance(grid, dict) or grid.get("status") != 200:
        raise ValueError
    names, rows = grid.get("sheets"), grid.get("rows")
    if (
        not isinstance(names, list)
        or not sheet <= len(names) <= office.MAX_SHEETS
        or not all(isinstance(name, str) and 0 < len(name) <= 255 for name in names)
        or not isinstance(rows, list)
        or not 1 <= len(rows) <= office.ROWS
        or not isinstance(rows[0], list)
        or not 1 <= len(rows[0]) <= office.COLUMNS
        or not all(
            isinstance(row, list)
            and len(row) == len(rows[0])
            and all(isinstance(cell, str) and len(cell) <= 32768 for cell in row)
            for row in rows
        )
    ):
        raise ValueError
    pages, columns = grid.get("pages"), grid.get("columns")
    if (
        type(pages) is not int
        or not page <= pages <= office.ROW_PAGES
        or type(columns) is not int
        or not column <= columns <= office.COLUMN_PAGES
        or (page - 1) * office.ROWS + len(rows) > office.MAX_ROW
    ):
        raise ValueError
    return JSONResponse(
        {
            "sheets": names,
            "sheet": sheet,
            "page": page,
            "pages": pages,
            "column": column,
            "columns": columns,
            "rows": rows,
            "startRow": (page - 1) * office.ROWS + 1,
            "startColumn": (column - 1) * office.COLUMNS + 1,
        }
    )


def _convert(
    stack: ExitStack,
    fd: int,
    op: str,
    page: int,
    start: float,
    authorized,
    sheet: int,
    column: int,
) -> Response:
    try:
        header, reader = _worker(stack, fd, op, page, start, sheet, column)
        if op in office.EXCEL:
            return _grid(reader, sheet, page, column)
        if op == "info":
            return _info(header)
        media = _TYPES["pdf" if op in office.WORD else op]
        if op in {"video", "audio"}:
            return StreamingResponse(_stream(reader, authorized), media_type=media)
        pages = header.get("pages", 1)
        if type(pages) is not int or not page <= pages <= 10000:
            raise ValueError
        limit = 16 * 1024 * 1024
        data = reader.read(limit + 1)
        if (
            len(data) > limit
            or not data.startswith(b"\xff\xd8")
            or not data.endswith(b"\xff\xd9")
        ):
            raise ValueError
        return Response(data, media_type=media, headers={"X-Preview-Pages": str(pages)})
    except (OSError, ValueError, RecursionError) as exc:
        raise HTTPException(503, _ERRORS[503]) from exc


def _block(fd: int, size: int, page: int) -> Response:
    # Never serve user-controlled markup as a document. The viewer renders
    # plain text and hexadecimal bytes using textContent only.
    pages = max(1, (size + BLOCK - 1) // BLOCK)
    if page > pages:
        raise HTTPException(400, "No such section.")
    # Include a short lookahead so the UI can finish a UTF-8 code point
    # split at a section boundary. Hex view uses the exact block only.
    data = os.pread(fd, BLOCK + 3, (page - 1) * BLOCK)
    end = BLOCK
    while end < len(data) and data[end] & 0xC0 == 0x80:
        end += 1
    return Response(
        data[:end],
        media_type="application/octet-stream",
        headers={"Content-Disposition": "attachment", "X-Preview-Pages": str(pages)},
    )


def serve(
    request: Request,
    path: str,
    library: Library,
    stack: ExitStack,
    authorized: Callable[[], bool],
    op: str,
    page: int,
    start: float,
    sheet: int = 1,
    column: int = 1,
) -> Response:
    ext = PurePosixPath(path).suffix.lower().lstrip(".")
    if not (
        op == "bytes"
        or (op == "word" and ext in office.WORD)
        or (op == "sheet" and ext in office.EXCEL)
        or (op == "pdf" and ext == "pdf")
        or (op == "heic" and ext in {"heic", "heif", "hif"})
        or (op in {"video", "info"} and ext in _VIDEO)
        or (op in {"audio", "info"} and ext in _AUDIO)
    ):
        raise HTTPException(415, "Unsupported file type for this preview.")
    if (
        page < 1
        or (op != "bytes" and page > (office.ROW_PAGES if op == "sheet" else 10000))
        or (page != 1 and op not in {"bytes", "pdf", "word", "sheet"})
        or not 1 <= sheet <= office.MAX_SHEETS
        or not 1 <= column <= office.COLUMN_PAGES
        or (op != "sheet" and (sheet != 1 or column != 1))
    ):
        raise HTTPException(400, "Invalid page.")
    if not 0 <= start <= 604800 or (start and op not in {"video", "audio"}):
        raise HTTPException(400, "Invalid playback position.")

    user = request.state.session.user
    with library.storage.open_file(path) as file:
        if not authorized():
            raise HTTPException(401, "Please sign in again.")
        fd = file.fileno()
        size = os.fstat(fd).st_size
        if op == "bytes":
            result = _block(fd, size, page)
        else:
            document = op in {"word", "sheet"}
            if (
                (op == "pdf" and size > 256 << 20)
                or (op == "heic" and size > 64 << 20)
                or (document and size > office.INPUT_LIMIT)
            ):
                raise HTTPException(413, _ERRORS[413])
            result = _convert(
                stack,
                fd,
                ext if document else op,
                page,
                start,
                authorized,
                sheet,
                column,
            )
    if not authorized():
        raise HTTPException(401, "Please sign in again.")
    if op != "info" and page == sheet == column == 1 and not start:
        library.record(user, path)
        if not authorized():
            raise HTTPException(401, "Please sign in again.")
    audit("preview." + op, user, request.state.location.id + "/" + path)
    return result
