"""Tests for connecting a user's Nebi to the Nebi team server with no sign-in.

The Nebi server takes Keycloak access tokens whose `aud` names its client.
The hub's client carries the audience scope, so the user's own token is the
credential: the hub hands it to the user's pod (04-nebi-server-token.py), and
uses it itself to list the server's projects for the app form
(03-nebi-envs.py).
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

_z2jh = types.ModuleType("z2jh")
_z2jh.get_config = lambda key, default=None: default
sys.modules.setdefault("z2jh", _z2jh)

from conftest import CONFIG_DIR, REPO_ROOT, FakeConfig, load_config_module  # noqa: E402

NEBI_CLIENT = "nebi-nebi-pack-nebari-nebi-pack-public"
SERVER = {
    "custom.nebi-remote-url": "https://nebi.example.test",
    "custom.nebi-internal-url": "http://nebi.internal.test",
    "custom.keycloak-token-url": "https://kc.example.test/token",
    "custom.nebi-client-id": NEBI_CLIENT,
    "custom.jupyterhub-client-id": "jhub",
    "custom.external-url": "hub.example.test",
}


def _jwt(aud=(NEBI_CLIENT,), seconds=300, **claims):
    payload = {"aud": list(aud), "exp": int(time.time()) + seconds, **claims}
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    return f"e30.{body}.sig"


def _load(custom=None, c=None):
    """Load 01, 03 and 04 into one namespace, as JupyterHub does."""
    base = {"custom.storage-capacity": "20Gi", "custom.shared-storage-enabled": False}
    base.update(custom or {})
    sys.modules["z2jh"].get_config = lambda key, default=None: base.get(key, default)
    mod = load_config_module("01-spawner.py", inject_c=c or FakeConfig())
    # 00-gateway-auth.py defines the authenticator; this stands in for it.
    mod.__dict__["KeyCloakOAuthenticator"] = type("KeyCloakOAuthenticator", (), {"hub_handlers": []})
    for name in ("03-nebi-envs.py", "04-nebi-server-token.py"):
        exec(compile((CONFIG_DIR / name).read_text(), name, "exec"), mod.__dict__)
    return mod


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# --- the pod's environment ----------------------------------------------------


def test_pod_is_told_the_server_and_the_token_helper():
    c = FakeConfig()
    _load(SERVER, c)
    env = c.KubeSpawner.environment
    assert env["NEBARI_NEBI_SERVER_URL"] == "https://nebi.example.test"
    assert env["NEBI_SERVER_TOKEN_HELPER"] == "/usr/local/bin/nebi-server-token"
    assert env["NEBI_PROJECTS_DIR"] == "/var/lib/nebi/workspaces"
    assert env["NEBI_WEB_ALLOWED_ORIGINS"] == "https://hub.example.test"


def test_pod_without_a_server_gets_no_helper():
    c = FakeConfig()
    _load({}, c)
    env = c.KubeSpawner.environment
    assert "NEBARI_NEBI_SERVER_URL" not in env
    assert "NEBI_SERVER_TOKEN_HELPER" not in env


def test_both_client_binaries_are_copied_into_the_pod():
    c = FakeConfig()
    # The file appends to it; in JupyterHub an unset list takes appends.
    c.KubeSpawner.init_containers = []
    _load({"custom.nebi-image": "quay.io/nebari/nebi-web:test"}, c)
    init = next(i for i in c.KubeSpawner.init_containers if i["name"] == "install-nebi")
    assert init["image"] == "quay.io/nebari/nebi-web:test"
    assert "/app/nebi" in init["command"][-1] and "/app/nebi-web" in init["command"][-1]
    assert {"name": "nebi-bin", "mountPath": "/opt/nebi/bin"} in c.KubeSpawner.volume_mounts


SEED = "s" * 40


def test_secrets_key_is_stable_per_user_and_differs_between_users(monkeypatch):
    mod = _load(SERVER)
    monkeypatch.setenv("NEBI_SECRETS_SEED", SEED)
    alice = mod._nebi_secrets_key("alice")
    assert alice == mod._nebi_secrets_key("alice")
    assert alice != mod._nebi_secrets_key("bob")
    # Nebi refuses a key shorter than 32 characters.
    assert len(alice) >= 32


def test_secrets_key_does_not_follow_the_hubs_own_keys(monkeypatch):
    """The chart generates the hub's keys when it is rendered: under Argo CD
    they change at a sync, and Nebi refuses what it stored under another key."""
    mod = _load(SERVER)
    monkeypatch.setenv("NEBI_SECRETS_SEED", SEED)
    monkeypatch.setenv("JUPYTERHUB_CRYPT_KEY", "one")
    alice = mod._nebi_secrets_key("alice")
    monkeypatch.setenv("JUPYTERHUB_CRYPT_KEY", "two")
    mod._nebi_seed = ""
    assert mod._nebi_secrets_key("alice") == alice


class _FakeKubernetes:
    """The two calls the seed makes: read the Secret, create it."""

    def __init__(self, existing=None, get_status=None, post_status=201):
        self.secret = existing
        self.get_status = get_status
        self.post_status = post_status
        self.calls = []

    def __call__(self, method, path, body=None):
        self.calls.append((method, path))
        if method == "GET":
            if self.get_status:
                return self.get_status, None
            return (200, self.secret) if self.secret else (404, None)
        if self.post_status == 201:
            seed = body["stringData"]["seed"]
            self.secret = {"data": {"seed": base64.b64encode(seed.encode()).decode()}}
            self.created = body
        elif self.post_status == 409:
            # Another hub created it between the read and the create.
            self.secret = {"data": {"seed": base64.b64encode(SEED.encode()).decode()}}
        return self.post_status, None


def _with_kubernetes(mod, monkeypatch, tmp_path, api):
    monkeypatch.delenv("NEBI_SECRETS_SEED", raising=False)
    (tmp_path / "namespace").write_text("data-science\n")
    mod._K8S_SA_DIR = str(tmp_path)
    mod._k8s_api = api
    return api


def test_seed_is_created_once_and_read_afterwards(monkeypatch, tmp_path):
    mod = _load(SERVER)
    api = _with_kubernetes(mod, monkeypatch, tmp_path, _FakeKubernetes())

    alice = mod._nebi_secrets_key("alice")

    assert [method for method, _ in api.calls] == ["GET", "POST"]
    assert api.calls[0][1] == "/api/v1/namespaces/data-science/secrets/nebi-secrets-seed"
    # Argo CD and Helm take a resource with this label for theirs.
    assert "app.kubernetes.io/instance" not in api.created["metadata"]["labels"]
    # Later spawns ask nobody.
    assert mod._nebi_secrets_key("alice") == alice
    assert len(api.calls) == 2

    # A hub that starts later (a restart, a sync) reads the same seed.
    mod._nebi_seed = ""
    assert mod._nebi_secrets_key("alice") == alice
    assert [method for method, _ in api.calls] == ["GET", "POST", "GET"]


def test_seed_another_hub_created_meanwhile_is_read(monkeypatch, tmp_path):
    mod = _load(SERVER)
    api = _with_kubernetes(mod, monkeypatch, tmp_path, _FakeKubernetes(post_status=409))

    assert mod._nebi_secrets_seed() == SEED
    assert [method for method, _ in api.calls] == ["GET", "POST", "GET"]


@pytest.mark.parametrize(
    "api",
    [
        _FakeKubernetes(get_status=403),                       # no RBAC
        _FakeKubernetes(post_status=403),                      # may read, not create
        _FakeKubernetes(existing={"data": {"seed": ""}}),      # somebody emptied it
        _FakeKubernetes(existing={"data": {}}),
    ],
)
def test_no_key_and_nothing_overwritten_when_the_seed_cannot_be_had(monkeypatch, tmp_path, api):
    mod = _load(SERVER)
    _with_kubernetes(mod, monkeypatch, tmp_path, api)

    assert mod._nebi_secrets_key("alice") == ""
    # An existing Secret is never written, whatever it holds.
    if api.secret is not None:
        assert [method for method, _ in api.calls] == ["GET"]


def test_no_key_outside_kubernetes(monkeypatch, tmp_path):
    mod = _load(SERVER)
    monkeypatch.delenv("NEBI_SECRETS_SEED", raising=False)
    mod._K8S_SA_DIR = str(tmp_path / "missing")
    assert mod._nebi_secrets_key("alice") == ""


def test_short_seed_from_the_environment_is_refused(monkeypatch):
    mod = _load(SERVER)
    monkeypatch.setenv("NEBI_SECRETS_SEED", "too-short")
    assert mod._nebi_secrets_key("alice") == ""


# --- an app's server project ---------------------------------------------------


class _Spawner:
    def __init__(self, conda_env):
        self.volumes = [{"name": "nebi-bin", "emptyDir": {}}]
        self.volume_mounts = []
        self.init_containers = []
        self.environment = {}
        self.image = "jupyterlab:test"
        self.user = types.SimpleNamespace(name="alice")
        self.user_options = {"conda_env": conda_env} if conda_env else {}
        self.hub = types.SimpleNamespace(api_url="http://hub:8081/hub/api")
        self.api_token = "server-token"


def test_app_imports_its_project_from_the_server_as_the_user(monkeypatch):
    mod = _load(SERVER)
    monkeypatch.setenv("NEBI_SECRETS_SEED", SEED)
    spawner = _Spawner("sales-dashboard")

    mod._nebi_pre_spawn_hook(spawner)

    init = next(i for i in spawner.init_containers if i["name"] == "nebi-import")
    env = {e["name"]: e["value"] for e in init["env"]}
    assert env["WORKSPACE_NAME"] == "sales-dashboard"
    assert env["NEBARI_NEBI_SERVER_URL"] == "https://nebi.example.test"
    # The helper asks the hub with this server's own token.
    assert env["JUPYTERHUB_API_URL"] == "http://hub:8081/hub/api"
    assert env["JUPYTERHUB_API_TOKEN"] == "server-token"
    script = init["command"][-1]
    assert "nebi server connect" in script and "--token-stdin" in script
    assert 'nebi import --from-server "$WORKSPACE_NAME"' in script
    # The selection is data, never script text.
    assert "sales-dashboard" not in script
    # The app's Nebi is the pod's own: its database and its key.
    assert env["NEBI_DATA_DIR"] == "/tmp/nebi-env"
    assert env["NEBI_SECRETS_KEY"] == spawner.environment["NEBI_SECRETS_KEY"]
    assert env["NEBI_SECRETS_KEY"] != mod._nebi_secrets_key("alice")
    assert {"name": "nebi-bin", "mountPath": "/opt/nebi/bin"} in init["volumeMounts"]
    # KubeSpawner runs str.format over every string of the container.
    for value in [*init["command"], *env.values()]:
        assert "{" not in value and "}" not in value


def test_jupyterlab_gets_the_users_key_and_no_import(monkeypatch):
    mod = _load(SERVER)
    monkeypatch.setenv("NEBI_SECRETS_SEED", SEED)
    spawner = _Spawner("")

    mod._nebi_pre_spawn_hook(spawner)

    assert spawner.init_containers == []
    assert spawner.environment["NEBI_SECRETS_KEY"] == mod._nebi_secrets_key("alice")


def test_project_name_with_a_brace_is_refused():
    mod = _load(SERVER)
    spawner = _Spawner("{username}")
    mod._nebi_pre_spawn_hook(spawner)
    assert spawner.init_containers == []


# --- which token the server takes ---------------------------------------------


def test_token_is_usable_only_with_the_audience_and_time_left():
    mod = _load(SERVER)
    assert mod.nebi_accepts(_jwt(), NEBI_CLIENT)
    assert mod.nebi_accepts(_jwt(aud=("account", NEBI_CLIENT)), NEBI_CLIENT)
    assert not mod.nebi_accepts(_jwt(aud=("account",)), NEBI_CLIENT)
    assert not mod.nebi_accepts(_jwt(seconds=30), NEBI_CLIENT)
    assert not mod.nebi_accepts(_jwt(seconds=-10), NEBI_CLIENT)
    assert not mod.nebi_accepts("opaque", NEBI_CLIENT)
    assert not mod.nebi_accepts("", NEBI_CLIENT)
    # Keycloak writes a single audience as a string.
    single = _jwt()
    payload = base64.urlsafe_b64encode(
        json.dumps({"aud": NEBI_CLIENT, "exp": int(time.time()) + 300}).encode()
    ).rstrip(b"=").decode()
    assert mod.nebi_accepts(f"e30.{payload}.sig", NEBI_CLIENT)
    assert single


def test_stored_token_is_used_while_it_lasts(monkeypatch):
    mod = _load(SERVER)
    monkeypatch.setattr(mod, "_sync_refresh_access_token", lambda *a: pytest.fail("refreshed"))
    token = _jwt()
    assert mod.get_nebi_access_token("rt", token, "kc", NEBI_CLIENT, "jhub", "secret") == token


def test_expiring_token_is_refreshed(monkeypatch):
    mod = _load(SERVER)
    fresh = _jwt()
    monkeypatch.setattr(mod, "_sync_refresh_access_token", lambda *a: fresh)
    assert mod.get_nebi_access_token("rt", _jwt(seconds=5), "kc", NEBI_CLIENT, "jhub", "secret") == fresh


def test_refreshed_token_without_the_audience_is_not_used(monkeypatch):
    """The hub's client lacks the audience scope: say so, send nothing."""
    mod = _load(SERVER)
    monkeypatch.setattr(mod, "_sync_refresh_access_token", lambda *a: _jwt(aud=("account",)))
    assert mod.get_nebi_access_token("rt", "", "kc", NEBI_CLIENT, "jhub", "secret") == ""


