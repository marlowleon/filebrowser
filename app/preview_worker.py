"""Offline preview service. The web process passes one open read-only file."""

import fcntl
import json
import os
import re
import resource
import select
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Generator, Iterator
from contextlib import closing, contextmanager, suppress
from pathlib import Path

from app import office, word_preview

SOCKET_PATH = "/run/preview/worker.sock"
_MIB = 1024 * 1024
_JPEG_LIMIT = 16 * _MIB
_MAX_PAGES = 10_000
_MAX_SECONDS = 7 * 24 * 3600
_FIRST_OUTPUT = 15
_IDLE = 30
_STREAM_LIMIT = 6 * 3600
_SLOTS = threading.BoundedSemaphore(2)
_OPERATIONS = ("info", "video", "audio", "pdf", "heic", *office.WORD, *office.EXCEL)

# FFmpeg's seekable fd: protocol reads stdin directly. No URLs, secondary
# files, devices, playlists or arbitrary demuxers are needed for playback.
_DEMUXERS = (
    "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,asf,flv,mpeg,mpegts,mpegvideo,"
    "m4v,h264,hevc,mjpeg,ogg,mp3,aac,ac3,eac3,dts,flac,wav,w64,aiff,ape,wv,amr,caf"
)
_SCALE = (
    "scale='min(iw,1280)':'min(ih,720)':force_original_aspect_ratio=decrease:"
    "force_divisible_by=2:reset_sar=1"
)
# Keep each option beside its value.
# fmt: off
_INPUT = [
    "-loglevel", "error", "-cpucount", "2", "-threads", "2",
    "-max_alloc", str(128 * _MIB), "-max_pixels", "16777216",
    "-max_streams", "32", "-probesize", "8M", "-analyzeduration", "5000000",
    "-protocol_whitelist", "fd", "-format_whitelist", _DEMUXERS,
]
_OUTPUT = [
    "-i", "fd:", "-map_metadata", "-1", "-map_chapters", "-1",
    "-filter_threads", "1", "-ac", "2", "-ar", "48000",
]
_VIDEO = [
    "-map", "0:V:0", "-map", "0:a:0?", "-vf", _SCALE, "-fpsmax", "30",
    "-c:v", "libvpx", "-threads:v", "2", "-deadline", "realtime",
    "-cpu-used", "8", "-lag-in-frames", "0", "-b:v", "1800k", "-maxrate", "2500k",
    "-bufsize", "3M", "-g", "48", "-pix_fmt", "yuv420p",
    "-c:a", "libopus", "-b:a", "112k", "-cluster_time_limit", "500",
    "-live", "1", "-f", "webm",
]
_AUDIO = [
    "-map", "0:a:0", "-c:a", "libmp3lame", "-b:a", "160k",
    "-write_xing", "0", "-id3v2_version", "0", "-f", "mp3",
]
# fmt: on


class PreviewError(Exception):
    def __init__(self, status: int):
        self.status = status


def _header(status: int, **fields: object) -> bytes:
    return (
        json.dumps({"status": status, **fields}, allow_nan=False).encode("ascii")
        + b"\n"
    )


