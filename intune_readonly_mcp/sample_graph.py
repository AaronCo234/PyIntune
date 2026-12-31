import copy
import time
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit

from . import graph, odata
from .graph import Graph
from .sample_data import build_exports, build_reports, build_store, evaluate_policies

STORE_SECONDS = 60
SINGLE_OBJECTS = {"windowsProtectionState"}


class SampleGraph(Graph):
    source = "sample"

    def __init__(self):
        super().__init__("Sample")
        self._renew()
        self._signed_in = False

    def _renew(self) -> None:
        self._store, self._built = build_store(), time.monotonic()

    @property
    def account(self) -> str:
        return "sample.admin@example.com" if self._signed_in else ""

    def sign_in(self) -> None:
        self._signed_in = True

    def _close_session(self) -> bool:
        was_signed_in, self._signed_in = self._signed_in, False
        return was_signed_in

    def export(self, report: str, filter: str = "") -> Iterator[dict[str, str]]:
        rows = build_exports(self._store)[report]
        return (dict(row) for row in rows if not filter or odata.matches(filter, row))

    def _request(self, method: str, path: str, body: dict | None = None) -> tuple[int, Any]:
        self._signed_in = True
        if time.monotonic() - self._built > STORE_SECONDS:
            self._renew()
        parts = urlsplit(path)
        location = parts.path.split("/", 1)[1]
        if method == "POST":
            return 200, self._answer_post(location, body)
        options = {name.removeprefix("$"): value for name, value in parse_qsl(parts.query)}
        counting = location.endswith("/$count")
        found = self._find(location.removesuffix("/$count"))
        if found is None:
            return 404, None
        if counting:
            return 200, len(found)
        if isinstance(found, list):
            return 200, self._page(parts.path, location, found, options)
        return 200, _select(self._expand(location, found, options), options)

    def _find(self, location: str) -> Any:
        if location in self._store:
            return copy.copy(self._store[location])
        parent, _, last = location.rpartition("/")
        if not parent:
            return None
        owner = self._find(parent)
        if isinstance(owner, list):
            if last.startswith("microsoft.graph."):
                return [item for item in owner if item["@odata.type"] == f"#{last}"]
            wanted = last.casefold()
            return next((item for item in owner if item.get("id", "").casefold() == wanted), None)
        if owner is None or last in SINGLE_OBJECTS:
            return None
        canonical = f"{parent.rpartition('/')[0]}/{owner['id']}/{last}"
        return self._store.get(canonical, [])

    def _page(self, path: str, location: str, records: list[dict], options: dict[str, str]) -> dict:
        if "filter" in options:
            records = [record for record in records if odata.matches(options["filter"], record)]
        if location == "auditLogs/signIns" and "signInEventTypes" not in options.get("filter", ""):
            records = [record for record in records if record.get("isInteractive", True)]
        if "search" in options:
            name, _, word = options["search"].strip('"').partition(":")
            records = [record for record in records if word.casefold() in (record.get(name) or "").casefold()]
        if "orderby" in options:
            name, _, direction = options["orderby"].partition(" ")
            records = sorted(records, key=lambda record: record.get(name) or "", reverse=direction == "desc")
        start, size = int(options.get("skip", 0)), int(options.get("top", 1000))
        page = [_select(self._expand(f"{location}/{record.get('id')}", record, options), options) for record in records[start : start + size]]
        result = {"value": page}
        if start + size < len(records):
            options = options | {"skip": str(start + size)}
            query = "&".join(f"${name}={quote(value, safe='')}" for name, value in options.items())
            result["@odata.nextLink"] = f"{graph.GRAPH_ROOT}{path}?{query}"
        return result

    def _expand(self, location: str, record: dict, options: dict[str, str]) -> dict:
        record = copy.deepcopy(record)
        if "expand" in options:
            name = options["expand"].split("(")[0].rsplit("/", 1)[-1]
            record.setdefault(name, copy.deepcopy(self._store.get(f"{location}/{name}", [])))
        return record

    def _answer_post(self, location: str, body: dict) -> dict:
        if location == "identity/conditionalAccess/evaluate":
            return {"value": evaluate_policies(self._store, body)}
        rows = build_reports(self._store)[location.rsplit("/", 1)[1]]
        rows = [row for row in rows if odata.matches(body["filter"], row)]
        page = rows[body["skip"] : body["skip"] + body["top"]]
        return {
            "TotalRowCount": len(rows),
            "Schema": [{"Column": column} for column in body["select"]],
            "Values": [[row.get(column) for column in body["select"]] for row in page],
        }


def _select(record: dict, options: dict[str, str]) -> dict:
    if "select" not in options or "expand" in options:
        return record
    wanted = {*options["select"].split(","), "@odata.type"}
    return {name: value for name, value in record.items() if name in wanted}
