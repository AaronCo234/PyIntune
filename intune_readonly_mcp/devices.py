import re
from datetime import UTC, datetime, timedelta
from functools import partial
from ipaddress import IPv4Address
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field, StringConstraints

from .config import ACTIVE_DAYS
from .graph import ConnectionFailure, Graph, GraphError, NoMatch, read_each, text, url
from .script_secrets import hide_in_columns
from .session import ALL_ROWS, NO_OPTIONS, Environment, Options, Result, session
from .tables import count_by, parse_time

DeviceName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=256),
    Field(description="Exact device name, serial number, Intune device ID or Entra device ID"),
]
Scope = Annotated[
    Literal["default", "mde", "all"],
    Field(description="default leaves out devices known only to Defender (MDE); mde keeps only those; all keeps every record"),
]
Activity = Annotated[
    Literal["any", "active", "inactive"], Field(description=f"active means checked in within {ACTIVE_DAYS} days")
]
IncludeWiredIp = Annotated[bool, Field(description="Look up the wired IPv4 address of Windows devices, one call per device")]
WINDOWS_VERSION = r"^[0-9]{1,5}(\.[0-9]{1,5}){3}$"
MinimumVersions = Annotated[
    list[Annotated[str, StringConstraints(pattern=WINDOWS_VERSION)]],
    Field(
        max_length=50,
        description="Full Windows versions devices should have, one per build, such as 10.0.26100.4349. A build without "
        "one is compared with the newest version seen on it, which one device reporting a wrong version can skew.",
    ),
]
MANAGED, MANAGEMENT = "v1.0/deviceManagement/managedDevices", "beta/deviceManagement"
FIELDS = (
    "id,deviceName,azureADDeviceId,userId,userPrincipalName,userDisplayName,operatingSystem,osVersion,model,manufacturer,"
    "serialNumber,lastSyncDateTime,enrolledDateTime,complianceState,managementAgent,managedDeviceOwnerType,isEncrypted"
)
GUID = re.compile(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
ZERO_ID = "00000000-0000-0000-0000-000000000000"
DEFENDER_ONLY = "msSense"
WIRED_LOOKUPS_MAX = 400
REMEDIATION_DEVICES_MAX = 100
SUCCEEDED, NOT_APPLICABLE = "2", "1"


def all_devices(graph: Graph, scope: str = "default") -> list[dict]:
    records = graph.cached("devices", 10, lambda: graph.list(url(MANAGED, select=FIELDS, top=999)))
    if scope == "all":
        return records
    return [record for record in records if (record.get("managementAgent") == DEFENDER_ONLY) == (scope == "mde")]


def is_active(device: dict) -> bool:
    synced = parse_time(device.get("lastSyncDateTime"))
    return synced is not None and synced >= datetime.now(UTC) - timedelta(days=ACTIVE_DAYS)


def by_activity(devices: list[dict], activity: str) -> list[dict]:
    return devices if activity == "any" else [device for device in devices if is_active(device) == (activity == "active")]


def match_devices(graph: Graph, name: str) -> list[dict]:
    if GUID.fullmatch(name):
        found = graph.find(url(f"{MANAGED}/{name}", select=FIELDS))
        return [found] if found else [item for item in all_devices(graph, "all") if same(item.get("azureADDeviceId"), name)]
    found = {}
    for column in ("deviceName", "serialNumber"):
        found |= {item["id"]: item for item in graph.list(url(MANAGED, filter=f"{column} eq {text(name)}", select=FIELDS))}
    return list(found.values())


def same(left: str | None, right: str) -> bool:
    return (left or "").casefold() == right.casefold()


def within(part: str | None, value: str | None) -> bool:
    return (part or "").casefold() in (value or "").casefold()


def locate(ctx: Context, name: str, environment: str | None) -> tuple[Graph, dict]:
    graphs = session(ctx).graphs(environment)
    found = [(graph, device) for graph in graphs for device in match_devices(graph, name)]
    if not found:
        raise NoMatch(f"No device matches '{name}' in {', '.join(graph.environment for graph in graphs)}.")
    if len(found) > 1:
        choices = "; ".join(
            f"{device['deviceName']} ({graph.environment}, ID {device['id']}, last check-in {device.get('lastSyncDateTime')})"
            for graph, device in found[:10]
        )
        raise NoMatch(f"{len(found)} devices match '{name}'. Use one of these IDs: {choices}.")
    return found[0]


def add_wired_addresses(graph: Graph, devices: list[dict]) -> str:
    windows = [device for device in devices if device.get("operatingSystem") == "Windows"]
    wanted = windows[:WIRED_LOOKUPS_MAX]
    answers = dict(zip((row["id"] for row in wanted), read_each(lambda row: wired_address(graph, row["id"]), wanted), strict=True))
    for device in devices:
        status = "not Windows" if device.get("operatingSystem") != "Windows" else "not looked up"
        device["wiredIPv4"], device["wiredIPv4Status"] = answers.get(device["id"], ("", status))
    skipped = len(windows) - len(wanted)
    failed = sum(status == "lookup failed" for _, status in answers.values())
    notes = [f"The wired address was not looked up for {skipped} devices; at most {WIRED_LOOKUPS_MAX} are read per call."] if skipped else []
    notes += [f"The wired address could not be read for {failed} devices. Try again later."] if failed else []
    return " ".join(notes)


def wired_address(graph: Graph, device_id: str) -> tuple[str, str]:
    def load() -> tuple[str, str]:
        refused = None
        for version in ("v1.0", "beta"):
            try:
                answer = graph.find(url(f"{version}/deviceManagement/managedDevices/{device_id}", select="hardwareInformation")) or {}
            except GraphError as error:
                if error.status != 400:
                    raise
                refused = error
                continue
            found = (answer.get("hardwareInformation") or {}).get("wiredIPv4Addresses")
            if found is not None:
                break
        else:
            if refused:
                raise refused
            return "", "not returned"
        addresses = [address for address in found if _is_ipv4(address)]
        return "; ".join(addresses), "found" if addresses else "none reported"

    try:
        return graph.cached(("wired", device_id), 60, load)
    except (GraphError, ConnectionFailure):
        return "", "lookup failed"


def _is_ipv4(value: str) -> bool:
    try:
        return bool(IPv4Address(value))
    except ValueError:
        return False


def lookup_device(
    ctx: Context,
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=256)],
    options: Options = NO_OPTIONS,
    environment: Environment = None,
) -> Result:
    """Find devices by part of the device name, serial number or user."""
    graph = session(ctx).graph(environment)
    columns = ("deviceName", "serialNumber", "userPrincipalName", "userDisplayName")
    rows = [device for device in all_devices(graph) if any(within(query, device.get(name)) for name in columns)]
    return session(ctx).result(graph, "lookup_device", f"{len(rows)} devices match '{query}'.", rows, options)


