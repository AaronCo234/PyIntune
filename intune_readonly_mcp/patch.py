import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context
from pydantic import Field

from .devices import MANAGEMENT, ZERO_ID, DeviceName, all_devices, is_active, locate, parse_version, storage_gigabytes
from .graph import Graph, GraphError, text, url
from .session import NO_OPTIONS, Environment, Options, Result, session
from .tables import count_by, parse_time

UPDATES = "beta/admin/windows/updates/catalog/entries"
RING = "#microsoft.graph.windowsUpdateForBusinessConfiguration"
CACHE_MINUTES = 30

NOT_JUDGED = "The patch status of {} is unknown: the update catalog has no recent required update for that system version. It may no longer be supported, or the period is too short."


@dataclass
class Release:
    name: str
    date: datetime
    cadence: str
    classification: str
    versions: dict[tuple[int, ...], tuple[int, ...]]
    windows_names: dict[tuple[int, ...], str]
    hotpatches: dict[tuple[int, ...], tuple[int, ...]]


@dataclass
class PatchData:
    releases: list[Release]
    features: list[dict]
    rings: dict[str, list[dict]]
    policies: list[dict]
    policy_members: dict[str, set[str] | None]
    excluded_members: dict[str, set[str]]
    approvals: set[tuple[str, str]]
    notes: list[str]


def load_patch_data(graph: Graph) -> PatchData:
    releases = read_releases(graph)
    policies = graph.list(f"{MANAGEMENT}/windowsQualityUpdatePolicies")
    included, excluded, notes = {}, {}, []
    for policy in policies:
        included[policy["id"]], excluded[policy["id"]] = _assigned_members(graph, policy, notes)
    feature = "isof('microsoft.graph.windowsUpdates.featureUpdateCatalogEntry')"
    return PatchData(
        releases, graph.list(url(UPDATES, filter=feature)), _ring_members(graph), policies, included, excluded,
        _approvals(graph, policies), notes,
    )


def read_releases(graph: Graph) -> list[Release]:
    kind = "microsoft.graph.windowsUpdates.qualityUpdateCatalogEntry"
    releases = []
    for entry in graph.list(url(UPDATES, filter=f"isof('{kind}')", orderby="releaseDateTime desc", expand=f"{kind}/productRevisions")):
        versions, names, hotpatches = {}, {}, {}
        for revision in entry.get("productRevisions") or []:
            build = revision["osBuild"]
            version = (build["majorVersion"], build["minorVersion"], build["buildNumber"], build["updateBuildRevision"])
            if revision.get("isHotpatchUpdate"):
                hotpatches[version[:3]] = version
            versions[version[:3]] = max(version, versions.get(version[:3], version))
            names[version[:3]] = revision.get("version") or ""
        releases.append(Release(
            entry.get("shortName") or entry["displayName"], parse_time(entry["releaseDateTime"]), entry.get("qualityUpdateCadence") or "",
            entry.get("qualityUpdateClassification") or "", versions, names, hotpatches,
        ))
    return releases


def _ring_members(graph: Graph) -> dict[str, list[dict]]:
    members = {}
    for ring in graph.list(f"{MANAGEMENT}/deviceConfigurations"):
        if ring.get("@odata.type") == RING:
            for row in graph.export("DeviceStatusesByConfigurationProfile", f"(PolicyId eq '{ring['id']}')"):
                rings = members.setdefault(row["IntuneDeviceId"].casefold(), [])
                if ring not in rings:
                    rings.append(ring)
    return members


