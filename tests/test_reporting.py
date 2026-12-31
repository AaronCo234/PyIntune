import base64
import copy
import csv
import os
import threading
import time

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from openpyxl import load_workbook

from intune_readonly_mcp.access import verdict
from intune_readonly_mcp.patch import overall_status
from intune_readonly_mcp.policies import catalog_rows, flatten
from intune_readonly_mcp.result_files import ResultFiles, read_table
from intune_readonly_mcp.sample_graph import SampleGraph
from intune_readonly_mcp.script_secrets import hide_script_secrets
from intune_readonly_mcp.tables import Finder, hide_small


def names(answer, column="deviceName"):
    return [row[column] for row in answer["rows"]]


@pytest.mark.parametrize(
    ("query", "expected"),
    [("pc-1002", ["PC-1002"]), ("smp0008", ["PHONE-01"]), ("ALEX", ["PC-1001", "PC-1007"]), ("absent", [])],
)
def test_lookup_matches_name_serial_and_user(call, query, expected):
    assert names(call("lookup_device", query=query)) == expected


def test_compliance_counts_managed_devices_only(call):
    answer = call("compliance_status")
    assert answer["facts"]["devices"] == 10
    assert answer["facts"]["complianceStates"] == {"compliant": 5, "noncompliant": 2, "inGracePeriod": 1, "error": 1, "unknown": 1}
    assert "compliant" not in names(answer, "complianceState")


def test_scope_can_add_devices_known_only_to_defender(call):
    assert call("list_devices", scope="all")["total"] == 11


def test_updates_compare_version_numbers_within_a_build(call):
    answer = call("devices_behind_on_updates", minimum_versions=["10.0.26100.10000"])
    assert [name for name in ("PC-1001", "PC-1003", "PC-1006") if name in names(answer)] == ["PC-1001", "PC-1003", "PC-1006"]
    assert "minimum_versions" in call.error("devices_behind_on_updates", minimum_versions=["26100"])


def test_unknown_device_is_an_error(call):
    assert "NOPE" in call.error("find_device", device="NOPE")


def test_patch_status_knows_deferrals_pauses_and_approvals(call):
    late = call("get_patch_status", device="PC-1003")
    assert {row["status"] for row in late["rows"]} == {"behind", "applied"}
    assert all(row["dueDate"] > row["released"] for row in late["rows"])
    assert "awaiting approval" in names(call("get_patch_status", device="PC-1002"), "status")
    fleet = call("get_patch_status", show_devices="behind")
    assert fleet["total"] == fleet["facts"]["patchStatus"]["behind"] > 0


def test_people_in_nested_groups_are_found(call):
    assert "Head Office" in names(call("list_user_groups", user="Casey Morgan", include_nested=True), "displayName")
    assert "Head Office" not in names(call("list_user_groups", user="Casey Morgan"), "displayName")


def test_quotes_in_input_stay_data(call):
    assert call("find_user", user="O'Neil' or 1 eq 1 or 'a' eq 'a")["total"] == 0


def test_domain_search_ignores_similar_domains(call):
    assert call("search_domain", domain="ner.example", what="users")["total"] == 0


def test_licenses_show_where_they_come_from(call):
    rows = call("check_users_licenses", group="All Staff", sku="SPE_E5")["rows"]
    assert {row["displayName"]: (row["licensed"], row["source"]) for row in rows}["Devon Patel"] == ("yes", "group")
    assert {row["displayName"]: row["licensed"] for row in rows}["Blair Chen"] == "no"


def policy(controls, operator="OR", state="enabled"):
    return {"policyApplies": True, "displayName": "P", "state": state, "grantControls": {"operator": operator, "builtInControls": controls}}


