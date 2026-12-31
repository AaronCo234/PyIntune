import ipaddress
import json
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .devices import GUID, ZERO_ID, DeviceName, locate, within
from .directory import UserName, find_users, group_name
from .graph import Graph, text, url
from .policies import NameContains
from .session import NO_OPTIONS, Environment, Options, Result, session
from .tables import count_by, days_ago

CONDITIONAL_ACCESS = "v1.0/identity/conditionalAccess"
KNOWN_APPS = {
    "exchange": "00000002-0000-0ff1-ce00-000000000000",
    "sharepoint": "00000003-0000-0ff1-ce00-000000000000",
    "teams": "cc15fd57-2c6c-4117-a88c-83b1d56b4bbe",
}
STATES = {"enabled": "enabled", "disabled": "disabled", "report_only": "enabledForReportingButNotEnforced"}
TRUST_TYPES = {"none": None, "registered": "Workplace", "entra": "AzureAD", "hybrid": "ServerAD"}
SIGN_IN_FIELDS = (
    "id,createdDateTime,userPrincipalName,appId,appDisplayName,resourceId,resourceDisplayName,status,conditionalAccessStatus,"
    "appliedConditionalAccessPolicies,deviceDetail,clientAppUsed,location,isInteractive,ipAddress"
)
BACKGROUND_ONLY = "signInEventTypes/any(t: t eq 'nonInteractiveUser')"
INTERACTIVE_ONLY = "Background sign-ins are not included; non_interactive lists them."
NOT_APPLIED = ("notApplied", "reportOnlyNotApplied", "notEnabled")


def get_conditional_access(
    ctx: Context,
    view: Annotated[
        Literal["policies", "policy", "named_locations", "auth_strengths", "auth_contexts"],
        Field(description="policies gives one line each; policy gives every setting of one policy"),
    ] = "policies",
    policy: Annotated[str | None, Field(description="For view policy: its name, part of it, or its ID")] = None,
    state: Annotated[Literal["any", "enabled", "disabled", "report_only"], Field(description="report_only is logged, not enforced")] = "any",
    name_contains: NameContains = None,
    options: Options = NO_OPTIONS,
    environment: Environment = None,
) -> Result:
    """Read Conditional Access policies, named locations, authentication strengths or authentication contexts."""
    graph = session(ctx).graph(environment)
    paths = {
        "named_locations": f"{CONDITIONAL_ACCESS}/namedLocations", "auth_strengths": "v1.0/policies/authenticationStrengthPolicies",
        "auth_contexts": f"{CONDITIONAL_ACCESS}/authenticationContextClassReferences",
    }
    items = graph.list(paths.get(view, f"{CONDITIONAL_ACCESS}/policies"))
    items = [item for item in items if within(name_contains, item.get("displayName"))]
    if view == "policy":
        return _one_policy(ctx, graph, items, policy, options)
    if view == "policies":
        rows = [_policy_row(graph, item) for item in items if state == "any" or item["state"] == STATES[state]]
        return session(ctx).result(graph, "get_conditional_access", f"{len(rows)} policies.", rows, options, {"states": count_by(rows, "state")})
    rows = [_location_row(item) if view == "named_locations" else item for item in items]
    return session(ctx).result(graph, "get_conditional_access", f"{len(rows)} {view.replace('_', ' ')}.", rows, options)


def _location_row(location: dict) -> dict:
    return {
        "displayName": location.get("displayName"), "type": location["@odata.type"].rsplit(".", 1)[-1], "isTrusted": location.get("isTrusted", ""),
        "ranges": [entry.get("cidrAddress") for entry in location.get("ipRanges") or []], "countries": location.get("countriesAndRegions") or [],
        "modifiedDateTime": location.get("modifiedDateTime"), "id": location["id"],
    }


