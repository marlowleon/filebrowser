"""Single-job Smart Scan worker, run with no network or file storage mount."""

import json
import os
import signal
import socket
import stat
import time
from contextlib import suppress
from pathlib import Path

from app import scan_client as wire
from app import scanner


def _render(data: bytes, edit: dict) -> bytes:
    result = scanner.render(data, edit["corners"], edit["rotation"], edit["mode"])
    if len(result) > wire.MAX_PAGE:
        raise wire.WorkerError(413, "Rendered photo exceeds 16 MiB.")
    return result


def _scan(operation: str, data: bytes, options: dict) -> bytes:
    if operation == "detect":
        return json.dumps(scanner.detect(data), allow_nan=False).encode()
    if operation == "render":
        return _render(data, options)
    offset = total = 0
    pages = []
    for edit in options["pages"]:
        end = offset + edit["size"]
        page = _render(data[offset:end], edit)
        offset = end
        total += len(page)
        if total > wire.MAX_DOCUMENT:
            raise wire.WorkerError(413, "Rendered pages exceed 64 MiB.")
        pages.append(page)
    if operation == "jpeg":
        return pages[0]
    result = scanner.pdf(pages, options["ocr"])
    if len(result) > wire.MAX_DOCUMENT:
        raise wire.WorkerError(413, "PDF exceeds 64 MiB. Try fewer pages.")
    return result


def _request(conn: socket.socket) -> bytes:
    deadline = time.monotonic() + 12
    try:
        header = wire.read_header(conn, deadline)
        if header.keys() != {"operation", "size", "options"}:
            raise ValueError
        operation, size, options = (
            header["operation"],
            header["size"],
            header["options"],
        )
        wire.validate(operation, size, options)
        data = wire.receive(conn, size, deadline)
        if conn.recv(1):
            raise ValueError
    except (TypeError, ValueError, RecursionError):
        raise wire.WorkerError(400, "Invalid scan request.") from None
    return _scan(operation, data, options)


def handle(conn: socket.socket) -> None:
    wire.check_peer(conn)
    try:
        result = _request(conn)
    except wire.WorkerError as error:
        reply = {"status": error.status, "message": error.message, "size": 0}
    except scanner.ScanError as error:
        reply = {"status": 422, "message": str(error), "size": 0}
    except Exception:  # noqa: BLE001 - isolate decoder failures to this request
        # Never send native decoder diagnostics, paths or raw input to the web app.
        reply = {"status": 503, "size": 0}
    else:
        conn.settimeout(10)
        wire.send_header(conn, {"status": 200, "size": len(result)})
        conn.sendall(result)
        return
    conn.settimeout(2)
    wire.send_header(conn, reply)


def main() -> None:
    os.umask(0o077)
    address = Path(wire.SOCKET_PATH)
    with suppress(FileNotFoundError):
        existing = address.lstat()
        if not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != os.geteuid():
            raise RuntimeError("Refusing to replace unexpected socket path")
        address.unlink()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(address))
        address.chmod(0o600)
        server.listen(1)
        while True:
            conn, _ = server.accept()
            # A stuck native codec must not outlive the web request. The container
            # supervisor restarts this process if the hard deadline is reached.
            signal.alarm(145)
            try:
                with conn, suppress(OSError):
                    handle(conn)
            finally:
                signal.alarm(0)


if __name__ == "__main__":
    main()
