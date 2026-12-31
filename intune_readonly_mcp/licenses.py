from typing import Annotated, Literal

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field, StringConstraints

from .devices import GUID, within
from .directory import GroupName, Nested, UserName, find_users, group_name, group_users, nested_note, one_group
from .graph import Graph, NoMatch, read_each, url
from .session import NO_OPTIONS, Environment, Options, Result, session
from .tables import count_by

NAMES = {
    "AAD_PREMIUM": "Microsoft Entra ID P1", "AAD_PREMIUM_P2": "Microsoft Entra ID P2",
    "Microsoft_Entra_ID_Governance_Step_Up_for_Microsoft_Entra_ID_P2": "Entra ID Governance Step-Up for P2",
    "Microsoft_Teams_Enterprise_New": "Microsoft Teams Enterprise",
    "Microsoft_Teams_Audio_Conferencing_select_dial_out": "Teams Audio Conferencing, dial-out USA/CAN",
    "Microsoft_Teams_Domestic_Calling_Plan_Zone_1": "Teams Domestic Calling Plan Zone 1",
    "IDENTITY_THREAT_PROTECTION": "Microsoft 365 E5 Security",
    "SPE_E3": "Microsoft 365 E3", "SPE_E5": "Microsoft 365 E5", "SPB": "Microsoft 365 Business Premium",
    "STANDARDPACK": "Office 365 E1", "ENTERPRISEPACK": "Office 365 E3", "ENTERPRISEPREMIUM": "Office 365 E5",
    "EMS": "Enterprise Mobility + Security E3", "EMSPREMIUM": "Enterprise Mobility + Security E5",
    "EXCHANGEENTERPRISE": "Exchange Online (Plan 2)",
    "M365_TEAMS_PREMIUM": "Microsoft Teams Premium", "MCOEV": "Microsoft Teams Phone Standard",
    "MCOMEETADV": "Microsoft 365 Audio Conferencing", "PHONESYSTEM_VIRTUALUSER": "Teams Phone Resource Account",
    "POWER_BI_STANDARD": "Power BI (free)", "POWER_BI_PRO": "Power BI Pro", "FLOW_FREE": "Power Automate Free",
    "POWERAUTOMATE_ATTENDED_RPA": "Power Automate Premium", "POWERAPPS_DEV": "Power Apps for Developer",
    "PROJECTPROFESSIONAL": "Project Plan 3", "PROJECTPREMIUM": "Project Plan 5", "VISIOCLIENT": "Visio Plan 2",
}
Sku = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=2, max_length=100),
    Field(description="License name such as Microsoft 365 E5, part number such as SPE_E5, or SKU ID"),
]
Source = Annotated[Literal["any", "direct", "group", "both"], Field(description="How the license was assigned")]
State = Annotated[Literal["any", "Active", "ActiveWithError", "Disabled", "Error"], Field(description="Assignment state")]
PEOPLE_MAX = 100
LICENSE_FIELDS = "id,displayName,userPrincipalName,assignedLicenses,licenseAssignmentStates"


def catalog(graph: Graph) -> list[dict]:
    def load() -> list[dict]:
        rows = []
        for sku in graph.list("v1.0/subscribedSkus"):
            bought = (sku.get("prepaidUnits") or {}).get("enabled") or 0
            part = sku["skuPartNumber"]
            rows.append({
                "name": NAMES.get(part, part.replace("_", " ")), "partNumber": part, "purchased": bought, "assigned": sku["consumedUnits"],
                "available": bought - sku["consumedUnits"], "status": sku.get("capabilityStatus"), "skuId": sku["skuId"],
            })
        return sorted(rows, key=lambda row: row["name"].casefold())

    return graph.cached("licenses", 30, load)


def find_sku(graph: Graph, sku: str) -> dict:
    wanted = sku.casefold()
    skus = catalog(graph)
    found = [row for row in skus if wanted in (row["name"].casefold(), row["partNumber"].casefold(), row["skuId"].casefold())]
    found = found or [row for row in skus if within(sku, row["name"]) or within(sku, row["partNumber"])]
    if len(found) != 1:
        names = "; ".join(f"{row['name']} ({row['partNumber']})" for row in found or skus)
        raise ToolError(f"{len(found)} licenses match '{sku}'. Licenses: {names}.")
    return found[0]