@contextmanager
def _request(conn: socket.socket) -> Iterator[tuple[int, str, int, float, int, int]]:
    peer = conn.getsockopt(
        socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII")
    )
    if struct.unpack("iII", peer)[1] != os.geteuid():
        raise PreviewError(400)
    deadline = time.monotonic() + 2
    conn.settimeout(2)
    data, fds, flags, _ = socket.recv_fds(conn, 1025, 1)
    try:
        if len(fds) != 1 or flags & socket.MSG_CTRUNC:
            raise PreviewError(400)
        fd = fds[0]
        os.set_inheritable(fd, False)
        while len(data) <= 1024:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PreviewError(400)
            conn.settimeout(remaining)
            chunk = conn.recv(1025 - len(data))
            if not chunk:
                break
            data += chunk
        if len(data) > 1024 or not data.endswith(b"\n") or data.count(b"\n") != 1:
            raise PreviewError(400)
        try:
            request = json.loads(data.decode("ascii"))
        except (ValueError, RecursionError):
            raise PreviewError(400) from None
        if not isinstance(request, dict):
            raise PreviewError(400)
        excel = request.get("op") in office.EXCEL
        keys = {"op", "page", "start"}
        if excel:
            keys.update(("sheet", "column"))
        if request.keys() != keys:
            raise PreviewError(400)
        op, page, start = request["op"], request["page"], request["start"]
        sheet, column = request.get("sheet", 1), request.get("column", 1)
        if (
            op not in _OPERATIONS
            or type(page) is not int
            or not 1 <= page <= (office.ROW_PAGES if excel else _MAX_PAGES)
            or type(sheet) is not int
            or not 1 <= sheet <= office.MAX_SHEETS
            or type(column) is not int
            or not 1 <= column <= office.COLUMN_PAGES
            or type(start) not in (float, int)
            or not 0 <= start <= _MAX_SECONDS
            or (start and op not in ("video", "audio"))
        ):
            raise PreviewError(400)
        file = os.fstat(fd)
        mode = fcntl.fcntl(fd, fcntl.F_GETFL)
        if not stat.S_ISREG(file.st_mode) or mode & (os.O_ACCMODE | os.O_PATH):
            raise PreviewError(400)
        if not file.st_size:
            raise PreviewError(422)
        limit = {"pdf": 256, "heic": 64}.get(op, 1024 * 1024)
        if file.st_size > (
            office.INPUT_LIMIT if excel or op in office.WORD else limit * _MIB
        ):
            raise PreviewError(413)
        yield fd, op, page, start, sheet, column
    finally:
        for received in fds:
            os.close(received)


def _run(
    conn: socket.socket,
    fd: int,
    command: list[str],
    deadline: float,
    *,
    stream: bool = False,
) -> Generator[bytes, None, None]:
    """Bound reads, detect full disconnect even before the first frame, and reap."""
    hard_stop = time.monotonic() + _STREAM_LIMIT
    process = subprocess.Popen(
        command,
        stdin=fd,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
        close_fds=True,
        start_new_session=True,
        env={
            "LC_ALL": "C",
            "PATH": "/usr/bin:/bin",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
        },
    )
    assert process.stdout is not None
    try:
        poll = select.poll()
        # SHUT_WR after passing the file is normal. Only a full disconnect
        # produces POLLHUP. A read/EOF check here would cancel every job.
        poll.register(conn, 0)
        poll.register(process.stdout, select.POLLIN)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PreviewError(503)
            events = poll.poll(max(1, int(remaining * 1000)))
            if not events:
                raise PreviewError(503)
            if any(key == conn.fileno() for key, _ in events):
                raise ConnectionAbortedError
            chunk = os.read(process.stdout.fileno(), 64 * 1024)
            if not chunk:
                if process.wait(timeout=1):
                    raise PreviewError(422)
                return
            yield chunk
            if stream:
                deadline = min(hard_stop, time.monotonic() + _IDLE)
    finally:
        process.stdout.close()
        if process.poll() is None:
            # Kill helper processes as well, including Writer's launcher.
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=1)


def _capture(
    conn: socket.socket,
    fd: int,
    command: list[str],
    deadline: float,
    limit: int = 64 * 1024,
) -> bytes:
    result = bytearray()
    with closing(_run(conn, fd, command, deadline)) as output:
        for chunk in output:
            if len(result) + len(chunk) > limit:
                raise PreviewError(413)
            result.extend(chunk)
    return bytes(result)