def compliance_status(ctx: Context, options: Options = NO_OPTIONS, environment: Environment = None) -> Result:
    """Count devices by compliance state and list the ones not reported as compliant: failing, in grace period, unknown or in error."""
    graph = session(ctx).graph(environment)
    devices = all_devices(graph)
    failing = [device for device in devices if device.get("complianceState") != "compliant"]
    facts = {"devices": len(devices), "complianceStates": count_by(devices, "complianceState")}
    summary = f"{len(failing)} of {len(devices)} devices are not reported as compliant."
    return session(ctx).result(graph, "compliance_status", summary, failing, options, facts)


def devices_behind_on_updates(
    ctx: Context, minimum_versions: MinimumVersions = [], options: Options = NO_OPTIONS, environment: Environment = None
) -> Result:
    """List Windows devices older than the target version for their build. A quick check on versions only.

    Say which target was used: a basis of 'newest seen' only compares devices with each other.
    get_patch_status also takes update rings, deferrals and approvals into account.
    """
    graph = session(ctx).graph(environment)
    behind, targets, unreadable = find_behind(all_devices(graph), minimum_versions)
    facts = {"targets": targets, "devicesWithUnreadableVersion": unreadable}
    summary = f"{len(behind)} Windows devices are behind the target version for their build."
    return session(ctx).result(graph, "devices_behind_on_updates", summary, behind, options, facts)


def parse_version(version: str | None) -> tuple[int, ...] | None:
    return tuple(int(part) for part in version.split(".")) if re.fullmatch(WINDOWS_VERSION, version or "") else None