@pytest.mark.parametrize(("policies", "compliant", "expected"), [
    ([], False, "allowed"),
    ([policy(["block"])], True, "BLOCKED"),
    ([policy(["block"], state="enabledForReportingButNotEnforced")], True, "allowed"),
    ([policy(["compliantDevice", "domainJoinedDevice"])], True, "allowed"),
    ([policy(["compliantDevice", "domainJoinedDevice"])], False, "BLOCKED"),
    ([policy(["mfa", "compliantDevice"])], False, "allowed after mfa"),
    ([policy(["mfa", "compliantDevice"])], True, "allowed"),
    ([policy(["mfa", "compliantDevice"], "AND")], False, "BLOCKED"),
    ([policy(["mfa", "compliantDevice"], "AND")], True, "allowed after mfa"),
])
def test_access_verdict_follows_the_grant_controls(policies, compliant, expected):
    assert verdict(policies, compliant, False)["verdict"] == expected


def test_country_policy_blocks_the_simulated_sign_in(call):
    answer = call("check_ca_access", user="Alex Rivera", apps=["teams"], country="FR", ip_address="203.0.113.5")
    assert set(names(answer, "verdict")) == {"BLOCKED"}
    assert "not an IP address" in call.error("check_ca_access", user="Alex Rivera", ip_address="somewhere")


def test_options_filter_shape_and_limit(call):
    options = {"where": [{"column": "operatingSystem", "value": "windows"}], "columns": ["deviceName"], "limit": 2, "file_label": "Windows PCs"}
    answer = call("list_devices", options=options)
    assert answer["total"] == 7
    assert answer["rows"] == [{"deviceName": "PC-1001"}, {"deviceName": "PC-1002"}]
    assert load_workbook(answer["file"])["Data"].max_row == 8


def test_options_count_groups_and_reject_unknown_columns(call):
    answer = call("list_devices", options={"pivot_rows": ["operatingSystem"]})
    assert {row["operatingSystem"]: row["count"] for row in answer["rows"]} == {"Windows": 7, "iOS": 1, "Android": 1, "macOS": 1}
    assert "no column 'nope'" in call.error("list_devices", options={"where": [{"column": "nope", "value": 1}]})
    assert call.raw("list_devices", options={"wher": []}).is_error


def test_result_files_can_be_filtered_and_nothing_else_is_read(call):
    file = call("list_devices", options={"save_file": True, "format": "csv"})["file"]
    kept = call("query_result_file", file=file, options={"where": [{"column": "deviceName", "op": "starts_with", "value": "phone"}]})
    assert names(kept) == ["PHONE-01", "PHONE-02"]
    (call.output / "secret.csv").write_text("a\n1\n")
    for name in ("secret.csv", "..\\secret.csv", "IntuneMCP_..\\secret.csv"):
        assert "not a result file" in call.error("query_result_file", file=name)


@pytest.mark.parametrize("format", ["csv", "xlsx"])
def test_values_never_become_formulas(tmp_path, format):
    from intune_readonly_mcp.result_files import ResultFiles

    path = ResultFiles(tmp_path).write("x", {"Data": [{"a": "=1+1", "b": "-5"}]}, format)
    if format == "csv":
        assert list(csv.reader(path.open(encoding="utf-8-sig")))[1] == ["'=1+1", "-5"]
    else:
        assert load_workbook(path)["Data"]["A2"].data_type == "s"


def test_replies_hide_personal_numbers_everywhere(call, store):
    store["deviceManagement/managedDevices"][0]["deviceName"] = "PC 123-45-6789"
    store["deviceManagement/managedDevices"][0]["model"] = "card 4111 1111 1111 1111 or 3782 822463 10005"
    answer = call("find_device", device="SMP0001")
    assert "123-45-6789" not in str(answer) and "4111" not in str(answer) and "822463" not in str(answer)


def test_a_slow_load_does_not_hold_up_other_lookups():
    graph = SampleGraph()
    release = threading.Event()
    slow = threading.Thread(target=lambda: graph.cached("slow", 1, lambda: release.wait(20)))
    slow.start()
    other = threading.Thread(target=lambda: graph.cached("other", 1, lambda: 1))
    other.start()
    other.join(5)
    finished = not other.is_alive()
    release.set()
    slow.join()
    assert finished


