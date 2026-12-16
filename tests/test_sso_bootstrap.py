"""Tests for the SSO bootstrap page's hand-off of the owner's session to Cinny (v5).

Renders admin.py's SSO_BOOTSTRAP_TEMPLATE, runs its script in Node with stubbed
localStorage/fetch/location, and checks what it leaves in localStorage and where
it sends the browser.
"""

import importlib.util
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
NODE = shutil.which("node")

USER = "@owner:hs.example.com"
HS = "http://chat.example.com"
NEW = {"baseUrl": HS, "userId": USER, "deviceId": "NEWDEVICE", "accessToken": "syt_new"}
LEGACY = {
    "cinny_access_token": "syt_old",
    "cinny_device_id": "OLDDEVICE",
    "cinny_user_id": USER,
    "cinny_hs_base_url": HS,
}


def _bootstrap_script(landing_path: str) -> str:
    spec = importlib.util.spec_from_file_location("synapse_admin_bootstrap", REPO / "admin.py")
    assert spec is not None and spec.loader is not None
    admin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(admin)
    with admin.app.app_context():
        page = admin.render_template_string(
            admin.SSO_BOOTSTRAP_TEMPLATE,
            access_token=NEW["accessToken"],
            device_id=NEW["deviceId"],
            user_id=USER,
            hs_base_url=HS,
            landing_path=landing_path,
        )
    match = re.search(r"<script>(.*?)</script>", page, re.S)
    assert match, page
    return match.group(1)


def run_bootstrap(storage: dict, landing_path: str = "/") -> tuple[dict, list, str | None]:
    """Returns localStorage afterwards, the fetches made ([url, method, auth header]), and the redirect target."""
    harness = f"""
    const localStorage = {{
      _d: {json.dumps(storage)},
      getItem(k) {{ return Object.prototype.hasOwnProperty.call(this._d, k) ? this._d[k] : null; }},
      setItem(k, v) {{ this._d[k] = String(v); }},
      removeItem(k) {{ delete this._d[k]; }},
    }};
    const fetches = [];
    let redirectedTo = null;
    const window = {{ location: {{ replace(u) {{ redirectedTo = u; }} }} }};
    function fetch(url, opts) {{
      fetches.push([url, opts.method || "GET", opts.headers.Authorization]);
      return Promise.resolve({{ ok: true }});
    }}
    {_bootstrap_script(landing_path)}
    setTimeout(() => process.stdout.write(JSON.stringify({{ storage: localStorage._d, fetches, redirectedTo }})), 50);
    """
    assert NODE is not None
    result = subprocess.run([NODE, "-e", harness], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    return out["storage"], out["fetches"], out["redirectedTo"]


@unittest.skipIf(NODE is None, "node not available to execute the bootstrap JS")
class TestSsoBootstrap(unittest.TestCase):
    def test_fresh_browser_gets_an_active_v5_session(self):
        storage, fetches, redirected = run_bootstrap({}, landing_path="/%21space%3Ahs/lobby/")
        self.assertEqual(json.loads(storage["client-sessions"]), [NEW])
        self.assertEqual(json.loads(storage["last-active-userId"]), USER)
        self.assertEqual(fetches, [[f"{HS}/_matrix/client/v3/account/whoami", "GET", "Bearer syt_new"]])
        self.assertEqual(redirected, "/%21space%3Ahs/lobby/")

    def test_leftover_v4_keys_are_removed(self):
        # Cinny v5 would otherwise migrate them into a second session for the same account.
        storage, _, _ = run_bootstrap(dict(LEGACY))
        self.assertEqual(json.loads(storage["client-sessions"]), [NEW])
        self.assertFalse([k for k in storage if k.startswith("cinny_")], storage)

    def test_existing_owner_session_is_kept_and_new_one_signed_out(self):
        # Cinny keeps encryption keys per account, so swapping the device under them would break the client.
        kept = {**NEW, "deviceId": "KEPT", "accessToken": "syt_kept"}
        storage, fetches, redirected = run_bootstrap({"client-sessions": json.dumps([kept])})
        self.assertEqual(json.loads(storage["client-sessions"]), [kept])
        self.assertEqual(json.loads(storage["last-active-userId"]), USER)
        self.assertEqual(fetches, [[f"{HS}/_matrix/client/v3/logout", "POST", "Bearer syt_new"]])
        self.assertEqual(redirected, "/")

    def test_incomplete_owner_session_is_replaced_and_other_accounts_kept(self):
        broken = {**NEW, "accessToken": ""}
        other = {**NEW, "userId": "@other:hs.example.com"}
        storage, _, _ = run_bootstrap({"client-sessions": json.dumps([broken, other])})
        self.assertEqual(json.loads(storage["client-sessions"]), [other, NEW])
        self.assertEqual(json.loads(storage["last-active-userId"]), USER)

    def test_corrupt_sessions_are_overwritten(self):
        storage, _, _ = run_bootstrap({"client-sessions": "not json"})
        self.assertEqual(json.loads(storage["client-sessions"]), [NEW])


if __name__ == "__main__":
    unittest.main()