def find_behind(devices: list[dict], minimum_versions: list[str]) -> tuple[list[dict], list[dict], int]:
    given = {version[:3]: version for version in sorted(map(parse_version, minimum_versions))}
    builds = {}
    unreadable = 0
    for device in devices:
        if device.get("operatingSystem") != "Windows":
            continue
        version = parse_version(device.get("osVersion"))
        if version:
            builds.setdefault(version[:3], []).append((version, device))
        else:
            unreadable += 1
    behind, targets = [], []
    for build, members in sorted(builds.items(), reverse=True):
        target = given.get(build) or max(version for version, _ in members)
        shown = ".".join(map(str, target))
        targets.append({
            "build": ".".join(map(str, build)), "targetVersion": shown,
            "basis": "given" if build in given else "newest seen", "devices": len(members),
        })
        late = sorted((member for member in members if member[0] < target), key=lambda member: member[0])
        behind += [{**device, "targetVersion": shown} for _, device in late]
    return behind, targets, unreadable


def find_device(
    ctx: Context,
    device: DeviceName,
    include_hash_attributes: Annotated[bool, Field(description="Show extension attributes 11 to 15")] = False,
    environment: Environment = None,
) -> Result:
    """Show one device: system, compliance, last check-in, user, model, wired address, storage, Entra join and attributes."""
    graph, record = locate(ctx, device, environment)
    total, free = storage_gigabytes(graph, record["id"])
    details = {**record, "active": is_active(record), "totalStorageSpaceInGB": total, "freeStorageSpaceInGB": free}
    add_wired_addresses(graph, [details])
    entra = entra_device(graph, record.get("azureADDeviceId"))
    details |= {
        "entraObjectId": entra.get("id", ""), "entraTrustType": entra.get("trustType", ""), "entraEnabled": entra.get("accountEnabled", ""),
        "entraLastSignIn": entra.get("approximateLastSignInDateTime", ""),
    }
    notes = []
    for name, value in (entra.get("extensionAttributes") or {}).items():
        if value and (include_hash_attributes or int(name.removeprefix("extensionAttribute")) <= 10):
            details[name] = value
        elif value:
            notes.append(f"{name} has a value; include_hash_attributes shows it.")
    rows = [{"property": name, "value": value} for name, value in details.items()]
    summary = f"{record['deviceName']} is {record.get('complianceState')} and last checked in {record.get('lastSyncDateTime')}."
    return session(ctx).result(graph, "find_device", summary, rows, ALL_ROWS, notes=notes)


def storage_gigabytes(graph: Graph, device_id: str) -> list[float | str]:
    names = ("totalStorageSpaceInBytes", "freeStorageSpaceInBytes")
    sizes = graph.get(url(f"{MANAGED}/{device_id}", select=",".join(names)))
    return [round(sizes[name] / 1e9, 1) if sizes.get(name) else "" for name in names]


def entra_device(graph: Graph, device_id: str | None) -> dict:
    if not device_id or device_id == ZERO_ID:
        return {}
    select = "id,deviceId,displayName,trustType,accountEnabled,approximateLastSignInDateTime,extensionAttributes"
    found = graph.list(url("v1.0/devices", filter=f"deviceId eq {text(device_id)}", select=select))
    return found[0] if found else {}


def list_devices(
    ctx: Context,
    scope: Scope = "default",
    activity: Activity = "any",
    operating_system: Annotated[str | None, Field(description="Windows, iOS, Android, macOS or Linux")] = None,
    compliance_state: Annotated[str | None, Field(description="Such as compliant, noncompliant or inGracePeriod")] = None,
    name_contains: Annotated[str | None, Field(description="Part of the device name")] = None,
    include_wired_ip: IncludeWiredIp = True,
    options: Options = NO_OPTIONS,
    environment: Environment = None,
) -> Result:
    """List devices, with counts by system, compliance and activity."""
    graph = session(ctx).graph(environment)
    devices = [
        dict(device)
        for device in by_activity(all_devices(graph, scope), activity)
        if (not operating_system or same(device.get("operatingSystem"), operating_system))
        and (not compliance_state or same(device.get("complianceState"), compliance_state))
        and within(name_contains, device.get("deviceName"))
    ]
    return device_table(ctx, graph, "list_devices", devices, include_wired_ip, options, device_facts(devices))


def device_facts(devices: list[dict]) -> dict[str, Any]:
    active = sum(map(is_active, devices))
    return {
        "devices": len(devices), "active": active, "inactive": len(devices) - active,
        "operatingSystems": count_by(devices, "operatingSystem"), "complianceStates": count_by(devices, "complianceState"),
    }


