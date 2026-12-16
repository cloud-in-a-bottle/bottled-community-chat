import json
import re
import time
import urllib.parse

import pytest
import requests
from openhost_test_harness import OpenhostStack
from playwright.sync_api import Browser
from playwright.sync_api import Page
from playwright.sync_api import Request
from playwright.sync_api import expect

HTML = {"Accept": "text/html"}


def _logs(stack: OpenhostStack) -> str:
    return f"\n\napp logs:\n{stack.app_logs()[-5000:]}"


def _owner_get(stack: OpenhostStack, path: str) -> requests.Response:
    """GET as the owner, retrying until Synapse and the admin UI behind Caddy answer."""
    deadline = time.monotonic() + 120
    while True:
        try:
            response = stack.owner_session.get(f"{stack.url}{path}", headers=HTML, timeout=30)
            if response.status_code == 200 or time.monotonic() > deadline:
                return response
        except requests.ConnectionError:
            if time.monotonic() > deadline:
                raise
        time.sleep(2)


def _wait_for_synapse(stack: OpenhostStack) -> None:
    """Synapse starts after Caddy and the admin UI, which answer (and Caddy 502s for Synapse) in the meantime."""
    deadline = time.monotonic() + 120
    while True:
        response = requests.get(f"{stack.url}/_matrix/client/versions", timeout=30)
        if response.status_code != 502 or time.monotonic() > deadline:
            break
        time.sleep(2)
    assert response.status_code == 200, (
        f"/_matrix/client/versions: {response.status_code}: {response.text[:300]}{_logs(stack)}"
    )


def _js_string(page: str, name: str) -> str:
    match = re.search(rf"var {name} = (\"[^\"]*\");", page)
    assert match, f"no `var {name}` in the SSO bootstrap page: {page[-1500:]}"
    return str(json.loads(match.group(1)))


@pytest.fixture(scope="module")
def owner_username(stack: OpenhostStack) -> str:
    """Onboards the owner (checking the onboarding page along the way) and returns their Matrix localpart."""
    _wait_for_synapse(stack)
    onboarding = _owner_get(stack, "/_openhost/community/onboarding")
    assert onboarding.status_code == 200, f"onboarding: {onboarding.status_code}{_logs(stack)}"
    # The suggested account name is the owner's username, sanitized to a Matrix localpart.
    username = re.sub(r"[^a-z0-9._=-]", "", stack.owner_username.lower()) or "owner"
    assert f'value="{username}"' in onboarding.text, f"onboarding doesn't suggest {username}: {onboarding.text[:2000]}"
    # No community join: CI can't federate with the hub server.
    done = stack.owner_session.post(
        f"{stack.url}/_openhost/community/onboarding", data={"username": username}, headers=HTML, timeout=60
    )
    assert done.status_code == 200 and 'class="err"' not in done.text, (
        f"onboarding POST: {done.status_code}: {done.text[:1000]}{_logs(stack)}"
    )
    return username


def _sso_bootstrap(stack: OpenhostStack) -> str:
    login = _owner_get(stack, "/_openhost/community/login")
    assert login.status_code == 200, f"SSO login: {login.status_code}: {login.text[:500]}{_logs(stack)}"
    assert "var token" in login.text, f"SSO login didn't sign in: {login.url}: {login.text[-1500:]}{_logs(stack)}"
    return login.text


def test_owner_onboards_and_is_signed_in_as_admin(stack: OpenhostStack, owner_username: str) -> None:
    username = owner_username
    login = _sso_bootstrap(stack)
    token = _js_string(login, "token")
    # The web client talks to the homeserver at this URL, so it must be the app's own URL.
    assert _js_string(login, "hsBase") == stack.url

    whoami = requests.get(
        f"{stack.url}/_matrix/client/v3/account/whoami", headers={"Authorization": f"Bearer {token}"}, timeout=30
    )
    assert whoami.status_code == 200, f"whoami: {whoami.status_code}: {whoami.text[:300]}"
    user_id = whoami.json()["user_id"]
    assert user_id == f"@{username}:{stack.manifest.name}.{stack.zone_domain}", user_id

    user = stack.owner_session.get(
        f"{stack.url}/_synapse/admin/v2/users/{urllib.parse.quote(user_id)}",
        headers={"Authorization": f"Bearer {token}"},
        timeout=30,
    )
    assert user.status_code == 200 and user.json().get("admin") is True, (
        f"owner account isn't a Synapse admin: {user.status_code}: {user.text[:300]}"
    )



def _user_id(stack: OpenhostStack, username: str) -> str:
    return f"@{username}:{stack.manifest.name}.{stack.zone_domain}"


def _is_sync(request: Request) -> bool:
    return "/_matrix/client/v3/sync?" in request.url


def _cinny_storage(page: Page) -> dict[str, str]:
    return dict(page.evaluate("() => Object.fromEntries(Object.entries(localStorage))"))


def _expect_signed_in_client(page: Page) -> None:
    # Neither Cinny's account chooser nor its login form: the owner is in the client.
    expect(page.get_by_text("Choose an account to continue.")).to_have_count(0)
    expect(page.locator("input[type=password]")).to_have_count(0)


