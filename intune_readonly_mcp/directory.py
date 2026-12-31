import re
from datetime import UTC, datetime
from typing import Annotated, Literal

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field, StringConstraints

from .devices import GUID, Activity, IncludeWiredIp, all_devices, by_activity, device_facts, device_table, same, within
from .graph import Graph, GraphError, NoMatch, text, url
from .session import NO_OPTIONS, Environment, Options, Result, session
from .tables import count_by, parse_time

Name = StringConstraints(strip_whitespace=True, min_length=2, max_length=256)
UserName = Annotated[
    str, Name, Field(description="'First Last', 'Last, First', first.last, a surname, a UPN or email address, or an object ID")
]
GroupName = Annotated[str, Name, Field(description="Exact group name or object ID")]
Nested = Annotated[bool, Field(description="Include nested groups")]
Domain = Annotated[
    str,
    StringConstraints(strip_whitespace=True, to_lower=True, pattern=r"^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9-]+)+$", max_length=253),
    Field(description="A domain name such as example.com, the tenant's own or any other"),
]
CORE = "id,displayName,givenName,surname,userPrincipalName,mail,accountEnabled,userType,jobTitle,department"
FULL = (
    "id,displayName,givenName,surname,userPrincipalName,mail,mailNickname,otherMails,proxyAddresses,accountEnabled,userType,"
    "creationType,createdDateTime,externalUserState,externalUserStateChangeDateTime,jobTitle,department,companyName,employeeId,"
    "employeeType,officeLocation,streetAddress,city,state,postalCode,country,usageLocation,businessPhones,mobilePhone,"
    "preferredLanguage,signInSessionsValidFromDateTime,onPremisesDistinguishedName,onPremisesDomainName,"
    "onPremisesExtensionAttributes,onPremisesImmutableId,onPremisesLastSyncDateTime,onPremisesSamAccountName,"
    "onPremisesSecurityIdentifier,onPremisesSyncEnabled,onPremisesUserPrincipalName"
)
GROUP_FIELDS = "id,displayName,groupTypes,securityEnabled,mailEnabled,mail,proxyAddresses,membershipRule,membershipRuleProcessingState,createdDateTime"
USERS_MAX = 5


def match_users(graph: Graph, name: str, select: str = CORE) -> list[dict]:
    if GUID.fullmatch(name):
        found = graph.find(url(f"v1.0/users/{name}", select=select))
        return [found] if found else []
    for filters in _address_filters(name) if "@" in name else _name_filters(name):
        found = {}
        for filter in filters:
            found |= {user["id"]: user for user in graph.list(url("v1.0/users", filter=filter, select=select, top=999, count=True))}
        if found:
            return list(found.values())
    if "@" in name:
        return []
    first, last = _split_name(name)
    word = re.sub(r'["\\]', "", last)
    found = graph.list(url("v1.0/users", search=f'"displayName:{word}"', select=select, top=999, count=True))
    return [user for user in found if within(first, user.get("displayName"))]


def _split_name(name: str) -> tuple[str, str]:
    if "," in name:
        last, first = (part.strip() for part in name.split(",", 1))
        if not first or not last:
            raise NoMatch(f"'{name}' is not a full name. Use 'Last, First' or 'First Last'.")
        return first, last
    parts = [part for part in re.split(r"[ .]+", name) if part]
    if not parts:
        raise NoMatch(f"'{name}' is not a name.")
    return (parts[0], parts[-1]) if len(parts) > 1 else ("", parts[0])


def _address_filters(address: str) -> list[list[str]]:
    return [
        [f"userPrincipalName eq {text(address)}"], [f"mail eq {text(address)}"],
        [f"proxyAddresses/any(p:p eq {text('smtp:' + address)})"], [f"proxyAddresses/any(p:p eq {text('SMTP:' + address)})"],
    ]


def _name_filters(name: str) -> list[list[str]]:
    def person(first: str, last: str) -> str:
        return f"startswith(givenName,{text(first)}) and startswith(surname,{text(last)})"

    first, last = _split_name(name)
    if "," in name:
        return [[person(first, last)]]
    if first:
        filters = [person(first, last), person(last, first), f"startswith(displayName,{text(name)})"]
        address = [f"startswith(userPrincipalName,{text(name + '@')})"]
        return [filters] if " " in name else [address, [*filters, f"startswith(userPrincipalName,{text(name)})"]]
    return [[f"startswith({field},{text(name)})" for field in ("surname", "userPrincipalName", "displayName")]]