# --- the hub API a pod asks ----------------------------------------------------


class _User:
    name = "alice"

    def __init__(self, auth_state):
        self.auth_state = auth_state

    async def get_auth_state(self):
        return self.auth_state


def test_token_must_be_able_to_enter_a_server_of_its_user():
    mod = _load(SERVER)
    ok = mod.may_enter_own_server
    # A server's own API token, default and named server.
    assert ok({"access:servers": {"server": {"alice/"}}}, "alice")
    assert ok({"access:servers": {"server": {"alice/app"}}}, "alice")
    # The user's own session: every server of theirs.
    assert ok({"access:servers": {"user": {"alice"}}}, "alice")
    # An OAuth token somebody else's shared app holds for alice: that app only.
    assert not ok({"access:servers": {"server": {"bob/app"}}}, "alice")
    assert not ok({"access:servers": {"user": {"bob"}}}, "alice")
    # A user whose name starts with alice's is not alice.
    assert not ok({"access:servers": {"server": {"alice2/"}}}, "alice")
    # A group filter is not resolved here: refused.
    assert not ok({"access:servers": {"group": {"team"}}}, "alice")
    # What a hub service gets for a visitor: who they are, no server.
    assert not ok({"read:users:name": {"user": {"alice"}}}, "alice")
    assert not ok({}, "alice")
    assert not ok(None, "alice")

    from jupyterhub import scopes
    assert ok({"access:servers": scopes.Scope.ALL}, "alice")
    # The real parser gives the shape this reads.
    parsed = scopes.parse_scopes(["users:activity!user=alice", "access:servers!server=alice/"])
    assert ok(parsed, "alice")
    assert not ok(parsed, "bob")


