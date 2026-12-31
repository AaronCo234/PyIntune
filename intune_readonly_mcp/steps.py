import re
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from statistics import fmean
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from openpyxl import Workbook
from pydantic import Field, model_validator

from .config import CSV_ABOVE_ROWS, ROWS_DEFAULT, ROWS_MAX
from .local_files import FilePattern, input_files
from .pivot_table import pivot_table
from .result_files import XLSX_MAX_CELL, Table, cut_note, fill_sheet, read_table, safe_name, save_workbook
from .session import ALL_ROWS, Result, Session, session
from .tables import VERSION_PARTS, Condition, Finder, Strict, check_comparable, column_list, hide_small, is_version, meets_all, parse_number, parse_time, plain, sort_key

ROWS_IN_MEMORY, CELLS_IN_MEMORY = 500_000, 20_000_000
FILES_MAX = 20
CLEAN_NUMBER = re.compile(r"-?(0|[1-9]\d{0,14})(\.\d{1,10})?")
SERIAL_DATES = (10_000, 100_000)
EXCEL_EPOCH = datetime(1899, 12, 30, tzinfo=UTC)
TableName = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,40}$")]
TabName = Annotated[str, Field(pattern=r"^[^\[\]:*?/\\']{1,31}$")]
Mode = Literal["all", "any"]
Function = Literal["count", "count_distinct", "count_nonempty", "sum", "average", "min", "max", "first"]


class Input(Strict):
    name: TableName
    path: str | None = None
    folder: str | None = None
    pattern: FilePattern = "*"
    subfolders: list[FilePattern] = []
    select: Annotated[Literal["newest", "all"], Field(description="all appends every match and adds a SourceFile column")] = "newest"
    sheet: str | None = None
    header_row: Annotated[int, Field(ge=1, le=100, description="Row that holds the column names")] = 1

    @model_validator(mode="after")
    def _one_place(self):
        if bool(self.path) == bool(self.folder):
            raise ValueError("Give either path or folder.")
        return self


class Step(Strict):
    table: Annotated[TableName | None, Field(description="Table to work on; the one of the step before when left out")] = None


class Filter(Step):
    op: Literal["filter"]
    where: Annotated[list[Condition], Field(min_length=1)]
    mode: Mode = "all"


class Select(Step):
    op: Literal["select"]
    columns: Annotated[list[str], Field(min_length=1)]


class Exclude(Step):
    op: Literal["exclude"]
    columns: Annotated[list[str], Field(min_length=1)]


class Rename(Step):
    op: Literal["rename"]
    column: str
    to: str


class Derive(Step):
    """Adds a column. Each kind uses only its own fields."""

    op: Literal["derive"]
    as_: Annotated[str, Field(alias="as")]
    kind: Literal["days_since", "days_between", "difference", "extract", "concat", "map", "flag", "constant", "copy"]
    column: Annotated[str | None, Field(description="days_since, extract, map, copy")] = None
    from_: Annotated[str | None, Field(alias="from", description="days_between: first date column")] = None
    to: Annotated[str | None, Field(description="days_between: second date column")] = None
    left: Annotated[str | None, Field(description="difference: number column to subtract from")] = None
    right: Annotated[str | None, Field(description="difference: number column to subtract")] = None
    pattern: Annotated[str | None, Field(max_length=500, description="extract: regular expression; group 1 is kept")] = None
    columns: Annotated[list[str], Field(description="concat")] = []
    separator: Annotated[str, Field(description="concat")] = " "
    values: Annotated[dict[str, str], Field(description="map: old value to new value")] = {}
    default: Annotated[str, Field(description="map: value for anything not listed when unmatched is default")] = ""
    unmatched: Annotated[Literal["keep", "default"], Field(description="map")] = "keep"
    where: Annotated[list[Condition], Field(description="flag")] = []
    mode: Mode = "all"
    true_value: str = "Yes"
    false_value: str = "No"
    value: Annotated[str | int | float, Field(description="constant")] = ""

    @model_validator(mode="after")
    def _has_its_fields(self):
        needed = {
            "days_since": ["column"], "days_between": ["from_", "to"], "difference": ["left", "right"], "extract": ["column", "pattern"],
            "concat": ["columns"], "map": ["column", "values"], "flag": ["where"], "constant": [], "copy": ["column"],
        }[self.kind]
        missing = [name.rstrip("_") for name in needed if not getattr(self, name)]
        if missing:
            raise ValueError(f"derive {self.kind} needs {', '.join(missing)}.")
        return self

    def source_columns(self) -> list[str]:
        single = [name for name in (self.column, self.from_, self.to, self.left, self.right) if name]
        return single + self.columns + [condition.column for condition in self.where]