def device_table(ctx, graph: Graph, tool: str, devices: list[dict], wired: bool, options: Options, facts: dict) -> Result:
    summary, notes, enrich = f"{len(devices)} devices.", [], None
    if "wiredIPv4" in options.model_dump_json(exclude={"exclude_columns"}):
        notes = [add_wired_addresses(graph, devices)]
    elif wired and not options.columns and "wiredIPv4" not in options.exclude_columns:
        enrich = partial(add_wired_addresses, graph)
    return session(ctx).result(graph, tool, summary, devices, options, facts, filter(None, notes), enrich)


def count_devices(ctx: Context, environment: Environment = None) -> Result:
    """Count devices by activity, system, compliance and ownership, plus Defender-only and all records."""
    graph = session(ctx).graph(environment)
    devices = all_devices(graph)
    facts = device_facts(devices) | {
        "ownership": count_by(devices, "managedDeviceOwnerType"),
        "defenderOnly": len(all_devices(graph, "mde")), "allRecords": len(all_devices(graph, "all")),
    }
    return session(ctx).result(graph, "count_devices", f"{len(devices)} devices, {facts['active']} active.", [], facts=facts)


def device_users(graph: Graph, device: dict) -> list[dict]:
    path = f"{MANAGEMENT}/managedDevices/{device['id']}"
    rows = [{"role": "record user", "userId": device.get("userId"), "name": device.get("userDisplayName"), "user": device.get("userPrincipalName")}]
    for user in graph.list(url(f"{path}/users", select="id,displayName,userPrincipalName")):
        rows.append({"role": "primary user", "userId": user["id"], "name": user.get("displayName"), "user": user.get("userPrincipalName")})
    for entry in graph.get(url(path, select="usersLoggedOn")).get("usersLoggedOn") or []:
        if GUID.fullmatch(entry.get("userId") or ""):
            user = graph.find(url(f"v1.0/users/{entry['userId']}", select="id,displayName,userPrincipalName")) or {}
            rows.append({
                "role": "logged on", "userId": entry["userId"], "name": user.get("displayName"),
                "user": user.get("userPrincipalName"), "lastLogOn": entry.get("lastLogOnDateTime"),
            })
    return [{"lastLogOn": "", **row} for row in rows if row["userId"]]


def get_device_users(ctx: Context, device: DeviceName, environment: Environment = None) -> Result:
    """Show a device's record user, primary user and logged-on users, and its Autopilot record."""
    graph, record = locate(ctx, device, environment)
    rows = device_users(graph, record)
    facts = {"device": record["deviceName"], "autopilot": _autopilot(graph, record.get("serialNumber") or "")}
    return session(ctx).result(graph, "get_device_users", f"{len(rows)} user entries for {record['deviceName']}.", rows, facts=facts)


def _autopilot(graph: Graph, serial: str) -> list[dict] | str:
    if not serial:
        return "not checked, because the device has no serial number"
    path = "v1.0/deviceManagement/windowsAutopilotDeviceIdentities"
    try:
        entries = graph.list(url(path, filter=f"contains(serialNumber,{text(serial)})"))
    except GraphError as error:
        if error.status not in (400, 500):
            raise
        entries = None
    if entries is None or (not entries and not serial.isalnum()):
        entries = graph.list(path)
    return [entry for entry in entries if same(entry.get("serialNumber"), serial)] or "no Autopilot record"


def list_discovered_apps(
    ctx: Context, device: DeviceName, options: Options = NO_OPTIONS, environment: Environment = None
) -> Result:
    """List the software Intune found on one device."""
    graph, record = locate(ctx, device, environment)
    apps = graph.list(f"{MANAGEMENT}/managedDevices/{record['id']}/detectedApps")
    rows = [{name: app.get(name) for name in ("displayName", "version", "publisher", "platform", "sizeInByte")} for app in apps]
    return session(ctx).result(graph, "list_discovered_apps", f"{len(rows)} apps found on {record['deviceName']}.", rows, options)


