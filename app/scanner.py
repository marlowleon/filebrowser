"""Local document capture. Coordinates are fractions of the EXIF-oriented image."""

import io
import os
import subprocess
import tempfile
from pathlib import Path

import numpy as np

# OpenCV reads these limits during module initialization, before any decoding.
os.environ["OPENCV_IO_MAX_IMAGE_PIXELS"] = "24000000"
os.environ["OPENCV_IO_MAX_IMAGE_WIDTH"] = "12000"
os.environ["OPENCV_IO_MAX_IMAGE_HEIGHT"] = "12000"
import cv2

MAX_BYTES = 16 * 1024 * 1024
MAX_PAGES = 12
MAX_PDF_BYTES = 64 * 1024 * 1024
_MAX_PIXELS = 24_000_000
_EDGE = 3000
_FULL_PAGE = ((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0))

# Don't let one scan exhaust a multi-core host.
cv2.setNumThreads(1)


class ScanError(ValueError):
    """A message safe to show in the scan editor."""


def _jpeg_dimensions(data: bytes) -> tuple[int, int]:
    # Read through the segment headers up to the start-of-frame marker.
    offset = 2
    for _ in range(512):
        if offset + 4 > len(data) or data[offset] != 0xFF:
            break
        kind = data[offset + 1]
        length = int.from_bytes(data[offset + 2 : offset + 4])
        if length < 2 or offset + length + 2 > len(data) or kind == 0xDA:
            break
        if kind in (0xC0, 0xC1, 0xC2) and length >= 8:
            return int.from_bytes(data[offset + 7 : offset + 9]), int.from_bytes(
                data[offset + 5 : offset + 7]
            )
        offset += length + 2
    raise ScanError("Unable to read this JPEG.")


def _header(data: bytes, rendered: bool) -> tuple[int, int, bool]:
    """Allow only still JPEG, PNG and WebP. Check headers before allocating pixels."""
    if not isinstance(data, bytes) or not 32 <= len(data) <= MAX_BYTES:
        raise ScanError("Select a photo up to 16 MiB.")
    if data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"):
        width, height = _jpeg_dimensions(data)
        return width, height, False
    if rendered:
        raise ScanError("The rendered scan must be a JPEG.")
    if data.startswith(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR") and data.endswith(
        b"IEND\xae\x42\x60\x82"
    ):
        alpha = data[25] in (4, 6)
        offset = 33  # End of IHDR.
        for _ in range(512):
            if offset + 12 > len(data):
                break
            chunk = data[offset + 4 : offset + 8]
            if chunk == b"acTL":
                raise ScanError("Choose a still image.")
            if chunk == b"tRNS":
                alpha = True
            if chunk == b"IDAT":
                return int.from_bytes(data[16:20]), int.from_bytes(data[20:24]), alpha
            offset += 12 + int.from_bytes(data[offset : offset + 4])
    if (
        data[:4] == b"RIFF"
        and data[8:12] == b"WEBP"
        and int.from_bytes(data[4:8], "little") == len(data) - 8
    ):
        if data[12:16] == b"VP8X" and not data[20] & 2:
            return (
                1 + int.from_bytes(data[24:27], "little"),
                1 + int.from_bytes(data[27:30], "little"),
                bool(data[20] & 16),
            )
        if data[12:16] == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
            return (
                int.from_bytes(data[26:28], "little") & 0x3FFF,
                int.from_bytes(data[28:30], "little") & 0x3FFF,
                False,
            )
        if data[12:16] == b"VP8L" and data[20] == 0x2F:
            fields = int.from_bytes(data[21:25], "little")
            return (
                1 + (fields & 0x3FFF),
                1 + ((fields >> 14) & 0x3FFF),
                bool(fields & (1 << 28)),
            )
    raise ScanError("Use a valid still JPEG, PNG or WebP.")


def _load(data: bytes, edge: int, *, rendered: bool = False) -> np.ndarray:
    width, height, alpha = _header(data, rendered)
    if (
        min(width, height) < 32
        or max(width, height) > (_EDGE if rendered else 12_000)
        or width * height > _MAX_PIXELS
    ):
        raise ScanError(
            "Use a photo at least 32 pixels on each side and up to 24 megapixels."
        )
    try:
        # IMREAD_COLOR applies EXIF orientation for camera photos. Preserve
        # alpha on transparent source images so we can composite on white.
        flags = cv2.IMREAD_UNCHANGED if alpha else cv2.IMREAD_COLOR
        image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), flags)
    except cv2.error:
        raise ScanError("Unable to read this photo.") from None
    if image is None or image.shape[:2] not in ((height, width), (width, height)):
        raise ScanError("Unable to read this photo.")
    if max(width, height) > edge:
        scale = edge / max(width, height)
        image = cv2.resize(
            image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA
        )
    if alpha:
        if image.ndim != 3 or image.shape[2] != 4:
            raise ScanError("Unable to read the transparency in this image.")
        if image.dtype == np.uint16:
            image = cv2.convertScaleAbs(image, alpha=1 / 257)
        opacity = image[:, :, 3]
        page = cv2.cvtColor(image, cv2.COLOR_BGRA2BGR)
        for channel in range(3):
            visible = cv2.multiply(page[:, :, channel], opacity, scale=1 / 255)
            page[:, :, channel] = cv2.add(visible, 255 - opacity)
        return page
    return image