def test_owner_opens_the_web_client_signed_in(stack: OpenhostStack, owner_username: str, page: Page) -> None:
    """A fresh browser: the guard sends the owner through SSO, Cinny boots with the session it wrote, and later loads
    (including deep links) reuse that session instead of signing in again."""
    sso_loads: list[str] = []
    page.on("request", lambda r: sso_loads.append(r.url) if "/_openhost/community/login" in r.url else None)
    stack.playwright_login(page)

    with page.expect_request(_is_sync, timeout=120_000) as first_sync:
        page.goto(f"{stack.url}/")
    # No community space joined (CI can't federate), so "/" lands on Cinny's Home.
    expect(page).to_have_url(re.compile(r"/home/$"), timeout=60_000)
    _expect_signed_in_client(page)
    assert len(sso_loads) == 1, sso_loads
    storage = _cinny_storage(page)
    sessions = json.loads(storage["client-sessions"])
    assert [s["userId"] for s in sessions] == [_user_id(stack, owner_username)], storage
    assert json.loads(storage["last-active-userId"]) == _user_id(stack, owner_username), storage
    assert sessions[0]["baseUrl"] == stack.url, storage
    assert first_sync.value.headers["authorization"] == f"Bearer {sessions[0]['accessToken']}"

    with page.expect_request(_is_sync, timeout=120_000) as second_sync:
        page.goto(f"{stack.url}/inbox/notifications/")
    expect(page).to_have_url(re.compile(r"/inbox/notifications/$"))
    _expect_signed_in_client(page)
    assert len(sso_loads) == 1, f"signed in again instead of reusing the session: {sso_loads}"
    assert second_sync.value.headers["authorization"] == f"Bearer {sessions[0]['accessToken']}"


def test_cinny_v4_session_survives_the_update(stack: OpenhostStack, owner_username: str, browser: Browser) -> None:
    """A browser signed in under Cinny v4 (the keys v4 and our old SSO bootstrap wrote) keeps its session and device
    on v5: Cinny migrates the keys, and the guard makes that account active instead of signing in again."""
    login = _sso_bootstrap(stack)
    v4_keys = {
        "cinny_access_token": _js_string(login, "token"),
        "cinny_device_id": _js_string(login, "deviceId"),
        "cinny_user_id": _js_string(login, "userId"),
        "cinny_hs_base_url": _js_string(login, "hsBase"),
    }
    context = browser.new_context()
    try:
        page = context.new_page()
        sso_loads: list[str] = []
        page.on("request", lambda r: sso_loads.append(r.url) if "/_openhost/community/login" in r.url else None)
        stack.playwright_login(page)
        # Seed localStorage from a same-origin page that doesn't run the guard.
        page.goto(f"{stack.url}/config.json")
        page.evaluate("keys => { for (const [k, v] of Object.entries(keys)) localStorage.setItem(k, v); }", v4_keys)

        with page.expect_request(_is_sync, timeout=120_000) as sync:
            page.goto(f"{stack.url}/inbox/notifications/")
        expect(page).to_have_url(re.compile(r"/inbox/notifications/$"))
        _expect_signed_in_client(page)
        assert sso_loads == [], f"the v4 session was dropped: {sso_loads}"
        assert sync.value.headers["authorization"] == f"Bearer {v4_keys['cinny_access_token']}"
        storage = _cinny_storage(page)
        sessions = json.loads(storage["client-sessions"])
        assert [(s["userId"], s["deviceId"]) for s in sessions] == [
            (_user_id(stack, owner_username), v4_keys["cinny_device_id"])
        ], storage
        assert not [k for k in storage if k.startswith("cinny_")], storage
    finally:
        context.close()


def test_web_client_is_served_with_the_sso_guard(stack: OpenhostStack) -> None:
    page = _owner_get(stack, "/")
    assert page.status_code == 200 and "openhost-firstrun-guard" in page.text, f"/: {page.text[:1000]}"
    config = _owner_get(stack, "/config.json")
    assert config.status_code == 200, config.text[:300]
    assert config.json()["homeserverList"] == [f"{stack.manifest.name}.{stack.zone_domain}"], config.text


def test_anonymous_access(stack: OpenhostStack) -> None:
    # Matrix APIs and discovery are public so other clients and servers can reach them.
    _wait_for_synapse(stack)
    for path in ("/_matrix/client/versions", "/.well-known/matrix/client"):
        response = requests.get(f"{stack.url}{path}", timeout=30)
        assert response.status_code == 200, f"anonymous GET {path}: {response.status_code}: {response.text[:300]}"
    # The SSO endpoint mints an owner session, so it and the admin UI must stay behind the router login.
    for path in ("/_openhost/community/login", "/_openhost/admin", "/"):
        response = requests.get(f"{stack.url}{path}", headers=HTML, allow_redirects=False, timeout=30)
        assert response.status_code in (302, 303, 307, 401), (
            f"anonymous GET {path}: {response.status_code}: {response.text[:300]}"
        )
        assert "access_token" not in response.text and "var token" not in response.text