def list_managed_apps(
    ctx: Context, device: DeviceName, options: Options = NO_OPTIONS, environment: Environment = None
) -> Result:
    """List the Intune apps aimed at one device, with intent and install state."""
    graph, record = locate(ctx, device, environment)
    names = ("displayName", "displayVersion", "mobileAppIntent", "installState", "applicationId")
    rows = []
    for user_id, user in {row["userId"]: row["user"] for row in device_users(graph, record)}.items():
        state = graph.find(f"beta/users/{user_id}/mobileAppIntentAndStates/{record['id']}") or {}
        rows += [{**{name: app.get(name) for name in names}, "user": user} for app in state.get("mobileAppList") or []]
    facts = {"installStates": count_by(rows, "installState"), "users": count_by(rows, "user")}
    apps = len({row["applicationId"] for row in rows})
    notes = [] if rows else ["Intune keeps this list per user, and none of the device's users has one for it."]
    return session(ctx).result(graph, "list_managed_apps", f"{apps} managed apps on {record['deviceName']}.", rows, options, facts, notes)


def get_compliance(
    ctx: Context,
    device: DeviceName,
    include_settings: Annotated[bool, Field(description="Also read the failing settings")] = True,
    options: Options = NO_OPTIONS,
    environment: Environment = None,
) -> Result:
    """Show a device's compliance policies and the settings that fail."""
    graph, record = locate(ctx, device, environment)
    path = f"{MANAGED}/{record['id']}/deviceCompliancePolicyStates"
    states = graph.list(path)
    rows = []
    for state in states:
        row = {"policy": state.get("displayName"), "state": state.get("state"), "setting": "", "settingState": "", "error": "", "currentValue": ""}
        failing = []
        if include_settings and state.get("state") not in ("compliant", "notApplicable"):
            failing = [
                {
                    **row, "setting": setting.get("settingName") or setting.get("setting"), "settingState": setting.get("state"),
                    "error": setting.get("errorDescription") or setting.get("errorCode"), "currentValue": setting.get("currentValue"),
                }
                for setting in graph.list(f"{path}/{state['id']}/settingStates")
                if setting.get("state") not in ("compliant", "notApplicable")
            ]
        rows += [item for item in failing or [row] if item not in rows]
    facts = {"complianceState": record.get("complianceState"), "policies": len({state["id"] for state in states})}
    return session(ctx).result(graph, "get_compliance", f"{record['deviceName']} is {record.get('complianceState')}.", rows, options, facts)


def get_config_status(
    ctx: Context,
    device: DeviceName,
    include_settings: Annotated[bool, Field(description="Also read the settings of policies that did not succeed")] = True,
    options: Options = NO_OPTIONS,
    environment: Environment = None,
) -> Result:
    """Show the status of every configuration policy on a device, and the settings that failed."""
    graph, record = locate(ctx, device, environment)
    kinds = (
        "Microsoft.Management.Services.Api.DeviceConfiguration", "DeviceManagementConfigurationPolicy",
        "DeviceConfigurationAdmxPolicy", "Microsoft.Management.Services.Api.DeviceManagementIntent",
    )
    columns = ["PolicyName", "PolicyId", "PolicyStatus", "PolicyBaseTypeName", "UserId", "PspdpuLastModifiedTimeUtc", "UnifiedPolicyType"]
    chosen = " or ".join(f"(PolicyBaseTypeName eq '{kind}')" for kind in kinds)
    policies = graph.report("getConfigurationPoliciesReportForDevice", columns, f"({chosen}) and (IntuneDeviceId eq '{record['id']}')")
    rows = []
    for policy in policies:
        row = {
            "policy": policy["PolicyName"], "status": policy_status(policy["PolicyStatus"]), "type": policy["PolicyBaseTypeName"].rsplit(".", 1)[-1],
            "setting": "", "settingStatus": "", "errorCode": "", "changed": policy["PspdpuLastModifiedTimeUtc"], "policyId": policy["PolicyId"],
        }
        failing = _failing_settings(graph, record["id"], policy, row) if include_settings and row["status"].startswith("status") else []
        rows += failing or [row]
    count = len({item["PolicyId"] for item in policies})
    facts = {"policies": count, "policyStatus": count_by([{"status": policy_status(item["PolicyStatus"])} for item in policies], "status")}
    return session(ctx).result(graph, "get_config_status", f"{count} policies on {record['deviceName']}.", rows, options, facts)


def policy_status(code: Any) -> str:
    return {SUCCEEDED: "succeeded", NOT_APPLICABLE: "not applicable"}.get(str(code), f"status {code}")