def test_each_result_keeps_its_own_file_and_source(call):
    files = [
        call("list_devices", operating_system=system, options={"save_file": True})["file"] for system in ("Windows", "iOS")
    ]
    first = call("query_result_file", file=files[0])
    assert (first["total"], first["source"], first["environment"]) == (7, "sample", "Sample")
    again = call("query_result_file", file=files[0], options={"save_file": True})["file"]
    assert call("query_result_file", file=again)["source"] == "sample"


def test_old_result_files_are_removed_even_if_one_is_open(call):
    call.output.mkdir()
    names = ["IntuneMCP_a_20260101-000000-aaaaaa.csv", "IntuneMCP_b_20260101-000000-bbbbbb.csv", "other.csv", "IntuneMCP_notes.csv"]
    for name in names:
        (call.output / name).write_text("n\n")
        os.utime(call.output / name, (1, 1))
    with (call.output / names[0]).open():
        call("list_devices", options={"save_file": True})
    assert [(call.output / name).exists() for name in names] == [True, False, True, True]


def condition(column, op, value):
    return {"where": [{"column": column, "op": op, "value": value}]}


def test_versions_compare_by_number(call, store):
    versions = ["10.0.26100.999", "10.0.26100.4349", "10.0.26100.10000"]
    for device, version in zip(store["deviceManagement/managedDevices"], versions):
        device["osVersion"] = version
    older = call("list_devices", operating_system="Windows", options=condition("osVersion", "lt", "10.0.26100.4349"))
    assert "PC-1001" in names(older) and "PC-1002" not in names(older) and "PC-1003" not in names(older)
    phones = store["deviceManagement/managedDevices"]
    for device in phones:
        device["osVersion"] = "17.10"
    phones[0]["osVersion"] = "17.6.1"
    assert names(call("list_devices", options=condition("osVersion", "lt", "17.9"))) == ["PC-1001"]


@pytest.mark.parametrize(("op", "value", "message"), [
    ("gt", "last week", "cannot be compared"), ("eq", ["a", "b"], "takes one value"), ("contains", None, "needs a value"),
])
def test_conditions_that_cannot_work_are_refused(call, op, value, message):
    assert message in call.error("list_devices", options=condition("lastSyncDateTime", op, value))


def test_an_empty_count_is_empty(call, store):
    for device in store["deviceManagement/managedDevices"]:
        device["model"] = None
    answer = call("list_devices", options={"pivot_rows": ["operatingSystem"], "pivot_count": "model"})
    assert (answer["total"], answer["rows"]) == (0, [])


def test_last_first_never_returns_someone_else(call):
    assert call("find_user", user="Rivera, Zebediah")["total"] == 0
    assert names(call("find_user", user="Rivera, Alex"), "displayName") == ["Alex Rivera"]
    assert "not a full name" in call.error("find_user", user=", Alex")


def test_unpatched_devices_without_a_ring_are_not_called_patched(call, store):
    for device in store["deviceManagement/managedDevices"]:
        if device["operatingSystem"] == "Windows":
            device["osVersion"] = "10.0.26100.1"
    ring = next(item for item in store["deviceManagement/deviceConfigurations"] if item["displayName"] == "Update ring - Standard")
    ring["qualityUpdatesPaused"] = True
    counts = call("get_patch_status")["facts"]["patchStatus"]
    assert "patched" not in counts
    assert "paused" in counts


def test_optional_and_hotpatch_updates_do_not_make_a_device_late(call, store):
    entries = store["admin/windows/updates/catalog/entries"]
    newest = next(entry for entry in entries if entry["id"] == "quality-0")
    preview = copy.deepcopy(newest) | {"id": "preview", "shortName": "Preview", "qualityUpdateClassification": "nonSecurity"}
    preview["productRevisions"][0]["osBuild"]["updateBuildRevision"] = 9999
    entries.append(preview)
    device = call("get_patch_status", device="PC-1001")
    assert device["facts"]["patchStatus"] == "patched"
    hotpatch = copy.deepcopy(newest["productRevisions"][0]) | {"isHotpatchUpdate": True}
    hotpatch["osBuild"]["updateBuildRevision"] -= 50
    newest["productRevisions"].append(hotpatch)
    store["deviceManagement/managedDevices"][0]["osVersion"] = f"10.0.26100.{hotpatch['osBuild']['updateBuildRevision']}"
    assert call("get_patch_status", device="PC-1001")["facts"]["patchStatus"] == "patched"


