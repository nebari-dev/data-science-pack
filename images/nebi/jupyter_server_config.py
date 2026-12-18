import glob
import json
import mimetypes
import os
import shutil
import subprocess
from pathlib import Path

# Browser rejects woff2 with "Failed to decode" if the server returns
# application/octet-stream. Register the correct MIME type.
mimetypes.add_type("font/woff2", ".woff2")

# Seed apputils-extension theme settings (IBM Plex Sans + Fira Code) into the
# user's home on every spawn. We *must* use user-settings, not admin-level
# overrides.json — `@jupyterlab/apputils-extension:themes` reads
# `settings.user.overrides` (NOT composite), so the schema-default path is
# bypassed. Only seed when no file exists, so user-customized themes win.
_skel = Path("/etc/skel/.jupyter/lab/user-settings/@jupyterlab/apputils-extension/themes.jupyterlab-settings")
_dest = Path(os.environ.get("HOME", "")) / ".jupyter/lab/user-settings/@jupyterlab/apputils-extension/themes.jupyterlab-settings"
if _skel.exists() and not _dest.exists():
    _dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(_skel, _dest)

# jupyter-server-proxy configuration for Nebi
# Launches `nebi-web`, Nebi's local web app, when the user clicks "Nebi" in
# the JupyterLab launcher. jupyter-server-proxy picks a free port, starts the
# process, and proxies to it. See "Embedding Nebi" in the Nebi docs for the
# contract this follows.

ICON_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "icons",
    "nebi.svg",
)

# nebi-web, the `nebi` CLI and this proxy share one data directory: it holds
# the database and owner.json, where the running nebi-web publishes its
# session token.
NEBI_DATA_DIR = Path(os.environ.get("NEBI_DATA_DIR") or Path.home() / ".local/share/nebi")


def _nebi_web_binary():
    # The copy the chart's init container put in /opt/nebi/bin (the version
    # the deployment pins), else the one baked into the image.
    pinned = "/opt/nebi/bin/nebi-web"
    return pinned if os.access(pinned, os.X_OK) else "/usr/local/libexec/nebi/nebi-web"


def _nebi_request_headers():
    """Called for each proxied request: add nebi-web's session token, read
    anew from owner.json, as a bearer header.

    Every other header goes on as the browser sent it. nebi-web tells the
    hub's pages from other sites' by Host, Origin and Sec-Fetch-Site, so
    they must not be overwritten here.
    """
    try:
        token = json.loads((NEBI_DATA_DIR / "owner.json").read_text())["token"]
    except (OSError, ValueError, KeyError):
        token = ""
    if not token:
        # nebi-web has not published its address yet: send no token, and
        # nebi-web refuses the request.
        return {}
    return {"Authorization": "Bearer " + token}


def _nebi_command():
    # {port} and {base_url} are templated by jupyter-server-proxy at launch.
    # NEBI_WEB_ALLOWED_ORIGINS, the hub's public origin, and the other NEBI_*
    # settings reach nebi-web through the pod environment, which
    # jupyter-server-proxy children inherit.
    return [
        "/bin/sh", "-c",
        # Connect to the Nebi team server first, in case JupyterLab's own
        # attempt at startup failed: it must not run while nebi-web holds
        # the data directory half started.
        'nebi-autoconnect; exec "$0" --port "$1" --base-path "$2"',
        _nebi_web_binary(), "{port}", "{base_url}nebi",
    ]


def _nebi_autoconnect():
    """Connect the user's Nebi to the Nebi team server before anything uses it.

    The hub supplies the user's Keycloak token, so there is no sign-in. Run
    here, before the server takes requests, so the CLI in a terminal and the
    kernel list see the connection without the Nebi tile ever being opened.
    Failures are for the log only.
    """
    if not os.environ.get("NEBARI_NEBI_SERVER_URL"):
        return
    try:
        result = subprocess.run(
            ["nebi-autoconnect"], capture_output=True, text=True, timeout=60, check=False,
        )
        for line in result.stderr.splitlines():
            print(line)
    except (OSError, subprocess.SubprocessError) as err:
        print(f"nebi-autoconnect did not run: {err}")


_nebi_autoconnect()

