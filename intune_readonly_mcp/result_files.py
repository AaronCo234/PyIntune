import codecs
import csv
import re
import secrets
import time
import zipfile
import zlib
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime
from itertools import chain
from pathlib import Path
from xml.etree import ElementTree

from mcp.server.mcpserver.exceptions import ToolError
from openpyxl import Workbook, load_workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import InvalidFileException

from .config import CSV_ABOVE_ROWS, RESULT_PREFIX, RESULT_RETENTION_DAYS
from .tables import plain

XLSX_MAX_ROWS = 1_048_575
XLSX_MAX_CELL = 32_767
COLUMN_NAME_LENGTH = 1000
COLUMNS_MAX = 16_384
SHEET_CELLS_MAX = 50_000_000
CSV_LINE_LENGTH = 10_000_000
OFFICE_BYTES = 50 * 1024 * 1024
UNPACKED_BYTES = 500 * 1024 * 1024
ILLEGAL_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
FORMULA_START = re.compile(r"\s*[=@\uff1d\uff20\uff0b\uff0d]|[\t\r\n]|\s*[+-](?![\d.]+$)")
OWN_FILE = re.compile(re.escape(RESULT_PREFIX) + r".*_\d{8}-\d{6}-[0-9a-f]{6}\.(xlsx|csv)")
NEVER_CALCULATED = re.compile(
    rb'<(\w{1,20}:)?c(?![^<>\w][^<>]{0,500}t="str")(?!\w)[^<>]{0,500}>'
    rb'<(\w{1,20}:)?f(?!\w)(?:[^<>]{0,500}/>|[^<>]{0,500}>[^<]*</(\w{1,20}:)?f>)(?:<(\w{1,20}:)?v ?/>|<(\w{1,20}:)?v></(\w{1,20}:)?v>)?</(\w{1,20}:)?c>'
)


def safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9-]+", "", value.title() if " " in value else value)[:60]


@dataclass
class Table:
    """The columns and rows of a file. Notes cover the rows read so far."""

    columns: list[str]
    rows: Iterator[dict]
    notes: list[str] = field(default_factory=list)


class ResultFiles:
    def __init__(self, folder: Path):
        self.folder = folder

    def write(self, name: str, tables: dict[str, list[dict]], format: str = "auto", save: Callable[[Path, dict], None] | None = None) -> Path:
        first = next(iter(tables.values()))
        if format == "xlsx" and len(first) > XLSX_MAX_ROWS:
            raise ToolError(f"The result has {len(first)} rows, more than an Excel sheet holds. Use format csv.")
        as_csv = format == "csv" or (format == "auto" and len(first) > CSV_ABOVE_ROWS)
        unique = f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"
        path = self.folder / f"{RESULT_PREFIX}{name}_{unique}.{'csv' if as_csv else 'xlsx'}"
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            self._remove_old()
            write_csv(path, first) if as_csv else (save or write_workbook)(path, tables)
        except Exception as error:
            with suppress(OSError):
                path.unlink(missing_ok=True)
            if isinstance(error, OSError):
                raise ToolError(f"{path} cannot be written: {error.strerror}.") from None
            raise
        return path

    def find(self, file: str) -> Path:
        name = re.split(r"[\\/]", file)[-1]
        path = self.folder / name
        if not re.fullmatch(re.escape(RESULT_PREFIX) + r"[\w.-]+\.(xlsx|csv)", name) or not path.is_file():
            raise ToolError(f"'{name}' is not a result file of this server. Pass the file value of an earlier result.")
        return path

    def _remove_old(self) -> None:
        oldest = time.time() - RESULT_RETENTION_DAYS * 86400
        for path in self.folder.glob(f"{RESULT_PREFIX}*"):
            with suppress(OSError):
                if OWN_FILE.fullmatch(path.name) and path.is_file() and path.stat().st_mtime < oldest:
                    path.unlink()


def column_names(rows: Iterable[dict]) -> list[str]:
    return list(dict.fromkeys(name for row in rows for name in row))