def test_a_deleted_group_does_not_stop_patch_status(call, store):
    for path, items in store.items():
        if "windowsQualityUpdatePolicies/" in path:
            for item in items:
                item["target"] = {"@odata.type": "#microsoft.graph.groupAssignmentTarget", "groupId": "99999999-0000-4000-8000-000000000000"}
    assert "no longer exists" in str(call("get_patch_status")["notes"])


def test_cut_sign_in_lists_say_so(call, store):
    events = store["auditLogs/signIns"]
    events += [copy.deepcopy(events[0]) | {"id": f"copy {number}"} for number in range(60)]
    answer = call("get_user_signins", user="Alex Rivera", pages=1, non_compliant_only=True)
    assert "There are more sign-ins" in answer["notes"][0]


def test_a_failed_assignment_is_shown(call, store):
    person = next(user for user in store["users"] if user["displayName"] == "Blair Chen")
    sku = next(item["skuId"] for item in store["subscribedSkus"] if item["skuPartNumber"] == "SPE_E5")
    person["licenseAssignmentStates"] = [{"skuId": sku, "assignedByGroup": None, "state": "Error", "error": "CountViolation"}]
    row = call("check_user_license", user="Blair Chen", sku="SPE_E5")["rows"][0]
    assert (row["licensed"], row["state"], row["error"]) == ("no", "Error", "CountViolation")


def test_people_without_a_license_are_named(call):
    answer = call("check_users_licenses", users=["Frankie Stone", "Alex Rivera", "Nobody Here"])
    assert {"displayName": "Frankie Stone", "license": "(none)"}.items() <= next(row for row in answer["rows"] if row["displayName"] == "Frankie Stone").items()
    assert "Nobody Here" in answer["notes"][0]


def test_a_failed_sign_in_is_not_repeated_for_every_name(call, monkeypatch):
    attempts = []

    def fail(self, method, path, body=None):
        attempts.append(path)
        raise ToolError("Sign-in was not finished")

    monkeypatch.setattr(SampleGraph, "_request", fail)
    assert "Sign-in" in call.error("check_users_licenses", users=["Alex Rivera", "Blair Chen", "Casey Morgan"])
    assert "Sign-in" in call.error("get_remediation_states", devices=["PC-1001", "PC-1002", "PC-1003"])
    assert len(attempts) == 2


def test_secrets_are_hidden_and_password_rules_are_not():
    def shown(path, value):
        return [row["value"] for row in flatten(path, value)]

    assert shown("customSettings", [{"name": "apiToken", "value": "made-up"}]) == ["apiToken", "(hidden)"]
    assert shown("omaSettings", [{"omaUri": "./Vendor/PreSharedKey", "value": "made-up"}])[-1] == "(hidden)"
    assert shown("advancedThreatProtectionOffboardingBlob", "made-up") == ["(hidden)"]
    assert shown("passwordMinimumLength", 8) == [8]
    assert shown("passwordRequiredType", "alphanumeric") == ["alphanumeric"]
    script = base64.b64encode(b"$password = 'made-up'; Get-Date").decode()
    assert shown("scriptContent", script) == ["$password = '(hidden)'; Get-Date"]
    secret = {"settingDefinitionId": "x_onboarding", "simpleSettingValue": {"@odata.type": "#microsoft.graph.deviceManagementConfigurationSecretSettingValue", "value": "made-up"}}
    assert catalog_rows(secret)[0]["value"] == "(hidden)"


def test_app_protection_ids_with_a_prefix_are_found(call, store):
    policy = store["deviceAppManagement/iosManagedAppProtections"][0]
    old, new = policy["id"], f"T_{policy['id']}"
    for path in [path for path in store if old in path]:
        store[path.replace(old, new)] = store.pop(path)
    policy["id"] = new
    assert call("get_policy_assignments", type="app_protection_ios", policy=new)["total"] == 1


