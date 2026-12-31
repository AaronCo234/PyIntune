import io
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from json import dumps, loads

import msal
import pytest
import requests
from mcp.server.mcpserver.exceptions import ToolError

from intune_readonly_mcp import graph as graph_module
from intune_readonly_mcp import tenant_graph
from intune_readonly_mcp.devices import all_devices, wired_address


class FakeSignIn:
    account = "someone"

    def token(self, force_refresh=False):
        return "renewed" if force_refresh else "first"


@pytest.fixture
def graph(monkeypatch):
    replies = []
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = self.rfile.read(int(self.headers["Content-Length"] or 0))
            requests.append((self.command, self.path, self.headers["Authorization"], loads(body) if body else None))
            status, body, headers = replies.pop(0)
            content = body if isinstance(body, bytes) else dumps(body).encode()
            self.send_response(status)
            for name, value in {"Content-Length": str(len(content)), **headers}.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(content)

        do_POST = do_GET

        def log_message(self, *arguments):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    root = f"http://127.0.0.1:{server.server_port}/"
    monkeypatch.setattr(graph_module, "GRAPH_ROOT", root)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    graph = tenant_graph.TenantGraph("Test", FakeSignIn())
    graph.replies, graph.requests, graph.root = replies, requests, root
    yield graph
    server.shutdown()
    server.server_close()


def page(*names, link=None):
    body = {"value": [{"id": name, "deviceName": name} for name in names]}
    if link:
        body["@odata.nextLink"] = link
    return 200, body, {}


def test_reads_every_page_of_devices(graph):
    graph.replies += [page("a", link=graph.root + "next"), page("b")]
    assert [device["id"] for device in all_devices(graph)] == ["a", "b"]
    assert "deviceManagement/managedDevices?$select=" in graph.requests[0][1]
    assert graph.requests[1][:3] == ("GET", "/next", "Bearer first")


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_retries_when_the_service_is_busy(graph, status):
    graph.replies += [(status, {}, {}), page("a")]
    assert len(graph.list("x")) == 1


def test_reports_the_status_when_retries_run_out(graph):
    graph.replies += [(503, {}, {})] * 5
    with pytest.raises(ToolError, match="HTTP 503"):
        graph.list("x")


def test_reports_an_unreachable_graph(graph, monkeypatch):
    monkeypatch.setattr(graph_module, "GRAPH_ROOT", "http://127.0.0.1:1/")
    with pytest.raises(ToolError, match="could not be reached"):
        graph.get("x")


def test_reports_an_entra_outage_without_its_details(graph, monkeypatch):
    def fail(self, force_refresh=False):
        raise msal.exceptions.MsalServiceError(error="503", error_description="private detail")

    monkeypatch.setattr(FakeSignIn, "token", fail)
    with pytest.raises(ToolError, match="could not be reached") as caught:
        graph.get("x")
    assert "private detail" not in str(caught.value)


def test_renews_the_token_once_after_401(graph):
    graph.replies += [(401, {}, {}), page("a")]
    assert len(graph.list("x")) == 1
    assert [request[2] for request in graph.requests] == ["Bearer first", "Bearer renewed"]


@pytest.mark.parametrize("suffix", ["https://attacker.example/next", "lookalike"])
def test_never_sends_the_token_to_another_host(graph, suffix):
    link = graph.root.rstrip("/") + ".attacker.example/" if suffix == "lookalike" else suffix
    graph.replies += [page("a", link=link)]
    with pytest.raises(ToolError, match="another host"):
        graph.list("x")


@pytest.mark.parametrize(
    ("status", "headers", "message"),
    [(403, {}, "consent"), (400, {}, "HTTP 400"), (302, {"Location": "/other"}, "HTTP 302")],
)
def test_a_failed_page_never_gives_partial_data(graph, status, headers, message):
    graph.replies += [page("a", link=graph.root + "next"), (status, {}, headers)]
    with pytest.raises(ToolError, match=message):
        graph.list("x")
    assert len(graph.requests) == 2


