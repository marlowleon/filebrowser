import io
import json
import os
import struct
import unittest
from unittest.mock import MagicMock, call, patch

from app import scan_client as client
from app import worker

CORNERS = [[0, 0], [1, 0], [1, 1], [0, 1]]
EDIT = {"corners": CORNERS, "rotation": 90, "mode": "gray"}
PAGE = {"size": 3, **EDIT}
DOCUMENT = {"pages": [PAGE], "ocr": False}
JPEG = b"\xff\xd8rendered\xff\xd9"
PDF = b"%PDF-1.4\n%%EOF\n"


def frame(header, payload=b""):
    encoded = json.dumps(header).encode()
    return len(encoded).to_bytes(4, "big") + encoded + payload


def endpoint():
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.getsockopt.return_value = struct.pack("iII", 1, os.geteuid(), os.getegid())
    return conn


def exchange(request):
    """Feed a raw request to the worker without requiring a host socket mount."""
    conn = endpoint()
    data, response = io.BytesIO(request), io.BytesIO()
    conn.recv.side_effect = lambda size: data.read(min(3, size))
    conn.sendall.side_effect = response.write
    worker.handle(conn)
    return response.getvalue()


def invoke(operation, data, options, respond=exchange):
    conn = endpoint()
    request = io.BytesIO()
    conn.sendall.side_effect = request.write

    def shutdown(_):
        response = io.BytesIO(respond(request.getvalue()))
        conn.recv.side_effect = lambda size: response.read(min(5, size))

    conn.shutdown.side_effect = shutdown
    with patch("app.scan_client.socket.socket", return_value=conn):
        return client.process(operation, data, options)