def test_report_ids_must_be_whole_ids(call):
    injected = "x') or (PolicyId ne '00000000-0000-4000-8000-000000000000"
    assert call.raw("export_report", report="DeviceRunStatesByScript", policy_id=injected).is_error


def test_small_counts_are_hidden_only_for_real_data(call, monkeypatch):
    pivot = {"pivot_rows": ["operatingSystem"]}
    exact = {row["operatingSystem"]: row["count"] for row in call("list_devices", options=pivot)["rows"]}
    assert all(type(count) is int for count in exact.values())
    monkeypatch.setattr(SampleGraph, "source", "graph")
    answer = call("list_devices", options=pivot)
    assert {row["count"] for row in answer["rows"]} == {"fewer than 10"}
    assert "exact counts" in str(answer["notes"])
    assert {row["count"].value for row in rows_of(answer["file"], "Pivot")} == set(exact.values())
    assert set(call("count_devices")["facts"]["operatingSystems"].values()) == {"fewer than 10"}
    call.environment = {"INTUNE_MCP_HIDE_COUNTS_UNDER": "0"}
    assert {row["operatingSystem"]: row["count"] for row in call("list_devices", options=pivot)["rows"]} == exact


def test_a_single_hidden_count_cannot_be_worked_out():
    assert hide_small([40, 3, 12], 10) == [40, "fewer than 10", "hidden"]
    assert hide_small([40, 12, 0], 10) == [40, 12, 0]


def rows_of(file, tab):
    header, *rows = load_workbook(file)[tab].iter_rows()
    return [dict(zip([cell.value for cell in header], row, strict=True)) for row in rows]


def test_an_app_name_may_be_the_start_of_the_real_name(call, store):
    app = store["servicePrincipals"][0]
    app["displayName"] = "Made-up Portal for Staff"
    answer = call("check_ca_access", user="Alex Rivera", apps=["Made-up Portal"])
    assert app["displayName"] in str(answer["rows"])


def test_nested_counts_and_empty_pivots_are_hidden_too(call, store, monkeypatch):
    monkeypatch.setattr(SampleGraph, "source", "graph")
    for release in call("get_patch_status")["facts"]["perRelease"].values():
        assert not any(type(count) is int and 0 < count < 10 for count in release.values())
    for device in store["deviceManagement/managedDevices"]:
        device["model"] = None
    facts = call("list_devices", options={"pivot_rows": ["operatingSystem"], "pivot_count": "model"})["facts"]
    assert set(facts["operatingSystems"].values()) == {"fewer than 10"}