def _policy_row(graph: Graph, policy: dict) -> dict:
    conditions = policy.get("conditions") or {}
    users, apps = conditions.get("users") or {}, conditions.get("applications") or {}
    others = {
        name: value for name, value in conditions.items()
        if value and name not in ("users", "applications") and value != ["all"]
    }
    others |= {
        name: value for name, value in [*users.items(), *apps.items()] if value and not name.startswith(("include", "exclude")) and "@odata" not in name
    }
    grant = policy.get("grantControls") or {}
    session_controls = {name: value for name, value in (policy.get("sessionControls") or {}).items() if value}
    return {
        "name": policy["displayName"], "state": policy["state"], "users": _named(graph, users, "include"),
        "excludedUsers": _named(graph, users, "exclude"), "apps": _named(graph, apps, "include"), "excludedApps": _named(graph, apps, "exclude"),
        "conditions": _named_text(graph, others), "grant": f" {grant.get('operator') or 'OR'} ".join(_controls(grant)),
        "session": session_controls or "", "modified": policy.get("modifiedDateTime"), "id": policy["id"],
    }


def _named(graph: Graph, scope: dict, verb: str) -> list[str]:
    names = []
    for key, values in scope.items():
        if key.startswith(verb) and values:
            names += [_name_id(graph, key, value) for value in values] if isinstance(values, list) else [json.dumps(values)]
    return names


def _name_id(graph: Graph, key: str, value: Any) -> str:
    if not isinstance(value, str) or not GUID.fullmatch(value) or value == ZERO_ID:
        return str(value)
    key = key.casefold()
    if "group" in key:
        return group_name(graph, value)
    if "location" in key:
        return graph.names(f"{CONDITIONAL_ACCESS}/namedLocations").get(value, value)
    kinds = {"role": "roleManagement/directory/roleDefinitions", "user": "users", "serviceprincipal": "servicePrincipals"}
    kind = next((kinds[word] for word in kinds if word in key), None)
    if kind:
        path = f"v1.0/{kind}/{value}"
        found = graph.cached(path, 30, lambda: graph.find(url(path, select="id,displayName")))
    else:
        apps = url("v1.0/servicePrincipals", filter=f"appId eq {text(value)}", select="id,displayName,appId")
        found = next(iter(graph.cached(apps, 30, lambda: graph.list(apps))), None)
    return found["displayName"] if found else value


def _named_text(graph: Graph, conditions: dict) -> str:
    named = {
        name: {key: [_name_id(graph, key, item) for item in items] if isinstance(items, list) else items for key, items in value.items() if items}
        if isinstance(value, dict) else value
        for name, value in conditions.items()
    }
    return json.dumps(named, ensure_ascii=False) if named else ""


def _controls(grant: dict) -> list[str]:
    controls = list(grant.get("builtInControls") or [])
    if grant.get("authenticationStrength"):
        controls.append(f"authentication strength: {grant['authenticationStrength'].get('displayName')}")
    controls += ["terms of use"] * bool(grant.get("termsOfUse")) + ["custom control"] * bool(grant.get("customAuthenticationFactors"))
    return controls


def _one_policy(ctx: Context, graph: Graph, items: list[dict], name: str | None, options: Options) -> Result:
    if not name:
        raise ToolError("Pass policy with the name or ID of the policy.")
    wanted = name.casefold()
    found = [item for item in items if wanted in (item["id"].casefold(), item["displayName"].casefold())]
    found = found or [item for item in items if within(name, item["displayName"])]
    if len(found) != 1:
        names = "; ".join(item["displayName"] for item in (found or items)[:20])
        raise ToolError(f"{len(found)} policies match '{name}'. Policies: {names}.")
    rows = _policy_settings(graph, "", {name: value for name, value in found[0].items() if name not in ("id", "displayName")})
    facts = {"name": found[0]["displayName"], "id": found[0]["id"], "state": found[0]["state"]}
    return session(ctx).result(graph, "get_conditional_access", f"{len(rows)} settings of {found[0]['displayName']}.", rows, options, facts)


