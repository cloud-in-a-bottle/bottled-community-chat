"""Tests for the Cinny first-run SSO guard injected by start.sh.

The guard is a small inline <script> that start.sh injects into Cinny's
index.html. Its job: if the visitor has no Matrix session yet, bounce them to
the OpenHost SSO/onboarding endpoint instead of letting Cinny show its own
(dead-end, custom-homeservers-disabled) login screen. It must fire on ANY app
path, because Cinny is a single-page app served with an index.html fallback, so
deep links and refreshes on sub-paths also boot session-less.

These tests extract the exact guard string from start.sh and execute its logic
in Node against simulated browser states, so we test real behavior (not just
text), including the regression we care about: firing on sub-paths, not only "/".

Run: python3 -m unittest discover -s tests
"""

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
START_SH = (REPO / "start.sh").read_text()


def extract_guard_script() -> str:
    """Pull the inline JS out of the GUARD='<script ...>...</script>' line in
    start.sh (the body between the script tags)."""
    m = re.search(r"GUARD='<script id=\"openhost-firstrun-guard\">(.*?)</script>'", START_SH)
    assert m, "openhost-firstrun-guard script not found in start.sh"
    return m.group(1)


GUARD_JS = extract_guard_script()
NODE = shutil.which("node")


USER = "@owner:hs.example.com"


def v5_storage(sessions: list, active: str | None) -> dict:
    """localStorage as Cinny v5 keeps it: a JSON array of sessions, and the active account's user id as JSON."""
    storage = {"client-sessions": json.dumps(sessions)}
    if active is not None:
        storage["last-active-userId"] = json.dumps(active)
    return storage


V5_SESSION = {
    "baseUrl": "https://hs.example.com",
    "userId": USER,
    "deviceId": "DEVICE123",
    "accessToken": "syt_sometoken",
}
# A complete Cinny v5 session: the active account has a stored session with all four fields Cinny needs.
FULL_SESSION = v5_storage([V5_SESSION], USER)

# A complete Cinny v4 session (what v4 and our old SSO bootstrap wrote). Cinny v5 migrates it into
# client-sessions on boot only when all four keys are present.
V4_SESSION = {
    "cinny_access_token": "syt_old",
    "cinny_device_id": "OLDDEVICE",
    "cinny_user_id": USER,
    "cinny_hs_base_url": "https://hs.example.com",
}


def run_guard(
    path: str,
    token: str | None = None,
    landing_path: str | None = "/",
    session: dict | None = None,
    preseed_session_storage: dict | None = None,
) -> str | None:
    return run_guard_with_storage(path, token, landing_path, session, preseed_session_storage)[0]


def run_guard_with_storage(
    path: str,
    token: str | None = None,
    landing_path: str | None = "/",
    session: dict | None = None,
    preseed_session_storage: dict | None = None,
) -> tuple[str | None, dict]:
    """Execute the guard JS in Node with a stubbed browser environment and return
    the URL it redirected to (via location.replace), or None if it did not.

    ``session`` is the localStorage contents to seed. For convenience, passing
    ``token`` is shorthand: a truthy ``token`` seeds a FULL, valid session; a
    ``None`` token seeds an empty localStorage. Pass ``session`` explicitly to
    test partial/corrupt states.

    ``preseed_session_storage`` seeds sessionStorage before the guard runs, used
    to simulate a repeat full-page load in the same tab (where sessionStorage
    survives). The guard must not depend on sessionStorage for its redirect
    decision.

    Stubs window.localStorage, location, sessionStorage, and a synchronous
    XMLHttpRequest (returning ``{"path": landing_path}``, or failing when
    ``landing_path`` is None) so both the SSO-redirect and the "/"-landing
    branches can be exercised. Also returns localStorage as the guard left it.
    """
    if session is None:
        session = dict(FULL_SESSION) if token else {}
    ls_json = repr(json.dumps(session))
    ss_json = repr(json.dumps(preseed_session_storage or {}))
    harness = f"""
    let redirectedTo = null;
    const localStorage = {{
      _d: JSON.parse({ls_json}),
      getItem(k) {{ return Object.prototype.hasOwnProperty.call(this._d, k) ? this._d[k] : null; }},
      setItem(k, v) {{ this._d[k] = String(v); }},
    }};
    const sessionStorage = {{
      _d: JSON.parse({ss_json}),
      getItem(k) {{ return Object.prototype.hasOwnProperty.call(this._d, k) ? this._d[k] : null; }},
      setItem(k, v) {{ this._d[k] = String(v); }},
      removeItem(k) {{ delete this._d[k]; }},
    }};
    const window = {{ localStorage: localStorage }};
    const location = {{
      pathname: {path!r},
      replace(u) {{ redirectedTo = u; }},
    }};
    // Minimal synchronous XMLHttpRequest that returns the landing path, matching
    // the /_openhost/community/landing endpoint the guard queries.
    class XMLHttpRequest {{
      open(method, url, async_) {{ this._url = url; }}
      send() {{
        if ({json.dumps(landing_path)} === null) throw new Error("network error");
        this.status = 200; this.responseText = JSON.stringify({{ path: {json.dumps(landing_path)} }});
      }}
    }}
    // The guard references these as browser globals. Evaluate it with them in scope.
    (function () {{ {GUARD_JS} }})();
    process.stdout.write(JSON.stringify({{ redirectedTo: redirectedTo, storage: localStorage._d }}));
    """
    result = subprocess.run(
        [NODE, "-e", harness], capture_output=True, text=True, timeout=15
    )
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    return out["redirectedTo"], out["storage"]


