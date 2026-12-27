import re
import shutil
import subprocess
import unittest
import zlib
from unittest.mock import patch

import cv2
import numpy as np

from app import scanner

FULL = [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]]


def encode(image: np.ndarray, ext: str = ".jpg") -> bytes:
    ok, data = cv2.imencode(ext, image)
    assert ok
    return data.tobytes()


def decode(data: bytes) -> np.ndarray:
    pixels = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    assert pixels is not None
    return pixels


def example(text: str) -> bytes:
    page = np.full((800, 1200, 3), 255, np.uint8)
    cv2.putText(
        page, text, (80, 180), cv2.FONT_HERSHEY_SIMPLEX, 3, (20, 20, 20), 6, cv2.LINE_AA
    )
    return encode(page)


class ScanTests(unittest.TestCase):
    def test_detect_and_flatten_document(self):
        scene = np.zeros((801, 1001, 3), np.uint8)
        corners = np.array([[205, 80], [780, 110], [830, 728], [141, 676]], np.int32)
        cv2.fillConvexPoly(scene, corners, (195, 205, 220))
        for ext in (".png", ".jpg", ".webp"):
            with self.subTest(ext=ext):
                data = encode(scene, ext)
                points = scanner.detect(data)
                np.testing.assert_allclose(points, corners / [1000, 800], atol=0.01)
                result = decode(scanner.render(data, points, 0, "original"))
                self.assertAlmostEqual(result.shape[0], 621, delta=5)
                self.assertAlmostEqual(result.shape[1], 692, delta=5)
                self.assertGreater(result[10:-10, 10:-10].mean(), 200)

    def test_blank_page_fallback_and_manual_crop(self):
        image = np.full((240, 400, 3), 220, np.uint8)
        self.assertEqual(scanner.detect(encode(image)), FULL)
        image[:120, :200] = [0, 0, 255]
        left = [[0.0, 0.0], [0.5, 0.0], [0.5, 1.0], [0.0, 1.0]]
        rotated = decode(scanner.render(encode(image), left, 90, "original"))
        self.assertEqual(rotated.shape, (200, 240, 3))
        self.assertLess(rotated[100, 200, 0], 10)
        self.assertGreater(rotated[100, 40, 0], 210)

    def test_exif_orientation_applied_and_metadata_stripped(self):
        data = encode(np.full((128, 256, 3), 180, np.uint8))
        # TIFF orientation tag 6 indicates a clockwise quarter turn.
        exif = bytes.fromhex(
            "457869660000 49492a00 08000000 0100 1201 0300 01000000 06000000 00000000"
        )
        oriented = (
            data[:2] + b"\xff\xe1" + (len(exif) + 2).to_bytes(2) + exif + data[2:]
        )
        rendered = scanner.render(oriented, FULL, 0, "original")
        self.assertEqual(decode(rendered).shape[:2], (256, 128))
        self.assertNotIn(b"Exif", rendered)
        self.assertNotIn(b"Exif", scanner.pdf([oriented], False))

    def test_filters_and_transparency(self):
        doc = np.full((240, 360, 3), (110, 145, 195), np.uint8)
        doc[80:100] = 0
        data = encode(doc)
        color = decode(scanner.render(data, FULL, 0, "color"))
        self.assertGreater(color[40, 40, 1], 160)
        gray = decode(scanner.render(data, FULL, 0, "gray"))
        np.testing.assert_array_equal(gray[:, :, 0], gray[:, :, 2])
        mono = decode(scanner.render(data, FULL, 0, "mono"))
        self.assertLess(mono[82, 100, 0], 10)
        self.assertGreater(mono[40, 100, 0], 250)
        alpha = np.zeros((240, 360, 4), np.uint8)
        alpha[80:100, :, 3] = 255
        for ext in (".png", ".webp"):
            page = decode(scanner.render(encode(alpha, ext), FULL, 0, "original"))
            self.assertLess(page[90, 100, 0], 10)
            self.assertGreater(page[40, 100, 0], 250)

    def test_invalid_images_rejected_before_decoding(self):
        png = encode(np.full((120, 160, 3), 255, np.uint8), ".png")
        huge = png[:16] + (5000).to_bytes(4) * 2 + png[24:]
        animation = png[:33] + b"\0\0\0\x08acTL" + png[33:]
        tiny = encode(np.zeros((31, 32, 3), np.uint8))
        with patch.object(cv2, "imdecode") as decode_call:
            for image in (b"", b"GIF89a" * 12, png[:-8], animation, huge, tiny):
                with self.assertRaises(scanner.ScanError):
                    scanner.detect(image)
            with (
                patch.object(scanner, "MAX_BYTES", 100),
                self.assertRaises(scanner.ScanError),
            ):
                scanner.detect(png)
            decode_call.assert_not_called()

    def test_bound_page_size(self):
        image = encode(np.full((1600, 3200, 3), 255, np.uint8))
        self.assertEqual(
            decode(scanner.render(image, FULL, 270, "gray")).shape[:2], (3000, 1500)
        )

    def test_reject_bad_editor_values(self):
        doc = example("Invoice")
        for points in (
            [],
            FULL[:3],
            FULL[::-1],
            FULL[:2] + FULL[::-1][:2],
            [[0.0, 0.0]] * 4,
            [[float("nan"), 0.0], *FULL[1:]],
            [[0.0, -1.0], *FULL[1:]],
            [[1.1, 0.0], *FULL[1:]],
        ):
            with self.assertRaises(scanner.ScanError):
                scanner.render(doc, points, 0, "original")
        with self.assertRaises(scanner.ScanError):
            scanner.render(doc, FULL, 36, "color")
        with self.assertRaises(scanner.ScanError):
            scanner.render(doc, FULL, 180, "invalid")

    def test_pdf_page_order_and_limits(self):
        first = example("Invoice")
        second = scanner.render(first, FULL, 90, "gray")
        with patch.object(subprocess, "run") as runner:
            data = scanner.pdf([first, second], False)
            self.assertTrue(data.startswith(b"%PDF-"))
            self.assertTrue(data.rstrip().endswith(b"%%EOF"))
            self.assertIn(b"/Count 2", data)
            self.assertLess(data.index(b"/Width 1200"), data.index(b"/Width 800"))
            for pages in ([], [first] * (scanner.MAX_PAGES + 1), [b"pages.txt"]):
                with self.assertRaises(scanner.ScanError):
                    scanner.pdf(pages, True)
            with (
                patch.object(scanner, "MAX_PDF_BYTES", len(first)),
                self.assertRaises(scanner.ScanError),
            ):
                scanner.pdf([first, second], True)
            runner.assert_not_called()

    def test_ocr_timeout_fails_cleanly(self):
        with (
            patch.object(
                subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired("tesseract", 15),
            ),
            self.assertRaisesRegex(scanner.ScanError, "Text recognition failed"),
        ):
            scanner.pdf([example("Invoice")], True)

    @unittest.skipUnless(
        shutil.which("tesseract"), "requires Tesseract and English data"
    )
    def test_real_searchable_pdf(self):
        data = scanner.pdf([example("Report Summary"), example("Weekly Invoice")], True)
        self.assertEqual(data.count(b"/Subtype /Image"), 2)
        # Tesseract embeds its invisible text as UTF-16BE hex in deflated content streams.
        text_layers = []
        for match in re.finditer(b"\nstream\n", data):
            try:
                stream = zlib.decompress(data[match.end() :])
            except zlib.error:
                continue
            if b"3 Tr" in stream:
                text_layers.append(stream.lower())
        self.assertEqual(len(text_layers), 2)
        for layer, word in zip(text_layers, ["Report", "Invoice"], strict=True):
            self.assertIn(word.encode("utf-16-be").hex().encode("ascii"), layer)