def _policy_settings(graph: Graph, path: str, value: Any) -> list[dict]:
    if isinstance(value, dict):
        return [row for key, item in value.items() if "@odata" not in key for row in _policy_settings(graph, f"{path}.{key}".strip("."), item)]
    if value in (None, [], ""):
        return []
    key = path.rsplit(".", 1)[-1]
    return [{"setting": path, "value": [_name_id(graph, key, item) for item in value] if isinstance(value, list) else value}]


def app_id(graph: Graph, app: str) -> tuple[str, str]:
    known = KNOWN_APPS.get(app.strip().casefold())
    if known:
        return known, app.strip().casefold()
    fields = "id,appId,displayName"
    if GUID.fullmatch(app):
        found = graph.list(url("v1.0/servicePrincipals", filter=f"appId eq {text(app)}", select=fields))
    else:
        found = graph.list(url("v1.0/servicePrincipals", filter=f"displayName eq {text(app)}", select=fields, top=10))
        found = found or graph.first_pages(url("v1.0/servicePrincipals", filter=f"startswith(displayName,{text(app)})", select=fields, top=10), 1)[0]
    if len(found) != 1:
        names = "; ".join(f"{item['displayName']} ({item['appId']})" for item in found) or "none"
        raise ToolError(f"The app '{app}' does not match exactly one enterprise app. Matches: {names}.")
    return found[0]["appId"], found[0]["displayName"]


def check_ca_access(
    ctx: Context,
    user: UserName,
    apps: Annotated[list[str], Field(min_length=1, max_length=10, description="exchange, sharepoint, teams, an enterprise app name or an app ID")] = ["exchange", "sharepoint", "teams"],
    device_state: Annotated[Literal["both", "not_compliant", "compliant"], Field(description="Device compliance to simulate")] = "both",
    device_join: Annotated[Literal["none", "registered", "entra", "hybrid"], Field(description="How the device is joined")] = "none",
    platform: Annotated[Literal["windows", "macOS", "iOS", "android", "linux"], Field(description="Device platform")] = "windows",
    client_app: Annotated[Literal["browser", "mobileAppsAndDesktopClients"], Field(description="Browser, or installed apps")] = "browser",
    country: Annotated[str, Field(pattern=r"^[A-Z]{2}$", description="Two-letter country of the sign-in")] = "US",
    ip_address: Annotated[str | None, Field(description="Public IP address, for policies that use trusted networks")] = None,
    options: Options = NO_OPTIONS,
    environment: Environment = None,
) -> Result:
    """Simulate a sign-in: can this person reach these apps, and what must they do? Nothing is changed.

    Uses Microsoft's Conditional Access What If evaluation. get_user_signins shows what really happened.
    """
    graph = session(ctx).graph(environment)
    person = find_users(graph, user, most=1)[0]
    if ip_address:
        try:
            ipaddress.ip_address(ip_address)
        except ValueError:
            raise ToolError(f"'{ip_address}' is not an IP address.") from None
    states = {"both": [True, False], "compliant": [True], "not_compliant": [False]}[device_state]
    cases = [(app_id(graph, app), compliant) for app in apps for compliant in states]

    def evaluate(case) -> dict:
        (app, name), compliant = case
        device = {"isCompliant": compliant} | ({"trustType": TRUST_TYPES[device_join]} if TRUST_TYPES[device_join] else {})
        conditions = {"devicePlatform": platform, "clientAppType": client_app, "country": country, "deviceInfo": device}
        policies = graph.evaluate_access({
            "signInIdentity": {"@odata.type": "#microsoft.graph.userSignIn", "userId": person["id"]},
            "signInContext": {"@odata.type": "#microsoft.graph.applicationContext", "includeApplications": [app]},
            "signInConditions": conditions | ({"ipAddress": ip_address} if ip_address else {}),
            "appliedPoliciesOnly": False,
        })
        return {"app": name, "deviceCompliant": compliant, **verdict(policies, compliant, device_join == "hybrid")}

    with ThreadPoolExecutor(3) as pool:
        rows = list(pool.map(evaluate, cases))
    notes = ["Risk levels, device filters and authentication flows were not simulated, so policies that depend on them may not be judged."]
    notes += [] if ip_address else ["No IP address was given, so policies that use trusted networks were not evaluated by address."]
    simulated = {"country": country, "platform": platform, "clientApp": client_app, "deviceJoin": device_join, "ipAddress": ip_address or ""}
    facts = {"user": person["userPrincipalName"], "accountEnabled": person.get("accountEnabled"), "simulated": simulated, "verdicts": count_by(rows, "verdict")}
    if person.get("accountEnabled") is False:
        notes.append("This account is disabled, so it cannot sign in at all.")
    return session(ctx).result(graph, "check_ca_access", f"{len(rows)} simulated sign-ins for {person['displayName']}.", rows, options, facts, notes)