class SortBy(Strict):
    column: str
    direction: Literal["asc", "desc"] = "asc"


class Sort(Step):
    op: Literal["sort"]
    by: Annotated[list[SortBy], Field(min_length=1)]


class Unique(Step):
    op: Literal["unique"]
    by: Annotated[list[str], Field(min_length=1)]


class Top(Step):
    op: Literal["top"]
    count: Annotated[int, Field(ge=1)]
    group_by: list[str] = []


class Join(Step):
    op: Literal["join"]
    with_: Annotated[TableName, Field(alias="with")]
    on: str
    right_on: str | None = None
    type: Annotated[Literal["inner", "left", "anti"], Field(description="anti keeps rows without a match")] = "left"
    match: Literal["first", "all"] = "first"
    columns: Annotated[list[str], Field(description="Columns to bring over; all when left out")] = []


class Append(Step):
    op: Literal["append"]
    with_: Annotated[TableName, Field(alias="with")]


class Aggregate(Strict):
    fn: Function
    column: str | None = None
    as_: Annotated[str, Field(alias="as")]

    @model_validator(mode="after")
    def _has_column(self):
        if self.fn != "count" and not self.column:
            raise ValueError(f"{self.fn} needs a column.")
        return self


class Group(Step):
    op: Literal["group"]
    by: list[str]
    aggregates: Annotated[list[Aggregate], Field(min_length=1)]
    into: Annotated[TableName | None, Field(description="Name of the new table; replaces the current one when left out")] = None


class Output(Step):
    op: Literal["output"]
    tab: TabName


class PivotValue(Strict):
    column: str
    fn: Literal["sum", "count", "average", "min", "max"] = "count"
    as_: Annotated[str | None, Field(alias="as")] = None


class Pivot(Step):
    """Writes the table and a real Excel PivotTable built on it."""

    op: Literal["pivot"]
    rows: Annotated[list[str], Field(min_length=1)]
    columns: list[str] = []
    filters: list[str] = []
    values: Annotated[list[PivotValue], Field(min_length=1)]
    tab: TabName = "Pivot"
    data_tab: TabName = "Data"


AnyStep = Annotated[
    Filter | Select | Exclude | Rename | Derive | Sort | Unique | Top | Join | Append | Group | Output | Pivot, Field(discriminator="op")
]


def number(value: Any) -> float | int | None:
    value = plain(value)
    found = parse_number(value)
    if found is not None and isinstance(value, str) and re.fullmatch(r"\s*-?\d+\s*", value):
        return int(value)
    return int(found) if found is not None and found.is_integer() else found


def moment(value: Any) -> datetime | None:
    value = plain(value)
    serial = parse_number(value)
    if serial is not None:
        return EXCEL_EPOCH + timedelta(days=serial) if SERIAL_DATES[0] <= serial < SERIAL_DATES[1] else None
    return parse_time(value)


def derive(step: Derive) -> Callable[[dict], Any]:
    now = datetime.now(UTC)
    pattern = Finder(step.pattern) if step.kind == "extract" else None
    mapping = {name.casefold(): value for name, value in step.values.items()}

    def days(first: datetime | None, second: datetime | None) -> int | str:
        return (second - first).days if first and second else ""

    def difference(row: dict) -> Any:
        left, right = number(row.get(step.left)), number(row.get(step.right))
        return left - right if left is not None and right is not None else ""

    def concat(row: dict) -> str:
        text = step.separator.join(str(plain(row.get(name))) for name in step.columns if plain(row.get(name)) != "")
        if len(text) > XLSX_MAX_CELL:
            raise ToolError(f"The column '{step.as_}' would be longer than an Excel cell can hold.")
        return text

    def mapped(row: dict) -> Any:
        value = plain(row.get(step.column))
        return mapping.get(str(value).casefold(), value if step.unmatched == "keep" else step.default)

    return {
        "days_since": lambda row: days(moment(row.get(step.column)), now),
        "days_between": lambda row: days(moment(row.get(step.from_)), moment(row.get(step.to))),
        "difference": difference,
        "extract": lambda row: "".join(pattern.find(str(plain(row.get(step.column))))),
        "concat": concat,
        "map": mapped,
        "flag": lambda row: step.true_value if meets_all(row, step.where, step.mode) else step.false_value,
        "constant": lambda row: step.value,
        "copy": lambda row: row.get(step.column),
    }[step.kind]