def _encode(page: np.ndarray) -> bytes:
    ok, encoded = cv2.imencode(".jpg", page, [cv2.IMWRITE_JPEG_QUALITY, 92])
    if not ok:
        raise ScanError("Unable to render this page.")
    return encoded.tobytes()


def _convex(points: np.ndarray) -> bool:
    # Positive cross products mean clockwise in screen coordinates.
    edges = np.roll(points, -1, axis=0) - points
    x, y = edges.T
    return bool(np.all(x * np.roll(y, -1) - y * np.roll(x, -1) > 0.001))


def detect(data: bytes) -> list[list[float]]:
    """Find the largest plausible paper outline, clockwise from the top left."""
    gray = cv2.cvtColor(_load(data, 1000), cv2.COLOR_BGR2GRAY)
    height, width = gray.shape
    blur = cv2.GaussianBlur(gray, (5, 5), 0)
    edges = cv2.Canny(blur, 35, 105)
    closed = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    _, paper = cv2.threshold(blur, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    best_area = 0.16 * width * height
    best = [list(p) for p in _FULL_PAGE]
    for mask in (closed, paper):
        contours, _ = cv2.findContours(mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        for contour in contours:
            area = cv2.contourArea(contour)
            if area <= best_area or area > 0.98 * width * height:
                continue
            shape = cv2.approxPolyDP(contour, 0.02 * cv2.arcLength(contour, True), True)
            if len(shape) != 4 or not cv2.isContourConvex(shape):
                continue
            points = shape.reshape(4, 2)
            if cv2.contourArea(shape, oriented=True) < 0:
                points = points[::-1]
            first = int(points.sum(axis=1).argmin())
            corners = np.roll(points, -first, axis=0) / [width - 1, height - 1]
            if _convex(corners):
                best = corners.tolist()
                best_area = area
    return best


def _crop(pixels: np.ndarray, corners: list[list[float]]) -> np.ndarray:
    if (
        not isinstance(corners, (list, tuple))
        or len(corners) != 4
        or any(
            not isinstance(p, (list, tuple))
            or len(p) != 2
            or any(type(v) not in (float, int) or not 0 <= v <= 1 for v in p)
            for p in corners
        )
    ):
        raise ScanError("Set four corners within the photo.")
    points = np.asarray(corners, dtype=np.float32)
    if not _convex(points):
        raise ScanError("Keep the corners in clockwise order without crossing edges.")
    height, width = pixels.shape[:2]
    points *= [width - 1, height - 1]
    lengths = np.linalg.norm(points - np.roll(points, -1, axis=0), axis=1)
    size = np.maximum(lengths[:2], lengths[2:]) + 1
    size *= min(1, _EDGE / max(size))
    w, h = map(round, size)
    if min(w, h) < 32:
        raise ScanError("Enlarge the crop to at least 32 pixels on each side.")
    rectangle = np.asarray(_FULL_PAGE, dtype=np.float32)
    rectangle *= [w - 1, h - 1]
    transform = cv2.getPerspectiveTransform(points, rectangle)
    return cv2.warpPerspective(
        pixels, transform, (w, h), borderMode=cv2.BORDER_REPLICATE
    )


def _enhance(page: np.ndarray, mode: str) -> np.ndarray:
    if mode == "original":
        return page
    gray = cv2.cvtColor(page, cv2.COLOR_BGR2GRAY)
    if mode == "mono":
        return cv2.adaptiveThreshold(
            gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 12
        )
    # Estimate paper illumination on a reduced image to flatten broad shadows.
    coarse = cv2.resize(gray, None, fx=0.125, fy=0.125, interpolation=cv2.INTER_AREA)
    light = cv2.GaussianBlur(cv2.dilate(coarse, np.ones((5, 5), np.uint8)), (9, 9), 0)
    background = cv2.resize(light.clip(110, 255), (gray.shape[1], gray.shape[0]))
    if mode == "gray":
        return cv2.divide(gray, background, scale=252)
    return cv2.divide(page, cv2.cvtColor(background, cv2.COLOR_GRAY2BGR), scale=252)


def render(data: bytes, corners: list[list[float]], rotation: int, mode: str) -> bytes:
    """Correct perspective, enhance and rotate clockwise, emitting a clean JPEG."""
    if type(rotation) is not int or rotation not in (0, 90, 180, 270):
        raise ScanError("Rotate by 0, 90, 180 or 270 degrees.")
    if mode not in ("original", "color", "gray", "mono"):
        raise ScanError("Choose a supported scan filter.")
    page = _crop(_load(data, _EDGE), corners)
    filtered = _enhance(page, mode)
    rotated = np.rot90(filtered, -rotation // 90)
    return _encode(rotated)


def _searchable(pages: list[bytes]) -> bytes:
    with tempfile.TemporaryDirectory(prefix="scan-") as tmp:
        folder = Path(tmp)
        files = []
        total = 0
        for i, page in enumerate(pages):
            name = f"page-{i}.jpg"
            path = folder / name
            # Only freshly encoded pixel data and generated names reach OCR.
            path.write_bytes(_encode(_load(page, _EDGE, rendered=True)))
            files.append(name)
            total += path.stat().st_size
            if total > MAX_PDF_BYTES:
                raise ScanError("Reduce the total size of the pages to 64 MiB.")
        (folder / "pages.txt").write_text("\n".join(files) + "\n", encoding="ascii")
        # Bound the child output with the scanner's private tmpfs. Read at
        # most one document into memory, even on unexpectedly verbose OCR.
        with tempfile.TemporaryFile(dir=folder) as output:
            subprocess.run(
                [
                    "/usr/bin/tesseract",
                    "pages.txt",
                    "stdout",
                    "-l",
                    "eng",
                    "--dpi",
                    "300",
                    "pdf",
                ],
                cwd=folder,
                env={"OMP_THREAD_LIMIT": "1"},
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.DEVNULL,
                timeout=min(90, 15 * len(pages)),
                check=True,
            )
            output.seek(0)
            result = output.read(MAX_PDF_BYTES + 1)
        if len(result) > MAX_PDF_BYTES:
            raise ScanError("Reduce the total size of the pages to 64 MiB.")
        if not result.startswith(b"%PDF-") or not result[-64:].rstrip().endswith(
            b"%%EOF"
        ):
            raise ScanError("Text recognition failed. Try saving without OCR.")
        return result


def _images_only(pages: list[bytes]) -> bytes:
    """Embed normalized JPEG streams in a fixed PDF layout at 300 dpi."""
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []

    def write_object(contents: str, stream: bytes | None = None) -> None:
        offsets.append(out.tell())
        out.write(f"{len(offsets)} 0 obj\n<< {contents}".encode("ascii"))
        if stream is not None:
            out.write(f" /Length {len(stream)} >>\nstream\n".encode("ascii"))
            out.write(stream)
            out.write(b"\nendstream")
        else:
            out.write(b" >>")
        out.write(b"\nendobj\n")

    write_object("/Type /Catalog /Pages 2 0 R")
    refs = " ".join(f"{3 + i * 3} 0 R" for i in range(len(pages)))
    write_object(f"/Type /Pages /Count {len(pages)} /Kids [{refs}]")
    for page in pages:
        pixels = _load(page, _EDGE, rendered=True)
        h, w = pixels.shape[:2]
        width, height = f"{w * 72 / 300:.2f}", f"{h * 72 / 300:.2f}"
        page_id = len(offsets) + 1
        write_object(
            f"/Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] "
            f"/Resources << /XObject << /Im {page_id + 1} 0 R >> >> "
            f"/Contents {page_id + 2} 0 R"
        )
        write_object(
            f"/Type /XObject /Subtype /Image /Width {w} /Height {h} "
            "/BitsPerComponent 8 /ColorSpace /DeviceRGB /Filter /DCTDecode",
            _encode(pixels),
        )
        write_object("", f"q {width} 0 0 {height} 0 0 cm /Im Do Q".encode("ascii"))
        if out.tell() > MAX_PDF_BYTES:
            raise ScanError("Reduce the total size of the pages to 64 MiB.")
    start = out.tell()
    count = len(offsets) + 1
    out.write(f"xref\n0 {count}\n0000000000 65535 f \n".encode("ascii"))
    for offset in offsets:
        out.write(f"{offset:010d} 00000 n \n".encode("ascii"))
    out.write(
        f"trailer\n<< /Size {count} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n".encode(
            "ascii"
        )
    )
    return out.getvalue()


def pdf(pages: list[bytes], ocr: bool) -> bytes:
    """Create a PDF from rendered JPEG pages, keeping page order."""
    if not isinstance(ocr, bool):
        raise ScanError("Select whether to enable OCR.")
    if not isinstance(pages, list) or not 1 <= len(pages) <= MAX_PAGES:
        raise ScanError("Select 1 to 12 pages.")
    if (
        not all(isinstance(page, bytes) for page in pages)
        or sum(map(len, pages)) > MAX_PDF_BYTES
    ):
        raise ScanError("Reduce the total size of the pages to 64 MiB.")
    try:
        if ocr:
            return _searchable(pages)
        return _images_only(pages)
    except subprocess.SubprocessError:
        raise ScanError(
            "Text recognition failed. Try fewer pages or save without OCR."
        ) from None
    except OSError:
        raise ScanError(
            "Could not create this PDF. Try again or save without OCR."
        ) from None
