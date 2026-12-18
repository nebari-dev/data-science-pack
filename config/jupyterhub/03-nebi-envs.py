"""Nebi environment listing for jhub-apps environment selector."""
# ruff: noqa: F821 - `c` is a magic global provided by JupyterHub

import asyncio
import json
import logging
import os
import tempfile
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

log = logging.getLogger(__name__)

# The token functions (get_nebi_access_token and what it uses) are defined in
# 01-spawner.py which loads first.  JupyterHub executes config files in the
# same namespace, so they are available here as globals.


# ---------------------------------------------------------------------------
# Nebi environment listing callable
# ---------------------------------------------------------------------------

# One page of the server's project list, and the most pages read: a selector
# with more entries than this is not usable anyway.
_PAGE_SIZE = 100
_MAX_PAGES = 20


def get_nebi_environments(user):
    """Return the names of the Nebi server's projects the user can view.

    Called synchronously by jhub-apps to populate the environment selector dropdown.
    The `user` parameter is a dict from the JupyterHub API, containing:
      {"name": "alice", "auth_state": {"access_token": "...", "refresh_token": "..."}, ...}

    The server is asked as the user, with the user's own Keycloak access
    token, so the list is what the user would see in Nebi. A project's name
    is unique on a server, and it is what the app pod imports
    (_nebi_pre_spawn_hook in 01-spawner.py).

    On any failure, returns an empty list (graceful degradation).
    """
    username = user.get("name", "<unknown>")

    # Read config values (chart-derived defaults fill in when blank)
    keycloak_url = get_chart_config("keycloak-token-url")
    nebi_cid = get_chart_config("nebi-client-id")
    hub_cid = get_chart_config("jupyterhub-client-id")
    hub_secret = os.environ.get("JUPYTERHUB_OIDC_CLIENT_SECRET", "")
    nebi_url = get_chart_config("nebi-internal-url")

    missing = [
        name for name, value in (
            ("keycloak-token-url", keycloak_url),
            ("nebi-client-id", nebi_cid),
            ("jupyterhub-client-id", hub_cid),
            ("JUPYTERHUB_OIDC_CLIENT_SECRET", hub_secret),
            ("nebi-internal-url", nebi_url),
        ) if not value
    ]
    if missing:
        log.error(
            "nebi-envs: cannot list environments for %s, missing config: %s",
            username, ", ".join(missing),
        )
        return []

    auth_state = _auth_state_of(user)
    if not auth_state:
        log.warning("nebi-envs: no auth_state for user %s, cannot list environments", username)
        return []

    try:
        token = get_nebi_access_token(
            auth_state.get("refresh_token"), auth_state.get("access_token") or "",
            keycloak_url, nebi_cid, hub_cid, hub_secret,
        )
        if not token:
            log.warning("nebi-envs: no Nebi server token for %s", username)
            return []
        envs = _server_project_names(username, nebi_url, token)
        log.info("nebi-envs: listed %d server projects for %s", len(envs), username)
        return envs
    except Exception:
        log.exception(
            "nebi-envs: unexpected error listing environments for %s", username,
        )
        return []


def _auth_state_of(user):
    """The user's auth_state: from the user dict, else from the hub API.

    jhub-apps fetches the user with a per-user token that lacks
    admin:auth_state scope, so auth_state is usually None.  Fall back to
    fetching it directly using the jhub-apps service API token
    (JUPYTERHUB_API_TOKEN) which has admin:auth_state. This is still
    per-user: we read THIS user's Keycloak tokens.
    """
    username = user.get("name", "<unknown>")
    auth_state = user.get("auth_state")
    if auth_state:
        return auth_state
    api_url = os.environ.get("JUPYTERHUB_API_URL", "")
    api_token = os.environ.get("JUPYTERHUB_API_TOKEN", "")
    if not (api_url and api_token):
        log.warning("nebi-envs: JUPYTERHUB_API_URL/TOKEN not set, cannot fetch auth_state")
        return None
    try:
        req = Request(
            f"{api_url}/users/{quote(username, safe='')}",
            headers={"Authorization": f"token {api_token}"},
        )
        with urlopen(req, timeout=10) as resp:
            return json.loads(resp.read()).get("auth_state")
    except Exception:
        log.exception("nebi-envs: failed to fetch auth_state for %s", username)
        return None