def find_users(graph: Graph, name: str, most: int = USERS_MAX) -> list[dict]:
    users = match_users(graph, name)
    if not users:
        raise NoMatch(f"No user matches '{name}'.")
    if len(users) > most:
        names = "; ".join(f"{user['displayName']} ({user['userPrincipalName']})" for user in users[:10])
        raise NoMatch(f"{len(users)} users match '{name}'. Name one of them by address: {names}.")
    return users


def one_group(graph: Graph, name: str) -> dict:
    if GUID.fullmatch(name):
        group = graph.find(url(f"v1.0/groups/{name}", select=GROUP_FIELDS))
        found = [group] if group else []
    else:
        found = graph.list(url("v1.0/groups", filter=f"displayName eq {text(name)}", select=GROUP_FIELDS))
    if not found:
        raise ToolError(f"No group is named '{name}'.")
    if len(found) > 1:
        raise ToolError(f"{len(found)} groups are named '{name}'. Use one of these IDs: {', '.join(group['id'] for group in found[:10])}.")
    return found[0]


def group_name(graph: Graph, group_id: str) -> str:
    name = graph.names(url("v1.0/groups", select="id,displayName", top=999)).get(group_id)
    if name:
        return name
    path = url(f"v1.0/groups/{group_id}", select="id,displayName")
    found = graph.cached(path, 30, lambda: graph.find(path))
    return found["displayName"] if found else f"(deleted group {group_id})"


def group_kind(group: dict) -> str:
    if "Unified" in (group.get("groupTypes") or []):
        kind = "Microsoft 365"
    elif group.get("mailEnabled"):
        kind = "mail-enabled security" if group.get("securityEnabled") else "distribution"
    else:
        kind = "security"
    return f"{kind}, dynamic" if group.get("membershipRule") else kind


def group_users(graph: Graph, group_id: str, nested: bool) -> list[dict]:
    members = "transitiveMembers" if nested else "members"
    return graph.list(url(f"v1.0/groups/{group_id}/{members}/microsoft.graph.user", select=CORE, top=999, count=True))


def find_user(ctx: Context, user: UserName, options: Options = NO_OPTIONS, environment: Environment = None) -> Result:
    """Find people and show their main Entra ID attributes, on-premises ones included."""
    graph = session(ctx).graph(environment)
    try:
        users = match_users(graph, user, FULL)
        notes = []
    except GraphError as error:
        if error.status not in (400, 501):
            raise
        users, notes = match_users(graph, user), ["This tenant refused the full attribute list, so only the main ones are shown."]
    return session(ctx).result(graph, "find_user", f"{len(users)} users match '{user}'.", users, options, notes=notes)


def get_user_devices(
    ctx: Context,
    user: UserName,
    scope: Annotated[Literal["default", "all"], Field(description="default leaves out devices known only to Defender")] = "default",
    activity: Activity = "any",
    include_wired_ip: IncludeWiredIp = True,
    options: Options = NO_OPTIONS,
    environment: Environment = None,
) -> Result:
    """List all devices of a person. A name that matches up to 5 people lists the devices of each."""
    graph = session(ctx).graph(environment)
    people = {person["id"]: person["displayName"] for person in find_users(graph, user)}
    devices = [dict(device) for device in by_activity(all_devices(graph, scope), activity) if device.get("userId") in people]
    return device_table(ctx, graph, "get_user_devices", devices, include_wired_ip, options, {"people": list(people.values()), **device_facts(devices)})


def list_user_groups(
    ctx: Context, user: UserName, include_nested: Nested = False, options: Options = NO_OPTIONS, environment: Environment = None
) -> Result:
    """List the groups a person is in."""
    graph = session(ctx).graph(environment)
    person = find_users(graph, user, most=1)[0]
    relation = "transitiveMemberOf" if include_nested else "memberOf"
    groups = graph.list(url(f"v1.0/users/{person['id']}/{relation}/microsoft.graph.group", select=GROUP_FIELDS, top=999, count=True))
    rows = [_group_row(group) for group in groups]
    return session(ctx).result(graph, "list_user_groups", f"{person['displayName']} is in {len(rows)} groups.", rows, options, {"user": person["userPrincipalName"], "kinds": count_by(rows, "kind")}, nested_note(include_nested))