def _assigned_members(graph: Graph, policy: dict, notes: list[str]) -> tuple[set[str] | None, set[str]]:
    included, excluded, everyone = set(), set(), False
    for item in graph.list(f"{MANAGEMENT}/windowsQualityUpdatePolicies/{policy['id']}/assignments"):
        kind = item["target"]["@odata.type"].rsplit(".", 1)[-1]
        if item["target"].get("deviceAndAppManagementAssignmentFilterId") not in (None, "", ZERO_ID):
            notes.append(f"The policy {policy['displayName']} is assigned with a filter, which is not taken into account.")
        if kind in ("allDevicesAssignmentTarget", "allLicensedUsersAssignmentTarget"):
            everyone = True
        elif item["target"].get("groupId"):
            (excluded if kind == "exclusionGroupAssignmentTarget" else included).update(_group_members(graph, item["target"]["groupId"], policy, notes))
    return None if everyone else included, excluded


def _group_members(graph: Graph, group_id: str, policy: dict, notes: list[str]) -> set[str]:
    members = f"v1.0/groups/{group_id}/transitiveMembers"
    try:
        devices = graph.list(url(f"{members}/microsoft.graph.device", select="id,deviceId", top=999, count=True))
        users = graph.list(url(f"{members}/microsoft.graph.user", select="id", top=999, count=True))
    except GraphError as error:
        if error.status != 404:
            raise
        notes.append(f"The policy {policy['displayName']} is assigned to a group that no longer exists.")
        return set()
    return {device["deviceId"].casefold() for device in devices} | {user["id"].casefold() for user in users}


def _approvals(graph: Graph, policies: list[dict]) -> set[tuple[str, str]]:
    if not any(rule.get("approvalMethodType") == "manual" for policy in policies for rule in policy.get("approvalSettings") or []):
        return set()
    items = f"{MANAGEMENT}/windowsUpdateCatalogItems"
    kind = "microsoft.graph.windowsQualityUpdateCatalogItem"
    approved = set()
    for item in graph.list(f"{items}/{kind}"):
        released = parse_time(item.get("releaseDateTime"))
        if released and released > datetime.now(UTC) - timedelta(days=750):
            details = graph.get(f"{items}('{item['id']}')/{kind}/retrieveWindowsQualityUpdateCatalogItemDetails(ids=[])")
            approved |= {(row["policyId"], f"{released:%Y-%m-%d}") for row in _rows_with(details, "approvalStatus") if row["approvalStatus"] == "approved"}
    return approved


def _rows_with(value: Any, name: str) -> list[dict]:
    if isinstance(value, list):
        return [row for item in value for row in _rows_with(item, name)]
    if isinstance(value, dict):
        return [value] if name in value else [row for item in value.values() for row in _rows_with(item, name)]
    return []


def judge(device: dict, release: Release, data: PatchData, now: datetime) -> dict | None:
    version = parse_version(device.get("osVersion"))
    needed = release.versions.get(version[:3]) if version else None
    if not needed:
        return None
    rings = data.rings.get(device["id"].casefold(), [])
    offers = [
        ("paused", None) if ring.get("qualityUpdatesPaused") else ("offered", ring.get("qualityUpdatesDeferralPeriodInDays") or 0)
        for ring in rings if release.classification == "security"
    ]
    policies = _device_policies(device, data)
    offers += [offer for policy in policies for offer in _policy_offers(policy, release, data)]
    days = [day for state, day in offers if state == "offered"]
    due = release.date + timedelta(days=max(days)) if days else None
    if version >= min(needed, release.hotpatches.get(version[:3], needed)):
        status = "applied"
    elif due:
        status = "behind" if due <= now else "in deferral"
    else:
        status = offers[0][0] if offers else "not assigned" if release.classification == "security" else "optional"
    return {
        "release": release.name, "released": f"{release.date:%Y-%m-%d}", "kind": f"{release.cadence} {release.classification}".strip(),
        "version": ".".join(map(str, needed)), "status": status, "dueDate": f"{due:%Y-%m-%d}" if due else "",
        "assignedBy": [ring["displayName"] for ring in rings] + [policy["displayName"] for policy in policies],
    }