def _server_project_names(username, nebi_url, token):
    """Read the project list of the Nebi server, page by page; [] on a failure."""
    names = []
    cursor = ""
    for _ in range(_MAX_PAGES):
        query = {"limit": _PAGE_SIZE}
        if cursor:
            query["cursor"] = cursor
        url = f"{nebi_url.rstrip('/')}/api/v1/projects?{urlencode(query)}"
        try:
            with urlopen(Request(url, headers={"Authorization": f"Bearer {token}"}), timeout=10) as resp:
                page = json.loads(resp.read())
        except Exception:
            log.exception("nebi-envs: failed to list server projects for %s (url=%s)", username, url)
            return []
        projects = page.get("projects") if isinstance(page, dict) else None
        if not isinstance(projects, list):
            log.error("nebi-envs: unexpected project list from the Nebi server for %s", username)
            return []
        # A brace would be expanded as a template by KubeSpawner (see
        # _add_workspace_build_container in 01-spawner.py).
        names += [
            p["name"] for p in projects
            if isinstance(p, dict) and isinstance(p.get("name"), str)
            and p["name"] and "{" not in p["name"] and "}" not in p["name"]
        ]
        cursor = page.get("next_cursor") or ""
        if not cursor:
            break
    return names


# ---------------------------------------------------------------------------
# Local project listing (no Nebi server)
# ---------------------------------------------------------------------------

# In-cluster address of the hub's proxy. The service name is hardcoded
# because JupyterHub starts jhub-apps with a scrubbed environment, so the
# PROXY_PUBLIC_SERVICE_* variables Kubernetes injects are not visible here.
_PROXY_URL = "http://proxy-public"


# Where the hub remembers each user's last list, so the selector still offers
# it while their JupyterLab is stopped. Workspaces are only created and
# changed from the main JupyterLab, so the last list it gave stays correct
# until it runs again. /srv/jupyterhub is the hub's own persistent volume.
_SAVED_LISTS_DIR = "/srv/jupyterhub/nebi-envs"


def _saved_list_path(username):
    return os.path.join(_SAVED_LISTS_DIR, f"{quote(username, safe='')}.json")


def _save_list(username, envs):
    # The hub (at stop) and jhub-apps (on form open) both write: each write
    # goes to its own temporary file, then replaces the list in one step.
    try:
        os.makedirs(_SAVED_LISTS_DIR, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=_SAVED_LISTS_DIR, suffix=".tmp")
        with os.fdopen(fd, "w") as f:
            json.dump(envs, f)
        os.replace(tmp, _saved_list_path(username))
    except OSError:
        log.exception("nebi-envs: could not save the environment list for %s", username)


def _saved_list(username):
    try:
        with open(_saved_list_path(username)) as f:
            envs = json.load(f)
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        log.exception("nebi-envs: could not read the saved environment list for %s", username)
        return []
    # Same check as a fresh listing: the file is only ever written from one.
    return [env for env in envs if isinstance(env, str) and _local_workspace_dir(env)]


def get_local_nebi_environments(user):
    """Return the user's local Nebi projects, each as the directory it lives in.

    Used when no Nebi server is deployed. The workspaces live on the
    user's own volumes, which the hub cannot read, so ask the Nebi instance
    inside the user's running JupyterLab and remember the answer. While
    JupyterLab is stopped, or if asking it fails, offer the remembered list.

    The directory, not the name, is what gets selected: at launch the app pod
    copies pixi.toml and pixi.lock out of it and builds its own environment
    (_add_local_workspace_container in 01-spawner.py), so starting an app
    needs neither JupyterLab nor the Nebi database, only those two files.
    """
    username = user.get("name", "<unknown>")
    lab = (user.get("servers") or {}).get("") or {}
    if not lab.get("ready"):
        log.info(
            "nebi-envs: JupyterLab is not running for %s, offering the saved list",
            username,
        )
        return _saved_list(username)

    envs = _list_from_lab(username, lab["url"])
    if envs is None:
        return _saved_list(username)
    _save_list(username, envs)
    return envs


