import base64
import re
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field, StringConstraints

from .devices import GUID, MANAGEMENT, ZERO_ID, within
from .directory import GroupName, group_name, one_group
from .graph import Graph, read_each, text, url
from .script_secrets import hide_script_secrets
from .session import NO_OPTIONS, Environment, Options, Result, session
from .tables import count_by, days_ago, parse_time

POLICY_NAME = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256), Field(description="Policy name, part of it, or its ID")
]
NameContains = Annotated[str | None, Field(description="Part of the name")]
APPS = "beta/deviceAppManagement"
SECRET = re.compile(
    r"password(?!\w*(required|minimum|maximum|block|expir|previous|type|complex|count|minutes|days|length|history|quality|attempts|enabled|policy))"
    r"|passphrase|secret|presharedkey|privatekey|api_?key|credential|token|boardingblob|onboarding_|payload(?!name|filename)|recoverykey|(license|access|account|product|workspace|shared|primary|secondary|functions|storage)[-_ ]?key|api-key|keymaterial|connectionstring|psk$|pin$|configurationxml",
    re.IGNORECASE,
)
POLICY_ID = re.compile(rf"([A-Za-z]_)?{GUID.pattern}[\w-]*")
SIBLING_NAMES = ("name", "key", "omaUri", "displayName")
NOT_SETTINGS = {"id", "displayName", "name", "description", "createdDateTime", "lastModifiedDateTime", "version", "roleScopeTagIds", "assignments"}
SETTINGS_DEPTH = 12
TOO_DEEP = "(not shown: nested too deeply)"


@dataclass(frozen=True)
class PolicyType:
    path: str
    columns: str
    assignments: Literal["expand", "each", "none"] = "expand"
    name: str = "displayName"
    details: tuple[str, ...] = ()


TYPES = {
    "compliance": PolicyType(f"{MANAGEMENT}/deviceCompliancePolicies", "@odata.type", details=("scheduledActionsForRule",)),
    "configuration": PolicyType(f"{MANAGEMENT}/deviceConfigurations", "@odata.type"),
    "settings_catalog": PolicyType(f"{MANAGEMENT}/configurationPolicies", "platforms,technologies,settingCount", name="name", details=("settings",)),
    "admin_templates": PolicyType(f"{MANAGEMENT}/groupPolicyConfigurations", "", details=("definitionValues",)),
    "platform_scripts": PolicyType(f"{MANAGEMENT}/deviceManagementScripts", "fileName,runAsAccount"),
    "remediations": PolicyType(f"{MANAGEMENT}/deviceHealthScripts", "publisher,version,isGlobalScript"),
    "compliance_scripts": PolicyType(f"{MANAGEMENT}/deviceComplianceScripts", "publisher,version"),
    "app_protection_ios": PolicyType(f"{APPS}/iosManagedAppProtections", "version"),
    "app_protection_android": PolicyType(f"{APPS}/androidManagedAppProtections", "version"),
    "app_protection_windows": PolicyType(f"{APPS}/windowsManagedAppProtections", "version", "each"),
    "policy_sets": PolicyType(f"{APPS}/policySets", "status", "none", details=("items",)),
    "assignment_filters": PolicyType(f"{MANAGEMENT}/assignmentFilters", "platform,rule", "none"),
    "intents": PolicyType(f"{MANAGEMENT}/intents", "templateId,isAssigned", "each", details=("settings",)),
    "notification_templates": PolicyType(f"{MANAGEMENT}/notificationMessageTemplates", "defaultLocale,brandingOptions", "none", details=("localizedNotificationMessages",)),
    "terms_and_conditions": PolicyType(f"{MANAGEMENT}/termsAndConditions", "version", "each"),
    "app_config_targeted": PolicyType(f"{APPS}/targetedManagedAppConfigurations", "version,deployedAppCount", "each"),
    "wip_policies": PolicyType(f"{APPS}/windowsInformationProtectionPolicies", "enforcementLevel", "each"),
    "wip_mdm_policies": PolicyType(f"{APPS}/mdmWindowsInformationProtectionPolicies", "enforcementLevel", "each"),
    "autopilot_profiles": PolicyType(f"{MANAGEMENT}/windowsAutopilotDeploymentProfiles", "deviceNameTemplate,language", "each"),
    "enrollment": PolicyType("v1.0/deviceManagement/deviceEnrollmentConfigurations", "priority,@odata.type", "each"),
    "apps": PolicyType(f"{APPS}/mobileApps", "@odata.type,publisher,isAssigned", "each"),
}
AnyType = Annotated[Literal[tuple(TYPES)], Field(description="What kind of item")]
AssignableType = Annotated[Literal[tuple(name for name, kind in TYPES.items() if kind.assignments != "none")], Field(description="What kind of item")]
TARGETS = {
    "groupAssignmentTarget": "include group", "exclusionGroupAssignmentTarget": "exclude group",
    "allDevicesAssignmentTarget": "all devices", "allLicensedUsersAssignmentTarget": "all users",
}