def test_usable_token_is_returned_without_a_refresh():
    mod = _load(SERVER)
    token = _jwt()

    async def refresh():
        pytest.fail("refreshed")

    got, left = asyncio.run(mod.nebi_token_for(_User({"access_token": token}), refresh, NEBI_CLIENT))
    assert got == token and 200 < left <= 300


def test_expiring_token_is_refreshed_by_the_hub():
    mod = _load(SERVER)
    user = _User({"access_token": _jwt(seconds=10)})
    fresh = _jwt()

    async def refresh():
        user.auth_state = {"access_token": fresh}
        return True

    got, _ = asyncio.run(mod.nebi_token_for(user, refresh, NEBI_CLIENT))
    assert got == fresh


@pytest.mark.parametrize(
    "auth_state, refreshed",
    [
        (None, False),                                   # no auth_state, sign-in needed
        ({"access_token": _jwt(seconds=-5)}, False),     # refresh token expired
        ({"access_token": ""}, True),                    # refresh gave nothing
    ],
)
def test_no_token_when_the_hub_has_none(auth_state, refreshed):
    mod = _load(SERVER)

    async def refresh():
        return refreshed

    assert asyncio.run(mod.nebi_token_for(_User(auth_state), refresh, NEBI_CLIENT)) == ("", 0)