def _list_from_lab(username, lab_url):
    """Ask the Nebi instance in the user's running JupyterLab for its workspaces.

    jupyter-server-proxy serves it at /user/<name>/nebi/, behind the
    JupyterLab server's hub authentication. Returns None on any failure.
    """
    token = _short_lived_user_token(username)
    if token is None:
        return None
    return _fetch_lab_workspaces(username, f"{_PROXY_URL}{lab_url}", token)


def _short_lived_user_token(username):
    """Ask the hub for a 60s token that acts as the user; None on failure."""
    req = Request(
        f"{os.environ.get('JUPYTERHUB_API_URL', '')}/users/{username}/tokens",
        data=json.dumps({"expires_in": 60}).encode(),
        headers={
            "Authorization": f"token {os.environ.get('JUPYTERHUB_API_TOKEN', '')}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())["token"]
    except Exception:
        log.exception("nebi-envs: could not get a token for %s", username)
        return None


def _fetch_lab_workspaces(username, server_url, token):
    """GET the projects from the Nebi of a JupyterLab server; None on any failure."""
    # The first request may have to start nebi-web, which jupyter-server-proxy
    # waits for. nebi-web answers only requests for the host users open
    # JupyterLab at, so name it: the hub's proxy routes by path, not by host.
    headers = {"Authorization": f"token {token}"}
    external_host = get_chart_config("external-url")
    if external_host:
        headers["Host"] = external_host
    req = Request(f"{server_url}nebi/api/v1/projects", headers=headers)
    try:
        with urlopen(req, timeout=60) as resp:
            body = json.loads(resp.read())
    except Exception:
        log.exception("nebi-envs: failed to list local environments for %s", username)
        return None

    projects = body.get("projects") if isinstance(body, dict) else None
    if not isinstance(projects, list):
        log.error(
            "nebi-envs: unexpected local project list for %s (%s)",
            username, type(body).__name__,
        )
        return None

    envs = _usable_workspace_dirs(projects)
    log.info(
        "nebi-envs: listed %d local environments for %s (total projects: %d)",
        len(envs), username, len(projects),
    )
    return envs


def _usable_workspace_dirs(projects):
    """The directories of the projects an app pod can copy from.

    An app builds its own environment from the project's pixi.toml and
    pixi.lock, so whether the project is installed in JupyterLab does not
    matter. _local_workspace_dir (01-spawner.py) is the same check the
    spawner applies to the selection.
    """
    return [
        p["path"] for p in projects
        if isinstance(p, dict) and _local_workspace_dir(p.get("path"))
    ]


async def save_list_before_stop(spawner):
    """Save the final list of a main JupyterLab that is about to stop.

    Called from the spawner's stop() while the pod is still up, so the list
    saved is exactly what JupyterLab had, even if the user never opened the
    app form after their last change. The hub asks the pod directly with the
    server's own token. Never raises: a stop must not fail because of this.
    """
    # JupyterHub also calls stop() to clean up a start that failed, when
    # there may be no server to ask.
    if not _local_nebi_workspaces or spawner.name or spawner.server is None:
        return
    envs = await asyncio.to_thread(
        _fetch_lab_workspaces, spawner.user.name, spawner.server.url, spawner.api_token,
    )
    if envs is not None:
        _save_list(spawner.user.name, envs)


# ---------------------------------------------------------------------------
# Register the callable with jhub-apps
# ---------------------------------------------------------------------------
# _local_nebi_workspaces is set in 01-spawner.py, so the selector and the
# spawner always agree on which kind of selection is in play.
if not _local_nebi_workspaces:
    c.JAppsConfig.conda_envs = get_nebi_environments
    log.info(
        "nebi-envs: environment selector enabled (nebi_url=%s)",
        get_chart_config("nebi-internal-url"),
    )
else:
    c.JAppsConfig.conda_envs = get_local_nebi_environments
    log.info(
        "nebi-envs: no Nebi server configured, "
        "environment selector lists local projects"
    )
