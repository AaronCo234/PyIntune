import json
import operator
import re
import time
from collections import Counter
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

import regex
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .config import CSV_ABOVE_ROWS, ROWS_DEFAULT, ROWS_MAX

Operator = Literal[
    "eq", "ne", "in", "not_in", "contains", "not_contains", "starts_with", "ends_with",
    "empty", "not_empty", "gt", "gte", "lt", "lte",
]
ORDERED = {"gt": operator.gt, "gte": operator.ge, "lt": operator.lt, "lte": operator.le}
NUMBER_LENGTH = 300
PATTERN_SECONDS, PATTERN_SECONDS_TOTAL = 1, 60
MATCHES_MAX = 50
AMOUNT = re.compile(r"[+-]?\$?(\d{1,3}(,\d{3})+|\d{1,300})(\.\d+)?")
VERSION_PARTS = re.compile(r"\d{1,10}(\.\d{1,10})*")
VERSION = re.compile(r"\d{1,10}(\.\d{1,10})+")
FACT_ENTRIES_MAX, FACT_LENGTH_MAX = 50, 2000
REPLY_CHARACTERS = 100_000


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Condition(Strict):
    column: str
    op: Operator = "eq"
    value: Annotated[
        str | int | float | bool | list[str | int | float] | None, Field(description="A list only for in and not_in; leave out for empty and not_empty")
    ] = None

    @model_validator(mode="after")
    def _has_fitting_value(self):
        if self.op not in ("empty", "not_empty"):
            if self.value is None:
                raise ValueError(f"{self.op} needs a value. To find blanks use empty or not_empty.")
            if isinstance(self.value, list) and self.op not in ("in", "not_in"):
                raise ValueError(f"{self.op} takes one value. For a list use in or not_in.")
        return self


class Extraction(Strict):
    column: str
    as_: Annotated[str, Field(alias="as", description="Name of the new column")]
    pattern: Annotated[str | None, Field(max_length=500, description="Regular expression; group 1 is kept")] = None
    after: str | None = None
    before: str | None = None
    all: Annotated[bool, Field(description="Keep every match, not only the first")] = False


class ListOptions(Strict):
    """Choose, filter and shape the rows of a result."""

    limit: Annotated[int, Field(ge=1, le=ROWS_MAX, description="Rows to show in the reply")] = ROWS_DEFAULT
    save_file: Annotated[bool, Field(description="Write a result file even when every row fits in the reply")] = False
    where: Annotated[list[Condition], Field(max_length=20, description="Keep only matching rows")] = []
    where_mode: Annotated[Literal["all", "any"], Field(description="Match every condition, or any one")] = "all"
    columns: Annotated[list[str], Field(description="Keep only these columns, in this order")] = []
    exclude_columns: Annotated[list[str], Field(description="Leave these columns out")] = []
    unique_by: Annotated[str | None, Field(description="Keep one row per value of this column")] = None
    extract: Annotated[list[Extraction], Field(max_length=5, description="New columns made from text in a column")] = []
    pivot_rows: Annotated[list[str], Field(max_length=3, description="Count rows grouped by these columns")] = []
    pivot_count: Annotated[str | None, Field(description="Count only rows where this column has a value")] = None
    pivot_distinct: Annotated[bool, Field(description="Count different values of pivot_count")] = False
    format: Annotated[
        Literal["auto", "csv", "xlsx"], Field(description=f"auto writes .xlsx, or .csv above {CSV_ABOVE_ROWS} rows")
    ] = "auto"
    file_label: Annotated[str | None, Field(max_length=60, description="What the rows are, used in the file name")] = None
    cell_length: Annotated[int, Field(ge=20, le=2000, description="Longest cell in the reply")] = 300

    @model_validator(mode="after")
    def _has_column_to_compare(self):
        if self.pivot_distinct and not self.pivot_count:
            raise ValueError("pivot_distinct needs pivot_count, the column whose different values are counted.")
        return self


def plain(value: Any) -> str | int | float | bool:
    if value is None:
        return ""
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "; ".join(str(plain(item)) for item in value)
    return value


