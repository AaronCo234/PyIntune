import time

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError

from .graph import Graph, url
from .session import ALL_ROWS, Environment, Result, session

CHECKS = {
    "signed-in user": "v1.0/me?$select=id",
    "managed devices": "v1.0/deviceManagement/managedDevices?$select=id&$count=true&$top=1",
    "Entra devices": "v1.0/devices/$count", "users": "v1.0/users?$select=id&$top=1", "groups": "v1.0/groups?$select=id&$top=1",
    "licenses": "v1.0/subscribedSkus", "apps": "v1.0/deviceAppManagement/mobileApps?$top=1",
    "audit events": "v1.0/deviceManagement/auditEvents?$top=1",
    "Conditional Access": "v1.0/identity/conditionalAccess/policies?$top=1", "sign-in logs": "v1.0/auditLogs/signIns?$top=1&$select=id",
    "organization": "v1.0/organization?$select=verifiedDomains", "domains": "v1.0/domains",
    "authentication contexts": "v1.0/identity/conditionalAccess/authenticationContextClassReferences",
    "directory roles": "v1.0/roleManagement/directory/roleDefinitions?$select=id", "app registrations": "v1.0/applications?$select=id&$top=1",
    "Autopilot": "v1.0/deviceManagement/windowsAutopilotDeviceIdentities?$top=1",
    "compliance policies": "beta/deviceManagement/deviceCompliancePolicies?$top=1",
    "settings catalog": "beta/deviceManagement/configurationPolicies?$top=1",
    "remediations": "beta/deviceManagement/deviceHealthScripts?$top=1", "scripts": "beta/deviceManagement/deviceManagementScripts?$top=1",
    "configuration profiles": "beta/deviceManagement/deviceConfigurations?$expand=assignments&$top=1",
    "quality update policies": "beta/deviceManagement/windowsQualityUpdatePolicies",
    "update catalog": url(
        "beta/admin/windows/updates/catalog/entries", filter="isof('microsoft.graph.windowsUpdates.featureUpdateCatalogEntry')"
    ),
}
PERMISSIONS = "beta/deviceManagement/getEffectivePermissions(scope='*')"


def sign_in(ctx: Context, environment: Environment = None) -> Result:
    """Sign in through the browser and show the account and its Intune permissions. Other tools sign in when needed."""
    graph = session(ctx).graph(environment)
    graph.sign_in()
    facts = {"account": graph.account, "intunePermissions": _permissions(graph)}
    note = "The sign-in is kept in memory only."
    return session(ctx).result(graph, "sign_in", f"Signed in as {graph.account}.", [], facts=facts, notes=[note])


def _permissions(graph: Graph) -> str:
    try:
        answer = graph.get(PERMISSIONS)
    except ToolError:
        return "could not be read"
    entries = answer["value"] if "value" in answer else [answer]
    actions = {
        action for entry in entries for resource in entry.get("resourceActions") or [] for action in resource.get("allowedResourceActions") or []
    }
    return "everything" if "*" in actions else f"{len(actions)} allowed actions"


def sign_out(ctx: Context, environment: Environment = None) -> Result:
    """Forget sign-ins and cached data; without an environment, for all of them. The next tool asks to sign in again."""
    graphs = session(ctx).graphs(environment)
    signed_out = [graph.environment for graph in graphs if graph.sign_out()]
    summary = f"Signed out of {', '.join(signed_out)}." if signed_out else "Nobody was signed in."
    note = "This clears the server's memory. It does not end the session at Microsoft."
    return session(ctx).result(graphs[0], "sign_out", summary, [], notes=[note])


def list_environments(ctx: Context) -> Result:
    """List the configured environments (tenants) and whether each is signed in."""
    graphs = session(ctx).graphs(None)
    rows = [
        {"environment": graph.environment, "source": graph.source, "signedIn": bool(graph.account), "account": graph.account} for graph in graphs
    ]
    return session(ctx).result(graphs[0], "list_environments", f"{len(rows)} environments.", rows)


def self_test(ctx: Context, environment: Environment = None) -> Result:
    """Check the main kinds of Microsoft Graph request this server uses, except the Conditional Access simulation.

    Usually takes under a minute, or longer when Intune is slow to make the test export.
    """
    graph = session(ctx).graph(environment)
    graph.sign_in()
    checks = {name: lambda path=path: graph.get(path) for name, path in {**CHECKS, "Intune permissions": PERMISSIONS}.items()}
    empty = "(IntuneDeviceId eq '00000000-0000-0000-0000-000000000000')"
    checks["device policy report"] = lambda: graph.report("getConfigurationPoliciesReportForDevice", ["PolicyName"], empty)
    checks["export reports"] = lambda: list(graph.export("ConfigurationPolicyAggregate"))
    rows = []
    for name, check in checks.items():
        started = time.monotonic()
        try:
            check()
            answer = "ok"
        except Exception as error:
            answer = str(error) if isinstance(error, ToolError) else f"unexpected answer ({type(error).__name__})"
        rows.append({"check": name, "result": answer, "milliseconds": round((time.monotonic() - started) * 1000)})
    failed = [row["check"] for row in rows if row["result"] != "ok"]
    summary = f"{len(failed)} of {len(rows)} checks failed: {', '.join(failed)}." if failed else f"All {len(rows)} checks passed."
    return session(ctx).result(graph, "self_test", summary, rows, ALL_ROWS)
