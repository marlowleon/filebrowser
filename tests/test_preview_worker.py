"""Synthetic Unix-socket and native-codec tests for the offline preview image."""

import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from app import preview_worker as worker


def exchange(fds: list[int], data: bytes) -> tuple[dict, bytes]:
    client, server = socket.socketpair()
    with client, server, ThreadPoolExecutor(1) as pool:
        client.settimeout(10)
        socket.send_fds(client, [data], fds)
        client.shutdown(socket.SHUT_WR)

        def respond() -> None:
            with server:
                worker.handle(server)

        future = pool.submit(respond)
        with client.makefile("rb") as response:
            line = response.readline(1024)
            assert line.endswith(b"\n")
            body = response.read()
        future.result()
    return json.loads(line.decode("ascii")), body


def preview(path: Path, op: str, /, **fields: object) -> tuple[dict, bytes]:
    request = {"op": op, "page": 1, "start": 0, **fields}
    with path.open("rb") as source:
        return exchange([source.fileno()], json.dumps(request).encode() + b"\n")


def run(*args: str, data: bytes = b"") -> bytes:
    return subprocess.run(
        args,
        input=data,
        capture_output=True,
        timeout=15,
        check=True,
    ).stdout


def pdf() -> bytes:
    # Deliberately distinct portrait and landscape pages, no external fonts.
    result = bytearray(b"%PDF-1.4\n")
    entries = [b"0000000000 65535 f \n"]
    objects = [
        "/Type/Catalog/Pages 2 0 R",
        "/Type/Pages/Kids[3 0 R 4 0 R]/Count 2",
        "/Type/Page/Parent 2 0 R/Resources<<>>/MediaBox[0 0 200 400]",
        "/Type/Page/Parent 2 0 R/Resources<<>>/MediaBox[0 0 400 200]",
    ]
    for i, obj in enumerate(objects, 1):
        entries.append(f"{len(result):010} 00000 n \n".encode())
        result.extend(f"{i} 0 obj\n<<{obj}>>\nendobj\n".encode())
    offset = len(result)
    result += b"xref\n0 5\n" + b"".join(entries)
    result += b"trailer\n<</Size 5/Root 1 0 R>>\nstartxref\n"
    return bytes(result) + f"{offset}\n%%EOF\n".encode()


class PreviewWorkerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name, "source")
        self.path.write_bytes(b"synthetic preview data")

    def test_private_listener_rejects_excess_jobs(self):
        address = self.path.with_suffix(".sock")
        start = (
            "from app import preview_worker as worker; import sys; "
            "worker.SOCKET_PATH = sys.argv[1]; worker.main()"
        )
        with subprocess.Popen([sys.executable, "-c", start, str(address)]) as service:
            try:
                deadline = time.monotonic() + 3
                while not address.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(address.stat().st_mode & 0o777, 0o600)
                with (
                    socket.socket(socket.AF_UNIX) as first,
                    socket.socket(socket.AF_UNIX) as second,
                    socket.socket(socket.AF_UNIX) as third,
                    self.path.open("rb") as source,
                ):
                    for client in (first, second, third):
                        client.settimeout(2)
                        client.connect(str(address))
                        socket.send_fds(client, [b"{"], [source.fileno()])
                    third.shutdown(socket.SHUT_WR)
                    self.assertEqual(json.loads(third.recv(1024)), {"status": 429})
            finally:
                service.terminate()

    def test_rejects_invalid_requests_and_descriptors_before_conversion(self):
        valid = b'{"op":"info","page":1,"start":0}\n'
        with (
            self.path.open("rb") as source,
            self.path.open("r+b") as writable,
            patch.object(subprocess, "Popen") as decoder,
        ):
            fd = source.fileno()
            for fds in ([], [fd, fd], [writable.fileno()]):
                self.assertEqual(exchange(fds, valid), ({"status": 400}, b""))
            for raw in (b"{}\n", valid[:-1], valid + valid, b" " * 1024 + valid):
                self.assertEqual(exchange([fd], raw), ({"status": 400}, b""))
            for params in (
                {"page": True},
                {"page": 0},
                {"page": 1.5},
                {"path": "/invalid"},
                {"start": -1},
                {"start": float("nan")},
                {"start": True},
            ):
                self.assertEqual(
                    preview(self.path, "pdf", **params), ({"status": 400}, b"")
                )
            with patch.object(worker, "_MIB", 0):
                self.assertEqual(preview(self.path, "pdf"), ({"status": 413}, b""))
            with patch.object(worker.os, "geteuid", return_value=os.geteuid() + 1):
                self.assertEqual(exchange([fd], valid), ({"status": 400}, b""))
            decoder.assert_not_called()

    def test_disconnect_kills_and_reaps_an_active_process(self):
        client, server = socket.socketpair()
        command = [
            sys.executable,
            "-c",
            "import os, time; print(os.getpid(), flush=True); time.sleep(60)",
        ]
        with server, client, self.path.open("rb") as source:
            client.shutdown(socket.SHUT_WR)
            output = worker._run(server, source.fileno(), command, time.monotonic() + 3)
            pid = int(next(output))
            client.close()
            with self.assertRaises(ConnectionAbortedError):
                next(output)
            with self.assertRaises(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)

    def test_native_timeout_and_output_caps(self):
        client, server = socket.socketpair()
        with server, client, self.path.open("rb") as source:
            for code, status in (
                ("import time; time.sleep(30)", 503),
                ("print('x'*512)", 413),
            ):
                command = [sys.executable, "-c", code]
                with self.assertRaises(worker.PreviewError) as raised:
                    worker._capture(
                        server, source.fileno(), command, time.monotonic() + 1, 32
                    )
                self.assertEqual(raised.exception.status, status)

    @unittest.skipUnless(shutil.which("pdftoppm"), "requires Poppler")
    def test_renders_requested_pdf_page_and_reports_total(self):
        self.path.write_bytes(pdf())
        header, image = preview(self.path, "pdf", page=2)
        self.assertEqual(header, {"status": 200, "pages": 2})
        self.assertTrue(image.startswith(b"\xff\xd8") and image.endswith(b"\xff\xd9"))
        frame = image.index(b"\xff\xc0")
        height, width = struct.unpack_from(">HH", image, frame + 5)
        self.assertEqual((width, height), (2200, 1100))
        self.assertEqual(preview(self.path, "pdf", page=3), ({"status": 400}, b""))

    @unittest.skipUnless(
        shutil.which("heif-enc") and shutil.which("ffmpeg"), "requires HEIF tools"
    )
    def test_heic_and_collection(self):
        photo = self.path.with_suffix(".jpg")
        run(
            "ffmpeg",
            "-cpucount",
            "2",
            "-f",
            "lavfi",
            "-i",
            "color=s=128x96",
            "-frames:v",
            "1",
            str(photo),
        )
        for count in (1, 2):
            path = self.path.with_suffix(f".{count}.heic")
            run(
                "heif-enc",
                "-p",
                "x265:pools=1",
                "-p",
                "x265:frame-threads=1",
                *([str(photo)] * count),
                "-o",
                str(path),
            )
            header, image = preview(path, "heic")
            self.assertEqual(header["status"], 200)
            self.assertTrue(
                image.startswith(b"\xff\xd8") and image.endswith(b"\xff\xd9")
            )

    @unittest.skipUnless(shutil.which("ffmpeg"), "requires FFmpeg")
    def test_probe_seek_and_stream_video_audio_and_raw_hevc(self):
        clip = self.path.with_suffix(".mp4")
        run(
            "ffmpeg",
            "-cpucount",
            "2",
            "-f",
            "lavfi",
            "-i",
            "color=s=1440x810:r=10:d=1.2",
            "-f",
            "lavfi",
            "-i",
            "sine=d=1.2",
            "-c:v",
            "libx265",
            "-preset",
            "ultrafast",
            "-x265-params",
            "pools=1:frame-threads=1",
            "-c:a",
            "aac",
            str(clip),
        )
        header, body = preview(clip, "info")
        self.assertEqual(
            (header["status"], header["video"], header["audio"]), (200, "hevc", "aac")
        )
        self.assertAlmostEqual(header["duration"], 1.2, delta=0.1)
        self.assertEqual(body, b"")
        header, webm = preview(clip, "video", start=0.5)
        self.assertEqual(header, {"status": 200})
        info = run(
            "ffprobe",
            "-count_frames",
            "-show_entries",
            "stream=codec_name,width,height,nb_read_frames",
            "-of",
            "json",
            "-i",
            "pipe:0",
            data=webm,
        )
        video, audio = json.loads(info)["streams"]
        self.assertEqual((video["codec_name"], audio["codec_name"]), ("vp8", "opus"))
        self.assertEqual((video["width"], video["height"]), (1280, 720))
        self.assertAlmostEqual(int(video["nb_read_frames"]), 7, delta=1)
        self.assertEqual(preview(clip, "video", start=30), ({"status": 422}, b""))
        header, mp3 = preview(clip, "audio", start=0.5)
        self.assertEqual(header, {"status": 200})
        self.assertAlmostEqual(len(mp3), 14000, delta=2000)
        raw = self.path.with_suffix(".hevc")
        run(
            "ffmpeg",
            "-cpucount",
            "2",
            "-i",
            str(clip),
            "-c:v",
            "copy",
            "-an",
            "-bsf:v",
            "hevc_mp4toannexb",
            str(raw),
        )
        self.assertEqual(preview(raw, "info")[0]["video"], "hevc")
        self.assertEqual(preview(raw, "video")[0], {"status": 200})
        self.assertEqual(preview(raw, "audio"), ({"status": 422}, b""))

    @unittest.skipUnless(shutil.which("ffmpeg"), "requires preview codecs")
    def test_bad_inputs_and_playlists_do_not_leak_diagnostics(self):
        self.path.write_bytes(b"#EXTM3U\n#EXTINF:1,Test\nexample.mp3\n#EXT-X-ENDLIST\n")
        for op in ("info", "audio", "video", "pdf", "heic"):
            with self.subTest(op=op):
                self.assertEqual(preview(self.path, op), ({"status": 422}, b""))