def parse_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    value = str(value).strip()
    if not re.match(r"\d{4}-\d\d-\d\d|\d{1,2}/\d{1,2}/\d{4}|\d{4}/\d{1,2}/\d{1,2}", value):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        for pattern in ("%m/%d/%Y", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %I:%M %p", "%m/%d/%Y %H:%M", "%Y/%m/%d", "%Y/%m/%d %H:%M:%S"):
            try:
                moment = datetime.strptime(value, pattern)
                break
            except ValueError:
                continue
        else:
            return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def days_ago(days: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_number(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    value = str(value).strip()
    return float(re.sub("[$,]", "", value)) if len(value) <= NUMBER_LENGTH and AMOUNT.fullmatch(value) else None


def is_version(value: Any, column: str) -> bool:
    value = str(value).strip()
    return VERSION.fullmatch(value) is not None and (value.count(".") > 1 or "version" in column.casefold())


def sort_key(value: Any, column: str = "", as_version: bool = False) -> tuple:
    value = plain(value)
    if value == "":
        return (0, 0)
    if is_version(value, column) or (as_version and VERSION_PARTS.fullmatch(str(value).strip())):
        return (4, tuple(map(int, str(value).strip().split("."))))
    number = parse_number(value)
    if number is not None:
        return (1, number)
    moment = parse_time(value)
    return (2, moment.timestamp()) if moment else (3, str(value).casefold())


def meets(row: dict, condition: Condition) -> bool:
    cell = plain(row.get(condition.column))
    shown = str(cell).casefold()
    if condition.op in ("empty", "not_empty"):
        return (shown.strip() == "") == (condition.op == "empty")
    if condition.op in ("in", "not_in"):
        wanted = condition.value if isinstance(condition.value, list) else str(condition.value).split(";")
        return (shown in {str(value).strip().casefold() for value in wanted}) == (condition.op == "in")
    wanted = str(plain(condition.value)).casefold()
    if condition.op in ORDERED:
        left, right = comparison_keys(cell, condition)
        return left[0] == right[0] and ORDERED[condition.op](left, right)
    return {
        "eq": shown == wanted,
        "ne": shown != wanted,
        "contains": wanted in shown,
        "not_contains": wanted not in shown,
        "starts_with": shown.startswith(wanted),
        "ends_with": shown.endswith(wanted),
    }[condition.op]


def comparison_keys(cell: Any, condition: Condition) -> tuple[tuple, tuple]:
    as_version = any(is_version(value, condition.column) for value in (cell, condition.value))
    return sort_key(cell, condition.column, as_version), sort_key(condition.value, condition.column, as_version)


def check_comparable(rows: list[dict], conditions: list[Condition]) -> list[str]:
    notes = []
    for condition in conditions:
        if condition.op in ORDERED:
            pairs = [comparison_keys(row.get(condition.column), condition) for row in rows if plain(row.get(condition.column)) != ""]
            unlike = sum(left[0] != right[0] for left, right in pairs)
            if pairs and unlike == len(pairs):
                raise ToolError(f"'{condition.value}' cannot be compared with the values in '{condition.column}'. Use a number, version or date like theirs.")
            if unlike:
                notes.append(f"{unlike} values in '{condition.column}' cannot be compared with '{condition.value}', so they do not match that condition.")
    return notes


def meets_all(row: dict, conditions: list[Condition], mode: str) -> bool:
    if not conditions:
        return True
    return (all if mode == "all" else any)(meets(row, condition) for condition in conditions)


class Finder:
    def __init__(self, pattern: str):
        self._seconds_left = PATTERN_SECONDS_TOTAL
        try:
            self._pattern = regex.compile(pattern)
        except regex.error as error:
            raise ToolError(f"'{pattern}' is not a valid regular expression: {error}") from None

    def find(self, value: str, every: bool = False) -> list[str]:
        started = time.perf_counter()
        found = []
        try:
            if self._seconds_left <= 0:
                raise TimeoutError
            for match in self._pattern.finditer(value, timeout=min(PATTERN_SECONDS, self._seconds_left)):
                if len(found) == MATCHES_MAX:
                    found.append(f"... (only the first {MATCHES_MAX} matches)")
                    break
                found.append((match[1] if self._pattern.groups else match[0]) or "")
                if not every:
                    break
        except TimeoutError:
            raise ToolError(f"The regular expression '{self._pattern.pattern}' takes too long. Use a simpler one.") from None
        self._seconds_left -= time.perf_counter() - started
        return found


def shape_rows(rows: Iterable[dict], options: ListOptions, notes: list[str]) -> list[dict]:
    rows = list(_extract(rows, options.extract))
    if rows:
        _check_columns(dict.fromkeys(name for row in rows for name in row), options)
        notes += check_comparable(rows, options.where)
    kept = []
    seen = set()
    for row in rows:
        if not meets_all(row, options.where, options.where_mode):
            continue
        if options.unique_by:
            value = str(plain(row.get(options.unique_by))).casefold()
            if value in seen:
                continue
            seen.add(value)
        kept.append(row)
    return kept


def _extract(rows: Iterable[dict], extractions: list[Extraction]) -> Iterator[dict]:
    patterns = []
    for item in extractions:
        if bool(item.pattern) == bool(item.after or item.before):
            raise ToolError(f"The extraction '{item.as_}' needs either a pattern or after/before text.")
        ending = f"(.*?){regex.escape(item.before)}" if item.before else r"([^\r\n]*)"
        source = item.pattern or regex.escape(item.after or "") + ending
        patterns.append((item, Finder(source)))
    rows = list(rows)
    columns = dict.fromkeys(name for row in rows for name in [*row, *(item.as_ for item in extractions)])
    for row in rows:
        for item, pattern in patterns:
            if item.column not in columns:
                raise ToolError(f"There is no column '{item.column}'. Columns: {column_list(columns)}.")
            row = {**row, item.as_: "; ".join(pattern.find(str(plain(row.get(item.column))), item.all))}
        yield row


def column_list(names: Iterable[str]) -> str:
    return mask(", ".join(names))[:FACT_LENGTH_MAX]


def _check_columns(columns: Iterable[str], options: ListOptions) -> None:
    named = [condition.column for condition in options.where] + options.columns + options.exclude_columns + options.pivot_rows
    named += [name for name in (options.unique_by, options.pivot_count) if name]
    missing = [name for name in named if name not in columns]
    if missing:
        raise ToolError(f"There is no column '{missing[0]}'. Columns: {column_list(columns)}.")
    if "count" in options.pivot_rows:
        raise ToolError("pivot_rows cannot use a column named 'count', because the result has its own.")


def choose_columns(rows: list[dict], options: ListOptions) -> list[dict]:
    if options.columns:
        rows = [{name: row.get(name) for name in options.columns} for row in rows]
    if options.exclude_columns:
        rows = [{name: value for name, value in row.items() if name not in options.exclude_columns} for row in rows]
    return rows


def count_pivot(rows: list[dict], options: ListOptions) -> list[dict]:
    if not options.pivot_rows:
        return []
    groups = {}
    for row in rows:
        key = tuple(plain(row.get(name)) for name in options.pivot_rows)
        value = plain(row.get(options.pivot_count)) if options.pivot_count else True
        if value != "":
            groups.setdefault(key, []).append(value)
    ordered = sorted(groups.items(), key=lambda group: [sort_key(value) for value in group[0]])
    return [
        {**dict(zip(options.pivot_rows, key, strict=True)), "count": len(set(map(str, values)) if options.pivot_distinct else values)}
        for key, values in ordered
    ]


def count_by(rows: Iterable[dict], name: str) -> dict[str, int]:
    return dict(Counter(str(plain(row.get(name))) or "(blank)" for row in rows).most_common())


def hide_small(counts: list[int], under: int) -> list[int | str]:
    hidden = {place for place, count in enumerate(counts) if 0 < count < under}
    others = [place for place, count in enumerate(counts) if count >= under]
    if len(hidden) == 1 and others:
        hidden.add(min(others, key=counts.__getitem__))
    return [("hidden" if count >= under else f"fewer than {under}") if place in hidden else count for place, count in enumerate(counts)]


def hide_small_facts(facts: Any, under: int) -> Any:
    if isinstance(facts, list) and facts and all(isinstance(item, dict) and "devices" in item for item in facts):
        counts = hide_small([item["devices"] for item in facts], under)
        return [{**item, "devices": count} for item, count in zip(facts, counts, strict=True)]
    if not isinstance(facts, dict):
        return facts
    if facts and all(type(count) is int for count in facts.values()):
        return dict(zip(facts, hide_small(list(facts.values()), under), strict=True))
    return {name: hide_small_facts(value, under) for name, value in facts.items()}


SOCIAL_SECURITY = re.compile(r"(?<![\w-])\d{3}-\d{2}-\d{4}(?![\w-])")
PAYMENT_CARD = re.compile(r"(?<![\w-])(?:\d{4}([ -])\d{4}\1\d{4}\1\d{4}|\d{4}([ -])\d{6}\2\d{5})(?![\w-])")


def mask(value: str) -> str:
    return PAYMENT_CARD.sub("[card number]", SOCIAL_SECURITY.sub("[social security number]", value))


def show_fact(value: Any) -> Any:
    if isinstance(value, str):
        return mask(value)[:FACT_LENGTH_MAX]
    if isinstance(value, dict):
        shown = {mask(str(name)): show_fact(item) for name, item in list(value.items())[:FACT_ENTRIES_MAX]}
        return shown | ({"...": f"{len(value) - FACT_ENTRIES_MAX} more"} if len(value) > FACT_ENTRIES_MAX else {})
    if isinstance(value, (list, tuple)):
        return [show_fact(item) for item in value[:FACT_ENTRIES_MAX]] + [f"... {len(value) - FACT_ENTRIES_MAX} more"] * (len(value) > FACT_ENTRIES_MAX)
    return value


def fit_rows(rows: Iterable[dict], cell_length: int, characters: int) -> list[dict]:
    shown, budget = [], characters
    for row in rows:
        row = show_row(row, cell_length)
        characters -= sum(len(name) + len(str(value)) for name, value in row.items())
        if characters < 0:
            if not shown:
                shown.append(_narrowed(row, budget))
            break
        shown.append(row)
    return shown


def _narrowed(row: dict, characters: int) -> dict:
    kept = {}
    for name, value in row.items():
        characters -= len(name) + len(str(value))
        if characters < 0:
            break
        kept[name] = value
    return kept | {"...": f"{len(row) - len(kept)} more columns do not fit in the reply"}


def show_row(row: dict, cell_length: int) -> dict:
    shown = {}
    for name, value in row.items():
        value = plain(value)
        if isinstance(value, str):
            value = mask(value)
            if len(value) > cell_length:
                value = value[:cell_length] + "..."
        shown[mask(name)] = value
    return shown