c.ServerApp.terminado_settings = {"shell_command": ["/bin/bash", "-l"]}
c.ServerApp.kernel_spec_manager_class = "nb_nebi_kernels.NebiKernelSpecManager"

c.ServerProxy.servers = {
    "nebi": {
        "command": _nebi_command(),
        "timeout": 60,
        # Send the full path: nebi-web serves under --base-path only.
        "absolute_url": True,
        "new_browser_tab": False,
        "environment": {"NEBI_DATA_DIR": str(NEBI_DATA_DIR)},
        "request_headers_override": _nebi_request_headers,
        "launcher_entry": {
            "title": "Nebi",
            "enabled": True,
            "icon_path": ICON_PATH,
        },
    }
}

# jupyter-server-proxy configuration for VS Code (code-server).
# Registered here instead of via the jupyter-vscode-proxy package so the
# entry can set update_last_activity=False: with it True (the packaged
# default), the VS Code browser client's websocket keepalives count as
# jupyter API activity, and the in-pod shutdown_no_activity_timeout — the
# mechanism that actually culls idle-tab pods — never fires while a tab is
# open (https://github.com/nebari-dev/data-science-pack/issues/208). (The
# hub-level idle culler is defeated separately and regardless of this
# setting: configurable-http-proxy counts websocket data as route
# activity.) Real user interaction is reported instead by the bundled
# nebari-activity-reporter extension (see
# images/jupyterlab/vscode-activity-reporter/).
VSCODE_ICON_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "icons",
    "code-server.svg",
)


def _vscode_command():
    # Mirrors the command jupyter-vscode-proxy generated (minus unix-socket
    # support, which nothing here used). {port} is templated by
    # jupyter-server-proxy at launch.
    cmd = ["code-server", "--auth", "none", "--disable-telemetry", "--port={port}"]
    extensions_dir = os.environ.get("CODE_EXTENSIONSDIR")
    if extensions_dir:
        cmd += ["--extensions-dir", extensions_dir]
    cmd.append(os.environ.get("CODE_WORKINGDIR", "."))
    return cmd


def _vscode_reporter_installed():
    # Shared fate with the keep-alive channel: the chart env var (set
    # reliably by the spawner) and the reporter vsix install (per-pod
    # postStart under `|| true`) live in separate failure domains, so a
    # pod can otherwise land with proxy activity disabled AND no reporter
    # — and cull an actively-working user at shutdown_no_activity_timeout.
    # Gate on the installed artifact so a failed install degrades to
    # over-spending (proxied traffic counts as activity again) instead.
    # Caveat: postStart runs concurrently with the container entrypoint,
    # so on a user's first-ever spawn the install may not have finished
    # when this file is evaluated; that session over-spends, and the
    # PVC-backed extensions dir makes every later spawn see the artifact.
    ext_dir = os.environ.get("CODE_EXTENSIONSDIR") or os.path.expanduser(
        "~/.local/share/code-server/extensions"
    )
    return bool(
        glob.glob(os.path.join(ext_dir, "nebari.nebari-activity-reporter-*"))
    )


# Fail-safe default: absent/empty means the OLD behavior (count proxied
# traffic as activity) applies. The chart actively opts pods into the new
# interaction-based behavior by setting this env var to "false" when
# vscodeActivity.enabled is true (config/jupyterhub/01-spawner.py). This
# polarity means chart/image skew (e.g. a newer image tag paired with an
# older chart release that doesn't yet set the env var) degrades to the
# safe failure mode (pods over-spend on proxied traffic staying "active")
# rather than the dangerous one (culling active VS Code users who have no
# activity-reporter extension installed to keep them alive). The same
# polarity covers per-pod install failure via _vscode_reporter_installed().
_value = os.environ.get("VSCODE_PROXY_UPDATE_LAST_ACTIVITY", "").strip().lower()
_vscode_count_proxy_traffic = (
    _value not in ("0", "false", "no") or not _vscode_reporter_installed()
)

c.ServerProxy.servers["vscode"] = {
    "command": _vscode_command(),
    "timeout": 300,
    "new_browser_tab": True,
    "update_last_activity": _vscode_count_proxy_traffic,
    "launcher_entry": {
        "title": "VS Code",
        "enabled": True,
        "icon_path": VSCODE_ICON_PATH,
    },
}