def _device_policies(device: dict, data: PatchData) -> list[dict]:
    members = {(device.get(name) or "").casefold() for name in ("azureADDeviceId", "userId")} - {"", ZERO_ID}
    return [
        policy for policy in data.policies
        if not members & data.excluded_members[policy["id"]]
        and (data.policy_members[policy["id"]] is None or members & data.policy_members[policy["id"]])
    ]


def _policy_offers(policy: dict, release: Release, data: PatchData) -> list[tuple[str, int | None]]:
    offers = []
    for rule in policy.get("approvalSettings") or []:
        cadence, category = rule.get("windowsQualityUpdateCadence"), rule.get("windowsQualityUpdateCategory")
        if cadence not in ("all", release.cadence) or category not in ("all", release.classification):
            continue
        approved = rule.get("approvalMethodType") != "manual" or (policy["id"], f"{release.date:%Y-%m-%d}") in data.approvals
        offers.append(("offered", rule.get("deferredDeploymentInDay") or 0) if approved else ("awaiting approval", None))
    return offers


def get_patch_status(
    ctx: Context,
    device: Annotated[DeviceName | None, Field(description="One device; leave out for all active Windows devices")] = None,
    months: Annotated[int, Field(ge=1, le=24, description="Months of quality updates to judge")] = 6,
    show_devices: Annotated[Literal["none", "behind", "all"], Field(description="Without a device: which devices to list")] = "none",
    feature_report_state: Annotated[bool, Field(description="Also read Intune's feature update state")] = False,
    refresh: Annotated[bool, Field(description="Read policies, rings and catalog again instead of using the 30-minute copy")] = False,
    options: Options = NO_OPTIONS,
    environment: Environment = None,
) -> Result:
    """Judge Windows updates per release: applied, behind, in deferral, paused, awaiting approval, not assigned, or optional.

    Takes update rings, quality update policies and manual approvals into account. The first call can take minutes
    in a real tenant, because it runs one export per update ring.
    """
    graph, record = locate(ctx, device, environment) if device else (session(ctx).graph(environment), None)
    if refresh:
        graph.forget("patch data")
    data = graph.cached("patch data", CACHE_MINUTES, lambda: load_patch_data(graph))
    now = datetime.now(UTC)
    recent = [release for release in data.releases if release.date >= now - timedelta(days=months * 30.5)]
    states = _feature_states(graph) if feature_report_state else None
    if record:
        return _one_device(ctx, graph, record, recent, data, now, states, options)
    return _fleet(ctx, graph, recent, data, now, states, show_devices, options)


def _feature_states(graph: Graph) -> dict[str, str]:
    states = {}
    for profile in graph.list(f"{MANAGEMENT}/windowsFeatureUpdateProfiles"):
        for row in graph.export("FeatureUpdateDeviceState", f"(PolicyId eq '{profile['id']}')"):
            states.setdefault(row["DeviceId"].casefold(), []).append(f"{profile['displayName']}: {row.get('CurrentDeviceUpdateStatus_loc') or row.get('CurrentDeviceUpdateStatus')}")
    return {device: "; ".join(found) for device, found in states.items()}


def _build(device: dict) -> tuple[int, ...]:
    return (parse_version(device.get("osVersion")) or ())[:3]


def _newer_features(device: dict, data: PatchData) -> list[str]:
    build = _build(device)
    installed = next((release.windows_names[build] for release in data.releases if build in release.windows_names), "")
    if not installed:
        return []
    names = {f"{item.get('displayName') or ''} {item.get('version') or ''}" for item in data.features}
    return sorted({found[0] for name in names if "Windows 10" not in name and (found := re.search(r"\d\dH\d", name)) and found[0] > installed})


def is_serviced(device: dict, releases: list[Release]) -> bool:
    monthly = [release for release in releases if (release.cadence, release.classification) == ("monthly", "security")]
    newest = max((release.date for release in monthly), default=None)
    build = _build(device)
    return any(build in release.versions for release in monthly if release.date > newest - timedelta(days=35))