def test_token_without_the_audience_is_never_handed_out():
    mod = _load(SERVER)
    user = _User({"access_token": _jwt(aud=("account",))})

    async def refresh():
        return True

    assert asyncio.run(mod.nebi_token_for(user, refresh, NEBI_CLIENT)) == ("", 0)


def test_endpoint_is_wired_when_a_server_is_configured():
    c = FakeConfig()
    c.JupyterHub.load_roles = [{"name": "user", "scopes": ["self"]}]
    mod = _load(SERVER, c)

    assert [route for route, _ in mod.KeyCloakOAuthenticator.hub_handlers] == [r"/api/nebi/server-token"]
    # No custom scope and no change to the roles or to the server's token:
    # jhub-apps fails on a custom scope in a user's token.
    assert c.JupyterHub.load_roles == [{"name": "user", "scopes": ["self"]}]
    assert not hasattr(c.JupyterHub, "custom_scopes")
    assert not hasattr(c.KubeSpawner, "server_token_scopes")


def test_nothing_is_wired_without_a_server():
    c = FakeConfig()
    mod_none = _load({}, c)
    assert mod_none.KeyCloakOAuthenticator.hub_handlers == []


def test_the_authenticator_serves_the_handlers_added_to_it():
    """00-gateway-auth.py: what later files append is registered with the hub."""
    pytest.importorskip("oauthenticator")
    auth = load_config_module("00-gateway-auth.py")
    marker = (r"/api/example", object)
    auth.KeyCloakOAuthenticator.hub_handlers = [marker]
    try:
        handlers = auth.KeyCloakOAuthenticator().get_handlers(None)
    finally:
        auth.KeyCloakOAuthenticator.hub_handlers = []
    assert marker in handlers
    assert any(route.endswith("oauth_callback") for route, *_ in handlers)