@pytest.mark.parametrize(("script", "secret"), [
    ("net user helper P@ss1 /add", "P@ss1"), ('New-Object PSCredential("u", "P@ss1")', "P@ss1"), ("client_secret=P@ss1&x=1", "P@ss1"),
    ("AccountKey=P@ss1;Endpoint=x", "P@ss1"), ('$password = @"\nP@ss1\n"@', "P@ss1"), ('$password = "a`"P@ss1"', "P@ss1"),
    ('ConvertTo-SecureString -String "P@ss1" -AsPlainText -Force', "P@ss1"), ('ConvertTo-SecureString -AsPlainText "P@ss1" -Force', "P@ss1"),
    ('$password = [string]"P@ss1"', "P@ss1"), ("x -Password P@ss1 -User a", "P@ss1"), ("<Password>P@ss1</Password>", "P@ss1"),
    ('$SharedKey = "abcdefgh12"', "abcdefgh12"), ('$adminPass = "P@ss1"', "P@ss1"), ('$password = ("P@ss1")', "P@ss1"), ('$secret = @("svc", "P@ss1")', "P@ss1"),
    ('"x-functions-key"="P@ss1"', "P@ss1"), ("https://x.example/a?code=abc123&x=1", "abc123"), ("https://x.example/a?sv=1&sig=abc123", "abc123"),
    ('$passphrase = "P@ss1"', "P@ss1"), ('$password += "P@ss1"', "P@ss1"), ('$password = $("P@ss1")', "P@ss1"), ('$password="a"+"P@ss1"', "P@ss1"),
    ("'P@ss1' | ConvertTo-SecureString -AsPlainText -Force", "P@ss1"), ("'Ocp-Apim-Subscription-Key' = 'P@ss1'", "P@ss1"), ('"x-api-key" = "P@ss1"', "P@ss1"),
    ("app.exe /password P@ss1", "P@ss1"), ("cmdkey /add:x /user:a /pass:P@ss1", "P@ss1"), ("psexec -u a -p P@ss1 cmd", "P@ss1"),
    ("net use Z: \\\\s\\x P@ss1 /user:a", "P@ss1"), ('net user "my admin" P@ss1 /add', "P@ss1"), ("curl --user=bob:P@ss1 x", "P@ss1"),
    ("https://bob:P@ss1@host/", "P@ss1"), ("password: P@ss1", "P@ss1"), ("reg add HKLM\\x /v DefaultPassword /t REG_SZ /d P@ss1", "P@ss1"),
    ('<add key="password" value="P@ss1"/>', "P@ss1"), ("-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----", "abc"), ("eyJ" + "a" * 20 + "." + "b" * 20 + ".cc", "bbb"),
    ("curl.exe -s -u user:P@ss1 https://x.example", "P@ss1"), ("schtasks /create /ru me /rp P@ss1", "P@ss1"), ("-".join(["123456"] * 8), "123456-"),
    ('$h = "Bearer P@ss1234"', "P@ss1234"), ('$pw="P@ss1"', "P@ss1"),
])
def test_more_kinds_of_script_secrets_are_hidden(script, secret):
    shown = flatten("scriptContent", base64.b64encode(script.encode()).decode())[0]["value"]
    assert secret not in shown and "(hidden)" in shown


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be", "utf-16"])
def test_secrets_in_wide_scripts_are_hidden(encoding):
    script = base64.b64encode('$password = "P@ss1"; Get-Date'.encode(encoding)).decode()
    assert flatten("scriptContent", script)[0]["value"] == '$password = "(hidden)"; Get-Date'


@pytest.mark.parametrize("text", ['$password = "' + "`" * 5000, "<token" * 20_000, "curl -s " * 20_000, "password=@(" * 20_000, "-Password " * 20_000, "$xkey = (" * 20_000, "pscredential " * 20_000, "eyJaaaaaaaaaaa-" * 20_000, "/v password " * 20_000, "psexec " * 20_000, "net use \\\\a " * 20_000, "://a:" * 40_000, "'a " * 40_000, "-----BEGIN PRIVATE KEY-----" * 10_000, "password+" * 20_000])
def test_hostile_scripts_do_not_stop_the_server(text):
    started = time.monotonic()
    hide_script_secrets(text)
    assert time.monotonic() - started < 5


@pytest.mark.parametrize("name", ["workspaceKey", "sharedKey", "psk", "licenseKey", "accessKey", "api-key", "password", "devicePin"])
@pytest.mark.parametrize("value", ["1234", 123456, "made-up"])
def test_more_kinds_of_named_secrets_are_hidden(name, value):
    assert flatten("customSettings", [{"name": name, "value": value}])[1]["value"] == "(hidden)"


def test_long_repeated_text_does_not_slow_down_script_reading():
    script = base64.b64encode(b"token" * 40_000).decode()
    start = time.monotonic()
    flatten("scriptContent", script)
    assert time.monotonic() - start < 5


def test_an_unknown_address_is_never_someone_else(call, store):
    store["users"][0]["displayName"] = "Maria Eduarda Silva"
    assert "No user matches" in call.error("list_user_groups", user="maria.lopez@example.org")


def test_a_failed_autopilot_read_is_not_a_missing_record(call, monkeypatch):
    original = SampleGraph._request

    def fail(self, method, path, body=None):
        return (500, None) if "windowsAutopilotDeviceIdentities" in path else original(self, method, path, body)

    monkeypatch.setattr(SampleGraph, "_request", fail)
    assert "500" in call.error("get_device_users", device="PC-1001")


def test_only_required_updates_make_a_device_patched():
    assert overall_status([{"status": "optional"}]) == "unknown"
    assert overall_status([{"status": "optional"}, {"status": "applied"}]) == "patched"


