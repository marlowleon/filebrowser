"""Synthetic Excel workbooks passed as seekable input to the offline reader."""

import datetime as dt
import io
import json
import struct
import subprocess
import sys
import tempfile
import unittest
from zipfile import ZIP_DEFLATED, ZipFile

from app import office

try:
    from openpyxl import Workbook
except ModuleNotFoundError as exc:
    if exc.name != "openpyxl":
        raise
    raise unittest.SkipTest("requires the offline preview image") from exc


def save(book: Workbook) -> bytes:
    target = io.BytesIO()
    book.save(target)
    return target.getvalue()


def worksheet(data: bytes, before: bytes, after: bytes) -> bytes:
    """Edit the first sheet to emulate output from another spreadsheet producer."""
    target = io.BytesIO()
    with ZipFile(io.BytesIO(data)) as source, ZipFile(target, "w", ZIP_DEFLATED) as out:
        for name in source.namelist():
            part = source.read(name)
            if name == "xl/worksheets/sheet1.xml":
                assert before in part
                part = part.replace(before, after, 1)
            out.writestr(name, part)
    return target.getvalue()


def legacy() -> bytes:
    """BIFF8 workbook stream with a hidden sheet and a formatted numeric cell."""

    def record(op: int, payload: bytes = b"") -> bytes:
        return struct.pack("<HH", op, len(payload)) + payload

    def bof(kind: int) -> bytes:
        return record(0x809, struct.pack("<HHHHII", 0x600, kind, 3515, 1996, 0, 0x600))

    def sheets(offset: int) -> bytes:
        return record(
            0x85, struct.pack("<IBBBB", offset, 1, 0, 4, 0) + b"Skip"
        ) + record(
            0x85, struct.pack("<IBBBB", offset + len(hidden), 0, 0, 4, 0) + b"Data"
        )

    eof = record(10)
    hidden = bof(16) + eof
    visible = bof(16) + record(0x203, struct.pack("<HHHd", 1, 1, 0, 0.25)) + eof
    header = bof(5) + record(0xE0, struct.pack("<HH", 0, 10) + bytes(16))
    return header + sheets(len(header + sheets(0) + eof)) + eof + hidden + visible