def list_policies(
    ctx: Context, type: AnyType, name_contains: NameContains = None, options: Options = NO_OPTIONS, environment: Environment = None
) -> Result:
    """List Intune policies, scripts, apps, app protection, policy sets or filters, with the IDs other tools take."""
    graph = session(ctx).graph(environment)
    kind = TYPES[type]
    names = [name for name in [kind.name, *kind.columns.split(","), "lastModifiedDateTime", "id"] if name]
    rows = [
        {name: policy.get(name) for name in names} for policy in graph.list(kind.path)
        if within(name_contains, policy.get(kind.name))
    ]
    return session(ctx).result(graph, "list_policies", f"{len(rows)} items of type {type}.", rows, options)


def find_policy(graph: Graph, type: str, policy: str) -> dict:
    kind = TYPES[type]
    if POLICY_ID.fullmatch(policy):
        found = graph.find(f"{kind.path}/{policy}")
        if not found:
            raise ToolError(f"There is no {type} item with the ID '{policy}'.")
        return found
    policies = graph.list(kind.path)
    exact = [item for item in policies if (item.get(kind.name) or "").casefold() == policy.casefold()]
    found = exact or [item for item in policies if within(policy, item.get(kind.name))]
    if not found:
        raise ToolError(f"No {type} item matches '{policy}'. list_policies shows them.")
    if len(found) > 1:
        raise ToolError(f"{len(found)} items match '{policy}': {'; '.join(f'{item[kind.name]} ({item['id']})' for item in found[:10])}.")
    return graph.get(f"{kind.path}/{found[0]['id']}")


def read_assignments(graph: Graph, kind: PolicyType, policy: dict) -> list[dict]:
    if "assignments" in policy and "assignments@odata.nextLink" not in policy:
        return policy["assignments"]
    path = kind.path.replace("beta/", "v1.0/") if kind is TYPES["apps"] else kind.path
    if kind is TYPES["compliance_scripts"]:
        return graph.get(url(f"{path}/{policy['id']}", expand="assignments")).get("assignments") or []
    return graph.list(f"{path}/{policy['id']}/assignments")


def assignment_rows(graph: Graph, assignments: list[dict]) -> list[dict]:
    rows = []
    for assignment in assignments:
        target = assignment.get("target") or {}
        group_id = target.get("groupId") or ""
        filter_id = target.get("deviceAndAppManagementAssignmentFilterId")
        filtered = filter_id and filter_id != ZERO_ID
        kind = (target.get("@odata.type") or "").rsplit(".", 1)[-1]
        rows.append({
            "assignedTo": TARGETS.get(kind, kind), "group": group_name(graph, group_id) if group_id else "",
            "intent": assignment.get("intent") or "", "filter": graph.names(TYPES["assignment_filters"].path).get(filter_id, filter_id) if filtered else "",
            "filterMode": target.get("deviceAndAppManagementAssignmentFilterType") if filtered else "", "groupId": group_id,
        })
    return rows


def get_policy_assignments(
    ctx: Context, type: AssignableType, policy: POLICY_NAME, options: Options = NO_OPTIONS, environment: Environment = None
) -> Result:
    """Show who one policy, script or app is assigned to, with excluded groups, intent and filter."""
    graph = session(ctx).graph(environment)
    kind = TYPES[type]
    found = find_policy(graph, type, policy)
    rows = assignment_rows(graph, read_assignments(graph, kind, {"id": found["id"]}))
    summary = f"{found[kind.name]} has {len(rows)} assignments." if rows else f"{found[kind.name]} is not assigned."
    return session(ctx).result(graph, "get_policy_assignments", summary, rows, options)