def verdict(policies: list[dict], compliant: bool, hybrid: bool) -> dict:
    blocked, needs, report_only, not_judged = [], [], [], []
    met = {"compliantDevice": compliant, "domainJoinedDevice": hybrid}
    for policy in policies:
        if not policy.get("policyApplies"):
            if policy.get("state") == "enabled" and "notenoughinformation" in str(policy.get("analysisReasons")).casefold():
                not_judged.append(policy["displayName"])
            continue
        if policy["state"] != "enabled":
            report_only.append(policy["displayName"])
            continue
        grant = policy.get("grantControls") or {}
        controls = _controls(grant)
        open_controls = [control for control in controls if control not in met]
        unmet = [control for control in controls if met.get(control) is False]
        any_is_enough = grant.get("operator") != "AND"
        if any_is_enough and any(met.get(control) for control in controls):
            continue
        if "block" in controls or (unmet and (not open_controls or not any_is_enough)):
            blocked.append(policy["displayName"])
        elif open_controls:
            needs.append(f" {'or' if any_is_enough else 'and'} ".join(open_controls))
    result = "BLOCKED" if blocked else "allowed after " + ", ".join(dict.fromkeys(needs)) if needs else "allowed"
    if not_judged and not blocked:
        result = f"uncertain, otherwise {result}"
    return {"verdict": result, "blockedBy": blocked, "notJudged": not_judged, "reportOnlyPolicies": report_only}


def get_user_signins(
    ctx: Context,
    user: UserName,
    days: Annotated[int, Field(ge=1, le=30, description="How many days back")] = 7,
    app: Annotated[str | None, Field(description="Only this app: exchange, sharepoint, teams, an app name or an app ID")] = None,
    result: Annotated[Literal["any", "ca_failure", "ca_success", "ca_not_applied"], Field(description="Conditional Access outcome")] = "any",
    non_compliant_only: Annotated[bool, Field(description="Only sign-ins from devices not marked compliant")] = False,
    non_interactive: Annotated[bool, Field(description="Background sign-ins instead of interactive ones")] = False,
    pages: Annotated[int, Field(ge=1, le=20, description="Pages of 50 sign-ins to read")] = 4,
    options: Options = NO_OPTIONS,
    environment: Environment = None,
) -> Result:
    """Show a person's recent sign-ins with what Conditional Access did, the device and the location."""
    graph = session(ctx).graph(environment)
    person = find_users(graph, user, most=1)[0]
    filters = [f"userId eq '{person['id']}'", f"createdDateTime ge {days_ago(days)}"]
    if app:
        side = "resourceId" if app.strip().casefold() in KNOWN_APPS else "appId"
        filters.append(f"{side} eq '{app_id(graph, app)[0]}'")
    if result != "any":
        filters.append(f"conditionalAccessStatus eq '{ {'ca_failure': 'failure', 'ca_success': 'success', 'ca_not_applied': 'notApplied'}[result] }'")
    rows, notes = read_sign_ins(graph, filters, pages, non_interactive, "Raise pages or lower days.")
    if non_compliant_only:
        rows = [row for row in rows if row["deviceCompliant"] is not True]
    chosen = [f"app {app}"] * bool(app) + [f"result {result}"] * (result != "any") + ["device not compliant"] * non_compliant_only
    limits = f", limited to {', '.join(chosen)}" if chosen else ""
    facts = {"user": person["userPrincipalName"], "results": count_by(rows, "result"), "conditionalAccess": count_by(rows, "conditionalAccess")}
    return session(ctx).result(graph, "get_user_signins", f"{len(rows)} sign-ins by {person['displayName']} in {days} days{limits}.", rows, options, facts, notes)


