import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from typing import Any
from urllib.parse import quote

from mcp.server.mcpserver.exceptions import ToolError

GRAPH_ROOT = "https://graph.microsoft.com/"
MAX_PAGES = 500
READS_AT_ONCE = 4
REPORT_PAGE_SIZE = 1000
REPORT_ACTIONS = ("getConfigurationPoliciesReportForDevice", "getConfigurationSettingsReport")


class GraphError(ToolError):
    def __init__(self, status: int, path: str):
        self.status = status
        area = path.split("?")[0]
        reasons = {
            400: "The request was not accepted.",
            401: "The sign-in was refused. Run sign_out and try again.",
            403: "The app may lack consent for the permission, or your account may lack an active role for it. "
            "To use another account, run sign_out and try again.",
            404: "It was not found.",
            429: "The service is busy. Try again in a minute.",
        }
        super().__init__(f"Microsoft Graph answered HTTP {status} for {area}. {reasons.get(status, 'Try again later.')}")


class ConnectionFailure(ToolError):
    pass


class NoMatch(ToolError):
    pass


def text(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def url(path: str, *, count: bool = False, **options: Any) -> str:
    parts = [f"${name}={quote(str(value), safe='')}" for name, value in options.items() if value]
    if count:
        parts.append("$count=true")
    return f"{path}?{'&'.join(parts)}" if parts else path


def read_each(read: Callable[[Any], Any], items: Iterable) -> list:
    with ThreadPoolExecutor(READS_AT_ONCE) as pool:
        return list(pool.map(read, items))


class Graph(ABC):
    source: str

    def __init__(self, environment: str):
        self.environment = environment
        self._cache = {}
        self._loading = {}
        self._lock = Lock()

    @property
    @abstractmethod
    def account(self) -> str: ...

    @abstractmethod
    def sign_in(self) -> None: ...

    @abstractmethod
    def _close_session(self) -> bool: ...

    @abstractmethod
    def _request(self, method: str, path: str, body: dict | None = None) -> tuple[int, Any]: ...

    @abstractmethod
    def export(self, report: str, filter: str = "") -> Iterator[dict[str, str]]: ...

    def sign_out(self) -> bool:
        was_signed_in = self._close_session()
        self._cache = {}
        return was_signed_in

    def get(self, path: str) -> Any:
        return self._answer("GET", path)

    def _answer(self, method: str, path: str, body: dict | None = None) -> Any:
        status, answer = self._request(method, path, body)
        if status != 200:
            raise GraphError(status, path)
        return answer

    def find(self, path: str) -> Any:
        try:
            return self.get(path)
        except GraphError as error:
            if error.status == 404:
                return None
            raise

    def list(self, path: str) -> list[dict]:
        records, is_complete = self.first_pages(path, MAX_PAGES)
        if not is_complete:
            raise ToolError(f"Microsoft Graph returned more than {MAX_PAGES} pages, so the list is incomplete.")
        return records

    def first_pages(self, path: str, pages: int) -> tuple[list[dict], bool]:
        records = []
        next_path = path
        for _ in range(pages):
            page = self.get(next_path)
            records += page["value"]
            link = page.get("@odata.nextLink")
            if not link:
                return records, True
            if not link.startswith(GRAPH_ROOT):
                raise ToolError("Blocked: Microsoft Graph returned a link to another host.")
            next_path = link.removeprefix(GRAPH_ROOT)
        return records, False

    def report(self, action: str, columns: list[str], filter: str) -> list[dict]:
        path = f"beta/deviceManagement/reports/{action}"
        rows = []
        for _ in range(MAX_PAGES):
            body = {"select": columns, "filter": filter, "skip": len(rows), "top": REPORT_PAGE_SIZE}
            table = self._answer("POST", path, body)
            names = [column["Column"] for column in table["Schema"]]
            rows += [dict(zip(names, values, strict=True)) for values in table["Values"]]
            if len(rows) >= table.get("TotalRowCount", 0) and len(table["Values"]) < REPORT_PAGE_SIZE:
                return rows
            if not table["Values"]:
                break
        raise ToolError(f"The report {action} stopped before its last row, so the list is incomplete.")

    def evaluate_access(self, body: dict) -> list[dict]:
        answer = self._answer("POST", "v1.0/identity/conditionalAccess/evaluate", body)
        if answer.get("@odata.nextLink"):
            raise ToolError("Microsoft returned only part of the policies, so the sign-in cannot be judged.")
        return answer["value"]

    def forget(self, key: Any) -> None:
        self._cache.pop(key, None)

    def cached(self, key: Any, minutes: float, load: Callable[[], Any]) -> Any:
        with self._lock:
            loading = self._loading.setdefault(key, Lock())
        with loading:
            cache = self._cache
            entry = cache.get(key)
            if entry and entry[0] > time.monotonic():
                return entry[1]
            value = load()
            cache[key] = (time.monotonic() + minutes * 60, value)
            return value

    def names(self, path: str) -> dict[str, str]:
        return self.cached(path, 30, lambda: {item["id"]: item["displayName"] for item in self.list(path)})