def _failing_settings(graph: Graph, device_id: str, policy: dict, row: dict) -> list[dict]:
    columns = ["SettingName", "SettingStatus", "ErrorCode", "SettingId", "SettingInstanceId"]
    owner = policy["UserId"] or ZERO_ID
    chosen = f"(PolicyId eq '{policy['PolicyId']}') and (DeviceId eq '{device_id}') and (UserId eq '{owner}')"
    return [
        {**row, "setting": setting["SettingName"], "settingStatus": policy_status(setting["SettingStatus"]), "errorCode": setting["ErrorCode"]}
        for setting in graph.report("getConfigurationSettingsReport", columns, chosen)
        if str(setting["SettingStatus"]) not in (SUCCEEDED, NOT_APPLICABLE)
    ]


def get_remediation_states(
    ctx: Context,
    devices: Annotated[list[DeviceName], Field(min_length=1, max_length=REMEDIATION_DEVICES_MAX, description="One or more devices; pass them all in one call")],
    script: Annotated[str | None, Field(description="Keep only scripts whose name contains this text")] = None,
    options: Options = NO_OPTIONS,
    environment: Environment = None,
) -> Result:
    """Show remediation script results, one row per device and script.

    For more devices use export_report with DeviceRunStatesByProactiveRemediation.
    """
    names = (
        "policyName", "detectionState", "remediationState", "lastStateUpdateDateTime", "preRemediationDetectionScriptOutput",
        "remediationScriptError", "postRemediationDetectionScriptOutput",
    )
    rows, notes, graphs, done = [], [], [], set()
    for name in devices:
        try:
            graph, record = locate(ctx, name, environment)
        except NoMatch as error:
            notes.append(str(error))
            continue
        graphs.append(graph)
        if record["id"] in done:
            continue
        done.add(record["id"])
        rows += [
            {"device": record["deviceName"], "environment": graph.environment, **hide_in_columns({name: state.get(name) for name in names})}
            for state in graph.list(f"{MANAGEMENT}/managedDevices/{record['id']}/deviceHealthScriptStates")
            if within(script, state.get("policyName"))
        ]
    if not graphs:
        raise ToolError(" ".join(notes))
    facts = {"detectionStates": count_by(rows, "detectionState")}
    one, origin = (graphs[0], ("", "")) if len(set(graphs)) == 1 else (None, (graphs[0].source, "Several"))
    return session(ctx).result(one, "get_remediation_states", f"{len(rows)} script results.", rows, options, facts, notes, origin=origin)


def get_defender_status(ctx: Context, device: DeviceName, environment: Environment = None) -> Result:
    """Show Microsoft Defender Antivirus on one device: protection, signatures, scans and malware found."""
    graph, record = locate(ctx, device, environment)
    state = graph.find(f"{MANAGED}/{record['id']}/windowsProtectionState")
    if not state:
        return session(ctx).result(graph, "get_defender_status", f"{record['deviceName']} reports no Defender state.", [])
    try:
        malware = graph.list(f"{MANAGEMENT}/managedDevices/{record['id']}/windowsProtectionState/detectedMalwareState")
    except GraphError as error:
        if error.status != 404:
            raise
        malware = []
    late = ("signatureUpdateOverdue", "quickScanOverdue", "fullScanOverdue", "fullScanRequired", "rebootRequired")
    protections = ("malwareProtectionEnabled", "realTimeProtectionEnabled", "networkInspectionSystemEnabled", "tamperProtectionEnabled")
    problems = [name for name in late if state.get(name)] + [f"{name} is off" for name in protections if state.get(name) is False]
    problems += [f"{name} is not reported" for name in protections if state.get(name) is None]
    problems += [f"productStatus is {state['productStatus']}"] if state.get("productStatus") not in (None, "", "noStatus", "productStatusHealthy") else []
    reported = parse_time(state.get("lastReportedDateTime"))
    if reported is None or reported < datetime.now(UTC) - timedelta(days=ACTIVE_DAYS):
        problems.append(f"the last report is {'missing' if reported is None else f'older than {ACTIVE_DAYS} days'}")
    problems += [f"deviceState is {state['deviceState']}"] if state.get("deviceState") not in (None, "", "clean") else []
    rows = [{"property": name, "value": value} for name, value in state.items() if not name.startswith("@")]
    facts = {"problems": problems, "malware": malware}
    summary = f"{record['deviceName']}: {len(problems)} Defender problems, {len(malware)} malware records."
    return session(ctx).result(graph, "get_defender_status", summary, rows, ALL_ROWS, facts)