# --- the app form's list of server projects -----------------------------------


def test_selector_lists_the_servers_projects_as_the_user(monkeypatch):
    mod = _load(SERVER)
    monkeypatch.setenv("JUPYTERHUB_OIDC_CLIENT_SECRET", "secret")
    token = _jwt()
    pages = {
        "": {"projects": [{"name": "alpha"}, {"name": "bad{name}"}], "next_cursor": "c1"},
        "c1": {"projects": [{"name": "beta"}], "next_cursor": ""},
    }
    asked = []

    def fake_urlopen(request, timeout=None):
        from urllib.parse import parse_qs, urlparse

        url = urlparse(request.full_url)
        assert f"{url.scheme}://{url.netloc}{url.path}" == "http://nebi.internal.test/api/v1/projects"
        assert request.headers["Authorization"] == f"Bearer {token}"
        cursor = parse_qs(url.query).get("cursor", [""])[0]
        asked.append(cursor)
        return _Response(json.dumps(pages[cursor]).encode())

    monkeypatch.setattr(mod, "urlopen", fake_urlopen)
    user = {"name": "alice", "auth_state": {"access_token": token, "refresh_token": "rt"}}

    assert mod.get_nebi_environments(user) == ["alpha", "beta"]
    assert asked == ["", "c1"]
    assert mod.c.JAppsConfig.conda_envs is mod.get_nebi_environments


def test_selector_is_empty_when_the_server_cannot_be_asked(monkeypatch):
    mod = _load(SERVER)
    monkeypatch.setenv("JUPYTERHUB_OIDC_CLIENT_SECRET", "secret")

    def fake_urlopen(request, timeout=None):
        raise OSError("connection refused")

    monkeypatch.setattr(mod, "urlopen", fake_urlopen)
    user = {"name": "alice", "auth_state": {"access_token": _jwt(), "refresh_token": "rt"}}
    assert mod.get_nebi_environments(user) == []


# --- the scripts in the image --------------------------------------------------

BIN = REPO_ROOT / "images" / "nebi" / "bin"


def _fake_nebi(tmp_path, body):
    """A stand-in for the real CLI at the path the launcher looks first."""
    real = tmp_path / "real-nebi"
    real.write_text("#!/bin/sh\n" + body + "\n")
    real.chmod(0o755)
    launcher = (BIN / "nebi").read_text().replace("/opt/nebi/bin/nebi", str(real))
    path = tmp_path / "nebi"
    path.write_text(launcher)
    path.chmod(0o755)
    return path