def write_csv(path: Path, rows: list[dict]) -> None:
    names = column_names(rows)
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file, quoting=csv.QUOTE_ALL)
        writer.writerow([_csv_cell(name) for name in names])
        for row in rows:
            writer.writerow([_csv_cell(row.get(name)) for name in names])


def _csv_cell(value):
    value = plain(value)
    return "'" + value if isinstance(value, str) and FORMULA_START.match(value) else value


def cut_note(tables: Iterable[list[dict]]) -> list[str]:
    if any(len(str(plain(value))) > XLSX_MAX_CELL for rows in tables for row in rows for value in row.values()):
        return ["Some values are longer than an Excel cell can hold, so they are cut in the .xlsx file. A .csv file keeps them whole."]
    return []


def _unprotected(value: str) -> str:
    return value[1:] if value.startswith("'") and FORMULA_START.match(value[1:]) else value


def write_workbook(path: Path, tables: dict[str, list[dict]]) -> None:
    workbook = Workbook(write_only=True)
    for title, rows in tables.items():
        fill_sheet(workbook.create_sheet(title), column_names(rows), rows)
    save_workbook(workbook, path)


def save_workbook(workbook: Workbook, path: Path) -> None:
    with path.open("wb") as file:
        workbook.save(file)


def fill_sheet(sheet, names: list[str], rows: list[dict]) -> None:
    for index, name in enumerate(names, 1):
        width = max((len(str(plain(row.get(name)))) for row in rows[:200]), default=0)
        sheet.column_dimensions[get_column_letter(index)].width = min(max(len(name), width) + 2, 60)
    sheet.freeze_panes = "A2"
    if names:
        sheet.auto_filter.ref = f"A1:{get_column_letter(len(names))}{len(rows) + 1}"
        sheet.append([_cell(sheet, name, bold=True) for name in names])
    for row in rows:
        sheet.append([_cell(sheet, plain(row.get(name))) for name in names])


def _cell(sheet, value, bold: bool = False):
    if value == "":
        return None
    if not isinstance(value, str):
        return value
    cell = WriteOnlyCell(sheet, ILLEGAL_XML.sub("", value)[:XLSX_MAX_CELL])
    cell.data_type = "s"
    if bold:
        cell.font = Font(bold=True)
    return cell


@contextmanager
def readable(path: Path):
    try:
        yield
    except (OSError, KeyError, ValueError, EOFError, RuntimeError, csv.Error, zlib.error, zipfile.BadZipFile, ElementTree.ParseError, InvalidFileException) as error:
        reason = "it is damaged, protected or not the kind of file its name says"
        if isinstance(error, csv.Error):
            reason = f"a quotation mark or cell is broken ({error})"
        elif isinstance(error, OSError) and error.strerror:
            reason = error.strerror
        raise ToolError(f"{path.name} cannot be read: {reason}.") from error


def check_office_file(path: Path) -> None:
    with readable(path), zipfile.ZipFile(path) as package:
        unpacked = sum(item.file_size for item in package.infolist())
    if path.stat().st_size > OFFICE_BYTES or unpacked > UNPACKED_BYTES:
        raise ToolError(f"{path.name} is too large to read.")


def read_table(path: Path, sheet: str | None = None, header_row: int = 1) -> Table:
    is_text = path.suffix.casefold() in (".csv", ".tsv")
    if not is_text:
        _check_calculated(path)
    is_result = path.name.startswith(RESULT_PREFIX)
    notes = []
    lines = _csv_lines(path, header_row) if is_text else _sheet_lines(path, sheet, notes)
    if is_result and is_text:
        lines = ([_unprotected(cell) for cell in line] for line in lines)
    header = next((line for number, line in enumerate(lines, 1) if number == header_row), [])
    names = _header(header)
    earlier_notes = len(notes)

    def rows() -> Iterator[dict]:
        long_rows = 0
        for line in lines:
            if any(cell not in (None, "") for cell in line[len(names):]):
                long_rows += 1
                notes[earlier_notes:] = [f"{path.name}: {long_rows} rows have more cells than the header row. Their columns may be shifted, and the extra cells were left out."]
            if is_result or any(cell not in (None, "") for cell in line):
                yield {name: _read_cell(cell) for name, cell in zip(names, [*line, *[None] * (len(names) - len(line))], strict=False)}

    return Table(names, rows(), notes)