def list_policy_assignments(
    ctx: Context,
    type: AssignableType,
    name_contains: NameContains = None,
    group: GroupName | None = None,
    unassigned_only: Annotated[bool, Field(description="List only items assigned to nobody")] = False,
    options: Options = NO_OPTIONS,
    environment: Environment = None,
) -> Result:
    """Show who every policy of one type is assigned to, one row per assignment.

    With group, it lists assignments made directly to that group plus those to all users or all devices.
    """
    graph = session(ctx).graph(environment)
    kind = TYPES[type]
    group_id = one_group(graph, group)["id"] if group else ""
    rows, unassigned = [], 0
    policies = graph.list(url(kind.path, expand="assignments" if kind.assignments == "expand" else ""))
    policies = [policy for policy in policies if within(name_contains, policy.get(kind.name))]
    assignments = read_each(lambda policy: read_assignments(graph, kind, policy), policies)
    for policy, assigned in zip(policies, assignments, strict=True):
        name = policy.get(kind.name) or ""
        found = assignment_rows(graph, assigned)
        unassigned += not found
        if unassigned_only:
            rows += [] if found else [{"policy": name, "policyId": policy["id"]}]
            continue
        rows += [{"policy": name, **row, "policyId": policy["id"]} for row in found if not group or row["groupId"] in (group_id, "")]
    notes = ["Groups that this group is nested in are not included."] if group else []
    return session(ctx).result(graph, "list_policy_assignments", f"{len(rows)} rows for {type}.", rows, options, {"unassignedItems": unassigned}, notes)


def get_policy_details(
    ctx: Context, type: AnyType, policy: POLICY_NAME, options: Options = NO_OPTIONS, environment: Environment = None
) -> Result:
    """Show every setting of one policy, script or template, one row per setting.

    Values that look like passwords, keys or tokens are hidden, as far as they can be recognized.
    """
    graph = session(ctx).graph(environment)
    kind = TYPES[type]
    if type == "apps":
        raise ToolError("Apps have no settings here. Use list_policies or get_policy_assignments.")
    found = find_policy(graph, type, policy)
    rows = [row for name, value in found.items() if name not in NOT_SETTINGS and "@odata" not in name for row in flatten(name, value)]
    for part in kind.details:
        path = f"{kind.path}/{found['id']}/{part}"
        if type == "admin_templates":
            rows += _template_rows(graph, path)
        elif type == "settings_catalog":
            rows += [row for setting in graph.list(path) for row in catalog_rows(setting["settingInstance"])]
        elif type == "intents":
            rows += [_row(setting["definitionId"].rsplit("_", 1)[-1], setting.get("valueJson"), setting["definitionId"]) for setting in graph.list(path)]
        else:
            query = "scheduledActionsForRule($expand=scheduledActionConfigurations)" if type == "compliance" else part
            rows += flatten(part, graph.get(url(f"{kind.path}/{found['id']}", expand=query)).get(part))
    facts = {"name": found[kind.name], "id": found["id"], "description": found.get("description"), "lastModified": found.get("lastModifiedDateTime")}
    return session(ctx).result(graph, "get_policy_details", f"{found[kind.name]} has {len(rows)} settings and properties.", rows, options, facts)


def _row(name: str, value: Any, path: str, is_secret: bool = False) -> dict:
    if isinstance(value, list):
        value = [hide_script_secrets(item) if isinstance(item, str) else item for item in value]
    elif isinstance(value, str):
        value = hide_script_secrets(value)
    shown = "(hidden)" if (is_secret or SECRET.search(path)) and _may_be_secret(value) else value
    return {"setting": name, "value": shown, "path": path}


def _may_be_secret(value: Any) -> bool:
    if isinstance(value, list):
        return any(map(_may_be_secret, value))
    return value is not None and not re.fullmatch(r"\d?|true|false|enabled|disabled", str(value), re.IGNORECASE)


def flatten(path: str, value: Any, depth: int = 0, is_secret: bool = False) -> list[dict]:
    if depth == SETTINGS_DEPTH and (isinstance(value, dict) or (isinstance(value, list) and any(isinstance(item, (dict, list)) for item in value))):
        return [{"setting": path.rsplit(".", 1)[-1], "value": TOO_DEEP, "path": path}]
    if isinstance(value, dict):
        named_secret = value.get("isEncrypted") is True or any(SECRET.search(str(value.get(name) or "")) for name in SIBLING_NAMES)
        return [
            row for name, item in value.items() if "@odata" not in name
            for row in flatten(f"{path}.{name}", item, depth + 1, is_secret or (named_secret and name.casefold().endswith("value")))
        ]
    if isinstance(value, list) and any(isinstance(item, (dict, list)) for item in value):
        return [row for index, item in enumerate(value, 1) for row in flatten(f"{path}[{index}]", item, depth + 1, is_secret)]
    if path.casefold().endswith("scriptcontent") and value:
        value = _decode_script(value)
    return [_row(path.rsplit(".", 1)[-1], value, path, is_secret)]


