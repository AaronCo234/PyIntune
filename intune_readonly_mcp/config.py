import json
import os
import re
import tempfile
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from uuid import UUID

ACTIVE_DAYS = 30
ROWS_DEFAULT = 20
ROWS_MAX = 50
CSV_ABOVE_ROWS = 100_000
HIDE_COUNTS_UNDER = 10
RESULT_PREFIX = "IntuneMCP_"
RESULT_RETENTION_DAYS = 30


@dataclass
class Tenant:
    name: str
    client_id: str
    tenant_id: str


@dataclass
class Settings:
    tenants: list[Tenant]
    output_folder: Path
    local_folders: list[Path]
    hide_counts_under: int


def load_settings(environment: dict[str, str]) -> Settings:
    output = environment.get("INTUNE_MCP_OUTPUT_FOLDER", "").strip()
    local = [Path(part.strip()) for part in environment.get("INTUNE_MCP_LOCAL_FOLDERS", "").split(os.pathsep) if part.strip()]
    return Settings(
        tenants=_load_tenants(environment),
        output_folder=Path(output) if output else Path(tempfile.gettempdir()) / "intune-readonly-mcp",
        local_folders=local or [Path(str(files(__package__).joinpath("sample_files")))],
        hide_counts_under=_load_number(environment, "INTUNE_MCP_HIDE_COUNTS_UNDER", HIDE_COUNTS_UNDER),
    )


def _load_number(environment: dict[str, str], name: str, default: int) -> int:
    value = environment.get(name, "").strip() or str(default)
    if not (value.isascii() and value.isdigit()):
        raise SystemExit(f"Set {name} to a whole number, or leave it out for {default}.")
    return int(value)


def _load_tenants(environment: dict[str, str]) -> list[Tenant]:
    several = environment.get("INTUNE_MCP_ENVIRONMENTS", "").strip()
    client_id = environment.get("INTUNE_MCP_CLIENT_ID", "").strip()
    tenant_id = environment.get("INTUNE_MCP_TENANT_ID", "").strip()
    try:
        if several:
            entries = json.loads(several)
            labels = {re.sub(r"[^a-z0-9-]+", "", name.casefold())[:60].strip("-") for name in entries}
            if "" in labels or len(labels) < max(len(entries), 1):
                raise ValueError
            return [_tenant(name, entry["client_id"], entry["tenant_id"]) for name, entry in entries.items()]
        if client_id or tenant_id:
            return [_tenant("Tenant", client_id, tenant_id)]
    except (AttributeError, KeyError, TypeError, ValueError):
        raise SystemExit(
            "Set INTUNE_MCP_CLIENT_ID and INTUNE_MCP_TENANT_ID to GUIDs, or INTUNE_MCP_ENVIRONMENTS to "
            '{"Name": {"client_id": "<GUID>", "tenant_id": "<GUID>"}}, or none of them for sample data. Environment names must differ in their letters or digits.'
        ) from None
    return []


def _tenant(name: str, client_id: str, tenant_id: str) -> Tenant:
    return Tenant(name, str(UUID(client_id)), str(UUID(tenant_id)))