class SheetPreviewTests(unittest.TestCase):
    def preview(self, data: bytes, kind="xlsx", sheet=1, page=1, column=1) -> dict:
        with tempfile.TemporaryFile() as source:
            source.write(data)
            source.flush()
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "app.sheet_preview",
                    kind,
                    str(sheet),
                    str(page),
                    str(column),
                ],
                stdin=source,
                capture_output=True,
                check=True,
                timeout=15,
            )
        self.assertLessEqual(len(result.stdout), office.GRID_LIMIT)
        return json.loads(result.stdout.decode("utf-8"))

    def test_visible_sheets_and_absolute_pagination(self):
        book = Workbook()
        data = book.active
        data.title = "Résumé"
        data["A1"] = "start"
        data["AF100"] = "end"
        data["AG101"] = "next"
        data["AH102"] = 123
        for state in ("hidden", "veryHidden"):
            other = book.create_sheet(state)
            other.sheet_state = state
            other["A1"] = "private"
        book.create_sheet("More")["B1"] = "other"
        document = save(book)
        first = self.preview(document)
        self.assertEqual(first["sheets"], ["Résumé", "More"])
        self.assertEqual(first["rows"][0][0], "start")
        self.assertEqual(first["rows"][-1][-1], "end")
        self.assertEqual(len(first["rows"]), 100)
        self.assertTrue(all(len(row) == 32 for row in first["rows"]))
        self.assertEqual(
            self.preview(document, page=2, column=2),
            {
                "status": 200,
                "sheets": ["Résumé", "More"],
                "sheet": 1,
                "page": 2,
                "pages": 2,
                "column": 2,
                "columns": 2,
                "startRow": 101,
                "startColumn": 33,
                "rows": [["next", ""], ["", "123"]],
            },
        )
        self.assertEqual(self.preview(document, sheet=2)["rows"], [["", "other"]])
        self.assertEqual(self.preview(document, sheet=3), {"status": 400})

    def test_numbers_dates_and_uncomputed_formulas(self):
        book = Workbook()
        data = book.active
        data.append([dt.date(2026, 1, 2), dt.datetime(2026, 2, 3, 4, 5, 6), True, 0])
        data.append([0.125, 1234.5, -25, 0.5])
        for cell, code in zip(
            data[2], ("0.0%", '"$"#,##0.00', "[$€-407]0.00", "0.00"), strict=True
        ):
            cell.number_format = code
        data.append(["=1+1", "=1+2", "='[unavailable.xlsx]Sheet1'!A1", "<b>text</b>"])
        data["A3"].number_format = "0.00"
        content = worksheet(save(book), b"<f>1+1</f><v></v>", b"<f>1+1</f><v>2</v>")
        rows = self.preview(content, kind="xlsm")["rows"]
        self.assertEqual(rows[0], ["2026-01-02", "2026-02-03 04:05:06", "TRUE", "0"])
        self.assertEqual(rows[1], ["12.5%", "$1,234.50", "-€25.00", "0.50"])
        self.assertEqual(
            rows[2], ["2.00", "=1+2", "='[unavailable.xlsx]Sheet1'!A1", "<b>text</b>"]
        )

    def test_legacy_biff(self):
        data = self.preview(legacy(), kind="xls")
        self.assertEqual(data["sheets"], ["Data"])
        self.assertEqual(data["rows"], [["", ""], ["", "25.00%"]])
        duplicate = legacy().replace(b"Skip", b"Data")
        self.assertEqual(self.preview(duplicate, kind="xls")["rows"], data["rows"])

    def test_ignores_style_only_cells_and_unreliable_dimensions(self):
        book = Workbook()
        book.active["AE201"].number_format = "0.0%"
        raw = worksheet(save(book), b"AE201:AE201", b"A1:XFD1048576")
        result = self.preview(raw)
        self.assertEqual(result["rows"], [[""]])
        self.assertEqual((result["pages"], result["columns"]), (1, 1))
        self.assertEqual(self.preview(raw, page=2), {"status": 400})
        self.assertEqual(self.preview(raw, column=2), {"status": 400})

    def test_invalid_arguments_and_unsupported_documents(self):
        for args in (
            ("csv",),
            ("xlsx", 0),
            ("xlsx", 1, -2),
            ("xls", 1, 1, 513),
            ("xlsx", 1, 10**200),
        ):
            self.assertEqual(self.preview(b"", *args), {"status": 400})
        for kind in office.EXCEL:
            self.assertEqual(
                self.preview(b"not a workbook", kind=kind), {"status": 422}
            )
        raw = worksheet(
            save(Workbook()),
            b"<worksheet ",
            b'<!DOCTYPE worksheet [<!ENTITY test "foo">]><worksheet ',
        )
        self.assertEqual(self.preview(raw), {"status": 422})

    def test_bounds_on_archive_size_entry_count_and_output_bytes(self):
        self.assertEqual(self.preview(bytes(office.INPUT_LIMIT + 1)), {"status": 413})
        expanded = io.BytesIO()
        with ZipFile(expanded, "w", ZIP_DEFLATED) as out:
            for i in range(129):
                out.writestr(f"file{i}", bytes(1 << 20))
        self.assertEqual(self.preview(expanded.getvalue()), {"status": 413})
        many = io.BytesIO()
        with ZipFile(many, "w") as out:
            for i in range(2049):
                out.writestr(str(i), b"")
        self.assertEqual(self.preview(many.getvalue()), {"status": 413})
        book = Workbook()
        for _ in range(100):
            book.active.append(["🙂" * 250] * 32)
        result = self.preview(save(book))
        self.assertTrue(result["rows"][99][31].endswith("…"))