def aggregate(function: str, rows: list[dict], column: str | None) -> Any:
    if function == "count":
        return len(rows)
    values = [value for row in rows if (value := plain(row.get(column))) != ""]
    numbers = [found for value in values if (found := number(value)) is not None]
    if function in ("sum", "average"):
        return (sum(numbers) if function == "sum" else fmean(numbers)) if numbers else ""
    has_versions = any(is_version(value, column or "") for value in values)
    by_column = partial(sort_key, column=column or "", as_version=has_versions)
    if function in ("min", "max") and has_versions:
        values = [value for value in values if by_column(value)[0] == by_column("1.1.1")[0]]
    elif function in ("min", "max") and numbers:
        return min(numbers) if function == "min" else max(numbers)
    return {
        "count_nonempty": lambda: len(values), "count_distinct": lambda: len({str(value).casefold() for value in values}),
        "min": lambda: min(values, key=by_column, default=""), "max": lambda: max(values, key=by_column, default=""),
        "first": lambda: values[0] if values else "",
    }[function]()


def grouped(rows: list[dict], names: list[str]) -> dict[tuple, list[dict]]:
    groups = {}
    for row in rows:
        groups.setdefault(tuple(str(plain(row.get(name))).casefold() for name in names), []).append(row)
    return groups


class Chain:
    def __init__(self, tables: dict[str, Table]):
        self.tables = {name: list(table.rows) for name, table in tables.items()}
        self.columns = {name: table.columns for name, table in tables.items()}
        self.current = next(iter(tables))
        self.tabs: dict[str, list[dict]] = {}
        self.tab_columns: dict[str, list[str]] = {}
        self.unwritten: dict[str, list[str]] = {}
        self.pivots: list[Pivot] = []
        self.counts: list[str] = []
        self.count_columns: set[str] = set()
        self.notes: list[str] = []

    def run(self, step: Step) -> None:
        self.current = step.table or self.current
        rows = self._table(self.current)
        earlier = self.unwritten.pop(self.current, [])
        result = getattr(self, f"_{step.op}")(rows, step)
        if result is not None:
            if len(result) > ROWS_IN_MEMORY:
                raise ToolError(f"The step {step.op} makes more than {ROWS_IN_MEMORY} rows. Filter first.")
            self.tables[self.current] = result
            earlier += self.unwritten.pop(self.current, []) + self.unwritten.pop(getattr(step, "with_", ""), [])
            self.unwritten[self.current] = [*earlier, step.op]
        self.counts.append(f"{step.op}: {len(rows)} -> {len(self.tables[self.current])} rows")

    def _table(self, name: str) -> list[dict]:
        if name not in self.tables:
            raise ToolError(f"There is no table '{name}'. Tables: {', '.join(self.tables)}.")
        return self.tables[name]

    def _need(self, names: list[str], table: str | None = None) -> None:
        known = self.columns[table or self.current]
        missing = [name for name in names if name not in known]
        if missing:
            raise ToolError(f"Table '{table or self.current}' has no column '{missing[0]}'. Columns: {column_list(known)}.")

    def _note_unreadable(self, rows: list[dict], columns: set[str], read: Callable[[Any], Any], kind: str) -> None:
        for name in sorted(columns):
            count = sum(1 for row in rows if plain(row.get(name)) != "" and read(row.get(name)) is None)
            if count:
                self.notes.append(f"{count} values in '{name}' are not {kind} and were left out.")

    def _keep_count_marks(self, new_names: dict[str, str]) -> None:
        self.count_columns |= {new for old, new in new_names.items() if old in self.count_columns}

    def _add_tab(self, name: str, columns: list[str], rows: list[dict]) -> None:
        if name.casefold() in [tab.casefold() for tab in self.tabs]:
            raise ToolError(f"Two steps write the tab '{name}'.")
        self.tabs[name], self.tab_columns[name] = rows, columns

    def _filter(self, rows, step: Filter):
        self._need([condition.column for condition in step.where])
        self.notes += check_comparable(rows, step.where)
        return [row for row in rows if meets_all(row, step.where, step.mode)]

    def _select(self, rows, step: Select):
        self._need(step.columns)
        self.columns[self.current] = step.columns
        return [{name: row.get(name) for name in step.columns} for row in rows]

    def _exclude(self, rows, step: Exclude):
        self._need(step.columns)
        self.columns[self.current] = [name for name in self.columns[self.current] if name not in step.columns]
        return [{name: value for name, value in row.items() if name not in step.columns} for row in rows]

    def _rename(self, rows, step: Rename):
        self._need([step.column])
        if step.to in self.columns[self.current]:
            raise ToolError(f"There already is a column '{step.to}'.")
        self._keep_count_marks({step.column: step.to})
        self.columns[self.current] = [step.to if name == step.column else name for name in self.columns[self.current]]
        return [{step.to if name == step.column else name: value for name, value in row.items()} for row in rows]

    def _derive(self, rows, step: Derive):
        self._need(step.source_columns())
        self.notes += check_comparable(rows, step.where)
        if step.kind in ("days_since", "days_between"):
            self._note_unreadable(rows, set(step.source_columns()), moment, "dates")
        elif step.kind == "difference":
            self._note_unreadable(rows, set(step.source_columns()), number, "numbers")
        self._keep_count_marks(dict.fromkeys(step.source_columns(), step.as_))
        compute = derive(step)
        self.columns[self.current] = list(dict.fromkeys([*self.columns[self.current], step.as_]))
        return [{**row, step.as_: compute(row)} for row in rows]

    def _sort(self, rows, step: Sort):
        self._need([item.column for item in step.by])
        for item in reversed(step.by):
            blank = [row for row in rows if plain(row.get(item.column)) == ""]
            filled = [row for row in rows if plain(row.get(item.column)) != ""]
            has_versions = any(is_version(plain(row.get(item.column)), item.column) for row in filled)
            rows = sorted(filled, key=lambda row: sort_key(row.get(item.column), item.column, has_versions), reverse=item.direction == "desc") + blank
        return rows

    def _unique(self, rows, step: Unique):
        self._need(step.by)
        return [group[0] for group in grouped(rows, step.by).values()]

    def _top(self, rows, step: Top):
        self._need(step.group_by)
        return [row for group in grouped(rows, step.group_by).values() for row in group[: step.count]]

    def _join(self, rows, step: Join):
        right_on = step.right_on or step.on
        self._need([step.on])
        other = self._table(step.with_)
        self._need([right_on, *step.columns], step.with_)
        names = {
            name: f"{name}_{step.with_}" if name in self.columns[self.current] else name
            for name in step.columns or [name for name in self.columns[step.with_] if name != right_on]
        }
        if step.type != "anti":
            _refuse_repeats([*self.columns[self.current], *names.values()])
            self.columns[self.current] = [*self.columns[self.current], *names.values()]
        self._keep_count_marks(names)
        matches = grouped(other, [right_on])
        blank = dict.fromkeys(names.values(), "")
        joined = []
        for row in rows:
            key = str(plain(row.get(step.on))).casefold()
            found = matches.get((key,), []) if key else []
            if step.type == "anti":
                joined += [] if found else [row]
                continue
            joined += [{**row, **{new: match.get(old) for old, new in names.items()}} for match in (found if step.match == "all" else found[:1])]
            if not found and step.type == "left":
                joined.append({**row, **blank})
            if len(joined) > ROWS_IN_MEMORY:
                raise ToolError(f"The join makes more than {ROWS_IN_MEMORY} rows. Use match first or filter first.")
        return joined

    def _append(self, rows, step: Append):
        result = rows + self._table(step.with_)
        self.columns[self.current] = list(dict.fromkeys([*self.columns[self.current], *self.columns[step.with_]]))
        return result

    def _group(self, rows, step: Group):
        self._need(step.by + [item.column for item in step.aggregates if item.column])
        _refuse_repeats([*step.by, *(item.as_ for item in step.aggregates)])
        self._note_unreadable(rows, {item.column for item in step.aggregates if item.fn in ("sum", "average")}, number, "numbers")
        for name in sorted({item.column for item in step.aggregates if item.fn in ("min", "max")}):
            values = [value for row in rows if (value := plain(row.get(name))) != ""]
            if any(is_version(value, name) for value in values):
                self._note_unreadable(rows, {name}, lambda value: VERSION_PARTS.fullmatch(str(value).strip()), "versions")
            elif any(number(value) is not None for value in values):
                self._note_unreadable(rows, {name}, number, "numbers")
        result = [
            {**{name: group[0].get(name) for name in step.by}, **{item.as_: aggregate(item.fn, group, item.column) for item in step.aggregates}}
            for group in grouped(rows, step.by).values()
        ]
        self.count_columns |= {item.as_ for item in step.aggregates if item.fn.startswith("count")}
        self.current = step.into or self.current
        self.columns[self.current] = step.by + [item.as_ for item in step.aggregates]
        return result

    def _output(self, rows, step: Output):
        self._add_tab(step.tab, self.columns[self.current], rows)

    def _pivot(self, rows, step: Pivot):
        self._need(step.rows + step.columns + step.filters + [value.column for value in step.values])
        used = step.rows + step.columns + step.filters
        if len(set(used)) != len(used):
            raise ToolError("A pivot column can be used only once in rows, columns and filters.")
        if not rows or len(rows) > CSV_ABOVE_ROWS:
            raise ToolError(f"A PivotTable needs 1 to {CSV_ABOVE_ROWS} rows; this table has {len(rows)}.")
        numeric = {value.column for value in step.values if value.fn != "count"}
        self._note_unreadable(rows, numeric, number, "numbers")
        rows = [{**row, **{name: found for name in numeric if (found := number(row.get(name))) is not None}} for row in rows]
        shown = [value_name(value) for value in step.values]
        _refuse_repeats([*self.columns[self.current], *shown])
        self._add_tab(step.data_tab, self.columns[self.current], rows)
        self._add_tab(step.tab, [*step.rows, *step.columns, *shown], pivot_figures(rows, step))
        self.pivots.append(step)
        self.count_columns |= {value_name(value) for value in step.values if value.fn == "count"}


