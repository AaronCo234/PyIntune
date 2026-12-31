import logging
import threading
import time

import msal
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from intune_readonly_mcp import sign_in as module


class FakeApp:
    interactive_result = {"access_token": "signed-in", "scope": "openid profile User.Read RoleManagement.Read.Directory"}
    has_browser = True

    def __init__(self, client_id, authority, timeout):
        assert timeout
        self.accounts = []
        self.revoked = False
        self.interactive_scopes = []

    def get_accounts(self):
        return self.accounts

    def remove_account(self, account):
        self.accounts.remove(account)

    def acquire_token_silent(self, scopes, account, force_refresh):
        if self.revoked:
            return None
        return {"access_token": "renewed" if force_refresh else "cached"}

    def acquire_token_interactive(self, scopes, prompt, timeout, auth_uri_callback):
        if not self.has_browser:
            auth_uri_callback("https://login.example/private-link")
        if isinstance(self.interactive_result, Exception):
            raise self.interactive_result
        self.interactive_scopes.append(scopes)
        self.accounts.append({"username": f"account {len(self.interactive_scopes)}"})
        return self.interactive_result


@pytest.fixture
def sign_in(monkeypatch):
    monkeypatch.setattr(module.msal, "PublicClientApplication", FakeApp)
    return module.EntraSignIn("client", "tenant")


def test_opens_one_sign_in_and_then_reuses_the_session(sign_in):
    assert [sign_in.token(), sign_in.token(), sign_in.token(force_refresh=True)] == ["signed-in", "cached", "renewed"]
    assert sign_in._app.interactive_scopes == [module.SCOPES]


def test_asks_for_read_permissions_only():
    assert all(".Read." in scope and "Write" not in scope for scope in module.SCOPES)


def test_keeps_the_sign_in_link_out_of_the_log():
    assert not logging.getLogger("msal.oauth2cli.authcode").isEnabledFor(logging.WARNING)


def test_signing_in_again_replaces_the_old_account(sign_in):
    sign_in.token()
    sign_in._app.revoked = True
    sign_in.token(force_refresh=True)
    assert sign_in._app.accounts == [{"username": "account 2"}]


@pytest.mark.parametrize(
    ("outcome", "message"),
    [
        (msal.BrowserInteractionTimeoutError("late"), "not finished within"),
        ({"error": "access_denied", "error_description": "private detail"}, "failed: access_denied"),
    ],
)
def test_reports_a_failed_sign_in(sign_in, monkeypatch, outcome, message):
    monkeypatch.setattr(FakeApp, "interactive_result", outcome)
    with pytest.raises(ToolError, match=message) as caught:
        sign_in.token()
    assert "private detail" not in str(caught.value)


def test_reports_a_tenant_that_cannot_be_loaded(monkeypatch):
    def reject(client_id, authority, timeout):
        raise ValueError("no such tenant")

    monkeypatch.setattr(module.msal, "PublicClientApplication", reject)
    with pytest.raises(ToolError, match="tenant ID"):
        module.EntraSignIn("client", "tenant").token()


def test_signing_out_ends_the_session(sign_in):
    sign_in.token()
    assert [sign_in.sign_out(), sign_in.sign_out()] == [True, False]


@pytest.mark.parametrize("scope", ["DeviceManagementManagedDevices.ReadWrite.All", "BitlockerKey.Read.All", "Directory.AccessAsUser.All", "Mail.Send"])
def test_refuses_a_token_that_can_do_more_than_read(sign_in, monkeypatch, scope):
    monkeypatch.setattr(FakeApp, "interactive_result", {"access_token": "x", "scope": f"User.Read.All {scope}"})
    for _ in range(2):
        with pytest.raises(ToolError, match=scope):
            sign_in.token()
    assert sign_in.account == ""


def test_another_account_is_reported_but_the_first_is_not(sign_in):
    changes = []
    sign_in.on_other_account = lambda: changes.append(sign_in.account)
    sign_in.token()
    sign_in.token()
    assert changes == []
    sign_in._app.revoked = True
    sign_in.token()
    assert changes == ["account 2"]


def test_a_missing_browser_is_reported_without_the_link(sign_in, monkeypatch):
    monkeypatch.setattr(FakeApp, "has_browser", False)
    with pytest.raises(ToolError, match="No browser") as caught:
        sign_in.token()
    assert "private-link" not in str(caught.value)


def test_waiting_calls_share_a_failed_sign_in(sign_in, monkeypatch):
    prompts, opened, close = [], threading.Event(), threading.Event()

    def abandon(self, scopes, **more):
        prompts.append(1)
        opened.set()
        close.wait(10)
        return {"error": "access_denied"}

    monkeypatch.setattr(FakeApp, "acquire_token_interactive", abandon)
    failures = []

    def ask():
        try:
            sign_in.token()
        except ToolError as error:
            failures.append(str(error))

    first, *others = [threading.Thread(target=ask) for _ in range(4)]
    first.start()
    opened.wait(10)
    for thread in others:
        thread.start()
    time.sleep(0.3)
    close.set()
    for thread in (first, *others):
        thread.join(10)
    assert (len(prompts), len(failures)) == (1, 4)
    with pytest.raises(ToolError):
        sign_in.token()
    assert len(prompts) == 2