def list_skus(
    ctx: Context,
    name_contains: Annotated[str | None, Field(description="Part of the license name or part number")] = None,
    options: Options = NO_OPTIONS,
    environment: Environment = None,
) -> Result:
    """List the tenant's licenses with purchased, assigned and available seats."""
    graph = session(ctx).graph(environment)
    rows = [row for row in catalog(graph) if within(name_contains, f"{row['name']} {row['partNumber']}")]
    return session(ctx).result(graph, "list_skus", f"{len(rows)} licenses.", rows, options)


def assignment(graph: Graph, user: dict, sku_id: str) -> dict:
    states = [state for state in user.get("licenseAssignmentStates") or [] if state["skuId"] == sku_id]
    groups = [group_name(graph, state["assignedByGroup"]) for state in states if state.get("assignedByGroup")]
    direct = any(not state.get("assignedByGroup") for state in states)
    source = "both" if direct and groups else "group" if groups else "direct" if direct else "unknown"
    errors = {state.get("error") for state in states} - {None, "None", ""}
    return {"source": source, "groups": groups, "state": "; ".join(dict.fromkeys(state["state"] for state in states)), "error": "; ".join(sorted(errors))}


def _person(user: dict) -> dict:
    return {"displayName": user["displayName"], "userPrincipalName": user["userPrincipalName"]}


def holders(graph: Graph, sku_id: str) -> list[dict]:
    if not GUID.fullmatch(sku_id):
        raise ValueError(sku_id)
    filter = f"assignedLicenses/any(s:s/skuId eq {sku_id})"
    return graph.list(url("v1.0/users", filter=filter, select=LICENSE_FIELDS, top=999, count=True))


def list_license_holders(
    ctx: Context, sku: Sku, source: Source = "any", state: State = "any", options: Options = NO_OPTIONS, environment: Environment = None
) -> Result:
    """List everyone who holds one license and how each got it: directly, through a group, or both."""
    graph = session(ctx).graph(environment)
    found = find_sku(graph, sku)
    rows = [{**_person(user), **assignment(graph, user, found["skuId"])} for user in holders(graph, found["skuId"])]
    rows = [row for row in rows if source in ("any", row["source"]) and (state == "any" or state in row["state"].split("; "))]
    chosen = f" with source {source} and state {state}" if (source, state) != ("any", "any") else ""
    notes = ["People whose assignment failed may hold no license, so they can be missing here. check_user_license shows why for one person, and check_users_licenses when at most 10 lack the license."] if state == "Error" else []
    facts = {"license": found["name"], "sources": count_by(rows, "source"), "states": count_by(rows, "state"), "groups": count_by(rows, "groups")}
    return session(ctx).result(graph, "list_license_holders", f"{len(rows)} people hold {found['name']}{chosen}.", rows, options, facts, notes)


def licensed_groups(graph: Graph, user_id: str, sku_id: str) -> str:
    base = f"v1.0/users/{user_id}"
    every = graph.list(url(f"{base}/transitiveMemberOf/microsoft.graph.group", select="id,displayName,assignedLicenses", top=100, count=True))
    carrying = [group for group in every if sku_id in [license["skuId"] for license in group.get("assignedLicenses") or []]]
    if not carrying:
        return "in no group that carries this license"
    direct = {group["id"] for group in graph.list(url(f"{base}/memberOf/microsoft.graph.group", select="id", top=100, count=True))}
    member = [group["displayName"] for group in carrying if group["id"] in direct]
    if member:
        return f"in {', '.join(member)}, which carries it, but it was not assigned"
    return f"only a nested member of {', '.join(group['displayName'] for group in carrying)}; group licenses cover direct members"


def _held(graph: Graph, user: dict) -> list[dict]:
    names = {row["skuId"]: row["name"] for row in catalog(graph)}
    return [
        {**_person(user), "license": names.get(item["skuId"], item["skuId"]), **assignment(graph, user, item["skuId"]), "disabledPlans": len(item.get("disabledPlans") or [])}
        for item in user.get("assignedLicenses") or []
    ] or [{**_person(user), "license": "(none)"}]