def get_device_signins(
    ctx: Context,
    device: DeviceName,
    minutes: Annotated[int, Field(ge=1, le=1440, description="How many minutes back")] = 5,
    non_interactive: Annotated[bool, Field(description="Background sign-ins instead of interactive ones")] = False,
    options: Options = NO_OPTIONS,
    environment: Environment = None,
) -> Result:
    """Show the Entra ID sign-ins from one device in the last minutes. The log runs a few minutes late."""
    graph, record = locate(ctx, device, environment)
    entra_id = record.get("azureADDeviceId")
    if not entra_id or entra_id == ZERO_ID:
        raise ToolError(f"{record['deviceName']} has no Entra device ID, so its sign-ins cannot be found.")
    filters = [f"deviceDetail/deviceId eq '{entra_id}'", f"createdDateTime ge {days_ago(minutes / 1440)}"]
    rows, notes = read_sign_ins(graph, filters, 4, non_interactive, "Lower minutes.")
    summary = f"{len(rows)} sign-ins from {record['deviceName']} in {minutes} minutes."
    return session(ctx).result(graph, "get_device_signins", summary, rows, options, notes=notes)


def read_sign_ins(graph: Graph, filters: list[str], pages: int, background: bool, advice: str) -> tuple[list[dict], list[str]]:
    path = f"{'beta' if background else 'v1.0'}/auditLogs/signIns"
    chosen = " and ".join(filters + [BACKGROUND_ONLY] * background)
    entries, is_complete = graph.first_pages(url(path, filter=chosen, select=SIGN_IN_FIELDS, top=50), pages)
    notes = [] if is_complete else [f"There are more sign-ins: only the newest {len(entries)} were read. {advice}"]
    return [_sign_in_row(entry) for entry in entries], notes + [INTERACTIVE_ONLY] * (not background)


def _sign_in_row(entry: dict) -> dict:
    status, device, place = entry.get("status") or {}, entry.get("deviceDetail") or {}, entry.get("location") or {}
    failed = status.get("errorCode") not in (0, None)
    applied = [item for item in entry.get("appliedConditionalAccessPolicies") or [] if item.get("result") not in NOT_APPLIED]
    return {
        "time": entry.get("createdDateTime"), "user": entry.get("userPrincipalName"), "app": entry.get("appDisplayName"), "resource": entry.get("resourceDisplayName"),
        "result": "failure" if failed else "unknown" if status.get("errorCode") is None else "success", "reason": f"{status.get('failureReason')} ({status.get('errorCode')})" if failed else "",
        "conditionalAccess": entry.get("conditionalAccessStatus"),
        "policies": [f"{item.get('displayName')}: {item.get('result')} [{', '.join(item.get('enforcedGrantControls') or [])}]" for item in applied],
        "device": device.get("displayName"), "deviceCompliant": device.get("isCompliant"), "deviceManaged": device.get("isManaged"),
        "deviceJoin": device.get("trustType"), "system": device.get("operatingSystem"), "browser": device.get("browser"),
        "clientApp": entry.get("clientAppUsed"), "location": ", ".join(filter(None, (place.get("city"), place.get("state"), place.get("countryOrRegion")))),
        "ipAddress": entry.get("ipAddress"),
    }
