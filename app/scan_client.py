"""Blocking Smart Scan client and shared Unix socket protocol.

One request per connection. Each side sends a 4-byte big-endian header
length, a UTF-8 JSON object and exactly the declared number of raw bytes.
Only primitive data crosses the boundary. Both peers validate sizes before
reading a payload. The web service needs no image-processing dependencies.
"""

import io
import json
import os
import socket
import struct
import time

SOCKET_PATH = "/run/scan/worker.sock"
MAX_PAGE = 16 * 1024 * 1024
MAX_DOCUMENT = 64 * 1024 * 1024
_MAX_HEADER = 16 * 1024
_EDIT_KEYS = {"corners", "rotation", "mode"}


class WorkerError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def check_peer(conn: socket.socket) -> None:
    identity = conn.getsockopt(
        socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII")
    )
    if struct.unpack("iII", identity)[1] != os.geteuid():
        raise PermissionError("Unexpected scan socket owner")


def _corners(points: object) -> bool:
    return (
        isinstance(points, list)
        and len(points) == 4
        and all(
            isinstance(point, list)
            and len(point) == 2
            and all(type(v) in (int, float) and 0 <= v <= 1 for v in point)
            for point in points
        )
    )


def validate(operation: str, size: int, options: dict) -> None:
    """Validate the metadata independently on each side of the socket."""
    if type(size) is not int or size < 1 or not isinstance(options, dict):
        raise WorkerError(400, "Invalid scan request.")
    if operation in ("detect", "render"):
        if size > MAX_PAGE:
            raise WorkerError(413, "Select a photo up to 16 MiB.")
        if operation == "detect" and not options:
            return
        if operation != "render" or options.keys() != _EDIT_KEYS:
            raise WorkerError(400, "Invalid preview options.")
        edits = [options]
    elif operation in ("jpeg", "pdf"):
        if size > MAX_DOCUMENT:
            raise WorkerError(413, "Select up to 64 MiB of photos.")
        if options.keys() != {"pages", "ocr"} or type(options["ocr"]) is not bool:
            raise WorkerError(400, "Invalid document options.")
        edits = options["pages"]
        if not isinstance(edits, list) or not 1 <= len(edits) <= 12:
            raise WorkerError(400, "Select 1 to 12 pages.")
        if operation == "jpeg" and (len(edits) != 1 or options["ocr"]):
            raise WorkerError(400, "A JPEG requires one page without OCR.")
        total = 0
        for page in edits:
            if not isinstance(page, dict) or page.keys() != _EDIT_KEYS | {"size"}:
                raise WorkerError(400, "Invalid page options.")
            if type(page["size"]) is not int or page["size"] < 1:
                raise WorkerError(400, "Invalid photo length.")
            if page["size"] > MAX_PAGE:
                raise WorkerError(413, "Select photos up to 16 MiB each.")
            total += page["size"]
        if total != size:
            raise WorkerError(400, "Photo lengths do not match the document.")
    else:
        raise WorkerError(400, "Unknown scan operation.")
    for edit in edits:
        if (
            not _corners(edit["corners"])
            or type(edit["rotation"]) is not int
            or edit["rotation"] not in (0, 90, 180, 270)
            or edit["mode"] not in ("original", "color", "gray", "mono")
        ):
            raise WorkerError(400, "Invalid scan corners, rotation or filter.")


def send_header(conn: socket.socket, header: dict) -> None:
    encoded = json.dumps(header, allow_nan=False, separators=(",", ":")).encode()
    if len(encoded) > _MAX_HEADER:
        raise ValueError("Scan header too large")
    conn.sendall(len(encoded).to_bytes(4, "big") + encoded)


def receive(conn: socket.socket, size: int, deadline: float) -> bytes:
    data = io.BytesIO()
    while data.tell() < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        conn.settimeout(remaining)
        chunk = conn.recv(min(size - data.tell(), 128 * 1024))
        if not chunk:
            raise ValueError("Incomplete scan frame")
        data.write(chunk)
    return data.getvalue()


def read_header(conn: socket.socket, deadline: float) -> dict:
    size = int.from_bytes(receive(conn, 4, deadline), "big")
    if not 0 < size <= _MAX_HEADER:
        raise ValueError("Invalid scan header length")
    header = json.loads(receive(conn, size, deadline).decode())
    if not isinstance(header, dict):
        raise TypeError("Invalid scan header")
    return header


def _response(conn: socket.socket, operation: str, deadline: float) -> bytes:
    header = read_header(conn, deadline)
    status, size = header.get("status"), header.get("size")
    if type(status) is not int or type(size) is not int:
        raise ValueError
    if status in (400, 413, 422) and size == 0:
        message = header.get("message")
        if (
            isinstance(message, str)
            and 0 < len(message) <= 180
            and message.isprintable()
        ):
            raise WorkerError(status, message)
    limit = {"detect": 1024, "render": MAX_PAGE, "jpeg": MAX_PAGE, "pdf": MAX_DOCUMENT}
    if (
        status != 200
        or header.keys() != {"status", "size"}
        or not 1 <= size <= limit[operation]
    ):
        raise ValueError
    payload = receive(conn, size, deadline)
    if operation == "detect":
        corners = json.loads(payload.decode())
        if _corners(corners):
            return json.dumps(corners, allow_nan=False).encode()
    elif operation == "pdf":
        if payload.startswith(b"%PDF-") and payload[-64:].rstrip().endswith(b"%%EOF"):
            return payload
    elif payload.startswith(b"\xff\xd8") and payload.endswith(b"\xff\xd9"):
        return payload
    raise ValueError("Unexpected scan response")


def process(operation: str, data: bytes, options: dict) -> bytes:
    """Run one scan. The caller owns concurrency limits and HTTP response types."""
    if not isinstance(data, bytes):
        raise WorkerError(400, "Invalid photo data.")
    validate(operation, len(data), options)
    deadline = time.monotonic() + 150
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(2)
            conn.connect(SOCKET_PATH)
            check_peer(conn)
            conn.settimeout(10)
            send_header(
                conn, {"operation": operation, "options": options, "size": len(data)}
            )
            conn.sendall(data)
            conn.shutdown(socket.SHUT_WR)
            return _response(conn, operation, deadline)
    except TimeoutError:
        raise WorkerError(504, "Smart Scan timed out. Try fewer pages.") from None
    except (OSError, TypeError, ValueError, RecursionError):
        raise WorkerError(503, "Smart Scan is unavailable. Please try again.") from None