def _refuse_repeats(names: list[str]) -> None:
    counts = Counter(name.casefold() for name in names)
    repeated = next((name for name in names if counts[name.casefold()] > 1), None)
    if repeated:
        raise ToolError(f"The result would have two columns named '{repeated}'. Rename one, or choose another name.")


def value_name(value: PivotValue) -> str:
    return value.as_ or f"{value.fn} of {value.column}"


def pivot_figures(rows: list[dict], step: Pivot) -> list[dict]:
    table = []
    groups = grouped(rows, step.rows + step.columns)
    for _, group in sorted(groups.items(), key=lambda item: [sort_key(part) for part in item[0]]):
        row = {name: group[0].get(name) for name in step.rows + step.columns}
        for value in step.values:
            function = "count_nonempty" if value.fn == "count" else value.fn
            row[value_name(value)] = aggregate(function, group, value.column)
        table.append(row)
    return table


def read_inputs(current: Session, inputs: list[Input]) -> tuple[dict[str, Table], dict[str, list[str]], list[str]]:
    tables, sources, notes, total, cells = {}, {}, [], 0, 0
    for item in inputs:
        if item.name in tables:
            raise ToolError(f"Two inputs are named '{item.name}'.")
        combine, skipped, columns, rows = item.select == "all", [], [], []
        files = input_files(current, item.path, item.folder, item.pattern, item.subfolders, combine, FILES_MAX, skipped)
        for file in files:
            table = read_table(file, item.sheet, item.header_row)
            names = [*table.columns, *["SourceFile"] * combine]
            _refuse_repeats(names)
            columns += [name for name in names if name not in columns]
            for row in table.rows:
                rows.append({**row, "SourceFile": file.name} if combine else row)
                total += 1
                cells += len(table.columns)
                if cells > CELLS_IN_MEMORY:
                    raise ToolError(f"The inputs have more than {CELLS_IN_MEMORY} cells together. Leave out columns or rows first.")
                if total > ROWS_IN_MEMORY:
                    raise ToolError(f"The inputs have more than {ROWS_IN_MEMORY} rows together.")
            notes += table.notes
        if skipped:
            notes.append(f"{len(skipped)} files or subfolders matching the request were skipped because of their name or because they are links.")
        tables[item.name] = Table(columns, iter(rows))
        sources[item.name] = [f"{file.name} ({datetime.fromtimestamp(file.stat().st_mtime):%Y-%m-%d %H:%M})" for file in files]
    return tables, sources, notes


