"""One read-only Excel preview per isolated process. Never calculate formulas."""

import datetime as dt
import io
import json
import os
import re
import sys
from contextlib import closing, redirect_stdout
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from . import office


class InvalidIndex(Exception):
    pass


class TooLarge(Exception):
    pass


def _display(value, code: str) -> str:
    if isinstance(value, dt.datetime):
        if value.time() != dt.time.min:
            return value.isoformat(sep=" ", timespec="seconds")
        return value.date().isoformat()
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if not isinstance(value, (float, int)):
        return str(value)
    # Common Excel number formats only. Do not interpret arbitrary format
    # programs or substitute any text from a format string into the output.
    positive, _, negative = code[:256].partition(";")
    positive = re.sub(r"\[\$([^\]-]*)[^\]]*\]", r"\1", positive)
    pattern = re.search(r"[#0][#,0]*(?:\.[#0]+)?", positive)
    if not pattern or re.search(r"[Ee][+-]", positive):
        return str(value) if isinstance(value, int) else format(value, ".15g")
    places = min(12, len(pattern.group().partition(".")[2]))
    grouping = "," if "," in pattern.group() else ""
    percent = "%" in positive
    amount = abs(value) * (100 if percent else 1)
    text = f"{amount:{grouping}.{places}f}"
    if percent:
        text += "%"
    currency = re.search(r"[$€£¥₹₩₽]", positive)
    if currency:
        symbol = currency.group()
        text = (
            symbol + text if currency.start() < pattern.start() else text + " " + symbol
        )
    if value < 0:
        return "(" + text + ")" if "(" in negative.split(";")[0] else "-" + text
    return text


class Grid:
    """Track populated bounds without storing cells outside the requested window."""

    def __init__(self, sheet: int, page: int, column: int):
        self.sheet = sheet
        self.page = page
        self.column = column
        self.top = (page - 1) * office.ROWS + 1
        self.left = (column - 1) * office.COLUMNS + 1
        self.height = self.width = 1
        self.cells: dict[tuple[int, int], str] = {}
        self.names: list[str] = []

    def select(self, sheets: list[tuple[str, bool]]) -> int:
        if len(sheets) > office.MAX_SHEETS:
            raise TooLarge
        # Index the selected sheet directly. A malformed file can repeat a
        # hidden sheet's title on a visible sheet, making name lookup ambiguous.
        visible = [i for i, (_, show) in enumerate(sheets) if show]
        self.names = [sheets[i][0] for i in visible]
        if not visible or any(not name or len(name) > 31 for name in self.names):
            raise ValueError
        if self.sheet > len(visible):
            raise InvalidIndex
        return visible[self.sheet - 1]

    def include(self, row: int, column: int) -> bool:
        if not 1 <= row <= office.MAX_ROW or not 1 <= column <= office.MAX_COLUMN:
            raise ValueError
        self.height = max(self.height, row)
        self.width = max(self.width, column)
        return (
            self.top <= row < self.top + office.ROWS
            and self.left <= column < self.left + office.COLUMNS
        )

    def response(self) -> bytes:
        if self.top > self.height or self.left > self.width:
            raise InvalidIndex
        data = {
            "status": 200,
            "sheets": self.names,
            "sheet": self.sheet,
            "page": self.page,
            "pages": (self.height + office.ROWS - 1) // office.ROWS,
            "column": self.column,
            "columns": (self.width + office.COLUMNS - 1) // office.COLUMNS,
            "startRow": self.top,
            "startColumn": self.left,
        }
        # Escaped controls can use six bytes per character in JSON. Reduce only
        # long cell values on unusually dense pages and make truncation visible.
        for limit in (32768, 8192, 2048, 1024, 512, 256, 96):
            if sum(min(len(t), limit) for t in self.cells.values()) > office.GRID_LIMIT:
                continue
            rows = []
            for r in range(self.top, min(self.height + 1, self.top + office.ROWS)):
                row = []
                for c in range(
                    self.left, min(self.width + 1, self.left + office.COLUMNS)
                ):
                    text = self.cells.get((r, c), "")
                    row.append(text if len(text) <= limit else text[: limit - 1] + "…")
                rows.append(row)
            body = json.dumps(
                {**data, "rows": rows}, ensure_ascii=False, separators=(",", ":")
            ).encode()
            if len(body) <= office.GRID_LIMIT:
                return body
        raise TooLarge


def _check_archive(data: bytes) -> None:
    if not data.startswith(b"PK\x03\x04"):
        raise ValueError
    with ZipFile(io.BytesIO(data)) as archive:
        parts = archive.infolist()
        if len(parts) > 2048 or sum(part.file_size for part in parts) > 128 << 20:
            raise TooLarge
        if len(set(archive.namelist())) != len(parts) or any(
            part.flag_bits & 1 or part.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
            for part in parts
        ):
            raise ValueError


