from collections.abc import Iterator
from dataclasses import dataclass
from typing import Annotated, Literal

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .devices import GUID, ZERO_ID, DeviceName, all_devices, locate
from .graph import Graph
from .policies import POLICY_NAME, find_policy
from .result_files import read_table
from .script_secrets import hide_in_columns
from .session import NO_OPTIONS, Environment, Options, Result, session
from .tables import count_by


@dataclass(frozen=True)
class Report:
    device_column: str = ""
    holds: Literal["id", "azureADDeviceId"] = "id"
    needs: str = ""
    device_filter: str = ""
    may_have: str = ""


REPORTS = {
    "Devices": Report("Device ID"), "DevicesWithInventory": Report("Device ID"),
    "DeviceConfigurationPolicyStatuses": Report("IntuneDeviceId", device_filter="IntuneDeviceId"),
    "DeviceStatusesByConfigurationProfile": Report("IntuneDeviceId", needs="PolicyId"),
    "ConfigurationPolicyAggregate": Report(),
    "ADMXSettingsByDeviceByPolicy": Report("DeviceId", needs="DeviceId", device_filter="DeviceId"),
    "PerSettingDeviceSummaryByConfigurationPolicy": Report(needs="PolicyId"),
    "DeviceStatusByCompliacePolicyReport": Report("AadDeviceId", device_filter="AadDeviceId"),
    "DevicePolicySettingsComplianceReport": Report("DeviceId", needs="PolicyId or DeviceId", device_filter="DeviceId"),
    "DeviceStatusByCompliancePolicySettingReportV3": Report("AadDeviceId", "azureADDeviceId", needs="PolicyId"),
    "DeviceStatusSummaryByCompliancePolicySettingsReportV3": Report(may_have="PolicyId"),
    "DeviceCompliance": Report("IntuneDeviceId"), "DeviceNonCompliance": Report("IntuneDeviceId"),
    "DeviceRunStatesByProactiveRemediation": Report("DeviceId", needs="PolicyId"),
    "DeviceRunStatesByScript": Report("DeviceId", needs="PolicyId"),
    "DeviceInstallStatusByApp": Report("DeviceId", needs="ApplicationId"),
    "AppInvByDevice": Report("DeviceId", needs="DeviceId", device_filter="DeviceId"), "AppInvAggregate": Report(),
    "AppInvRawData": Report("DeviceId", device_filter="DeviceId"), "DefenderAgents": Report("DeviceId"),
    "UnhealthyDefenderAgents": Report("DeviceId"), "ActiveMalware": Report("DeviceId"), "EADeviceScoresV2": Report("DeviceId"),
    "EAStartupPerfDevicePerformanceV2": Report("DeviceId", device_filter="DeviceId"),
    "FeatureUpdateDeviceState": Report("DeviceId", needs="PolicyId"),
}
ItemId = Annotated[str | None, Field(pattern=f"^{GUID.pattern}$", description="The ID from list_policies")]