def _check(graph: Graph, user: dict, holder: dict | None, sku: dict, explain: bool) -> dict:
    person = {**_person(user), "license": sku["name"]}
    if holder:
        return {**person, "licensed": "yes", **assignment(graph, holder, sku["skuId"]), "why": ""}
    failed = {"source": "", "groups": [], "state": "", "error": ""}
    why = "not checked"
    if explain:
        latest = read_licenses(graph, user["id"])
        if sku["skuId"] in [item["skuId"] for item in latest.get("assignedLicenses") or []]:
            return _check(graph, user, latest, sku, explain)
        found = assignment(graph, latest, sku["skuId"])
        failed = found if found["state"] else failed
        reason = "the assignment is not finished" if found["state"] == "Active" else "the assignment failed"
        why = reason if found["state"] else licensed_groups(graph, user["id"], sku["skuId"])
    return {**person, "licensed": "no", **failed, "why": why}


def read_licenses(graph: Graph, user_id: str) -> dict:
    return graph.get(url(f"v1.0/users/{user_id}", select=LICENSE_FIELDS))


def check_user_license(
    ctx: Context, user: UserName, sku: Sku | None = None, options: Options = NO_OPTIONS, environment: Environment = None
) -> Result:
    """Say whether a person holds a license, and how or why not. Without sku, list every license they hold."""
    graph = session(ctx).graph(environment)
    person = read_licenses(graph, find_users(graph, user, most=1)[0]["id"])
    if not sku:
        rows = _held(graph, person)
        return session(ctx).result(graph, "check_user_license", f"{person['displayName']} holds {sum('source' in row for row in rows)} licenses.", rows, options)
    found = find_sku(graph, sku)
    held = found["skuId"] in [item["skuId"] for item in person.get("assignedLicenses") or []]
    row = _check(graph, person, person if held else None, found, explain=True)
    summary = f"{person['displayName']} {'holds' if held else 'does not hold'} {found['name']}."
    return session(ctx).result(graph, "check_user_license", summary, [row], options)


def check_users_licenses(
    ctx: Context,
    users: Annotated[list[UserName], Field(max_length=PEOPLE_MAX, description="People to check, all in one call")] = [],
    group: GroupName | None = None,
    include_nested: Nested = False,
    sku: Sku | None = None,
    options: Options = NO_OPTIONS,
    environment: Environment = None,
) -> Result:
    """Check the licenses of many people, given as a list or as a group.

    With sku, one row per person says yes or no and why. Without it, one row per person and license.
    """
    if bool(users) == bool(group):
        raise ToolError("Pass either users or group.")
    graph = session(ctx).graph(environment)
    people, notes = _people(graph, users, group, include_nested)
    if sku:
        found = find_sku(graph, sku)
        holding = {user["id"]: user for user in holders(graph, found["skuId"])}
        explain = sum(person["id"] not in holding for person in people) <= 10
        rows = [_check(graph, person, holding.get(person["id"]), found, explain) for person in people]
        facts = {"license": found["name"], "licensed": count_by(rows, "licensed")}
        return session(ctx).result(graph, "check_users_licenses", f"{len(rows)} people checked for {found['name']}.", rows, options, facts, notes)
    if len(people) > PEOPLE_MAX:
        raise ToolError(f"The group has {len(people)} people. Without sku, at most {PEOPLE_MAX} can be checked.")
    details = read_each(lambda person: read_licenses(graph, person["id"]), people)
    rows = [row for person in details for row in _held(graph, person)]
    return session(ctx).result(graph, "check_users_licenses", f"{sum('source' in row for row in rows)} licenses held by {len(people)} people.", rows, options, {"licenses": count_by(rows, "license")}, notes)


def _people(graph: Graph, users: list[str], group: str | None, nested: bool) -> tuple[list[dict], list[str]]:
    if group:
        return group_users(graph, one_group(graph, group)["id"], nested), nested_note(nested)

    def find(name: str) -> dict | str:
        try:
            return find_users(graph, name, most=1)[0]
        except NoMatch as error:
            return str(error)

    found = [find(users[0]), *read_each(find, users[1:])]
    people = {person["id"]: person for person in found if isinstance(person, dict)}
    return list(people.values()), [answer for answer in found if isinstance(answer, str)]