def test_workspace_list_is_answered_from_the_project_list(tmp_path):
    """nb_nebi_kernels and jhub-app-proxy read name, path and missing."""
    here = tmp_path / "here"
    here.mkdir()
    projects = {"projects": [
        {"id": "1", "name": "here", "path": str(here), "state": "installed"},
        {"id": "2", "name": "gone", "path": str(tmp_path / "gone"), "state": "installed"},
    ]}
    nebi = _fake_nebi(tmp_path, f"""
if [ "$1 $2 $3" = "project list --json" ]; then
cat <<'JSON'
{json.dumps(projects)}
JSON
else
exit 9
fi""")

    out = subprocess.run([nebi, "workspace", "list", "--json"], capture_output=True, text=True, check=True)

    assert json.loads(out.stdout) == [
        {"name": "here", "path": str(here), "missing": False},
        {"name": "gone", "path": str(tmp_path / "gone"), "missing": True},
    ]


def test_every_other_command_goes_to_the_real_cli(tmp_path):
    nebi = _fake_nebi(tmp_path, 'echo "real: $*"; exit 3')
    out = subprocess.run([nebi, "project", "list", "--json"], capture_output=True, text=True)
    assert out.stdout.strip() == "real: project list --json"
    assert out.returncode == 3


def test_a_failing_project_list_fails_the_workspace_list(tmp_path):
    nebi = _fake_nebi(tmp_path, "echo boom >&2; exit 4")
    out = subprocess.run([nebi, "workspace", "list", "--json"], capture_output=True, text=True)
    assert out.returncode != 0 and out.stdout == ""


def test_token_helper_fails_outside_a_hub_server():
    env = {k: v for k, v in os.environ.items() if not k.startswith("JUPYTERHUB_")}
    out = subprocess.run(
        [sys.executable, str(BIN / "nebi-server-token")], capture_output=True, text=True, env=env,
    )
    assert out.returncode == 1 and out.stdout == ""
    assert "JUPYTERHUB_API_URL" in out.stderr


def test_token_helper_prints_the_hubs_token(tmp_path):
    import http.server
    import threading

    seen = {}

    class Hub(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen["path"] = self.path
            seen["auth"] = self.headers["Authorization"]
            body = json.dumps({"access_token": "the-token", "expires_in": 200}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Hub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        env = {
            **os.environ,
            "JUPYTERHUB_API_URL": f"http://127.0.0.1:{server.server_port}/hub/api",
            "JUPYTERHUB_API_TOKEN": "server-token",
        }
        out = subprocess.run(
            [sys.executable, str(BIN / "nebi-server-token")], capture_output=True, text=True, env=env,
        )
    finally:
        server.shutdown()

    assert out.returncode == 0, out.stderr
    assert out.stdout == "the-token\n"
    assert seen == {"path": "/hub/api/nebi/server-token", "auth": "token server-token"}


def test_image_config_runs_nebi_web_behind_the_proxy(tmp_path, monkeypatch):
    """The Nebi tile: nebi-web under the Jupyter base URL, with its session
    token added to each request and no header overwritten."""
    monkeypatch.setenv("NEBI_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("NEBARI_NEBI_SERVER_URL", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    c = FakeConfig()
    namespace = {"c": c, "__file__": str(REPO_ROOT / "images" / "nebi" / "jupyter_server_config.py")}
    exec(compile(Path(namespace["__file__"]).read_text(), namespace["__file__"], "exec"), namespace)

    nebi = c.ServerProxy.servers["nebi"]
    assert nebi["absolute_url"] is True
    command = nebi["command"]
    assert command[-2:] == ["{port}", "{base_url}nebi"]
    assert command[-3].endswith("/nebi-web")
    assert "--base-path" in command[2] and "nebi-autoconnect" in command[2]

    headers = nebi["request_headers_override"]
    assert callable(headers)
    # nebi-web has not started: no token, and nebi-web refuses the request.
    assert headers() == {}
    (tmp_path / "owner.json").write_text(json.dumps({"token": "session-1"}))
    assert headers() == {"Authorization": "Bearer session-1"}
    # Read anew for each request: a restarted nebi-web has a new token.
    (tmp_path / "owner.json").write_text(json.dumps({"token": "session-2"}))
    assert headers() == {"Authorization": "Bearer session-2"}
