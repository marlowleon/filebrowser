"""Check the web boundary with isolated files and a local conversion socket."""

import fcntl
import json
import os
import socket
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from unittest.mock import patch

from app import viewer
from tests.test_api import ApiFixture

VIEW = "/api/view"
JPEG = b"\xff\xd8sample\xff\xd9"


class ViewerTests(ApiFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch("app.viewer.audit"))

    @contextmanager
    def worker(self, reply: bytes):
        address = str(self.state / "preview.sock")
        with (
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener,
            patch.object(viewer, "SOCKET", address),
            ThreadPoolExecutor(1) as pool,
        ):
            listener.bind(address)
            listener.listen()
            listener.settimeout(4)

            def serve():
                conn, _ = listener.accept()
                with conn:
                    conn.settimeout(4)
                    message, descriptors, _, _ = socket.recv_fds(conn, 1024, 1)
                    (fd,) = descriptors
                    with os.fdopen(fd, "rb") as file:
                        self.assertEqual(
                            fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE, os.O_RDONLY
                        )
                        self.assertEqual(conn.recv(1), b"")
                        source = file.read()
                        conn.sendall(reply)
                        return json.loads(message), source

            future = pool.submit(serve)
            try:
                yield future
            finally:
                future.result()
                os.unlink(address)

    async def test_readonly_pdf_uses_selected_file_without_exposing_path(self):
        client = await self.client(self.make_locations("both"))
        args = {
            "op": "pdf",
            "path": "Private name.PDF",
            "location": "archive",
            "page": "2",
        }
        self.assertEqual((await client.get(VIEW, params=args)).status_code, 401)
        await self.login(client, "reader")
        (self.root / args["path"]).write_bytes(b"local")
        (self.shares / "archive" / args["path"]).write_bytes(b"remote")
        with self.worker(b'{"status":200,"pages":3}\n' + JPEG) as result:
            response = await client.get(VIEW, params=args)
        self.assertEqual(
            result.result(), ({"op": "pdf", "page": 2, "start": 0}, b"remote")
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "image/jpeg")
        self.assertEqual(response.headers["x-preview-pages"], "3")
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.content, JPEG)

    async def test_media_metadata_seek_and_audio(self):
        client = await self.client()
        await self.login(client)
        (self.root / "phone.mov").write_bytes(b"video file")
        (self.root / "track.flac").write_bytes(b"audio file")
        data = {"audio": "aac", "video": "hevc", "duration": 4.5}
        with self.worker(json.dumps({"status": 200, **data}).encode() + b"\n"):
            info = await client.get(VIEW, params={"path": "phone.mov", "op": "info"})
        self.assertEqual(info.json(), data)
        for kind, filename, mime, content in (
            ("video", "phone.mov", "video/webm", b"\x1a\x45\xdf\xa3" + b"a" * 300_000),
            ("audio", "track.flac", "audio/mpeg", b"\xff\xfbtest"),
        ):
            with self.worker(b'{"status":200}\n' + content) as result:
                response = await client.get(
                    VIEW, params={"op": kind, "path": filename, "start": 1.5}
                )
            self.assertEqual(result.result()[0], {"op": kind, "start": 1.5, "page": 1})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["content-type"], mime)
            self.assertEqual(response.content, content)

    async def test_unsupported_operations_never_reach_worker(self):
        client = await self.client()
        await self.login(client)
        (self.root / "photo.heic").write_bytes(b"photo")
        (self.root / "outside.heic").symlink_to(self.root / "photo.heic")
        with (self.root / "large.heif").open("wb") as file:
            file.truncate(64 * 1024 * 1024 + 1)
        with patch("app.viewer._worker") as worker:
            for op, name, extra, status in (
                ("pdf", "photo.heic", {}, 415),
                ("html", "photo.heic", {}, 415),
                ("heic", "outside.heic", {}, 404),
                ("heic", "large.heif", {}, 413),
                ("heic", "photo.heic", {"location": "fake"}, 400),
                ("heic", "photo.heic", {"page": -1}, 400),
                ("heic", "photo.heic", {"page": "unknown"}, 400),
                ("video", "test.mp4", {"start": "NaN"}, 400),
                ("bytes", "../photo.heic", {}, 400),
            ):
                with self.subTest(op=op, name=name, extra=extra):
                    response = await client.get(
                        VIEW, params={"path": name, "op": op, **extra}
                    )
                    self.assertEqual(response.status_code, status)
            worker.assert_not_called()

    async def test_invalid_worker_replies_never_become_documents(self):
        client = await self.client()
        await self.login(client)
        (self.root / "example.heic").write_bytes(b"data")
        for reply, status in (
            (b'{"status":422,"message":"private"}\n', 422),
            (b'{"status":429}\n', 429),
            (b'{"status":200}\n<script>private</script>', 503),
            (b'{"status":200,"pages":-1}\n' + JPEG, 503),
            (b"x" * 2048 + b"\n", 503),
        ):
            with self.worker(reply):
                response = await client.get(
                    VIEW, params={"path": "example.heic", "op": "heic"}
                )
            self.assertEqual(response.status_code, status)
            self.assertNotIn("private", response.text)
        with self.worker(b'{"status":200}\n' + JPEG):
            ok = await client.get(VIEW, params={"path": "example.heic", "op": "heic"})
        self.assertEqual(ok.content, JPEG)

    async def test_bytes_paged_and_never_inline_html(self):
        client = await self.client()
        await self.login(client)
        (self.root / "index.html").write_bytes(
            b"<script>".ljust(viewer.BLOCK, b" ") + b"end"
        )
        args = {"path": "index.html", "op": "bytes"}
        first = await client.get(VIEW, params=args)
        self.assertEqual(len(first.content), viewer.BLOCK)
        self.assertEqual(first.headers["content-type"], "application/octet-stream")
        self.assertEqual(first.headers["content-disposition"], "attachment")
        self.assertEqual(first.headers["x-preview-pages"], "2")
        self.assertEqual(
            (await client.get(VIEW, params={**args, "page": 2})).content, b"end"
        )
        self.assertEqual(
            (await client.get(VIEW, params={**args, "page": 3})).status_code, 400
        )

    async def test_utf8_lookahead(self):
        client = await self.client()
        await self.login(client)
        data = b"a" * (viewer.BLOCK - 1) + "📄".encode() + b"done"
        (self.root / "text.txt").write_bytes(data)
        first = await client.get(VIEW, params={"path": "text.txt", "op": "bytes"})
        self.assertEqual(first.content, data[:-4])

    def test_revocation_during_read_stops_converted_stream(self):
        preview = self.root / "clip.webm"
        preview.write_bytes(b"preview")
        with preview.open("rb") as source:
            states = iter([True, False])
            self.assertEqual(list(viewer._stream(source, lambda: next(states))), [])

    async def test_word_and_excel_use_readonly_share_descriptors(self):
        client = await self.client(self.make_locations("both"))
        await self.login(client, "reader")
        args = {"location": "archive", "page": "2"}
        for extension in ("docx", "doc"):
            filename = "Report." + extension.upper()
            (self.shares / "archive" / filename).write_bytes(b"report")
            with self.worker(b'{"status":200,"pages":3}\n' + JPEG) as result:
                response = await client.get(
                    VIEW, params={**args, "op": "word", "path": filename}
                )
            self.assertEqual(
                result.result(), ({"op": extension, "page": 2, "start": 0}, b"report")
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, JPEG)
            self.assertEqual(response.headers["x-preview-pages"], "3")
            self.assertEqual(response.headers["content-type"], "image/jpeg")
        data = {
            "status": 200,
            "columns": 2,
            "pages": 3,
            "sheets": ["Overview", "Sales"],
            "rows": [["Amount", "<b>Literal</b>"]],
        }
        for extension in ("xlsx", "xlsm", "xls"):
            name = "Prices." + extension
            (self.root / name).write_bytes(b"local")
            (self.shares / "archive" / name).write_bytes(b"archive")
            with self.worker(b'{"status":200}\n' + json.dumps(data).encode()) as result:
                response = await client.get(
                    VIEW,
                    params={
                        **args,
                        "op": "sheet",
                        "path": name,
                        "sheet": "2",
                        "column": "2",
                    },
                )
            self.assertEqual(
                result.result(),
                (
                    {"op": extension, "sheet": 2, "page": 2, "column": 2, "start": 0},
                    b"archive",
                ),
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["content-type"], "application/json")
            self.assertEqual(response.headers["cache-control"], "no-store")
            grid = response.json()
            self.assertEqual((grid["startRow"], grid["startColumn"]), (101, 33))
            self.assertEqual(grid["rows"], data["rows"])
            self.assertEqual(grid["sheets"], data["sheets"])

    async def test_office_input_validation_precedes_conversion(self):
        client = await self.client()
        await self.login(client)
        with (self.root / "Huge.docx").open("wb") as file:
            file.truncate(32 * 1024 * 1024 + 1)
        with patch("app.viewer._worker") as worker:
            for name, op, params, status in (
                ("Huge.docx", "word", {}, 413),
                ("report.docm", "word", {}, 415),
                ("report.pdf", "word", {}, 415),
                ("report.docx", "sheet", {}, 415),
                ("report.xls", "word", {}, 415),
                ("report.doc", "word", {"sheet": 2}, 400),
                ("report.xlsx", "sheet", {"page": 10487}, 400),
                ("report.xlsx", "sheet", {"column": 513}, 400),
                ("report.xlsx", "sheet", {"sheet": 0}, 400),
                ("report.xlsx", "sheet", {"start": 1}, 400),
                ("report.xlsx", "sheet", {"location": "missing"}, 400),
            ):
                result = await client.get(
                    VIEW, params={"path": name, "op": op, **params}
                )
                self.assertEqual(result.status_code, status)
            worker.assert_not_called()

    async def test_sheet_grid_bounds_and_cell_types(self):
        client = await self.client()
        await self.login(client)
        (self.root / "book.xlsx").write_bytes(b"fixture")
        data = {
            "status": 200,
            "sheets": ["Sheet"],
            "pages": 1,
            "columns": 1,
            "rows": [["cell"]],
        }
        cases: list[dict[str, object]] = [
            {"rows": []},
            {"rows": [["a"], ["a", "b"]]},
            {"rows": [[None]]},
            {"rows": [["a"] * 33]},
            {"sheets": []},
            {"pages": True},
            {"columns": 9999},
        ]
        for bad in cases:
            with self.worker(
                b'{"status":200}\n' + json.dumps({**data, **bad}).encode()
            ):
                response = await client.get(
                    VIEW, params={"path": "book.xlsx", "op": "sheet"}
                )
            self.assertEqual(response.status_code, 503)