class WorkerTests(unittest.TestCase):
    def test_detect_preview_and_save_jpeg(self):
        with patch.object(worker.scanner, "detect", return_value=CORNERS) as detect:
            self.assertEqual(json.loads(invoke("detect", b"raw", {})), CORNERS)
            detect.assert_called_once_with(b"raw")
        with patch.object(worker.scanner, "render", return_value=JPEG) as render:
            self.assertEqual(invoke("render", b"img", EDIT), JPEG)
            self.assertEqual(invoke("jpeg", b"raw", DOCUMENT), JPEG)
            self.assertEqual(
                render.call_args_list,
                [call(b"img", CORNERS, 90, "gray"), call(b"raw", CORNERS, 90, "gray")],
            )

    def test_pdf_uses_ordered_freshly_rendered_pages(self):
        pages = [PAGE, {**PAGE, "rotation": 0, "mode": "mono", "size": 4}]
        rendered = [JPEG, b"\xff\xd8another\xff\xd9"]
        with (
            patch.object(worker.scanner, "render", side_effect=rendered) as render,
            patch.object(worker.scanner, "pdf", return_value=PDF) as pdf,
        ):
            output = invoke("pdf", b"onefour", {"pages": pages, "ocr": True})
            self.assertEqual(output, PDF)
            self.assertEqual(
                render.call_args_list,
                [call(b"one", CORNERS, 90, "gray"), call(b"four", CORNERS, 0, "mono")],
            )
            pdf.assert_called_once_with(rendered, True)

    def test_reject_malformed_metadata_before_reading_photos(self):
        invalid: list[tuple[str, int, dict]] = [
            ("detect", True, {}),
            ("detect", 0, {}),
            ("detect", client.MAX_PAGE + 1, {}),
            ("detect", 1, {"unknown": 0}),
            ("unknown", 1, {}),
            ("render", 1, {**EDIT, "corners": [[0, 1]]}),
            ("render", 1, {**EDIT, "corners": [[float("nan"), 0]] * 4}),
            ("render", 1, {**EDIT, "corners": [[1.1, 0]] * 4}),
            ("render", 1, {**EDIT, "rotation": False}),
            ("render", 1, {**EDIT, "rotation": 100}),
            ("render", 1, {**EDIT, "mode": "red"}),
            ("jpeg", 6, {"pages": [PAGE, PAGE], "ocr": False}),
            ("jpeg", 3, {"pages": [PAGE], "ocr": True}),
            ("pdf", 3, {"pages": [PAGE], "ocr": 1}),
            ("pdf", 3, {"pages": [], "ocr": True}),
            ("pdf", 3, {"pages": [None], "ocr": True}),
            ("pdf", 39, {"pages": [PAGE] * 13, "ocr": True}),
            ("pdf", 3, {"pages": [{**PAGE, "size": False}], "ocr": True}),
            ("pdf", 3, {"pages": [{**PAGE, "size": client.MAX_PAGE + 1}], "ocr": True}),
            ("pdf", client.MAX_DOCUMENT + 1, DOCUMENT),
            ("pdf", 2, DOCUMENT),
        ]
        for operation, size, options in invalid:
            with self.subTest(operation=operation, size=size, options=options):
                with self.assertRaises(client.WorkerError):
                    client.validate(operation, size, options)
                packet = frame(
                    {"operation": operation, "size": size, "options": options}
                )
                self.assertIn(json.loads(exchange(packet)[4:])["status"], (400, 413))

    def test_bad_frames_and_mismatched_payloads(self):
        header = {"operation": "detect", "size": 3, "options": {}}
        for data in (
            b"",
            b"\xff\xff\xff\xff",
            b"\x00\x00\x00\x01{",
            frame([]),
            frame({}),
            frame(header, b"x"),
            frame(header, b"four"),
        ):
            self.assertEqual(json.loads(exchange(data)[4:])["status"], 400)

    def test_worker_error_details_are_private(self):
        for error, status in (
            (worker.scanner.ScanError("Invalid photo."), 422),
            (RuntimeError("private diagnostic"), 503),
        ):
            with (
                patch.object(worker.scanner, "detect", side_effect=error),
                self.assertRaises(client.WorkerError) as cm,
            ):
                invoke("detect", b"raw", {})
            self.assertEqual(cm.exception.status, status)
            self.assertNotIn("private diagnostic", cm.exception.message)
            if status == 422:
                self.assertEqual(cm.exception.message, "Invalid photo.")

    def test_client_rejects_untrusted_responses(self):
        for response in (
            b"",
            frame({"status": 200, "size": 2}, b"[]"),
            frame({"status": 200, "size": 900_000_000}),
            frame({"status": 200, "size": 5, "content-type": "text/html"}, b"<img>"),
            frame({"status": 422, "size": 0, "message": "error\nmessage"}),
        ):
            with self.assertRaises(client.WorkerError) as cm:
                invoke("detect", b"raw", {}, lambda _, data=response: data)
            self.assertEqual(cm.exception.status, 503)
        with (
            patch.object(worker.scanner, "render", return_value=b"unexpected"),
            self.assertRaises(client.WorkerError) as cm,
        ):
            invoke("jpeg", b"raw", DOCUMENT)
        self.assertEqual(cm.exception.status, 503)

    def test_output_limit_applies_after_rendering(self):
        with (
            patch.object(client, "MAX_DOCUMENT", len(JPEG) + 1),
            patch.object(worker.scanner, "render", return_value=JPEG),
            patch.object(worker.scanner, "pdf") as pdf,
            self.assertRaises(client.WorkerError) as cm,
        ):
            invoke("pdf", b"onetwo", {"pages": [PAGE, PAGE], "ocr": True})
        self.assertEqual(cm.exception.status, 413)
        pdf.assert_not_called()

    def test_timeouts_and_unexpected_credentials(self):
        peer = endpoint()
        peer.getsockopt.return_value = struct.pack("iII", 1, os.geteuid() + 1, 1)
        with self.assertRaises(PermissionError):
            worker.handle(peer)
        with (
            patch("app.scan_client.socket.socket", return_value=peer),
            self.assertRaises(client.WorkerError) as cm,
        ):
            client.process("detect", b"raw", {})
        self.assertEqual(cm.exception.status, 503)
        peer.sendall.assert_not_called()
        with (
            patch("app.scan_client.socket.socket", side_effect=TimeoutError),
            self.assertRaises(client.WorkerError) as cm,
        ):
            client.process("detect", b"raw", {})
        self.assertEqual(cm.exception.status, 504)
