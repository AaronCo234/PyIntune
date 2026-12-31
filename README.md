# Intune read-only MCP server

An MCP server that lets an AI assistant answer questions about Intune and Entra ID: devices, compliance, updates, policies, people, licenses and sign-ins. It is written in Python with the official MCP SDK, and it can only read.

It starts with made-up sample data for every tool, so you can try it without a tenant.

## Tools

| Area | Tools |
|---|---|
| Devices | `lookup_device`, `find_device`, `list_devices`, `count_devices`, `get_device_users`, `list_discovered_apps`, `list_managed_apps` |
| Device health | `compliance_status`, `get_compliance`, `get_config_status`, `get_remediation_states`, `get_defender_status` |
| Windows updates | `devices_behind_on_updates`, `get_patch_status` |
| People and groups | `find_user`, `get_user_devices`, `list_user_groups`, `list_group_members`, `list_groups_by_kind`, `list_guests`, `list_domains`, `search_domain` |
| Policies | `list_policies`, `get_policy_details`, `get_policy_assignments`, `list_policy_assignments`, `get_policy_settings_compliance`, `search_settings`, `get_audit_events` |
| Access | `get_conditional_access`, `check_ca_access`, `get_user_signins`, `get_device_signins` |
| Licenses | `list_skus`, `list_license_holders`, `check_user_license`, `check_users_licenses` |
| Reports and result files | `export_report`, `query_result_file` |
| Files on this PC | `list_local_files`, `read_local_file`, `read_latest_local_files`, `process_local_files` |
| Connection | `sign_in`, `sign_out`, `list_environments`, `self_test` |

Every table names its `source`: `sample` for made-up data, `graph` for a real tenant, `local file` for files on this PC. A reply shows at most 50 rows. Longer results are also written to an Excel or CSV file, and `query_result_file` can filter that file without asking Intune again. Every result gets its own file, so nothing is overwritten.

If a file for `process_local_files` has a title above its column names, set `header_row` to the row that holds the names.

**Two ways to check updates.** `devices_behind_on_updates` is quick: it compares Windows devices on the same build with the version you pass in `minimum_versions`, or else with the newest version seen on that build. Without `minimum_versions`, a build on which every device is equally out of date shows none behind. `get_patch_status` is thorough: it uses Microsoft's update catalog and takes update rings, deferrals, pauses and manual approvals into account.

Devices that only Defender for Endpoint knows about are left out unless you ask for them with `scope`.

## Install on Windows

Extract the download to a folder that only administrators can change. Your own user profile is fine if your account is the administrator, but not if you type in another account's password to become administrator. The script runs as administrator, so anyone who can change its files could take over the PC.

Close Claude Code and quit Claude Desktop from its tray icon. Then run this from an administrator PowerShell prompt, in the extracted folder:

```
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Install-IntuneMcp.ps1
```

This installs the server for everyone on the PC in Program Files, under `Intune Read-Only MCP`. It needs 64-bit Windows and internet access to python.org and pypi.org. Python and every package are checked against known checksums.

It uses an all-users 64-bit Python 3.12 to 3.14 if that Python is in Program Files too. If there is none, it downloads Python and keeps a private copy with the server. Other Python installations stay as they are.

The installer adds the server to Claude Code and Claude Desktop for every user who has them. It finds an app by these files or their folders, so start each app once before you install. If you add an app later, or a new user joins, run the installer again.

| App | Settings file |
|---|---|
| Claude Code, also in VS Code | `%USERPROFILE%\.claude.json`, and for the person installing also `.claude.json` in the folder `CLAUDE_CONFIG_DIR` names |
| Claude Desktop | `claude_desktop_config.json` in `%APPDATA%\Claude`, `%LOCALAPPDATA%\Packages\Claude_*\LocalCache\Roaming\Claude`, `%LOCALAPPDATA%\Claude-Data\claude_*`, `%APPDATA%\Claude-3p` or `%LOCALAPPDATA%\Claude-3p` |

Other servers and settings in these files stay as they are, and so do the tenant settings you add to this server's `env`. If your organization manages the MCP servers of Claude Code, it may have to allow this one. If `AppData` is redirected to another place, such as a network share, Claude Desktop is not found there; add the configuration the installer prints yourself.

For other MCP clients, the installer prints the configuration to add.

**Update or repair.** Close the MCP client and run the installer again. If an update fails, the previous version is put back. Logs are in the `Logs` folder of the installation.

**Uninstall.** Close Claude, run this from an administrator PowerShell prompt, and then delete the `Intune Read-Only MCP` folder:

```
cd "$env:ProgramFiles\Intune Read-Only MCP\app"
.\venv\Scripts\python.exe -I register_claude.py --remove
cd \
```

## Run it from this folder

Needs Python 3.12 or later.

```
python -m venv .venv
.venv\Scripts\python -m pip install -c constraints.txt -e .[test]
.venv\Scripts\python -m pytest
```

Add it to your MCP client, for example in Claude Desktop's `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "intune-readonly": {
      "command": "C:\\path\\to\\IntuneMCP\\.venv\\Scripts\\python.exe",
      "args": ["-I", "-m", "intune_readonly_mcp"]
    }
  }
}
```

Keep `-I`: it stops Python from loading modules out of whatever folder the client starts in. Install the server in a folder that only your account can change, such as one under your user profile.

## Settings

All settings are optional environment variables, set in the `env` part of the client configuration.

| Variable | Meaning |
|---|---|
| `INTUNE_MCP_CLIENT_ID`, `INTUNE_MCP_TENANT_ID` | The app and tenant to read. Without them, the server uses sample data. |
| `INTUNE_MCP_ENVIRONMENTS` | Several tenants instead of one: `{"Test": {"client_id": "...", "tenant_id": "..."}}` |
| `INTUNE_MCP_OUTPUT_FOLDER` | Where result files go. The default is `intune-readonly-mcp` in your temp folder. |
| `INTUNE_MCP_HIDE_COUNTS_UNDER` | Smaller counts are hidden in count tables, and in the breakdowns of replies without rows, when they are about real data. The default is 10; 0 shows every count. Overall totals, lists of rows and result files keep the exact numbers, so this keeps small groups out of summaries but does not keep them secret. |
| `INTUNE_MCP_LOCAL_FOLDERS` | Folders the file tools may read, separated by `;`. The default is the bundled sample files. |

## Use your own test tenant

1. In Entra ID, register an app. Under **Authentication**, add the platform **Mobile and desktop applications** with the redirect URI `http://localhost`. Do not create a client secret.
2. Under **API permissions**, add these delegated Microsoft Graph permissions, then grant admin consent:

   `Application.Read.All`, `AuditLog.Read.All`, `AuthenticationContext.Read.All`, `Device.Read.All`, `DeviceManagementApps.Read.All`, `DeviceManagementConfiguration.Read.All`, `DeviceManagementManagedDevices.Read.All`, `DeviceManagementRBAC.Read.All`, `DeviceManagementScripts.Read.All`, `DeviceManagementServiceConfig.Read.All`, `Domain.Read.All`, `Group.Read.All`, `Organization.Read.All`, `Policy.Read.All`, `RoleManagement.Read.Directory`, `User.Read.All`, `WindowsUpdates.Read.All`

3. Put both IDs in the client configuration and restart the client.

The first tool call opens a browser so you can sign in as yourself. Your account also needs roles that can read Intune and Entra ID. Run `self_test` to see which areas your account can read, and `sign_out` to switch accounts.

The server refuses the sign-in if the app has any permission that is not read-only, or one that reads recovery keys or passwords.

## Security

- **Read-only:** Graph gets only GET requests, plus POST requests to four fixed addresses that Microsoft uses for reading: two reports, report exports, and the Conditional Access What If check. An export creates a temporary export job in Intune and changes nothing else.
- **No stored secrets:** sign-in uses the browser with PKCE. Tokens stay in memory and are gone when the server stops.
- **Tokens stay with Graph:** redirects are not followed, paging links to any other host are refused, and exports are downloaded from Microsoft storage without the token.
- **Files on this PC:** the file tools read only inside the allowed folders, plus the server's own result files. They skip links that lead elsewhere and files whose names suggest credentials. That name check is a safety net, so do not allow folders that hold secrets.
- **Result files hold real data:** with a real tenant they contain names, addresses and device details, unencrypted. On Linux or macOS, set `INTUNE_MCP_OUTPUT_FOLDER` to a private folder, because the temp folder there can be shared. The server deletes its own result files after 30 days, the next time it writes one.
- **What the assistant sees:** everything in a reply goes to the AI service your client uses. Social Security and payment card numbers written in their usual format are hidden in replies, but not in result files. This is a safety net and can miss some. Passwords and keys in scripts, script output and policies are hidden in replies and files, as far as they can be recognized.
- **Logs:** the server logs only errors, because the texts of ordinary messages can hold names and device details.
- **Pinned packages:** `constraints.txt` and `pyproject.toml` hold the exact versions this was tested with, the build tool included. The installer uses `requirements.txt`, which holds the same versions with their checksums.