def with_numbers(columns: list[str], rows: list[dict]) -> list[dict]:
    numeric = []
    for name in columns:
        values = [value for row in rows if (value := plain(row.get(name))) != ""]
        if not re.search("version|build", name, re.IGNORECASE) and values and all(isinstance(value, str) and CLEAN_NUMBER.fullmatch(value) for value in values):
            numeric.append(name)
    return [{**row, **{name: number(row.get(name)) for name in numeric}} for row in rows] if numeric else rows


def write_result(current: Session, name: str, chain: Chain) -> dict[str, str]:
    """Say which file holds each tab."""
    label = f"Local_{safe_name(name) or 'Result'}"
    large = {tab: rows for tab, rows in chain.tabs.items() if len(rows) > CSV_ABOVE_ROWS}
    small = {tab: rows for tab, rows in chain.tabs.items() if tab not in large}
    workbook = str(current.files.write(label, small, "xlsx", partial(write_tabs, chain))) if small else ""
    files = dict.fromkeys(small, workbook) | {tab: str(current.files.write(f"{label}-{safe_name(tab)}", {tab: rows}, "csv")) for tab, rows in large.items()}
    chain.notes += cut_note(small.values())
    return files


def write_tabs(chain: Chain, path: Path, tabs: dict[str, list[dict]]) -> None:
    pivots = {pivot.tab: pivot for pivot in chain.pivots}
    workbook = Workbook()
    workbook.remove(workbook.active)
    for number_of_tab, (tab, rows) in enumerate(tabs.items(), 1):
        sheet = workbook.create_sheet(tab)
        if tab in pivots:
            pivot = pivots[tab]
            values = [(value.column, value.fn, value_name(value)) for value in pivot.values]
            columns, count = chain.tab_columns[pivot.data_tab], len(tabs[pivot.data_tab])
            sheet.add_pivot(pivot_table(number_of_tab, tab, pivot.data_tab, columns, count, pivot.rows, pivot.columns, pivot.filters, values))
        else:
            fill_sheet(sheet, chain.tab_columns[tab], with_numbers(chain.tab_columns[tab], rows))
    save_workbook(workbook, path)