def test_sign_ins_to_a_service_are_found_by_resource(call, store):
    for entry in store["auditLogs/signIns"]:
        entry["appId"] = "11111111-0000-4000-8000-000000000000"
    answer = call("get_user_signins", user="Alex Rivera", app="exchange", result="ca_success")
    assert answer["total"] == 1 and answer["rows"][0]["resource"]
    assert "limited to app exchange, result ca_success" in answer["summary"]


def test_background_sign_ins_are_listed_only_on_request(call):
    assert call("get_device_signins", device="PC-1001", minutes=1440)["total"] == 1
    assert call("get_device_signins", device="PC-1001", minutes=1440, non_interactive=True)["total"] == 1


def test_a_license_that_was_just_assigned_counts(call, store, monkeypatch):
    monkeypatch.setattr("intune_readonly_mcp.licenses.holders", lambda graph, sku: [])
    rows = call("check_users_licenses", users=["Alex Rivera"], sku="SPE_E5")["rows"]
    assert (rows[0]["licensed"], rows[0]["why"]) == ("yes", "")


def test_the_simulated_sign_in_is_described(call):
    answer = call("check_ca_access", user="Alex Rivera", country="FR")
    assert answer["facts"]["simulated"]["country"] == "FR" and "were not simulated" in answer["notes"][0]


def test_direct_membership_says_so(call):
    assert "include_nested" in str(call("list_user_groups", user="Casey Morgan")["notes"])
    assert "include_nested" not in str(call("list_user_groups", user="Casey Morgan", include_nested=True)["notes"])


def test_counts_per_build_are_hidden_too(call, monkeypatch):
    monkeypatch.setattr(SampleGraph, "source", "graph")
    facts = call("devices_behind_on_updates", options={"pivot_rows": ["targetVersion"]})["facts"]
    assert facts["targets"] and all(target["devices"] == "fewer than 10" for target in facts["targets"])


def test_a_report_refuses_an_id_it_cannot_use(call):
    policy_id = "11111111-0000-4000-8000-000000000000"
    assert "cannot be limited by policy_id" in call.error("export_report", report="Devices", policy_id=policy_id)


def test_failed_wired_lookups_are_counted(call, monkeypatch):
    original = SampleGraph._request

    def fail(self, method, path, body=None):
        return (503, None) if "hardwareInformation" in path else original(self, method, path, body)

    monkeypatch.setattr(SampleGraph, "_request", fail)
    assert "could not be read for" in str(call("list_devices", include_wired_ip=True)["notes"])


def test_a_device_given_twice_is_counted_once(call):
    assert call("get_remediation_states", devices=["PC-1001", "pc-1001"])["total"] == call("get_remediation_states", devices=["PC-1001"])["total"] > 0


def test_distinct_counts_need_a_column(call):
    assert "pivot_distinct needs pivot_count" in call.error("list_devices", options={"pivot_rows": ["model"], "pivot_distinct": True})


def test_a_missing_feature_update_state_is_said(call, store):
    store["deviceManagement/windowsFeatureUpdateProfiles"] = []
    assert call("get_patch_status", device="PC-1001", feature_report_state=True)["facts"]["featureUpdateState"] == "none reported"


def test_a_failed_save_leaves_no_file(tmp_path):
    def fail(path, tables):
        path.write_text("half")
        raise ValueError("broken")

    with pytest.raises(ValueError, match="broken"):
        ResultFiles(tmp_path).write("x", {"Data": [{"a": 1}]}, "xlsx", fail)
    assert list(tmp_path.iterdir()) == []


def test_a_policy_microsoft_could_not_judge_is_not_called_allowed():
    open_question = policy(["block"]) | {"policyApplies": False, "analysisReasons": "notEnoughInformation"}
    assert verdict([open_question], True, False) == {"verdict": "uncertain, otherwise allowed", "blockedBy": [], "notJudged": [open_question["displayName"]], "reportOnlyPolicies": []}
    assert verdict([open_question | {"analysisReasons": "users"}], True, False)["verdict"] == "allowed"


