import logging
import re
import time
from threading import Lock

import msal
from mcp.server.mcpserver.exceptions import ToolError

SCOPES = [
    f"https://graph.microsoft.com/{name}"
    for name in (
        "Application.Read.All",
        "AuditLog.Read.All",
        "AuthenticationContext.Read.All",
        "Device.Read.All",
        "DeviceManagementApps.Read.All",
        "DeviceManagementConfiguration.Read.All",
        "DeviceManagementManagedDevices.Read.All",
        "DeviceManagementRBAC.Read.All",
        "DeviceManagementScripts.Read.All",
        "DeviceManagementServiceConfig.Read.All",
        "Domain.Read.All",
        "Group.Read.All",
        "Organization.Read.All",
        "Policy.Read.All",
        "RoleManagement.Read.Directory",
        "User.Read.All",
        "WindowsUpdates.Read.All",
    )
]
READ_SCOPE = re.compile(r"(?!BitlockerKey|DeviceLocalCredential)[\w-]+\.Read(Basic)?(\.\w+)*|openid|profile|email|offline_access", re.IGNORECASE)
SIGN_IN_SECONDS = 180
TIMEOUT_SECONDS = (10, 120)

logging.getLogger("msal").setLevel(logging.ERROR)


def _report_no_browser(link: str) -> None:
    raise ToolError("No browser could be opened for the sign-in.")


class EntraSignIn:
    def __init__(self, client_id: str, tenant_id: str):
        self._client_id = client_id
        self._authority = f"https://login.microsoftonline.com/{tenant_id}"
        self._app = None
        self._lock = Lock()
        self._last_account = ""
        self._last_failure = (0.0, "")
        self.on_other_account = lambda: None

    @property
    def account(self) -> str:
        app = self._app
        accounts = app.get_accounts() if app else []
        return accounts[0]["username"] if accounts else ""

    def token(self, force_refresh: bool = False) -> str:
        asked = time.monotonic()
        with self._lock:
            failed, reason = self._last_failure
            if failed > asked:
                raise ToolError(reason)
            if self._app is None:
                self._app = self._create_app()
            result = None
            accounts = self._app.get_accounts()
            if accounts:
                result = self._app.acquire_token_silent(SCOPES, account=accounts[0], force_refresh=force_refresh)
            if not result:
                for account in accounts:
                    self._app.remove_account(account)
                try:
                    result = self._sign_in()
                except ToolError as error:
                    self._last_failure = (time.monotonic(), str(error))
                    raise
            self._refuse_more_than_reading(result)
            previous, self._last_account = self._last_account, self.account
            if previous not in ("", self._last_account):
                self.on_other_account()
            return result["access_token"]

    def sign_out(self) -> bool:
        with self._lock:
            was_signed_in = bool(self.account)
            self._app = None
            return was_signed_in

    def _create_app(self) -> msal.PublicClientApplication:
        try:
            return msal.PublicClientApplication(self._client_id, authority=self._authority, timeout=TIMEOUT_SECONDS)
        except ValueError as error:
            raise ToolError(
                "The sign-in settings for this tenant could not be loaded. Check the tenant ID and your network or proxy."
            ) from error

    def _sign_in(self) -> dict:
        try:
            result = self._app.acquire_token_interactive(SCOPES, prompt="select_account", timeout=SIGN_IN_SECONDS, auth_uri_callback=_report_no_browser)
        except msal.BrowserInteractionTimeoutError:
            raise ToolError(f"Sign-in was not finished within {SIGN_IN_SECONDS} seconds. Try again.") from None
        if "access_token" not in result:
            raise ToolError(f"Entra ID sign-in failed: {result.get('error', 'unknown error')}.")
        return result

    def _refuse_more_than_reading(self, result: dict) -> None:
        scopes = [scope.removeprefix("https://graph.microsoft.com/") for scope in result.get("scope", "").split()]
        refused = [scope for scope in scopes if not READ_SCOPE.fullmatch(scope)]
        if refused:
            self._app = None
            raise ToolError(f"Sign-in was refused because the app registration may do more than read: {', '.join(refused)}. Remove those permissions.")