def _check_calculated(path: Path) -> None:
    with readable(path), zipfile.ZipFile(path) as package:
        for name in package.namelist():
            if name.casefold().endswith(".xml"):
                with package.open(name) as content:
                    rest = b""
                    while block := content.read(1024 * 1024):
                        if NEVER_CALCULATED.search(rest + block):
                            raise ToolError(f"{path.name} has formulas that were never calculated. Open and save it in Excel first.")
                        rest = (rest + block)[-10_000:]


def _sheet_lines(path: Path, sheet: str | None, notes: list[str]) -> Iterator[list]:
    with readable(path), closing(load_workbook(path, read_only=True, data_only=True)) as workbook:
        sheets = {item.title: item for item in workbook.worksheets}
        if not sheets or (sheet and sheet not in sheets):
            raise ToolError(f"{path.name} has no tab '{sheet or 'with cells'}'. Tabs: {', '.join(sheets)}.")
        chosen = sheets[sheet] if sheet else next(iter(sheets.values()))
        if len(sheets) > 1 and not sheet:
            notes.append(f"{path.name}: only the tab '{chosen.title}' was read. Other tabs: {', '.join(list(sheets)[1:])}.")
        chosen.reset_dimensions()
        cells = 0
        for number, line in enumerate(chosen.iter_rows(values_only=True)):
            cells += len(line)
            if cells > SHEET_CELLS_MAX:
                raise ToolError(f"{path.name} has more than {SHEET_CELLS_MAX} cells in one tab, which is too many to read.")
            if number > XLSX_MAX_ROWS:
                raise ToolError(f"{path.name} has more rows than an Excel sheet can hold, so it is damaged.")
            yield list(line)


def _read_cell(value):
    if value is None:
        return ""
    if isinstance(value, datetime) and value.time() == datetime.min.time():
        return value.date().isoformat()
    return value.isoformat() if hasattr(value, "isoformat") else value


def _csv_lines(path: Path, header_row: int) -> Iterator[list]:
    def next_line() -> str:
        line = file.readline(CSV_LINE_LENGTH + 1)
        if len(line) > CSV_LINE_LENGTH:
            raise ToolError(f"{path.name} has a line that is too long for a table.")
        return line

    csv.field_size_limit(CSV_LINE_LENGTH)
    with readable(path), path.open(encoding=text_encoding(path), newline="") as file:
        first = [next_line() for _ in range(header_row)]
        if "\0" in first[0]:
            raise ToolError(f"{path.name} is not a text table.")
        separator = "\t" if path.suffix.casefold() == ".tsv" else max(",;\t", key=first[-1].count)
        yield from csv.reader(chain(first, iter(next_line, "")), delimiter=separator, strict=True)


def _header(cells: Iterable) -> list[str]:
    given = ["" if cell is None else str(cell).strip()[:COLUMN_NAME_LENGTH] for cell in cells]
    if len(given) > COLUMNS_MAX:
        raise ToolError(f"The table has more than {COLUMNS_MAX} columns.")
    names, wanted, next_number = {}, set(given), {}
    for index, name in enumerate(given, 1):
        base = name = name or f"Column{index}"
        while name in names or (name != base and name in wanted):
            next_number[base] = next_number.get(base, 1) + 1
            name = f"{base}_{next_number[base]}"
        names[name] = True
    return list(names)


def text_encoding(path: Path) -> str:
    with path.open("rb") as file:
        block = file.read(1024 * 1024)
        if block.startswith((b"\xff\xfe", b"\xfe\xff")):
            return "utf-16"
        if block.startswith(codecs.BOM_UTF8):
            return "utf-8-sig"
        decoder = codecs.getincrementaldecoder("utf-8")()
        try:
            while block:
                decoder.decode(block)
                block = file.read(1024 * 1024)
            decoder.decode(b"", final=True)
        except UnicodeDecodeError:
            return "cp1252"
    return "utf-8"