def overall_status(judged: list[dict], serviced: bool = True) -> str:
    found = {row["status"] for row in judged}
    return next((status for status in ("behind", "not assigned", "awaiting approval", "paused", "in deferral") if status in found), "patched" if "applied" in found and serviced else "unknown")


def _one_device(ctx, graph: Graph, device: dict, releases: list[Release], data: PatchData, now: datetime, states: dict | None, options: Options) -> Result:
    rows = [row for release in releases if (row := judge(device, release, data, now))]
    total, free = storage_gigabytes(graph, device["id"])
    history = graph.list(url(f"{MANAGEMENT}/userExperienceAnalyticsDeviceStartupHistory", filter=f"deviceId eq {text(device['id'])}"))
    synced = parse_time(device.get("lastSyncDateTime"))
    facts = {
        "device": device["deviceName"], "version": device.get("osVersion"), "statuses": count_by(rows, "status"),
        "rings": [ring["displayName"] for ring in data.rings.get(device["id"].casefold(), [])],
        "newerFeatureUpdates": _newer_features(device, data), "daysSinceCheckIn": (now - synced).days if synced else None,
        "freeGB": free, "totalGB": total,
        "startupHistory": [
            {"time": item.get("startTime"), "version": item.get("operatingSystemVersion"), "featureUpdate": item.get("isFeatureUpdate")}
            for item in sorted(history, key=lambda item: item.get("startTime") or "", reverse=True)[:10]
        ],
    }
    if states is not None:
        facts["featureUpdateState"] = states.get(device["id"].casefold(), "none reported")
    status = overall_status(rows, is_serviced(device, data.releases))
    facts["patchStatus"] = status
    notes = data.notes + [NOT_JUDGED.format("this device")] * (status == "unknown")
    summary = f"{device['deviceName']}: {status}" + (f" on {facts['statuses']['behind']} releases." if status == "behind" else ".")
    return session(ctx).result(graph, "get_patch_status", summary, rows, options, facts, notes)


def _fleet(ctx, graph: Graph, releases: list[Release], data: PatchData, now: datetime, states: dict | None, show: str, options: Options) -> Result:
    rows, per_release = [], {}
    for device in all_devices(graph):
        if device.get("operatingSystem") != "Windows" or not is_active(device):
            continue
        judged = [row for release in releases if (row := judge(device, release, data, now))]
        for row in judged:
            per_release.setdefault(row["release"], Counter())[row["status"]] += 1
        behind = [row["release"] for row in judged if row["status"] == "behind"]
        row = {
            "deviceName": device["deviceName"], "patchStatus": overall_status(judged, is_serviced(device, data.releases)), "releasesBehind": len(behind),
            "missing": behind, "osVersion": device.get("osVersion"), "ring": [ring["displayName"] for ring in data.rings.get(device["id"].casefold(), [])],
            "user": device.get("userPrincipalName"), "lastSyncDateTime": device.get("lastSyncDateTime"), "id": device["id"],
        }
        rows.append(row | ({"featureUpdateState": states.get(device["id"].casefold(), "none reported")} if states is not None else {}))
    unknown = sum(row["patchStatus"] == "unknown" for row in rows)
    late = [row for row in rows if row["patchStatus"] == "behind"]
    facts = {
        "activeWindowsDevices": len(rows), "patchStatus": count_by(rows, "patchStatus"), "behindByRing": count_by(late, "ring"),
        "behindByVersion": count_by(late, "osVersion"), "releasesMissing": count_by(late, "releasesBehind"), "perRelease": per_release,
    }
    notes = data.notes + [NOT_JUDGED.format(f"{unknown} devices")] * bool(unknown)
    shown = {"none": [], "behind": sorted(late, key=lambda row: -row["releasesBehind"]), "all": rows}[show]
    summary = f"{len(late)} of {len(rows)} active Windows devices are behind."
    return session(ctx).result(graph, "get_patch_status", summary, shown, options, facts, notes)