def test_stops_at_the_page_cap(graph, monkeypatch):
    monkeypatch.setattr(graph_module, "MAX_PAGES", 2)
    graph.replies += [page("a", link=graph.root + "next")] * 2
    with pytest.raises(ToolError, match="incomplete"):
        graph.list("x")


@pytest.mark.parametrize(("method", "path"), [
    ("POST", "beta/deviceManagement/managedDevices"), ("DELETE", "beta/deviceManagement/reports/exportJobs"), ("PATCH", "v1.0/users/x"),
    ("POST", "beta/deviceManagement/managedDevices('x')/wipe"),
])
def test_only_reading_requests_leave_the_server(graph, method, path):
    with pytest.raises(ToolError, match="only reads"):
        graph._request(method, path, {})
    assert graph.requests == []


def test_reports_are_paged_by_row_count(graph, monkeypatch):
    monkeypatch.setattr(graph_module, "REPORT_PAGE_SIZE", 2)
    schema = [{"Column": "Name"}]
    graph.replies += [(200, {"Schema": schema, "Values": [["a"], ["b"]]}, {}), (200, {"Schema": schema, "Values": [["c"]]}, {})]
    rows = graph.report("getConfigurationSettingsReport", ["Name"], "")
    assert [row["Name"] for row in rows] == ["a", "b", "c"]
    assert [request[3]["skip"] for request in graph.requests] == [0, 2]


def packed(text):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("report.csv", text)
    return archive.getvalue()


def test_an_export_is_downloaded_without_the_token(graph, monkeypatch):
    monkeypatch.setattr(tenant_graph, "EXPORT_HOST", tenant_graph.re.compile(graph.root))
    graph.replies += [
        (201, {"id": "job"}, {}), (503, {}, {}), (200, {"status": "inProgress"}, {}), (200, {"status": "completed", "url": graph.root + "blob"}, {}),
        (200, packed("\ufeffName\r\nPC-1\r\n"), {}),
    ]
    assert list(graph.export("Devices", "(X eq 'y')")) == [{"Name": "PC-1"}]
    assert graph.requests[0][3]["reportName"] == "Devices"
    assert graph.requests[-1][:3] == ("GET", "/blob", None)


@pytest.mark.parametrize("link", ["https://evil.example/x", "https://a.blob.core.windows.net.evil.example/", "http://a.blob.core.windows.net/"])
def test_an_export_from_another_host_is_blocked(graph, link):
    graph.replies += [(201, {"id": "job"}, {}), (200, {"status": "completed", "url": link}, {})]
    with pytest.raises(ToolError, match="storage address"):
        list(graph.export("Devices"))


def test_a_busy_export_service_is_asked_again(graph):
    graph.replies += [(429, {}, {}), (201, {"id": "job"}, {}), (200, {"status": "failed"}, {})]
    with pytest.raises(ToolError, match="could not create"):
        list(graph.export("Devices"))


def test_signing_out_forgets_cached_data(graph):
    graph._entra.sign_out = lambda: True
    assert graph.cached("k", 5, lambda: 1) == 1
    graph.sign_out()
    assert graph.cached("k", 5, lambda: 2) == 2


def test_a_cancelled_export_stops_at_once(graph):
    graph.replies += [(201, {"id": "job"}, {}), (200, {"status": "cancelled"}, {})]
    with pytest.raises(ToolError, match="could not create"):
        list(graph.export("Devices"))


def test_a_proxy_page_is_reported_as_a_connection_problem(graph):
    graph.replies += [(200, b"<html>Sign in to the proxy</html>", {})]
    with pytest.raises(graph_module.ConnectionFailure, match="could not be read"):
        graph.get("x")


def test_a_damaged_export_is_reported(graph, monkeypatch):
    monkeypatch.setattr(tenant_graph, "EXPORT_HOST", tenant_graph.re.compile(graph.root))
    graph.replies += [(201, {"id": "job"}, {}), (200, {"status": "completed", "url": graph.root + "blob"}, {}), (200, b"not a zip", {})]
    with pytest.raises(ToolError, match="could not be read"):
        list(graph.export("Devices"))