def _xlsx(data: bytes, grid: Grid) -> None:
    _check_archive(data)
    # openpyxl determines its XML implementation once, at import time.
    os.environ["OPENPYXL_LXML"] = "False"
    os.environ["OPENPYXL_DEFUSEDXML"] = "True"
    # Alpine's build imports NumPy. Limit BLAS stacks under the worker's memory cap.
    os.environ["OPENBLAS_NUM_THREADS"] = "1"
    import openpyxl

    if openpyxl.LXML or not openpyxl.DEFUSEDXML:
        raise ValueError

    def load(cached: bool):
        return openpyxl.load_workbook(
            io.BytesIO(data),
            read_only=True,
            keep_links=False,
            keep_vba=False,
            data_only=cached,
        )

    formulas: set[tuple[int, int]] = set()
    with closing(load(False)) as book:
        index = grid.select(
            [(ws.title, ws.sheet_state == "visible") for ws in book.worksheets]
        )
        sheet = book.worksheets[index]
        # Ignore unreliable dimension hints and trailing style-only cells.
        sheet.reset_dimensions()
        slots = 0
        for number, row in enumerate(sheet.iter_rows(), 1):
            slots += len(row)
            if number > office.MAX_ROW or slots > 8_000_000:
                raise TooLarge
            for cell in row:
                if cell.value is None or not grid.include(cell.row, cell.column):
                    continue
                key = cell.row, cell.column
                if cell.data_type == "f":
                    formulas.add(key)
                    grid.cells[key] = getattr(cell.value, "text", None) or (
                        cell.value if isinstance(cell.value, str) else ""
                    )
                else:
                    grid.cells[key] = _display(cell.value, cell.number_format)
    if not formulas:
        return
    # Only a page with formulas needs the second pass. A missing cached value
    # leaves the original formula as literal text, including its leading "=".
    with closing(load(True)) as cached:
        for row in cached.worksheets[index].iter_rows(
            min_row=grid.top,
            max_row=grid.top + office.ROWS - 1,
            min_col=grid.left,
            max_col=grid.left + office.COLUMNS - 1,
        ):
            for cell in row:
                if cell.value is not None and (cell.row, cell.column) in formulas:
                    grid.cells[cell.row, cell.column] = _display(
                        cell.value, cell.number_format
                    )


def _xls(data: bytes, grid: Grid) -> None:
    # OLE compound documents and raw BIFF workbook streams only.
    if not data.startswith(
        (
            b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",
            b"\x09\x00",
            b"\x09\x02",
            b"\x09\x04",
            b"\x09\x08",
        )
    ):
        raise ValueError
    import xlrd

    with xlrd.open_workbook(
        file_contents=data,
        on_demand=True,
        ragged_rows=True,
        formatting_info=True,
        logfile=sys.stderr,
    ) as book:
        # xlrd's BOUNDSHEET visibility flags avoid loading every legacy sheet.
        index = grid.select(
            [
                (title, hidden == 0)
                for title, hidden in zip(
                    book.sheet_names(), book._sheet_visibility, strict=True
                )
            ]
        )
        sheet = book.sheet_by_index(index)
        for r in range(sheet.nrows):
            for c in range(sheet.row_len(r)):
                kind = sheet.cell_type(r, c)
                if kind in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK) or not grid.include(
                    r + 1, c + 1
                ):
                    continue
                value = sheet.cell_value(r, c)
                if kind == xlrd.XL_CELL_DATE:
                    stamp = xlrd.xldate_as_datetime(value, book.datemode)
                    value = stamp.time() if 0 <= value < 1 else stamp
                elif kind == xlrd.XL_CELL_BOOLEAN:
                    value = bool(value)
                elif kind == xlrd.XL_CELL_ERROR:
                    value = xlrd.error_text_from_code.get(value, "#ERROR!")
                xf = book.xf_list[sheet.cell_xf_index(r, c)]
                fmt = book.format_map.get(xf.format_key)
                grid.cells[r + 1, c + 1] = _display(
                    value, fmt.format_str if fmt else ""
                )


def _read() -> bytes:
    args = sys.argv[1:]
    if (
        len(args) != 4
        or args[0] not in office.EXCEL
        or not all(re.fullmatch("[1-9][0-9]{0,4}", value) for value in args[1:])
    ):
        raise InvalidIndex
    sheet, page, column = map(int, args[1:])
    if (
        sheet > office.MAX_SHEETS
        or page > office.ROW_PAGES
        or column > office.COLUMN_PAGES
    ):
        raise InvalidIndex
    grid = Grid(sheet, page, column)
    source = sys.stdin.buffer
    if os.fstat(source.fileno()).st_size > office.INPUT_LIMIT:
        raise TooLarge
    source.seek(0)
    data = source.read(office.INPUT_LIMIT + 1)
    if len(data) > office.INPUT_LIMIT:
        raise TooLarge
    if args[0] == "xls":
        _xls(data, grid)
    else:
        _xlsx(data, grid)
    return grid.response()


if __name__ == "__main__":
    try:
        with redirect_stdout(sys.stderr):
            result = _read()
    except InvalidIndex:
        result = b'{"status":400}'
    except (TooLarge, MemoryError):
        result = b'{"status":413}'
    except Exception:  # noqa: BLE001 - keep arbitrary parser errors out of the response.
        result = b'{"status":422}'
    sys.stdout.buffer.write(result)