def _hide_counts(rows: list[dict], columns: set[str], under: int) -> list[dict]:
    for name in columns:
        if rows and all(type(row.get(name)) is int for row in rows):
            hidden = hide_small([row[name] for row in rows], under)
            rows = [{**row, name: count} for row, count in zip(rows, hidden, strict=True)]
    return rows


def process_local_files(
    ctx: Context,
    inputs: Annotated[list[Input], Field(min_length=1, max_length=6, description="Tables to read: .xlsx, .xlsm, .csv or .tsv files")],
    steps: Annotated[list[AnyStep], Field(min_length=1, max_length=40, description="What to do, in order. Filter first; end with output or pivot")],
    output_name: Annotated[str, Field(min_length=1, max_length=60, description="Name for the workbook")] = "Result",
    show: Annotated[str | None, Field(description="Tab to show in the reply; the first when left out")] = None,
    rows_shown: Annotated[int, Field(ge=1, le=ROWS_MAX, description="Rows to show in the reply")] = ROWS_DEFAULT,
) -> Result:
    """Combine, filter, compute, group and pivot local tables with a chain of steps, and write one workbook.

    A pivot step makes a real Excel PivotTable. A tab of more than 100,000 rows is written as its own .csv.
    """
    current = session(ctx)
    tables, sources, notes = read_inputs(current, inputs)
    chain = Chain(tables)
    facts = {"inputFiles": sources, "inputRows": {name: len(rows) for name, rows in chain.tables.items()}}
    for step in steps:
        chain.run(step)
    if not chain.tabs:
        chain.run(Output(op="output", tab="Data"))
    if chain.unwritten:
        notes.append(f"The steps after the last output or pivot are in no tab: {', '.join(name for names in chain.unwritten.values() for name in names)}. Add an output step at the end.")
    shown = show or next(iter(chain.tabs))
    if shown not in chain.tabs:
        raise ToolError(f"There is no tab '{shown}'. Tabs: {', '.join(chain.tabs)}.")
    file_of = write_result(current, output_name, chain)
    files = list(dict.fromkeys(file_of.values()))
    facts |= {"steps": chain.counts, "tabs": {tab: len(rows) for tab, rows in chain.tabs.items()}, "files": files}
    rows = chain.tabs[shown]
    origins = [current.origin(item.path) for item in inputs if item.path]
    origin = next((found for found in origins if found[0] == "graph"), ("local file", ""))
    if origin[0] == "graph" and current.settings.hide_counts_under:
        rows = _hide_counts(rows, chain.count_columns, current.settings.hide_counts_under)
        notes += ["Small counts of tenant data are hidden for privacy. The file has the exact counts."] if rows != chain.tabs[shown] else []
    result = current.result(None, "process_local_files", f"Wrote {len(files)} file(s).", rows[:rows_shown], ALL_ROWS, facts, notes + chain.notes, origin=origin)
    result.total, result.file = len(rows), file_of[shown]
    return result