def nested_note(include_nested: bool) -> list[str]:
    return [] if include_nested else ["Only direct membership is counted; include_nested adds nested groups."]


def _group_row(group: dict) -> dict:
    return {
        "displayName": group.get("displayName"), "kind": group_kind(group), "mail": group.get("mail"),
        "membershipRule": group.get("membershipRule"), "createdDateTime": group.get("createdDateTime"), "id": group["id"],
    }


def list_group_members(
    ctx: Context, group: GroupName, include_nested: Nested = False, options: Options = NO_OPTIONS, environment: Environment = None
) -> Result:
    """List the people in a group."""
    graph = session(ctx).graph(environment)
    found = one_group(graph, group)
    rows = group_users(graph, found["id"], include_nested)
    notes = ["Only people are listed, not devices" + (" in the group." if include_nested else " or nested groups in the group.")]
    facts = {"group": found["displayName"], "kind": group_kind(found), "accountEnabled": count_by(rows, "accountEnabled")}
    return session(ctx).result(graph, "list_group_members", f"{len(rows)} people in {found['displayName']}.", rows, options, facts, notes)


def list_groups_by_kind(
    ctx: Context,
    kind: Annotated[Literal["unified", "dynamic", "mail_enabled"], Field(description="unified means Microsoft 365 groups")] = "unified",
    name_contains: Annotated[str | None, Field(description="Part of the group name")] = None,
    domain: Domain | None = None,
    options: Options = NO_OPTIONS,
    environment: Environment = None,
) -> Result:
    """List Microsoft 365, dynamic or mail-enabled groups. A domain matches the address or the dynamic rule."""
    graph = session(ctx).graph(environment)
    filter = {
        "unified": "groupTypes/any(c:c eq 'Unified')",
        "dynamic": "membershipRuleProcessingState eq 'On'",
        "mail_enabled": "mailEnabled eq true and not(groupTypes/any(c:c eq 'Unified'))",
    }[kind]
    groups = graph.list(url("v1.0/groups", filter=filter, select=GROUP_FIELDS, top=999, count=True))
    rows = [
        _group_row(group) for group in groups
        if within(name_contains, group["displayName"]) and (not domain or _group_names_domain(group, domain))
    ]
    notes = ["Dynamic groups whose processing is paused are not listed."] if kind == "dynamic" else []
    return session(ctx).result(graph, "list_groups_by_kind", f"{len(rows)} {kind} groups.", rows, options, notes=notes)


def _group_names_domain(group: dict, domain: str) -> bool:
    addresses = [group.get("mail") or "", *(group.get("proxyAddresses") or [])]
    return any(address.casefold().endswith("@" + domain) for address in addresses) or _mentions(group.get("membershipRule"), domain)


def _mentions(value: str | None, domain: str) -> bool:
    return re.search(rf"(?<![\w-]){re.escape(domain)}(?![\w-]|\.\w)", value or "", re.IGNORECASE) is not None


def list_guests(
    ctx: Context,
    domain: Domain | None = None,
    pending_only: Annotated[bool, Field(description="Only invitations that were not accepted yet")] = False,
    older_than_days: Annotated[int | None, Field(ge=0, description="Only guests created more than this many days ago")] = None,
    options: Options = NO_OPTIONS,
    environment: Environment = None,
) -> Result:
    """List guest users with invitation state and age."""
    graph = session(ctx).graph(environment)
    select = f"{CORE},createdDateTime,externalUserState,companyName"
    rows, undated = [], 0
    for guest in graph.list(url("v1.0/users", filter="userType eq 'Guest'", select=select, top=999, count=True)):
        created = parse_time(guest.get("createdDateTime"))
        age = (datetime.now(UTC) - created).days if created else None
        address = (guest.get("mail") or "").casefold()
        from_domain = not domain or address.endswith("@" + domain) or f"_{domain}#ext#" in guest["userPrincipalName"].casefold()
        pending = guest.get("externalUserState") == "PendingAcceptance"
        if from_domain and (pending or not pending_only):
            undated += older_than_days is not None and age is None
            if older_than_days is None or (age is not None and age > older_than_days):
                rows.append({**guest, "ageInDays": age})
    notes = [f"{undated} guests have no creation date, so they are not listed."] if undated else []
    facts = {"invitationStates": count_by(rows, "externalUserState")}
    return session(ctx).result(graph, "list_guests", f"{len(rows)} guests.", rows, options, facts, notes)