def test_a_report_that_ends_early_is_not_shown_as_complete(graph):
    schema = [{"Column": "Name"}]
    graph.replies += [(200, {"TotalRowCount": 3, "Schema": schema, "Values": [["a"]]}, {}), (200, {"TotalRowCount": 3, "Schema": schema, "Values": []}, {})]
    with pytest.raises(ToolError, match="incomplete"):
        graph.report("getConfigurationSettingsReport", ["Name"], "")


def test_another_account_does_not_get_cached_data(graph):
    assert graph.cached("k", 5, lambda: "first account") == "first account"
    graph._entra.on_other_account()
    assert graph.cached("k", 5, lambda: "second account") == "second account"


def test_a_damaged_archive_is_reported(graph, monkeypatch):
    monkeypatch.setattr(tenant_graph, "EXPORT_HOST", tenant_graph.re.compile(graph.root))
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as package:
        package.writestr("report.csv", "Name\n" + "PC-1\n" * 5000)
    content = bytearray(archive.getvalue())
    content[45:55] = b"\xff" * 10
    graph.replies += [(201, {"id": "job"}, {}), (200, {"status": "completed", "url": graph.root + "blob"}, {}), (200, bytes(content), {})]
    with pytest.raises(ToolError, match="could not be read"):
        list(graph.export("Devices"))


def test_an_export_that_never_finishes_says_why(graph, monkeypatch):
    clock = iter(range(0, 100_000, 400))
    monkeypatch.setattr(tenant_graph.time, "monotonic", lambda: next(clock))
    graph._request = lambda method, path, body=None: (503, None)
    with pytest.raises(ToolError, match="within 15 minutes. Microsoft last answered HTTP 503"):
        graph._wait_for_export("Devices", "job")


def test_the_wired_address_falls_back_to_beta(graph):
    graph.replies += [(400, {}, {}), (200, {"hardwareInformation": {"wiredIPv4Addresses": ["192.0.2.1"]}}, {})]
    assert wired_address(graph, "a") == ("192.0.2.1", "found")
    graph.replies += [(200, {"hardwareInformation": {}}, {}), (200, {"hardwareInformation": {"wiredIPv4Addresses": []}}, {})]
    assert wired_address(graph, "b") == ("", "none reported")
    graph.replies += [(400, {}, {}), (400, {}, {})]
    assert wired_address(graph, "c") == ("", "lookup failed")


def test_counting_requests_ask_for_eventual_consistency(graph, monkeypatch):
    sent = []
    monkeypatch.setattr(graph._session, "request", lambda method, link, headers, **more: sent.append(headers) or requests.get(graph.root))
    graph.replies += [page("a"), page("b")]
    graph.list(graph_module.url("v1.0/users", count=True))
    graph.list("v1.0/users")
    assert sent == [{"ConsistencyLevel": "eventual"}, {}]


def test_signing_out_clears_what_was_loaded_meanwhile(graph):
    graph._entra.sign_out = lambda: graph.cached("k", 5, lambda: "old account") == "old account"
    assert graph.sign_out()
    assert graph.cached("k", 5, lambda: "new account") == "new account"


def test_an_export_that_unpacks_too_large_is_refused(monkeypatch):
    monkeypatch.setattr(tenant_graph, "EXPORT_UNPACKED_BYTES", 10)
    with pytest.raises(ToolError, match="too large to read"):
        list(tenant_graph.read_export(io.BytesIO(packed("Name\r\nPC-1 and more\r\n"))))


def test_part_of_the_policies_is_not_a_verdict(graph):
    graph.replies += [(200, {"value": [], "@odata.nextLink": graph.root + "next"}, {})]
    with pytest.raises(ToolError, match="only part of the policies"):
        graph.evaluate_access({})
