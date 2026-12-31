import csv
import io
import json
import re
import tempfile
import time
import zipfile
import zlib
from collections.abc import Iterator
from threading import Lock
from typing import Any

import requests
from mcp.server.mcpserver.exceptions import ToolError
from msal.exceptions import MsalServiceError
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

from . import graph
from .graph import REPORT_ACTIONS, ConnectionFailure, Graph, GraphError
from .result_files import CSV_LINE_LENGTH
from .sign_in import TIMEOUT_SECONDS, EntraSignIn

EXPORT_JOBS = "beta/deviceManagement/reports/exportJobs"
READ_ONLY_POSTS = {
    EXPORT_JOBS,
    "v1.0/identity/conditionalAccess/evaluate",
    *(f"beta/deviceManagement/reports/{action}" for action in REPORT_ACTIONS),
}
BUSY = (429, 500, 502, 503, 504)
EXPORT_GAP_SECONDS = 12
EXPORT_BUSY_SECONDS = 60
EXPORT_ATTEMPTS = 4
EXPORT_POLL_SECONDS = 4
EXPORT_TIMEOUT_SECONDS = 900
EXPORT_UNPACKED_BYTES = 1024**3
EXPORT_MAX_BYTES = 2 * 1024**3
EXPORT_HOST = re.compile(r"https://[a-z0-9-]+\.blob\.core\.windows\.net/")


class TenantGraph(Graph):
    source = "graph"

    def __init__(self, environment: str, entra: EntraSignIn):
        super().__init__(environment)
        self._entra = entra
        entra.on_other_account = self._forget_all
        self._export_lock = Lock()
        self._last_export = -float("inf")
        self._session = requests.Session()
        retry = Retry(
            total=3,
            redirect=0,
            allowed_methods=("GET", "POST"),
            backoff_factor=1,
            backoff_jitter=1,
            status_forcelist=BUSY,
            retry_after_max=30,
            raise_on_status=False,
        )
        self._session.mount(graph.GRAPH_ROOT, HTTPAdapter(max_retries=retry))
        self._session.mount(graph.GRAPH_ROOT + EXPORT_JOBS, HTTPAdapter(max_retries=0))

    def _forget_all(self) -> None:
        self._cache = {}

    @property
    def account(self) -> str:
        return self._entra.account

    def sign_in(self) -> None:
        with _reported_failures():
            self._entra.token()

    def _close_session(self) -> bool:
        return self._entra.sign_out()

    def _request(self, method: str, path: str, body: dict | None = None) -> tuple[int, Any]:
        if method != "GET" and (method != "POST" or path not in READ_ONLY_POSTS):
            raise ToolError("Blocked: this server only reads.")
        with _reported_failures():
            response = self._send(method, path, body, self._entra.token())
            if response.status_code == 401:
                response = self._send(method, path, body, self._entra.token(force_refresh=True))
            if response.status_code not in (200, 201):
                return response.status_code, None
            if path.split("?")[0].endswith("/$count"):
                return 200, int(response.content.decode("utf-8-sig"))
            return 200, json.loads(response.content.decode("utf-8-sig"))

    def _send(self, method: str, path: str, body: dict | None, token: str) -> requests.Response:
        def authorize(request):
            request.headers["Authorization"] = f"Bearer {token}"
            return request

        headers = {"ConsistencyLevel": "eventual"} if "$count" in path else {}
        return self._session.request(
            method,
            graph.GRAPH_ROOT + path,
            json=body,
            headers=headers,
            auth=authorize,
            timeout=TIMEOUT_SECONDS,
            allow_redirects=False,
        )

    def export(self, report: str, filter: str = "") -> Iterator[dict[str, str]]:
        job = self._create_export(report, filter)
        link = self._wait_for_export(report, job)
        if not EXPORT_HOST.match(link):
            raise ToolError("Blocked: the export is not on a Microsoft storage address.")
        with tempfile.TemporaryFile() as archive:
            with _reported_failures():
                self._download(link, archive)
            yield from read_export(archive)

    def _create_export(self, report: str, filter: str) -> str:
        body = {
            "reportName": report,
            "format": "csv",
            "localizationType": "LocalizedValuesAsAdditionalColumn",
            "filter": filter,
        }
        with self._export_lock:
            for attempt in range(EXPORT_ATTEMPTS):
                time.sleep(max(0, self._last_export + EXPORT_GAP_SECONDS - time.monotonic()))
                status, job = self._request("POST", EXPORT_JOBS, body)
                self._last_export = time.monotonic()
                if status == 200:
                    return job["id"]
                if status != 429 or attempt == EXPORT_ATTEMPTS - 1:
                    break
                time.sleep(EXPORT_BUSY_SECONDS)
        raise GraphError(status, f"the export of {report}")

    def _wait_for_export(self, report: str, job: str) -> str:
        deadline = time.monotonic() + EXPORT_TIMEOUT_SECONDS
        problem = ""
        while time.monotonic() < deadline:
            try:
                status, state = self._request("GET", f"{EXPORT_JOBS}('{job}')")
                problem = "" if status == 200 else f" Microsoft last answered HTTP {status}."
            except ConnectionFailure as error:
                status, state, problem = BUSY[0], None, f" {error}"
            if status == 200 and state["status"] == "completed":
                return state["url"]
            if status == 200 and state["status"] in ("failed", "cancelled"):
                raise ToolError(f"Intune could not create the export {report}.")
            if status != 200 and status not in BUSY:
                raise GraphError(status, f"the export of {report}")
            time.sleep(EXPORT_POLL_SECONDS)
        raise ToolError(f"The export {report} was not ready within {EXPORT_TIMEOUT_SECONDS // 60} minutes.{problem}")

    @staticmethod
    def _download(link: str, target) -> None:
        deadline = time.monotonic() + EXPORT_TIMEOUT_SECONDS
        with requests.get(
            link, stream=True, timeout=TIMEOUT_SECONDS, allow_redirects=False, auth=lambda request: request
        ) as response:
            if response.status_code != 200:
                raise ToolError(f"The export download answered HTTP {response.status_code}.")
            size = 0
            for block in response.iter_content(1024 * 1024):
                size += len(block)
                if size > EXPORT_MAX_BYTES or time.monotonic() > deadline:
                    raise ToolError("The export download is too large or too slow.")
                target.write(block)


def read_export(archive) -> Iterator[dict[str, str]]:
    csv.field_size_limit(CSV_LINE_LENGTH)
    with _reported_failures(), zipfile.ZipFile(archive) as package, package.open(package.namelist()[0]) as content:
        if package.infolist()[0].file_size > EXPORT_UNPACKED_BYTES:
            raise ToolError("The export is too large to read. Limit it to one device, policy or app.")
        yield from csv.DictReader(io.TextIOWrapper(content, encoding="utf-8-sig", newline=""))


class _reported_failures:
    def __enter__(self):
        return self

    def __exit__(self, kind, error, trace):
        if isinstance(error, (requests.RequestException, MsalServiceError)):
            raise ConnectionFailure(f"Microsoft could not be reached ({kind.__name__}). Try again.") from error
        if isinstance(error, (ValueError, IndexError, csv.Error, zlib.error, zipfile.BadZipFile)):
            raise ConnectionFailure("Microsoft's answer could not be read. A proxy may have replaced it. Try again.") from error