def list_domains(ctx: Context, options: Options = NO_OPTIONS, environment: Environment = None) -> Result:
    """List the tenant's verified domains."""
    graph = session(ctx).graph(environment)
    organizations = graph.list(url("v1.0/organization", select="verifiedDomains"))
    rows = [domain for organization in organizations for domain in organization["verifiedDomains"]]
    return session(ctx).result(graph, "list_domains", f"{len(rows)} verified domains.", rows, options)


def search_domain(
    ctx: Context,
    domain: Domain,
    what: Annotated[Literal["summary", "users", "groups", "apps"], Field(description="summary counts each kind")] = "summary",
    match: Annotated[Literal["any", "upn", "mail", "proxy"], Field(description="Which user address to search")] = "any",
    options: Options = NO_OPTIONS,
    environment: Environment = None,
) -> Result:
    """Find the users, groups and app registrations tied to any domain."""
    graph = session(ctx).graph(environment)
    searches = {
        "users": lambda: _domain_users(graph, domain, match), "groups": lambda: _domain_groups(graph, domain),
        "apps": lambda: _domain_apps(graph, domain),
    }
    notes = ["Alternate addresses, guest names, on-premises user names and sign-in identities are not searched."]
    if what in ("summary", "groups"):
        notes.append("Rules of dynamic groups whose processing is paused are not searched.")
    if what != "summary":
        rows = searches[what]()
        return session(ctx).result(graph, "search_domain", f"{len(rows)} {what} use {domain}.", rows, options, notes=notes)
    facts = {kind: len(search()) for kind, search in searches.items()}
    facts["domain"] = graph.find(f"v1.0/domains/{domain}") or "not a domain of this tenant"
    summary = f"{domain}: {facts['users']} users, {facts['groups']} groups, {facts['apps']} app registrations."
    return session(ctx).result(graph, "search_domain", summary, [], facts=facts, notes=notes)


def _domain_users(graph: Graph, domain: str, match: str) -> list[dict]:
    ending = text("@" + domain)
    filters = {
        "upn": f"endsWith(userPrincipalName,{ending})", "mail": f"endsWith(mail,{ending})",
        "proxy": f"proxyAddresses/any(p:endsWith(p,{ending}))",
    }
    users = {}
    for kind, filter in filters.items():
        if match in ("any", kind):
            for user in graph.list(url("v1.0/users", filter=filter, select=CORE, top=999, count=True)):
                users.setdefault(user["id"], {**user, "matchedBy": []})["matchedBy"].append(kind)
    return list(users.values())


def _domain_groups(graph: Graph, domain: str) -> list[dict]:
    dynamic = graph.list(url("v1.0/groups", filter="membershipRuleProcessingState eq 'On'", select=GROUP_FIELDS, top=999))
    groups = {group["id"]: group for group in dynamic if _mentions(group.get("membershipRule"), domain)}
    ending = text("@" + domain)
    for filter in (f"endsWith(mail,{ending})", f"proxyAddresses/any(p:endsWith(p,{ending}))"):
        groups |= {group["id"]: group for group in graph.list(url("v1.0/groups", filter=filter, select=GROUP_FIELDS, top=999, count=True))}
    return [_group_row(group) for group in groups.values()]


def _domain_apps(graph: Graph, domain: str) -> list[dict]:
    select = "id,appId,displayName,identifierUris,web,spa,publicClient,publisherDomain,signInAudience,createdDateTime"
    names = ("displayName", "appId", "publisherDomain", "signInAudience", "createdDateTime", "id")
    rows = []
    for app in graph.list(url("v1.0/applications", select=select, top=999)):
        redirects = [link for kind in ("web", "spa", "publicClient") for link in (app.get(kind) or {}).get("redirectUris") or []]
        found = [link for link in [*(app.get("identifierUris") or []), *redirects] if _mentions(link, domain)]
        if found or same(app.get("publisherDomain"), domain):
            rows.append({**{name: app.get(name) for name in names}, "matchingLinks": found})
    return rows