def export_report(
    ctx: Context,
    report: Annotated[Literal[tuple(REPORTS)], Field(description="Intune report name")],
    policy_id: ItemId = None,
    app_id: ItemId = None,
    device: DeviceName | None = None,
    scope: Annotated[Literal["default", "all"], Field(description="default leaves out devices known only to Defender, in reports with one row per device")] = "default",
    column_set: Annotated[Literal["all", "useful"], Field(description="useful hides IDs and codes that have a readable column")] = "all",
    options: Options = NO_OPTIONS,
    environment: Environment = None,
) -> Result:
    """Run an Intune export report. Use options to keep only the rows and columns needed.

    Policy and script reports need policy_id, DeviceInstallStatusByApp needs app_id, and per-device reports need device.
    query_result_file can filter the saved file again without another export.
    """
    layout = REPORTS[report]
    graph, record = locate(ctx, device, environment) if device else (session(ctx).graph(environment), None)
    filters = {name: value for name, value in (("PolicyId", policy_id), ("ApplicationId", app_id)) if value}
    for name, argument in (("PolicyId", "policy_id"), ("ApplicationId", "app_id")):
        if name in filters and name not in f"{layout.needs} {layout.may_have}":
            raise ToolError(f"{report} cannot be limited by {argument}. Leave it out.")
    if record:
        if not layout.device_column:
            raise ToolError(f"{report} has no devices in it. Leave device out.")
        if layout.device_filter:
            filters[layout.device_filter] = record["id"]
    if layout.needs and not any(name in filters for name in layout.needs.split(" or ")):
        argument = layout.needs.replace("PolicyId", "policy_id").replace("ApplicationId", "app_id").replace("DeviceId", "device")
        raise ToolError(f"{report} needs {argument}.")
    notes = []
    rows = _scoped(graph, report, layout, " and ".join(f"({name} eq '{value}')" for name, value in filters.items()), record, scope, notes)
    if report.startswith("DeviceRunStates"):
        rows = map(hide_in_columns, rows)
    if column_set == "useful":
        rows = map(_useful, rows)
    result = session(ctx).result(graph, f"export_{report}", "", rows, options, notes=notes)
    result.summary = f"{report}: {result.total} {'groups' if options.pivot_rows else 'rows'}."
    return result


def _scoped(graph: Graph, report: str, layout: Report, filter: str, record: dict | None, scope: str, notes: list[str]) -> Iterator[dict]:
    wanted, left_out = None, 0
    if layout.device_column and (record or scope == "default"):
        chosen = [record] if record else all_devices(graph)
        wanted = {(device.get(layout.holds) or "").casefold() for device in chosen} - {"", ZERO_ID}
        if record and not wanted:
            raise ToolError(f"{record['deviceName']} has no Entra device ID, so it cannot be found in this report.")
    for row in graph.export(report, filter):
        if wanted is None or row[layout.device_column].casefold() in wanted:
            yield row
        else:
            left_out += 1
    if left_out and not record:
        notes.append(f"{left_out} rows were left out: their devices are known only to Defender, have no Entra device ID or are not in the device list. export_report with scope all keeps them.")


def _useful(row: dict) -> dict:
    return {name: value for name, value in row.items() if f"{name}_loc" not in row and not name.casefold().endswith(("id", "id_loc"))}


def get_policy_settings_compliance(
    ctx: Context, policy: POLICY_NAME, options: Options = NO_OPTIONS, environment: Environment = None
) -> Result:
    """Show one compliance policy's result per device and setting, with counts per setting and status."""
    graph = session(ctx).graph(environment)
    found = find_policy(graph, "compliance", policy)
    report = "DeviceStatusByCompliancePolicySettingReportV3"
    notes = []
    rows = [_useful(row) for row in _scoped(graph, report, REPORTS[report], f"(PolicyId eq '{found['id']}')", None, "default", notes)]
    counts = {}
    for row in rows:
        name = row.get("SettingName_loc") or row.get("SettingName") or row.get("SettingNm_loc") or "(setting)"
        counts.setdefault(name, []).append(row)
    status = next((name for name in ("SettingStatus_loc", "SettingStatus") if rows and name in rows[0]), "SettingStatus")
    facts = {"policy": found["displayName"], "settings": {name: count_by(items, status) for name, items in counts.items()}}
    return session(ctx).result(graph, "get_policy_settings_compliance", f"{len(rows)} results for {found['displayName']}.", rows, options, facts, notes)


def query_result_file(
    ctx: Context,
    file: Annotated[str, Field(max_length=500, description="The file value of an earlier result")],
    options: Options = NO_OPTIONS,
) -> Result:
    """Filter, count or reshape a result file this server wrote, without asking Microsoft Graph again."""
    current = session(ctx)
    table = read_table(current.files.find(file))
    label = options.file_label or "Query"
    result = current.result(None, "query", "", table.rows, options.model_copy(update={"file_label": label}), notes=table.notes, origin=current.origin(file))
    result.summary = f"{result.total} {'groups' if options.pivot_rows else 'rows'} from the result file."
    return result