def _info(conn: socket.socket, fd: int, deadline: float) -> bytes:
    command = [
        "ffprobe",
        *_INPUT,
        "-show_entries",
        "format=duration:stream=codec_type,codec_name,duration:stream_disposition=attached_pic",
        "-of",
        "json",
        "-i",
        "fd:",
    ]
    raw = _capture(conn, fd, command, deadline)
    codecs = {"video": "", "audio": ""}
    try:
        result = json.loads(raw)
        durations = [float(result["format"].get("duration", 0))]
        for track in result["streams"]:
            kind, codec = track.get("codec_type"), track.get("codec_name", "")
            if kind not in codecs or track.get("disposition", {}).get("attached_pic"):
                continue
            if not codecs[kind] and re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", codec):
                codecs[kind] = codec
            durations.append(float(track.get("duration", 0)))
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise PreviewError(422) from None
    if not any(codecs.values()):
        raise PreviewError(422)
    duration = max((s for s in durations if 0 < s <= _MAX_SECONDS), default=0)
    return _header(200, duration=duration, **codecs)


def _video_audio(
    conn: socket.socket, fd: int, op: str, start: float, deadline: float
) -> Iterator[bytes]:
    command = ["ffmpeg", "-nostdin", *_INPUT]
    if start:
        command += ["-ss", f"{start:.6f}"]
    command += _OUTPUT
    command += _VIDEO if op == "video" else _AUDIO
    command += ["-flush_packets", "1", "pipe:1"]
    with closing(_run(conn, fd, command, deadline, stream=True)) as output:
        first = bytearray()
        for chunk in output:
            first.extend(chunk)
            # An empty WebM can still include a container header. Wait for
            # the first Cluster before committing the success status.
            if op == "video":
                if b"\x1f\x43\xb6\x75" not in first and len(first) < 65536:
                    continue
                if (
                    not first.startswith(b"\x1a\x45\xdf\xa3")
                    or b"\x1f\x43\xb6\x75" not in first
                ):
                    raise PreviewError(422)
            elif len(first) < 2:
                continue
            elif first[0] != 255 or first[1] & 0xE0 != 0xE0:
                raise PreviewError(422)
            yield _header(200)
            yield bytes(first)
            yield from output
            return
    raise PreviewError(422)


def _image(
    conn: socket.socket, fd: int, op: str, page: int, deadline: float
) -> Iterator[bytes]:
    # Both converters need a filename. /proc refers to the child's inherited
    # stdin only and does not require mounting any part of the file store.
    source = "/proc/self/fd/0"
    if op == "pdf":
        details = _capture(conn, fd, ["pdfinfo", source], deadline)
        counts = re.findall(
            rb"^Pages:[ \t]+([0-9]{1,10})[ \t]*$", details, re.MULTILINE
        )
        if len(counts) != 1 or not int(counts[0]):
            raise PreviewError(422)
        pages = int(counts[0])
        if pages > _MAX_PAGES:
            raise PreviewError(413)
        if page > pages:
            raise PreviewError(400)
        command = [
            "pdftoppm",
            "-f",
            str(page),
            "-l",
            str(page),
            "-singlefile",
            "-scale-to",
            "2200",
            "-jpeg",
            "-jpegopt",
            "quality=88",
            source,
        ]
        jpeg = _capture(conn, fd, command, deadline, _JPEG_LIMIT)
    else:
        pages = 1
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            target = Path(directory, "photo.jpg")
            command = [
                "heif-dec",
                "--quiet",
                "--codec-threads",
                "2",
                "--tile-threads",
                "1",
                "-q",
                "88",
                source,
                str(target),
            ]
            _capture(conn, fd, command, deadline)
            if not target.exists():
                # Multi-image HEIF collections are numbered from one.
                target = target.with_name("photo-1.jpg")
            if not target.is_file():
                raise PreviewError(422)
            with target.open("rb") as image:
                jpeg = image.read(_JPEG_LIMIT + 1)
            if len(jpeg) > _JPEG_LIMIT:
                raise PreviewError(413)
    if not jpeg.startswith(b"\xff\xd8") or not jpeg.endswith(b"\xff\xd9"):
        raise PreviewError(422)
    yield _header(200, pages=pages)
    yield jpeg