@unittest.skipIf(NODE is None, "node not available to execute guard JS")
class TestGuardBehavior(unittest.TestCase):
    SSO = "/_openhost/community/login"

    def test_no_token_on_root_redirects(self):
        self.assertEqual(run_guard("/", None), self.SSO)

    def test_no_token_on_subpath_redirects(self):
        # The regression this change fixes: deep links / refreshes on sub-paths
        # must also route through SSO.
        for path in ["/inbox", "/direct", "/home", "/room/!abc:server", "/explore"]:
            with self.subTest(path=path):
                self.assertEqual(run_guard(path, None), self.SSO)

    def test_token_present_does_not_redirect(self):
        # "/" always moves on with a session (Cinny v5's "/" is its account chooser): see the landing tests below.
        for path in ["/inbox", "/room/!abc:server"]:
            with self.subTest(path=path):
                self.assertIsNone(run_guard(path, "syt_sometoken"))

    def test_deep_and_nested_paths_redirect(self):
        # Deeper nesting and trailing slashes still redirect when session-less.
        for path in [
            "/inbox/notifications/",
            "/direct/create",
            "/room/!abc:server/settings",
            "/spaces/!s:server",
            "/login",  # even Cinny's own login route should bounce to SSO
        ]:
            with self.subTest(path=path):
                self.assertEqual(run_guard(path, None), self.SSO)

    def test_token_present_on_nested_paths_does_not_redirect(self):
        for path in ["/inbox/notifications/", "/room/!abc:server/settings"]:
            with self.subTest(path=path):
                self.assertIsNone(run_guard(path, "syt_sometoken"))

    def test_session_on_root_lands_on_space(self):
        # A returning visit to "/" WITH a session lands on the community space
        # lobby (from the landing endpoint), not Cinny's Home.
        space = "/%21abc%3Amatrix.openhost.imbue.com/lobby/"
        self.assertEqual(run_guard("/", "syt_sometoken", landing_path=space), space)

    def test_session_on_root_lands_on_space_on_every_load(self):
        # Regression: opening the app on "/" must redirect to the space on EVERY
        # full-page load, not just the first one in a tab. A prior design gated
        # this on a one-shot sessionStorage flag ("oh_landed"), which meant that
        # reopening the app in the same tab (e.g. clicking the OpenHost dashboard
        # link again) skipped the redirect and dead-ended on Cinny's Home view.
        # Seed sessionStorage as if a previous load had already run and confirm we
        # still redirect to the space.
        space = "/%21abc%3Amatrix.openhost.imbue.com/lobby/"
        landed = run_guard(
            "/", "syt_sometoken", landing_path=space, preseed_session_storage={"oh_landed": "1"}
        )
        self.assertEqual(landed, space)

    def test_session_on_root_no_space_goes_home(self):
        # If the landing endpoint says "/" (no joined space), go to Cinny's Home.
        # Cinny v5's "/" is its account chooser (v4 redirected "/" to /home/ itself).
        self.assertEqual(run_guard("/", "syt_sometoken", landing_path="/"), "/home/")

    def test_session_on_root_goes_home_when_landing_fails(self):
        self.assertEqual(run_guard("/", "syt_sometoken", landing_path=None), "/home/")

    def test_session_on_subpath_ignores_landing(self):
        # The space-landing redirect only applies to "/"; a session-carrying deep
        # link is left alone even if a space is configured.
        space = "/%21abc%3Amatrix.openhost.imbue.com/lobby/"
        self.assertIsNone(run_guard("/inbox", "syt_sometoken", landing_path=space))

    def test_partial_session_routes_through_sso(self):
        # A token WITHOUT the device id / homeserver url can't boot Cinny and
        # would dead-end on its own login screen. The guard must treat any
        # incomplete session as no session and route through SSO (which
        # repopulates all the keys). Cover each missing-key combination on both
        # "/" and a sub-path.
        # Cinny v5 sessions missing a field, and v4 key sets Cinny v5 won't migrate.
        partials = [
            v5_storage([{**V5_SESSION, field: ""}], USER) for field in ("baseUrl", "deviceId", "accessToken")
        ] + [
            {"client-sessions": "not json", "last-active-userId": json.dumps(USER)},
            v5_storage([], USER),  # active account without a stored session
            {**V4_SESSION, "cinny_user_id": ""},  # v4's three keys without the user id
            {"cinny_access_token": "syt_x"},  # token only
            {"cinny_access_token": "syt_x", "cinny_device_id": "D"},  # no hs
            {"cinny_access_token": "syt_x", "cinny_hs_base_url": "https://h"},  # no device
            {"cinny_device_id": "D", "cinny_hs_base_url": "https://h"},  # no token
            {"cinny_access_token": ""},  # empty token
        ]
        for sess in partials:
            for path in ("/", "/inbox", "/room/!abc:server"):
                with self.subTest(session=sorted(sess), path=path):
                    self.assertEqual(run_guard(path, session=sess), self.SSO)

    def test_full_session_does_not_route_through_sso(self):
        # The complete key set is treated as a real session (no SSO redirect).
        self.assertIsNone(run_guard("/inbox", session=dict(FULL_SESSION)))

    def test_v4_session_survives_the_update(self):
        # A browser signed in under Cinny v4 keeps its session: no SSO (which would mint a new device), and the v4
        # user becomes the active account, which Cinny's migration of the v4 keys doesn't do by itself (without it,
        # Cinny shows its account chooser).
        for storage in (dict(V4_SESSION), {**V4_SESSION, "last-active-userId": "undefined"}):
            with self.subTest(storage=sorted(storage)):
                redirected, after = run_guard_with_storage("/inbox", session=storage)
                self.assertIsNone(redirected)
                self.assertEqual(json.loads(after["last-active-userId"]), USER)
                # The v4 keys stay for Cinny to migrate.
                self.assertEqual(after["cinny_access_token"], "syt_old")

    def test_stored_session_without_active_account_is_picked(self):
        # Eg after signing out of a second account, which clears the active account: Cinny would show its account
        # chooser; the guard opens the owner's remaining session instead.
        other = {**V5_SESSION, "userId": "@other:hs.example.com", "accessToken": ""}
        for active in (None, "@gone:hs.example.com"):
            with self.subTest(active=active):
                redirected, after = run_guard_with_storage(
                    "/inbox", session=v5_storage([other, V5_SESSION], active)
                )
                self.assertIsNone(redirected)
                self.assertEqual(json.loads(after["last-active-userId"]), USER)

    def test_active_second_account_is_kept(self):
        other = {**V5_SESSION, "userId": "@other:hs.example.com"}
        redirected, after = run_guard_with_storage(
            "/inbox", session=v5_storage([V5_SESSION, other], "@other:hs.example.com")
        )
        self.assertIsNone(redirected)
        self.assertEqual(json.loads(after["last-active-userId"]), "@other:hs.example.com")


class TestGuardStatic(unittest.TestCase):
    def test_guard_checks_the_session_key(self):
        self.assertIn('"client-sessions"', GUARD_JS)
        self.assertIn('"last-active-userId"', GUARD_JS)
        self.assertIn("cinny_access_token", GUARD_JS)

    def test_guard_targets_sso_endpoint(self):
        self.assertIn("/_openhost/community/login", GUARD_JS)

    def test_guard_fires_on_any_path(self):
        # The guard must run on every app path, so it must not gate on the
        # location being exactly "/". (Cinny is an SPA served with an
        # index.html fallback, so sub-paths boot session-less too.)
        self.assertNotIn('location.pathname==="/"', GUARD_JS.replace(" ", ""))

    def test_guard_injected_idempotently(self):
        # start.sh only injects when the marker is absent.
        self.assertIn("openhost-firstrun-guard", START_SH)
        self.assertIn('grep -q "openhost-firstrun-guard"', START_SH)

    def test_guard_inserted_into_head_before_boot(self):
        self.assertIn('html.replace("<head>", "<head>" + guard, 1)', START_SH)


if __name__ == "__main__":
    unittest.main()