def _decode_script(value: str) -> str:
    content = base64.b64decode(value)
    encoding = "utf-16" if content.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    if encoding != "utf-16" and content.count(0) > len(content) // 4:
        encoding = "utf-16-le" if content[1::2].count(0) > content[::2].count(0) else "utf-16-be"
    return content.decode(encoding, "replace").replace("\0", "")


def catalog_rows(instance: dict, depth: int = 0) -> list[dict]:
    definition = instance["settingDefinitionId"]
    rows, children, values, is_secret = [], [], [], False
    for name, value in instance.items():
        if name.endswith("Value") or name.endswith("ValueCollection"):
            for item in value if isinstance(value, list) else [value or {}]:
                is_secret = is_secret or "secret" in (item.get("@odata.type") or "").casefold()
                if "value" in item:
                    values.append(str(item["value"]).removeprefix(f"{definition}_"))
                children += item.get("children") or []
    if values:
        rows.append(_row(definition.rsplit("_", 1)[-1], values[0] if len(values) == 1 else values, definition, is_secret))
    if depth < SETTINGS_DEPTH:
        rows += [row for child in children for row in catalog_rows(child, depth + 1)]
    elif children:
        rows.append({"setting": definition.rsplit("_", 1)[-1], "value": TOO_DEEP, "path": definition})
    return rows


def _template_rows(graph: Graph, path: str) -> list[dict]:
    rows = []
    settings = graph.list(url(path, expand="definition"))
    shown_values = read_each(lambda setting: graph.list(f"{path}/{setting['id']}/presentationValues"), settings)
    for value, presentations in zip(settings, shown_values, strict=True):
        definition = value.get("definition") or {}
        name = definition.get("displayName") or value["id"]
        location = f"{definition.get('categoryPath') or ''}\\{name}"
        rows.append(_row(name, "Enabled" if value.get("enabled") else "Disabled", location))
        rows += [_row(name, shown.get("value", shown.get("values")), name) | {"path": location} for shown in presentations]
    return rows


def search_settings(
    ctx: Context,
    keyword: Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True, min_length=2, max_length=100), Field(description="Word in the setting name")],
    options: Options = NO_OPTIONS,
    environment: Environment = None,
) -> Result:
    """Search the names of settings catalog settings."""
    graph = session(ctx).graph(environment)
    path = f"{MANAGEMENT}/configurationSettings"
    found = graph.list(url(path, filter=f"contains(tolower(name),{text(keyword)})", select="id,name,displayName,settingUsage", top=100))
    return session(ctx).result(graph, "search_settings", f"{len(found)} settings contain '{keyword}'.", found, options)


def get_audit_events(
    ctx: Context,
    days: Annotated[int, Field(ge=1, le=365, description="How many days back")] = 30,
    options: Options = NO_OPTIONS,
    environment: Environment = None,
) -> Result:
    """Show who changed what in Intune, newest first."""
    graph = session(ctx).graph(environment)
    since = parse_time(days_ago(days))
    rows = []
    for event in graph.list(url("v1.0/deviceManagement/auditEvents", filter=f"activityDateTime ge {days_ago(days)}", top=500)):
        actor = event.get("actor") or {}
        moment = parse_time(event.get("activityDateTime"))
        if moment and moment >= since:
            rows.append({
                "time": event["activityDateTime"], "actor": actor.get("userPrincipalName") or actor.get("applicationDisplayName"),
                "activity": event.get("displayName") or event.get("activityType"), "operation": event.get("activityOperationType"),
                "result": event.get("activityResult"), "component": event.get("componentName"),
                "resources": [item.get("displayName") for item in event.get("resources") or []],
            })
    rows.sort(key=lambda row: row["time"], reverse=True)
    return session(ctx).result(graph, "get_audit_events", f"{len(rows)} changes in {days} days.", rows, options, {"actors": count_by(rows, "actor")})