def _word(
    conn: socket.socket, fd: int, kind: str, page: int, deadline: float
) -> Iterator[bytes]:
    def run(command: list[str]) -> bytes:
        os.lseek(fd, 0, os.SEEK_SET)
        return _capture(conn, fd, command, deadline)

    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        try:
            path = word_preview.convert(fd, kind, Path(directory), run)
        except word_preview.InvalidDocument as exc:
            raise PreviewError(exc.status) from None
        with path.open("rb") as pdf:
            yield from _image(conn, pdf.fileno(), "pdf", page, deadline)


def _sheet(
    conn: socket.socket,
    fd: int,
    kind: str,
    sheet: int,
    page: int,
    column: int,
    deadline: float,
) -> Iterator[bytes]:
    command = [
        sys.executable,
        "-m",
        "app.sheet_preview",
        kind,
        str(sheet),
        str(page),
        str(column),
    ]
    data = _capture(conn, fd, command, deadline, office.GRID_LIMIT)
    result = json.loads(data)
    status = result.get("status")
    if status != 200:
        raise PreviewError(status if status in (400, 413, 422) else 503)
    yield _header(200)
    yield data


def _preview(conn: socket.socket) -> Generator[bytes, None, None]:
    with _request(conn) as (fd, op, page, start, sheet, column):
        deadline = time.monotonic() + _FIRST_OUTPUT
        if op in office.WORD:
            yield from _word(conn, fd, op, page, deadline)
        elif op in office.EXCEL:
            yield from _sheet(conn, fd, op, sheet, page, column, deadline)
        elif op == "info":
            yield _info(conn, fd, deadline)
        elif op in ("video", "audio"):
            yield from _video_audio(conn, fd, op, start, deadline)
        else:
            yield from _image(conn, fd, op, page, deadline)


def handle(conn: socket.socket) -> None:
    started = False
    try:
        with closing(_preview(conn)) as reply:
            for chunk in reply:
                conn.settimeout(_IDLE)
                started = True
                conn.sendall(chunk)
        return
    except PreviewError as error:
        status = error.status
    except Exception:  # noqa: BLE001 - no codec errors or paths cross the socket
        status = 503
    if not started:
        _reject(conn, status)


def _reject(conn: socket.socket, status: int) -> None:
    # Drain queued malformed or refused requests before close so the peer
    # receives a JSON error instead of a connection reset.
    with suppress(OSError):
        conn.settimeout(0.1 if status == 429 else 0)
        conn.recv(64 * 1024)
    with suppress(OSError):
        conn.settimeout(2)
        conn.sendall(_header(status))


def _job(conn: socket.socket) -> None:
    try:
        with conn:
            handle(conn)
    finally:
        _SLOTS.release()


def main() -> None:
    os.umask(0o077)
    # The limits are inherited by each decoder alongside container-wide caps.
    for name, size in (
        (resource.RLIMIT_CORE, 0),
        (resource.RLIMIT_AS, 640 * _MIB),
        (resource.RLIMIT_FSIZE, 48 * _MIB),
    ):
        resource.setrlimit(name, (size, size))
    address = Path(SOCKET_PATH)
    with suppress(FileNotFoundError):
        previous = address.lstat()
        if not stat.S_ISSOCK(previous.st_mode) or previous.st_uid != os.geteuid():
            raise RuntimeError("Unexpected preview socket path")
        address.unlink()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(address))
        address.chmod(0o600)
        listener.listen(8)
        while True:
            conn, _ = listener.accept()
            if _SLOTS.acquire(blocking=False):
                threading.Thread(target=_job, args=(conn,), daemon=True).start()
            else:
                with conn:
                    _reject(conn, 429)


if __name__ == "__main__":
    main()