def test_a_windows_version_without_new_updates_is_not_called_patched(call, store):
    assert call("get_patch_status", device="PC-1001")["facts"]["patchStatus"] == "patched"
    build = int(store["deviceManagement/managedDevices"][0]["osVersion"].split(".")[2])
    monthly = sorted((entry for entry in store["admin/windows/updates/catalog/entries"] if entry["id"].startswith("quality-")), key=lambda entry: entry["releaseDateTime"], reverse=True)
    for entry in monthly[:2]:
        entry["productRevisions"] = [item for item in entry["productRevisions"] if item["osBuild"]["buildNumber"] != build]
    answer = call("get_patch_status", device="PC-1001")
    assert answer["facts"]["patchStatus"] == "unknown" and "no longer be supported" in str(answer["notes"])


def test_defender_values_that_are_missing_are_problems(call, store):
    path = next(name for name in store if name.endswith("00000001-0000-4000-8000-000000000000/windowsProtectionState"))
    assert call("get_defender_status", device="PC-1001")["facts"]["problems"] == []
    store[path] |= {"realTimeProtectionEnabled": None, "productStatus": "serviceNotRunning", "lastReportedDateTime": "2020-01-01T00:00:00Z"}
    assert len(call("get_defender_status", device="PC-1001")["facts"]["problems"]) == 3


def test_a_device_name_cannot_hide_another_serial_number(call, store):
    first, second = store["deviceManagement/managedDevices"][:2]
    second["deviceName"] = first["serialNumber"]
    assert "2 devices match" in call.error("get_compliance", device=first["serialNumber"])


def test_a_second_account_of_the_same_person_is_not_missed(call, store):
    store["users"].append(copy.deepcopy(store["users"][0]) | {"id": "99999999-0000-4000-8000-000000000000", "displayName": "Alex Rivera (Admin)", "givenName": None, "surname": None, "userPrincipalName": "adm-alex@example.com", "mail": None, "proxyAddresses": []})
    assert "2 users match" in call.error("list_user_groups", user="Alex Rivera")
    assert call("list_user_groups", user="alex.rivera")["facts"]["user"] == "alex.rivera@example.com"


def test_script_output_hides_secrets(call, store):
    path = next(name for name in store if name.endswith("00000001-0000-4000-8000-000000000000/deviceHealthScriptStates"))
    store[path][0]["preRemediationDetectionScriptOutput"] = "password=made-up1"
    assert "made-up1" not in str(call("get_remediation_states", devices=["PC-1001"]))


def test_settings_nested_too_deeply_are_not_shown():
    value = {"password": "made-up"}
    for _ in range(20):
        value = {"a": value}
    assert "made-up" not in str(flatten("x", value))


def test_secrets_inside_policy_values_are_hidden():
    shown = str(flatten("omaSettings", [{"displayName": "Wi-Fi", "omaUri": "./x/WlanXml", "value": "<keyMaterial>made-up</keyMaterial>"}, {"displayName": "x", "value": "Server=a;Password=made-up;"}]))
    assert "made-up" not in shown and "Server=a" in shown


def test_a_sign_in_without_a_status_is_unknown(call, store):
    for entry in store["auditLogs/signIns"]:
        entry["status"] = None
    assert {row["result"] for row in call("get_user_signins", user="Alex Rivera")["rows"]} == {"unknown"}


@pytest.mark.parametrize("value", ["\n=1+1", " =1+1", "\uff1d1+1", " -x"])
def test_disguised_formulas_are_protected(tmp_path, value):
    file = ResultFiles(tmp_path).write("x", {"Data": [{"a": value}]}, "csv")
    assert list(csv.reader(file.open(encoding="utf-8-sig", newline="")))[1] == ["'" + value]
    assert next(read_table(file).rows)["a"] == value


def test_a_slow_pattern_is_stopped_for_the_whole_step(monkeypatch):
    monkeypatch.setattr("intune_readonly_mcp.tables.PATTERN_SECONDS_TOTAL", 0)
    finder = Finder("(a+)+$")
    with pytest.raises(ToolError, match="takes too long"):
        finder.find("a")
