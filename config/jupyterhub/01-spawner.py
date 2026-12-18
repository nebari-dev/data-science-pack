"""KubeSpawner configuration."""
# ruff: noqa: F821 - `c` is a magic global provided by JupyterHub

import json
import logging
import os
import posixpath
import shlex
import string
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import escapism
from kubernetes_asyncio.client.rest import ApiException
from kubespawner.objects import make_pvc
from z2jh import get_config

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------
# Dynamic PVC per user via the cluster's default StorageClass.
# We configure volumes here instead of via singleuser.storage in values.yaml because
# jhub-apps' JHubSpawner expects volumes as a list, but the subchart's dynamic storage
# generates a dict, causing a TraitError on startup.
#
# Using fixed /home/jovyan mount path because {username} expands differently in
# KubeSpawner (escaped slug) vs base Spawner traits like notebook_dir (raw username),
# causing a path mismatch when usernames contain special characters (e.g. emails).
# Each user still gets an isolated PVC via claim-{username}.
c.KubeSpawner.storage_pvc_ensure = True
c.KubeSpawner.storage_capacity = get_config("custom.storage-capacity", "20Gi")
c.KubeSpawner.storage_access_modes = ["ReadWriteOnce"]
# KubeSpawner 7 defaults to slug_scheme="safe". Keep the old escaped slug
# behavior until PVC names and affinity labels are intentionally migrated.
c.KubeSpawner.slug_scheme = "escape"
# Without this override, KubeSpawner's default template is
# `claim-{username}--{servername}`, so for jhub-apps named servers it ensures
# a per-server PVC — while the `volumes` block below mounts the per-user
# `claim-{username}`. Users with a pre-existing per-user PVC (legacy
# JupyterLab launch) survived this mismatch; fresh users hit
# FailedScheduling because the per-user PVC is never auto-created. Forcing
# the template to `{username}` makes ensure + mount converge on the same
# RWO claim, which the pod-affinity rule below keeps to a single node.
c.KubeSpawner.pvc_name_template = "claim-{username}"
c.KubeSpawner.volumes = [
    {
        "name": "home",
        "persistentVolumeClaim": {
            "claimName": "claim-{username}",
        },
    },
    {
        "name": "singleuser-config",
        "configMap": {
            "name": "__SINGLEUSER_CONFIG_CM__",  # replaced by Helm template
        },
    },
]
c.KubeSpawner.volume_mounts = [
    {
        "name": "home",
        "mountPath": "/home/jovyan",
    },
    {
        "name": "singleuser-config",
        "mountPath": "/etc/jupyter/jupyter_server_config.py",
        "subPath": "jupyter_server_config.py",
    },
]

c.KubeSpawner.notebook_dir = "/home/jovyan"
c.KubeSpawner.working_dir = "/home/jovyan"

# Apply umask 0002 to the singleuser server process so files in /shared/<group>
# are group-writable (664/2775). This image is NOT jupyter docker-stacks — there
# is no start.sh to apply the umask, and the k8s `command:` overrides any
# Dockerfile ENTRYPOINT. So we wrap the server command here: `umask` runs before
# `exec`, and the kernel and terminal processes (children of the server) inherit
# it. Done hub-side rather than in the image so it takes effect without an image
# rebuild / tag bump. The value is hardcoded (not read from an env var) because it
# is intrinsically coupled to the shared-storage setgid design (2775 dirs), not an
# independently tunable knob. `$0` is the real command (jupyterhub-singleuser);
# `$@` is KubeSpawner's args, appended by k8s after `command`. See
# https://github.com/nebari-dev/data-science-pack/issues/144
c.KubeSpawner.cmd = [
    "sh",
    "-c",
    'umask 0002; exec "$0" "$@"',
    "jupyterhub-singleuser",
]

# affinity — co-locate all pods for the same user on the same node.
# hcloud-volumes is ReadWriteOnce — only one node can mount it at a time.
# Pod affinity ensures jhub-apps app pods land on the same node as the
# user's JupyterLab pod so the shared home PVC can be mounted by all of them.
#
# The affinity selects on a chart-owned label set via extra_labels below,
# NOT on kubespawner's hub.jupyter.org/username label: kubespawner escapes
# that label with a different scheme (label-safe slug, e.g.
# "tpotts-openteams-com---c9bc22a3") than the {username} expansion used in
# extra_pod_config templates (DNS escaping, e.g. "tpotts-40openteams-2ecom").
# For any username needing escaping (emails), label != affinity value, the
# scheduler's self-match bootstrap never applies, and every spawn deadlocks
# in Pending ("didn't match pod affinity rules"). Using the identical
# template string on both sides guarantees they render equal for every
# username shape.
#
# securityContext.fsGroup: 100 — GID 100 (users group) as the pod's fsGroup.
# Kubernetes adds GID 100 as a supplemental group and chgrps mounted volumes
# to 100 at pod start. This ensures shared dirs (created by init container as
# root:root) become root:100, writable by every member of the users group.
#
# securityContext.fsGroupChangePolicy: OnRootMismatch — the kubelet's default
# recursive chown of every file on the home PVC to match fsGroup can take
# 30-150s on PVCs with large pixi envs / model caches and time out the spawn.
# OnRootMismatch only chowns when the root dir's GID is wrong, so the cost is
# paid once and skipped on subsequent spawns.
#
# fsGroup is set here (not via c.KubeSpawner.fs_gid) because kubespawner's
# extra_pod_config applies pod.spec attributes with a top-level overwrite —
# any securityContext we set here REPLACES the one fs_gid would produce, so
# both fields must live in this dict together.
# Merge with singleuser.extraLabels rather than assign: z2jh's default there
# is hub.jupyter.org/network-access-hub: "true", which the hub NetworkPolicy
# requires for singleuser -> hub API traffic. Dropping it leaves the server
# unable to complete its startup handshake with the hub, so it never binds
# its port and every spawn dies on the hub's http_timeout.
c.KubeSpawner.extra_labels = {
    **get_config("singleuser.extraLabels", {}),
    "nebari.dev/colocate-user": "{username}",
}

c.KubeSpawner.extra_pod_config = {
    "affinity": {
        "podAffinity": {
            "requiredDuringSchedulingIgnoredDuringExecution": [
                {
                    "labelSelector": {
                        "matchExpressions": [
                            {
                                "key": "nebari.dev/colocate-user",
                                "operator": "In",
                                "values": ["{username}"],
                            }
                        ]
                    },
                    "topologyKey": "kubernetes.io/hostname",
                }
            ]
        }
    },
    "securityContext": {
        "fsGroup": 100,
        "fsGroupChangePolicy": "OnRootMismatch",
    },
}


# ---------------------------------------------------------------------------
# Shared storage (RWX PVC for group directories)
# ---------------------------------------------------------------------------
# When enabled, mount the shared-storage PVC so users can collaborate via
# /shared/<group>. Group-specific subPaths and init containers are added
# dynamically in _setup_shared_storage() at spawn time based on group membership.
shared_storage_enabled = get_chart_config("shared-storage-enabled", False)
shared_storage_groups_allowlist = get_config("custom.shared-storage-groups", [])
shared_storage_mount_prefix = get_config("custom.shared-storage-mount-prefix", "/shared")

if shared_storage_enabled:
    c.KubeSpawner.volumes.append({
        "name": "shared",
        "persistentVolumeClaim": {"claimName": "shared-storage"},
    })

# ---------------------------------------------------------------------------
# Nebi binary (init container)
# ---------------------------------------------------------------------------
# Copy the Nebi client (the `nebi` CLI and `nebi-web`, the local web app) from
# the nebi-web image into the JupyterLab pod, so the version matches what the
# deployment specifies, not what was baked into the jupyterlab image at build
# time. The image's own /usr/local/bin/nebi and its jupyter_server_config.py
# prefer the copies in _NEBI_BIN_DIR when they are there.
_NEBI_BIN_DIR = "/opt/nebi/bin"
_NEBI_BIN_MOUNT = {"name": "nebi-bin", "mountPath": _NEBI_BIN_DIR}
nebi_image = get_chart_config("nebi-image")
if nebi_image:
    c.KubeSpawner.volumes.append({
        "name": "nebi-bin",
        "emptyDir": {},
    })
    c.KubeSpawner.volume_mounts.append(dict(_NEBI_BIN_MOUNT))
    c.KubeSpawner.init_containers.append({
        "name": "install-nebi",
        "image": nebi_image,
        "command": [
            "sh", "-c",
            "cp /app/nebi /app/nebi-web /nebi-bin/ && chmod +x /nebi-bin/nebi /nebi-bin/nebi-web",
        ],
        "imagePullPolicy": get_config("custom.nebi-image-pull-policy", "IfNotPresent"),
        "volumeMounts": [{
            "name": "nebi-bin",
            "mountPath": "/nebi-bin",
        }],
    })


# ---------------------------------------------------------------------------
# Enterprise CA bundle (TLS-inspected egress)
# ---------------------------------------------------------------------------
# On clusters behind a TLS-inspecting proxy, NIC core's trust-manager projects
# the org CA into every namespace as a ConfigMap. We merge it with the image's
# system CA bundle into an emptyDir and point the standard CA env vars at the
# merged file, so pip/conda/git verify BOTH proxy-inspected (org-signed) and
# genuine public-root endpoints with no flags. Gated off by default.
_trust_bundle_enabled = get_chart_config("trust-bundle-enabled", False)
_trust_bundle_configmap = get_chart_config("trust-bundle-configmap", "nebari-trust-bundle")
_trust_bundle_key = get_chart_config("trust-bundle-key", "ca-certificates.crt")
_MERGED_CA_PATH = "/etc/ssl/certs-extra/ca-bundle.crt"


def _setup_trust_bundle(spawner):
    """Mount + merge the org CA into the pod and set the CA env vars.

    The merge init container runs spawner.image so it reads the SAME system CA
    store the main container has (a generic busybox would not). The org-ca
    ConfigMap is mounted optional, so a cluster without trust-manager — or a
    spawn that races the projection — still starts; the merged file is then
    just the system bundle, i.e. no behavior change.
    """
    spawner.volumes = list(spawner.volumes) + [
        {
            "name": "org-ca",
            "configMap": {"name": _trust_bundle_configmap, "optional": True},
        },
        {"name": "ca-merged", "emptyDir": {}},
    ]
    spawner.volume_mounts = list(spawner.volume_mounts) + [
        {"name": "ca-merged", "mountPath": "/etc/ssl/certs-extra"},
    ]
    spawner.init_containers = list(spawner.init_containers) + [
        {
            "name": "merge-ca-bundle",
            "image": spawner.image,
            "imagePullPolicy": get_config("custom.nebi-image-pull-policy", "IfNotPresent"),
            "command": [
                "/bin/sh",
                "-c",
                (
                    "cp /etc/ssl/certs/ca-certificates.crt /merged/ca-bundle.crt && "
                    f"if [ -f /org-ca/{_trust_bundle_key} ]; then "
                    f"cat /org-ca/{_trust_bundle_key} >> /merged/ca-bundle.crt; fi"
                ),
            ],
            "volumeMounts": [
                {"name": "org-ca", "mountPath": "/org-ca", "readOnly": True},
                {"name": "ca-merged", "mountPath": "/merged"},
            ],
        },
    ]
    spawner.environment = {
        **spawner.environment,
        "REQUESTS_CA_BUNDLE": _MERGED_CA_PATH,
        "SSL_CERT_FILE": _MERGED_CA_PATH,
        "NODE_EXTRA_CA_CERTS": _MERGED_CA_PATH,
        "CURL_CA_BUNDLE": _MERGED_CA_PATH,
        "GIT_SSL_CAINFO": _MERGED_CA_PATH,
    }


# ---------------------------------------------------------------------------
# Environment variables
# ---------------------------------------------------------------------------
# Start with extraEnv from values.yaml so deployers can inject env vars
# (e.g. MLFLOW_TRACKING_URI) without modifying this config file.
env = dict(get_config("singleuser.extraEnv", {}))
env["HOME"] = "/home/jovyan"

# The Nebi team server (nebari-nebi-pack), when one is deployed. The user's
# Nebi is connected to it for them, with the Keycloak sign-in they already
# gave JupyterHub: images/nebi/bin/nebi-autoconnect connects with a token
# from NEBI_SERVER_TOKEN_HELPER, and nebi runs the same helper whenever the
# token is about to expire (see 04-nebi-server-token.py for the hub's side).
_NEBI_TOKEN_HELPER = "/usr/local/bin/nebi-server-token"
nebi_remote_url = get_chart_config("nebi-remote-url")
if nebi_remote_url:
    env["NEBARI_NEBI_SERVER_URL"] = nebi_remote_url
    env["NEBI_SERVER_TOKEN_HELPER"] = _NEBI_TOKEN_HELPER

# Where the Nebi tile and `nebi project create` put new projects: the
# per-user workspace volume.
env["NEBI_PROJECTS_DIR"] = "/var/lib/nebi/workspaces"

# Tell jhub-app-proxy to activate an app's environment with pixi (it looks
# the project up via `nebi workspace list`, which images/nebi/bin/nebi
# answers) instead of conda. Set for every pod rather than only when a Nebi
# server is configured, so apps can also run in the user's local projects.
env["JHUB_APP_ENV_MANAGER"] = "pixi"

# nebi-web answers only requests for its own loopback address unless told
# which origin embeds it. JupyterLab frames it from the hub's public origin,
# and jupyter-server-proxy passes the browser's Host and Origin on unchanged.
_hub_external_host = get_chart_config("external-url")
if _hub_external_host:
    env["NEBI_WEB_ALLOWED_ORIGINS"] = f"https://{_hub_external_host}"

# code-server >= 4.106 exits this many seconds after its last browser
# connection closes. Keyed to singleuserCuller.server.shutdownNoActivityTimeout
# (via _CHART_DERIVED), NOT the hub-level cull.timeout: the hub culler never
# fires while a tab is connected (CHP counts websocket data as route
# activity), so the in-pod timeout is the schedule idle pods actually cull
# on, and a lingering code-server child (tab closed, laptop asleep) should
# die on that same clock (issue #208). Values <= 60 are rejected by
# code-server at startup, so skip them rather than break every pod's VS
# Code; 0 (in-pod culling disabled) lands there too, coherently disabling
# this timer. The value is deployer-supplied and may not parse as an int
# (bad YAML, a stray string); guard the conversion so a bad value just
# disables this feature instead of raising and taking down the whole
# spawner config file.
try:
    _vscode_idle_timeout = int(
        get_chart_config("shutdown-no-activity-timeout", 0) or 0
    )
except (TypeError, ValueError):
    _vscode_idle_timeout = 0
if _vscode_idle_timeout > 60:
    env["CODE_SERVER_IDLE_TIMEOUT_SECONDS"] = str(_vscode_idle_timeout)

# Escape hatch for the interaction-based VS Code idle culling (issue #208).
# The image defaults to the OLD behavior (counting raw proxied traffic as
# activity) when this env var is absent, so chart/image skew fails safe
# (pods over-spend, rather than culling active users with no reporter
# installed). When vscodeActivity.enabled is true (the chart default),
# actively opt the pod into the new behavior by setting the env var to
# "false"; the image's jupyter_server_config.py reads it when building
# c.ServerProxy.servers["vscode"]. When the deployer sets
# vscodeActivity.enabled=false, set nothing so the image's fail-safe
# default (True) applies.
if get_chart_config("vscode-activity-enabled", True):
    env["VSCODE_PROXY_UPDATE_LAST_ACTIVITY"] = "false"

c.KubeSpawner.environment = env


# ---------------------------------------------------------------------------
# Profiles (resource sizing)
# ---------------------------------------------------------------------------
# Each profile maps directly to a KubeSpawner profile_list entry. The
# optional ``slug`` key gives a stable identifier independent of the
# human-facing ``display_name``; kubespawner falls back to slugifying
# ``display_name`` when ``slug`` is omitted.
# ``kubespawner_override`` accepts any valid KubeSpawner trait so deployers
# can add node_selector, image, extra_resource_limits (GPU), etc. without
# code changes. Empty list = no profile selector (single-instance mode).
# Keys used only for group gating; KubeSpawner must never see them. They are
# stripped per user in _filter_profiles because gating is a per-user decision.
# ``image-variant`` is the other chart-only key — it is stripped once at load
# in _resolve_image_variants because its effect (image injection) is the same
# for every user and jhub-apps reads the resolved list too. A future custom key
# belongs in whichever of the two matches how it is evaluated.
_PROFILE_GATING_KEYS = ("access", "groups", "users")


def _get_profile_groups(auth_state):
    """Resolve the user's full Keycloak group list for profile gating.

    Unlike _get_user_groups (shared-storage), this uses the user's COMPLETE
    group list — not the mount-role gated subset and not the shared-storage
    allowlist — so profile visibility does not depend on shared-storage RBAC
    being deployed. Group names are normalised to the leaf segment
    (/projects/foo -> foo) and deduplicated, matching classic Nebari.
    """
    if not auth_state:
        return []
    raw_groups = auth_state.get("groups")
    if raw_groups is None:
        raw_groups = (auth_state.get("oauth_user") or {}).get("groups", [])

    seen = set()
    result = []
    for g in raw_groups or []:
        name = Path(g).name
        if name and name not in seen:
            seen.add(name)
            result.append(name)
    return result


def _get_keycloak_profile_slugs(auth_state):
    """Profile slugs allowed via ``access: keycloak``.

    Read from ``auth_state["allowed_jupyterlab_profiles"]``, which the
    authenticator resolves at login from the user's ``jupyterlab-profiles``
    Keycloak role (its ``profiles`` attribute) on the hub client.
    """
    return (auth_state or {}).get("allowed_jupyterlab_profiles", []) or []


def _profile_username(auth_state):
    """Username matched against a profile's ``users`` list.

    Uses the Keycloak ``preferred_username`` (mirrors classic Nebari) so it
    resolves identically in the spawner and in jhub-apps' fake-spawner path,
    where ``spawner.user.name`` is a Mock rather than a real username.
    """
    oauth_user = (auth_state or {}).get("oauth_user") or {}
    return oauth_user.get("preferred_username") or ""


def _filter_profiles(profiles, groups, username, keycloak_profile_slugs=()):
    """Return the profiles a user may select, stripped of gating-only keys.

    Mirrors classic Nebari's ``access:`` semantics on each profile:
      * ``access: all`` (or omitted) — visible to everyone.
      * ``access: yaml`` — visible only if the user is in the profile's
        ``users`` list or shares one of the profile's ``groups``.
      * ``access: keycloak``: visible only if the profile's ``slug`` is in
        the allow-list granted by the user's ``jupyterlab-profiles`` Keycloak
        role (its ``profiles`` attribute), resolved at login by the
        authenticator and stamped into auth_state.
    """
    group_set = set(groups)
    profile_slug_set = set(keycloak_profile_slugs)
    visible = []
    for profile in profiles:
        access = profile.get("access", "all")
        if access == "yaml":
            in_users = username in set(profile.get("users") or [])
            in_groups = bool(group_set & set(profile.get("groups") or []))
            if not in_users and not in_groups:
                continue
        elif access == "keycloak":
            if profile.get("slug") not in profile_slug_set:
                continue
        elif access != "all":
            # Fail closed on an unrecognized access mode: restricted profiles
            # gate expensive resources, so a typo must hide the profile rather
            # than expose it to everyone.
            log.warning(
                "profiles: hiding %r — unsupported access mode %r "
                "(use 'all', 'yaml', or 'keycloak')",
                profile.get("slug") or profile.get("display_name"),
                access,
            )
            continue
        clean = {k: v for k, v in profile.items() if k not in _PROFILE_GATING_KEYS}
        visible.append(clean)
    return visible


async def _render_profile_list(spawner):
    """Per-user profile_list callable — filters profiles by group membership.

    KubeSpawner (and jhub-apps' server-types endpoint) accept an async callable
    here and invoke it with the spawner at selection time. We resolve the
    user's Keycloak groups from auth_state and return only the profiles they
    are allowed to see, with gating-only keys stripped.
    """
    auth_state = await spawner.user.get_auth_state()
    groups = _get_profile_groups(auth_state)
    username = _profile_username(auth_state)
    keycloak_profile_slugs = _get_keycloak_profile_slugs(auth_state)
    visible = _filter_profiles(_profiles, groups, username, keycloak_profile_slugs)
    log.info(
        "profiles: user %s (groups=%s) sees %d/%d profile(s): %s",
        username, groups, len(visible), len(_profiles),
        [p.get("slug") or p.get("display_name") for p in visible],
    )
    return visible


def _resolve_image_variants(profiles, base_name, base_tag, overrides):
    """Inject a variant of the singleuser image into ``image-variant`` profiles.

    Every jupyterlab image variant (today only ``gpu``) is built from the same
    commit as the CPU image and shares its ``sha-<short>`` tag, so a profile
    marked ``image-variant: gpu`` resolves to
    ``<singleuser.image.name>-gpu:<singleuser.image.tag>`` and stays current
    across pack updates without a hardcoded SHA in the overlay (issue #230).

    Order of precedence for the injected image:
      1. the profile's own ``kubespawner_override.image`` — never touched
      2. ``custom.image-variants.<variant>`` — deployer override, full ref
         (mirrored registries, a variant published elsewhere)
      3. ``<base_name>-<variant>:<base_tag>`` — derived
      4. nothing — ``base_name``/``base_tag`` empty (schema-valid in z2jh);
         the profile falls back to the CPU default image and the hub warns.
    An empty ``image-variant:`` value is stripped without injecting anything
    and warns, since it is almost certainly a mistake.

    The ``image-variant`` key is stripped whatever its value — KubeSpawner
    must never see it. Variant profiles are rebuilt as new dicts; the rest pass
    through by reference. Nothing is mutated — the input list and its dicts are
    left untouched.

    Every degraded path only warns, because raising here would break hub
    startup (and therefore login) for every user. Besides the empty-ref
    fallback above, this covers: ``custom.image-variants`` that is not a
    mapping, or maps a variant to something other than a non-empty string
    (both ignored); an ``image-variants`` key no profile claims (a likely typo
    that would otherwise silently hand the mirrored-registry deployer the
    derived ref); and a profile that also declares ``profile_options.image`` —
    KubeSpawner applies the selected choice's ``kubespawner_override`` AFTER
    the profile-level one and replaces rather than merges, so the choice's
    image silently wins over the injected one at spawn time (while jhub-apps
    still displays the injected one).
    """
    if overrides and not isinstance(overrides, dict):
        log.warning(
            "profiles: custom.image-variants is %s, expected a mapping of "
            "variant -> image ref — ignoring it",
            type(overrides).__name__,
        )
        overrides = {}
    overrides = overrides or {}
    claimed_variants = set()
    resolved = []
    for profile in profiles:
        if "image-variant" not in profile:
            resolved.append(profile)
            continue
        name = profile.get("slug") or profile.get("display_name")
        variant = profile["image-variant"]
        profile = {k: v for k, v in profile.items() if k != "image-variant"}
        if not variant:
            log.warning("profiles: %r has an empty image-variant — no image injected", name)
            resolved.append(profile)
            continue
        claimed_variants.add(variant)
        override = dict(profile.get("kubespawner_override") or {})
        if not override.get("image"):
            image = overrides.get(variant)
            if image and not isinstance(image, str):
                log.warning(
                    "profiles: custom.image-variants.%s is %r, expected an image ref "
                    "string — ignoring it",
                    variant, image,
                )
                image = None
            if not image and base_name and base_tag:
                image = f"{base_name}-{variant}:{base_tag}"
            if image:
                override["image"] = image
                log.info("profiles: %r image-variant %r — injected image %s", name, variant, image)
            else:
                log.warning(
                    "profiles: %r has image-variant %r but no image could be derived "
                    "(singleuser.image.name/tag empty?) and custom.image-variants.%s is "
                    "unset — the profile will spawn the CPU default image",
                    name, variant, variant,
                )
        if "image" in (profile.get("profile_options") or {}):
            log.warning(
                "profiles: %r has image-variant %r but declares profile_options.image; "
                "the selected choice's image overrides the injected one at spawn time — "
                "drop the option or point its choices at the variant image",
                name, variant,
            )
        profile["kubespawner_override"] = override
        resolved.append(profile)
    for unclaimed in sorted(set(overrides) - claimed_variants, key=str):
        log.warning(
            "profiles: custom.image-variants.%s matches no profile's image-variant "
            "(typo?) — variant profiles use the derived ref instead",
            unclaimed,
        )
    return resolved


_profiles = _resolve_image_variants(
    get_config("custom.profiles", []),
    get_config("singleuser.image.name", ""),
    get_config("singleuser.image.tag", ""),
    get_config("custom.image-variants", {}),
)
if _profiles:
    c.KubeSpawner.profile_list = _render_profile_list
    log.info(
        "profiles: loaded %d profile(s): %s",
        len(_profiles),
        [p.get("slug") or p.get("display_name") for p in _profiles],
    )
else:
    log.info("profiles: none configured — single-instance mode")


# ---------------------------------------------------------------------------
# Keycloak token helpers (synchronous, shared)
# ---------------------------------------------------------------------------
# The Nebi server is an OIDC resource server: it takes the access tokens of
# the realm's Keycloak whose `aud` names its client ID, and mints none of its
# own. The hub's Keycloak client carries nebi-pack's audience client scope
# (see templates/nebariapp.yaml), so the user's own access token, refreshed,
# is the credential. These synchronous functions are used by:
#   - 03-nebi-envs.py (jhub-apps calls conda_envs synchronously)
#   - 04-nebi-server-token.py (the hub API a user's pod asks for a token)
#
# Using urllib.request (not Tornado AsyncHTTPClient) so the same code works
# in both sync and async contexts.


def _extract_error_body(exc):
    """Extract HTTP response body from an exception for diagnostic logging.

    urllib.error.HTTPError exposes the body via .read(); other exceptions
    do not.  Returns an empty string if the body cannot be read.
    """
    if hasattr(exc, "read"):
        try:
            return exc.read().decode("utf-8", errors="replace")
        except (AttributeError, OSError):
            pass
    return ""


def _decode_jwt_claims(token):
    """Decode JWT payload without verification, for diagnostic logging only.

    Returns a dict of claims or {} if the token is not a valid JWT.
    """
    import base64
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    try:
        payload = parts[1]
        # Add padding
        payload += "=" * (4 - len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except (ValueError, TypeError):
        return {}


def _log_token_diagnostics(label, token):
    """Log JWT claims relevant to token exchange debugging."""
    claims = _decode_jwt_claims(token)
    if not claims:
        log.warning(
            "nebi-token: %s token is not a JWT (opaque token, len=%d)",
            label, len(token),
        )
        return
    import time
    exp = claims.get("exp", 0)
    now = int(time.time())
    log.info(
        "nebi-token: %s token — iss=%s, aud=%s, azp=%s, exp=%s (%s), sub=%s, scope=%s",
        label,
        claims.get("iss", "<missing>"),
        claims.get("aud", "<missing>"),
        claims.get("azp", "<missing>"),
        exp,
        "EXPIRED" if exp and exp < now else f"valid for {exp - now}s",
        claims.get("sub", "<missing>"),
        claims.get("scope", "<missing>"),
    )


def _sync_refresh_access_token(refresh_token, keycloak_url, hub_client_id, hub_client_secret):
    """Use the refresh token to get a fresh access token from Keycloak.

    Returns the new access token string, or empty string on failure.
    """
    log.info("nebi-token: refreshing access token (url=%s, client_id=%s)", keycloak_url, hub_client_id)
    body = urlencode({
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": hub_client_id,
        "client_secret": hub_client_secret,
    }).encode("utf-8")
    req = Request(
        keycloak_url,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())
            token = data.get("access_token", "")
            if token:
                log.info("nebi-token: refresh succeeded")
                _log_token_diagnostics("refreshed access", token)
            else:
                log.error("nebi-token: refresh response had no access_token (keys: %s)", list(data.keys()))
            return token
    except Exception as exc:
        resp_body = _extract_error_body(exc)
        log.exception(
            "nebi-token FAILED: response=%s (url=%s, client_id=%s)",
            resp_body, keycloak_url, hub_client_id,
        )
        return ""


def _token_audiences(token):
    """The `aud` claim of a JWT as a list; empty when there is none."""
    aud = _decode_jwt_claims(token).get("aud")
    if isinstance(aud, str):
        return [aud]
    return [a for a in aud if isinstance(a, str)] if isinstance(aud, list) else []


def _token_seconds_left(token):
    """Seconds until a JWT's `exp`; 0 when it has none or is not a JWT."""
    import time
    exp = _decode_jwt_claims(token).get("exp")
    if not isinstance(exp, (int, float)):
        return 0
    return exp - time.time()


def nebi_accepts(token, nebi_client_id, min_seconds=60):
    """Whether the Nebi server would take `token` for at least `min_seconds` more.

    Not a verification: the server checks the signature. This only tells a
    usable token from one that has expired or was issued before the hub's
    client carried the audience scope.
    """
    return bool(
        token
        and nebi_client_id in _token_audiences(token)
        and _token_seconds_left(token) > min_seconds
    )


def get_nebi_access_token(refresh_token, access_token, keycloak_url, nebi_cid, hub_cid, hub_secret):
    """Return a Keycloak access token for the user that the Nebi server accepts.

    The stored access token is used while it has time left; otherwise the
    refresh token gets a new one. Returns "" on any failure.
    """
    if nebi_accepts(access_token, nebi_cid):
        return access_token
    if not refresh_token:
        log.warning("nebi-token: the access token is not usable and there is no refresh token")
        return ""
    token = _sync_refresh_access_token(refresh_token, keycloak_url, hub_cid, hub_secret)
    if not token:
        return ""
    if nebi_cid not in _token_audiences(token):
        log.error(
            "nebi-token: the hub's Keycloak token does not name %s in aud (aud=%s). "
            "The hub's Keycloak client %s needs the client scope %s-audience, which "
            "nebi-pack creates and this chart asks for in nebariapp.auth.scopes.",
            nebi_cid, _token_audiences(token), hub_cid, nebi_cid,
        )
        return ""
    return token


# ---------------------------------------------------------------------------
# Nebi in the user's pod (pre-spawn hook)
# ---------------------------------------------------------------------------


# The Secret the hub keeps the seed of every user's Nebi key in, and where a
# pod finds the Kubernetes API's credentials.
_NEBI_SEED_SECRET = "nebi-secrets-seed"
_K8S_SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
_nebi_seed = ""


def _k8s_api(method, path, body=None):
    """Call the Kubernetes API as the hub's service account: (status, JSON body)."""
    import ssl
    from urllib.error import HTTPError

    host = os.environ["KUBERNETES_SERVICE_HOST"]
    if ":" in host:
        host = f"[{host}]"
    port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
    token = Path(_K8S_SA_DIR, "token").read_text().strip()
    request = Request(
        f"https://{host}:{port}{path}",
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    context = ssl.create_default_context(cafile=str(Path(_K8S_SA_DIR, "ca.crt")))
    try:
        with urlopen(request, timeout=10, context=context) as response:
            return response.status, json.loads(response.read() or b"null")
    except HTTPError as e:
        return e.code, None


def _read_or_create_nebi_seed():
    """Read the seed from its Secret in the hub's namespace, creating it once.

    A Secret that exists is never written: a seed that changed would lock
    every user out of what their Nebi stored.
    """
    import base64
    import secrets

    namespace = Path(_K8S_SA_DIR, "namespace").read_text().strip()
    collection = f"/api/v1/namespaces/{namespace}/secrets"
    # Twice: when two hubs start together one creates it and the other reads it.
    for _ in range(2):
        status, found = _k8s_api("GET", f"{collection}/{_NEBI_SEED_SECRET}")
        if status == 200:
            seed = base64.b64decode((found.get("data") or {}).get("seed", "")).decode()
            if len(seed) < 32:
                raise RuntimeError(f"Secret {namespace}/{_NEBI_SEED_SECRET} holds no seed of 32 characters or more")
            return seed
        if status != 404:
            raise RuntimeError(f"reading Secret {namespace}/{_NEBI_SEED_SECRET}: HTTP {status}")
        seed = secrets.token_hex(32)
        status, _created = _k8s_api("POST", collection, {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "Opaque",
            "metadata": {
                "name": _NEBI_SEED_SECRET,
                # No app.kubernetes.io/instance label: Argo CD and Helm must
                # not take this for theirs and prune or replace it.
                "labels": {"app.kubernetes.io/created-by": "jupyterhub"},
                "annotations": {
                    "nebari.dev/description": "Seed of the keys users' Nebi encrypt stored "
                    "credentials with. Deleting or changing it locks every user out of them.",
                },
            },
            "stringData": {"seed": seed},
        })
        if status == 201:
            log.info("nebi: created Secret %s/%s", namespace, _NEBI_SEED_SECRET)
            return seed
        if status != 409:
            raise RuntimeError(f"creating Secret {namespace}/{_NEBI_SEED_SECRET}: HTTP {status}")
    raise RuntimeError(f"Secret {namespace}/{_NEBI_SEED_SECRET} could be neither read nor created")


def _nebi_secrets_seed():
    """The secret every user's Nebi key is derived from, or "" when there is none.

    NEBI_SECRETS_SEED in the hub's environment when a deployer manages it,
    else a Secret the hub creates once in its own namespace. Not one of the
    hub's own keys: the chart generates those when it is rendered, so under
    Argo CD they change at a sync, and Nebi refuses what it stored under
    another key.
    """
    global _nebi_seed
    if not _nebi_seed:
        seed = os.environ.get("NEBI_SECRETS_SEED", "")
        if seed and len(seed) < 32:
            log.error("nebi: NEBI_SECRETS_SEED is shorter than 32 characters, not used")
            return ""
        try:
            _nebi_seed = seed or _read_or_create_nebi_seed()
        except Exception:
            log.exception("nebi: no seed for users' Nebi keys")
            return ""
    return _nebi_seed


def _nebi_secrets_key(username):
    """The key a user's Nebi encrypts its stored credentials with, or "".

    A pod has no keyring, so Nebi keeps the server token and registry
    credentials in a file in the user's home, encrypted with NEBI_SECRETS_KEY.
    The key must be the same at every spawn: Nebi refuses a file written
    with another key. So it is derived from a seed that never changes
    (_nebi_secrets_seed) and the user's name. It protects the file at rest;
    inside the pod the user can read both, as they can any credential of
    their own.
    """
    import hashlib
    import hmac

    seed = _nebi_secrets_seed()
    if not seed:
        return ""
    return hmac.new(seed.encode(), f"nebi-secrets:{username}".encode(), hashlib.sha256).hexdigest()


def _nebi_pre_spawn_hook(spawner):
    """Give the pod what its Nebi needs to hold credentials, and an app its environment.

    Nothing is fetched here: the pod asks the hub for the user's token itself
    (NEBI_SERVER_TOKEN_HELPER), when it starts and whenever the token is
    about to expire. Non-fatal: if any step fails, the pod still spawns.
    """
    try:
        secrets_key = _nebi_secrets_key(spawner.user.name)
        if secrets_key:
            spawner.environment = {**spawner.environment, "NEBI_SECRETS_KEY": secrets_key}
        else:
            log.warning(
                "nebi: no seed to derive NEBI_SECRETS_KEY from; Nebi for %s cannot "
                "store its server connection or registry credentials", spawner.user.name,
            )

        if not _nebi_server_configured:
            return

        # If a Nebi project is selected (via the jhub-apps environment
        # selector), import it from the server into the pod's own directory.
        project = getattr(spawner, "user_options", {}).get("conda_env", "")
        if not project:
            return
        if "{" in project or "}" in project:
            log.warning("nebi: project name %r for %s has a brace, ignoring", project, spawner.user.name)
            return
        log.info(
            "Adding nebi-import init container for project %s (user %s)",
            project, spawner.user.name,
        )
        _add_workspace_build_container(
            spawner,
            name="nebi-import",
            fetch=_IMPORT_SERVER_PROJECT,
            env={
                "WORKSPACE_NAME": project,
                "NEBARI_NEBI_SERVER_URL": nebi_remote_url,
                "NEBI_SERVER_TOKEN_HELPER": _NEBI_TOKEN_HELPER,
                # What the helper asks the hub with: this server's own token,
                # which JupyterHub made before this hook runs.
                "JUPYTERHUB_API_URL": spawner.hub.api_url,
                "JUPYTERHUB_API_TOKEN": spawner.api_token,
            },
        )
    except Exception:
        log.exception("Nebi setup failed for %s (pod will still spawn)", spawner.user.name)


# Connects the app pod's own Nebi to the server as the user, and imports the
# selected project into the current directory under the server's name, the
# name jhub-app-proxy looks up. No braces: KubeSpawner runs str.format over it
# (see _add_workspace_build_container).
_IMPORT_SERVER_PROJECT = (
    f'{_NEBI_TOKEN_HELPER} | nebi server connect "$NEBARI_NEBI_SERVER_URL" --token-stdin && '
    'nebi import --from-server "$WORKSPACE_NAME" --path .'
)


# ---------------------------------------------------------------------------
# An app's own copy of its workspace
# ---------------------------------------------------------------------------
# A jhub-apps app runs in the environment of the Nebi workspace picked for it.
# The app pod never shares that environment, or a nebi database, with the
# user's other pods: it gets the workspace's pixi.toml and pixi.lock into an
# emptyDir of its own and builds the environment there. What crosses between
# pods is the lockfile; nothing about the result depends on those pods sharing
# a node, a volume that attaches to one node, or a SQLite file.

_NEBI_ENV_DIR = "/tmp/nebi-env"
_NEBI_ENV_WORKSPACE = f"{_NEBI_ENV_DIR}/workspace"


def _add_workspace_build_container(spawner, name, fetch, env, mounts=()):
    """Add an init container that fetches one workspace and builds its environment.

    `fetch` is a shell command, run in the empty workspace directory, that
    puts pixi.toml and pixi.lock there and makes the directory a Nebi project
    of the pod's own Nebi. Anything chosen by the user reaches it through `env`, never as part
    of the command text. The environment is installed here so jhub-app-proxy's
    `pixi run` does not have to build it inside the app's ready-check window.

    KubeSpawner runs `str.format` over every string of an init container to
    expand `{username}` and friends, so neither `fetch` nor an `env` value may
    contain a brace: an unknown field fails the whole spawn with a KeyError.

    Not fatal: if any step fails the pod still starts, and jhub-app-proxy
    reports that it ran the app without the environment.
    """
    _use_private_nebi_env_dir(spawner)

    container_env = {
        "HOME": _NEBI_ENV_DIR,
        "NEBI_DATA_DIR": _NEBI_ENV_DIR,
        "NEBI_SECRETS_KEY": spawner.environment["NEBI_SECRETS_KEY"],
        **env,
    }
    container_mounts = [{"name": "nebi-env", "mountPath": _NEBI_ENV_DIR}, *mounts]
    if any(volume["name"] == "nebi-bin" for volume in spawner.volumes):
        container_mounts.append(dict(_NEBI_BIN_MOUNT))
    trust_env, trust_mounts = _org_ca_for_init_container()
    container_env.update(trust_env)
    container_mounts += trust_mounts

    spawner.init_containers = list(spawner.init_containers) + [{
        "name": name,
        "image": spawner.image,
        "workingDir": _NEBI_ENV_WORKSPACE,
        "command": ["/bin/sh", "-c", _workspace_build_script(fetch)],
        "env": [{"name": key, "value": value} for key, value in container_env.items()],
        "volumeMounts": container_mounts,
    }]


def _use_private_nebi_env_dir(spawner):
    """Give the app pod its own emptyDir for the workspace and nebi database.

    NEBI_DATA_DIR points every nebi process in the pod, jhub-app-proxy's
    project lookup included, at the database in that directory. It lives as
    long as the pod, so the key for what it stores is the pod's own, not the
    user's (_nebi_secrets_key): the app holds nothing of the user's home.
    """
    import secrets
    spawner.volumes = list(spawner.volumes) + [{"name": "nebi-env", "emptyDir": {}}]
    spawner.volume_mounts = list(spawner.volume_mounts) + [
        {"name": "nebi-env", "mountPath": _NEBI_ENV_DIR},
    ]
    spawner.environment = {
        **spawner.environment,
        "NEBI_DATA_DIR": _NEBI_ENV_DIR,
        "NEBI_SECRETS_KEY": secrets.token_hex(32),
    }


def _org_ca_for_init_container():
    """Return the (env, volume mounts) an init container needs to trust the org CA.

    Empty when the org CA bundle is not enabled. When it is, the container's
    own egress (`nebi import` over HTTPS, `pixi install` from PyPI/conda) goes
    through the inspecting proxy too. _setup_trust_bundle ran first (see
    _pre_spawn_hook ordering), so the ca-merged volume exists and
    merge-ca-bundle precedes this in init-container order, leaving the merged
    file ready to mount.
    """
    if not _trust_bundle_enabled:
        return {}, []
    env = {
        "REQUESTS_CA_BUNDLE": _MERGED_CA_PATH,
        "SSL_CERT_FILE": _MERGED_CA_PATH,
        "NODE_EXTRA_CA_CERTS": _MERGED_CA_PATH,
        "CURL_CA_BUNDLE": _MERGED_CA_PATH,
        "GIT_SSL_CAINFO": _MERGED_CA_PATH,
    }
    return env, [{"name": "ca-merged", "mountPath": "/etc/ssl/certs-extra"}]


def _workspace_build_script(fetch):
    """The init container's shell script: fetch the workspace, then install it."""
    return (
        f"mkdir -p {_NEBI_ENV_WORKSPACE} && cd {_NEBI_ENV_WORKSPACE} && "
        f"{fetch} && "
        "pixi install && "
        # Nebi's own files, not the environment: the app's container may run
        # as another user than this one.
        f"for f in {_NEBI_ENV_DIR}/* {_NEBI_ENV_DIR}/.[!.]*; do "
        f'if [ -e "$f" ] && [ "$f" != {_NEBI_ENV_WORKSPACE} ]; then chmod -R a+rwX "$f"; fi; '
        "done || "
        "echo \"WARNING: could not prepare the environment for $WORKSPACE_NAME\""
    )


# With a Nebi server the environment selector offers the server's projects,
# by name. With none it offers the user's own projects, each as the directory
# that holds its pixi.toml (see 03-nebi-envs.py, which shares these switches).
_nebi_server_configured = bool(nebi_remote_url and get_chart_config("nebi-internal-url"))
_local_nebi_workspaces = not get_chart_config("nebi-internal-url")

# Where a user's workspaces can live: the home, and the workspace volume the
# Nebi tile in JupyterLab creates them on.
_LOCAL_WORKSPACE_ROOTS = ("/home/jovyan/", "/var/lib/nebi/workspaces/")


def _local_workspace_dir(selection):
    """Return `selection` if it is a directory path inside the user's own storage, else "".

    Braces are refused too: the path travels in the init container's
    environment, and KubeSpawner would expand them as a template.
    """
    path = posixpath.normpath(selection or "")
    if path != selection or not path.startswith(_LOCAL_WORKSPACE_ROOTS):
        return ""
    if "{" in path or "}" in path:
        return ""
    return path


# Copies the selected project's two files into the app's own directory and
# makes the copy a project of the pod's Nebi under the selection's last path
# segment, the name jhub-app-proxy looks up. `pixi lock` writes the lockfile
# when the source has none and leaves an up-to-date one alone; Nebi adopts a
# directory only with a lockfile that matches its manifest. No braces:
# KubeSpawner runs str.format over it (see _add_workspace_build_container).
_COPY_LOCAL_WORKSPACE = (
    'cp "$WORKSPACE_DIR/pixi.toml" . && '
    'if [ -f "$WORKSPACE_DIR/pixi.lock" ]; then cp "$WORKSPACE_DIR/pixi.lock" .; fi && '
    "pixi lock && "
    'nebi project create "$WORKSPACE_NAME" --adopt . --description "App environment"'
)


def _add_local_workspace_container(spawner):
    """Build the app's environment from the user's own workspace, if one is selected.

    The selection is the workspace's directory. Only its pixi.toml and
    pixi.lock are read, from volumes mounted read-only.
    """
    selection = getattr(spawner, "user_options", {}).get("conda_env", "")
    if not selection:
        return
    workspace_dir = _local_workspace_dir(selection)
    if not workspace_dir:
        log.warning(
            "local workspace %r for %s is not a directory in the user's storage, ignoring",
            selection, spawner.user.name,
        )
        return

    log.info(
        "Adding nebi-local-workspace init container for %s (user %s)",
        workspace_dir, spawner.user.name,
    )
    _add_workspace_build_container(
        spawner,
        name="nebi-local-workspace",
        fetch=_COPY_LOCAL_WORKSPACE,
        env={
            "WORKSPACE_DIR": workspace_dir,
            "WORKSPACE_NAME": posixpath.basename(workspace_dir),
        },
        mounts=_read_only_workspace_sources(spawner),
    )


def _read_only_workspace_sources(spawner):
    """Mount the volumes a local workspace can live on, read-only, at their usual paths."""
    sources = [{"name": "home", "mountPath": "/home/jovyan", "readOnly": True}]
    if any(volume["name"] == "nebi-workspaces" for volume in spawner.volumes):
        sources.append(
            {"name": "nebi-workspaces", "mountPath": "/var/lib/nebi/workspaces", "readOnly": True}
        )
    return sources


# ---------------------------------------------------------------------------
# Shared storage hook helpers
# ---------------------------------------------------------------------------

def _get_user_groups(auth_state):
    """Extract and filter user groups from auth_state.

    Source priority:
      1. ``auth_state["groups_with_permission_to_mount"]`` if present —
         this is the role-gated subset stamped by KeyCloakOAuthenticator
         when RBAC is enabled. Being in 10 KC groups should NOT mean
         mounting 10 shared dirs; only those holding the
         ``shared-directory-mount`` role on the hub client get to mount.
      2. ``auth_state["groups"]`` — the user's full group list, used as
         a fallback for clusters that have not yet deployed the RBAC
         bootstrap (legacy / chart-default behaviour).

    Then applies the chart's static allowlist, Path(g).name normalisation
    (so /projects/myproj → myproj), and dedup.

    Note: does NOT fall back to spawner.user.groups — accessing that
    SQLAlchemy relationship from an async hook causes
    DetachedInstanceError.
    """
    raw_groups = []
    if auth_state:
        if "groups_with_permission_to_mount" in auth_state:
            raw_groups = auth_state["groups_with_permission_to_mount"]
            log.debug(
                "shared-storage: role-gated groups from auth_state: %s",
                raw_groups,
            )
        else:
            raw_groups = auth_state.get("groups", [])
            log.debug(
                "shared-storage: fallback groups from auth_state (no RBAC filter): %s",
                raw_groups,
            )
    else:
        log.debug("shared-storage: no auth_state (DummyAuthenticator?), groups will be empty")

    if shared_storage_groups_allowlist:
        before = raw_groups
        raw_groups = [g for g in raw_groups if g in shared_storage_groups_allowlist]
        log.debug(
            "shared-storage: allowlist %s filtered %s → %s",
            shared_storage_groups_allowlist, before, raw_groups,
        )

    seen = set()
    result = []
    for g in raw_groups:
        name = Path(g).name
        if not name:
            log.debug("shared-storage: skipping empty group name from %r", g)
            continue
        if name in seen:
            log.debug("shared-storage: deduplicating group %r (already have it)", name)
            continue
        seen.add(name)
        result.append(name)

    log.info("shared-storage: resolved groups for user: %s", result)
    return result


async def _setup_shared_storage(spawner, groups):
    """Add per-group volume mounts and a single init container for shared directories.

    Creates /shared/<group> on the PVC with:
    - chown 0:100 so group owner is GID 100 (users), matching pod fs_gid
    - chmod 2775 (rwxrwsr-x) so group has write and setgid propagates GID to new files
    Combined with the server's umask 0002 (see c.KubeSpawner.cmd), new files
    are group-writable (664/775).
    """
    log.info(
        "shared-storage: setting up PVC mounts for user %s, groups: %s",
        spawner.user.name, groups,
    )
    for group in groups:
        spawner.volume_mounts = list(spawner.volume_mounts) + [{
            "mountPath": f"{shared_storage_mount_prefix}/{group}",
            "name": "shared",
            "subPath": f"shared/{group}",
        }]
        log.debug("shared-storage: added volume mount for group %r", group)

    # chown 0:100 sets GID 100 (users group) as owner, matching the pod's fs_gid=100.
    # chmod 2775: group has rwx + setgid bit so new files inherit GID 100.
    mkdir_cmds = " && ".join([
        f"mkdir -p /mnt/shared/{g} && chown 0:100 /mnt/shared/{g} && chmod 2775 /mnt/shared/{g}"
        for g in groups
    ])
    spawner.init_containers = list(spawner.init_containers) + [{
        "name": "initialize-shared-mounts",
        "image": "busybox:1.31",
        "command": ["sh", "-c", mkdir_cmds],
        "securityContext": {"runAsUser": 0},
        "volumeMounts": [
            {
                "mountPath": f"/mnt/shared/{g}",
                "name": "shared",
                "subPath": f"shared/{g}",
            }
            for g in groups
        ],
    }]
    log.info(
        "shared-storage: added initialize-shared-mounts init container for groups: %s",
        groups,
    )


def _generate_nss_files(username, uid=1000, gid=1000):
    """Generate /tmp/passwd and /tmp/group content for libnss_wrapper.

    Maps uid 1000 to the real username so whoami/id show the correct name.
    Home dir is /home/jovyan to match the actual PVC mount point.
    GID 1000 (jovyan) matches the pod's primary GID from the container image.
    GID 100 (users) is included as a supplemental group for shared dir access.
    Additional supplemental GIDs suppress 'missing GID' warnings at startup.
    """
    passwd = f"{username}:x:{uid}:{gid}:{username}:/home/jovyan:/bin/bash"
    additional_gids = [4, 20, 24, 25, 27, 29, 30, 44, 46]
    group_lines = [
        f"jovyan:x:{gid}:",    # primary group — matches pod securityContext GID 1000
        "users:x:100:",         # supplemental — needed for shared dir write access
    ] + [f"nogroup{g}:x:{g}:" for g in additional_gids]
    return passwd, "\n".join(group_lines)


async def _setup_nss_wrapper(spawner, username, groups):
    """Configure libnss_wrapper so whoami/id report the real username.

    Sets LD_PRELOAD and the NSS_WRAPPER_* paths so getpwuid/getgrgid resolve
    against the generated /tmp/passwd and /tmp/group.
    The postStart hook writes both files with printf and preserves other
    lifecycle hooks.

    For users with a shared mount, the hook moves any local file or directory
    at ~/shared to a unique ~/shared-local.XXXXXX/shared on the private home
    volume before linking ~/shared to the mount prefix. If creating the backup
    directory or moving the original fails, startup stops before linking.

    With sharing disabled, the hook creates local ~/shared/<group> directories.
    With no eligible groups, it only removes a stale ~/shared symlink.
    """
    log.info(
        "nss-wrapper: configuring for user %s (groups=%s, shared_storage=%s)",
        username, groups, shared_storage_enabled,
    )

    etc_passwd, etc_group = _generate_nss_files(username)
    log.debug("nss-wrapper: passwd entry: %s", etc_passwd)

    spawner.environment = {
        **spawner.environment,
        "LD_PRELOAD": "libnss_wrapper.so",
        "NSS_WRAPPER_PASSWD": "/tmp/passwd",
        "NSS_WRAPPER_GROUP": "/tmp/group",
    }
    log.debug("nss-wrapper: LD_PRELOAD and NSS_WRAPPER_* set in spawner environment")

    # Use printf instead of echo '...' to safely handle special characters in
    # usernames (e.g. '@', colons) without shell quoting issues. /tmp/group
    # is multi-line: pass each entry as a separate printf argument so
    # `'%s\n'` is reused per arg and produces real newlines between entries.
    # A single-arg `printf '%s\n' 'a\nb\nc'` would NOT split — the inner
    # `\n` is a literal backslash-n inside a single-quoted shell string,
    # libnss_wrapper would see one malformed group entry, and getgrgid()
    # would fail for every supplementary GID.
    etc_group_lines = etc_group.split("\n")
    nss_cmds = [
        f"printf '%s\\n' {etc_passwd!r} > /tmp/passwd",
        "printf '%s\\n' "
        + " ".join(repr(line) for line in etc_group_lines)
        + " > /tmp/group",
    ]

    # Install the bundled VS Code activity-reporter extension (issue #208)
    # into the user's PVC-backed extensions dir. Runs every spawn:
    # idempotent, and --force re-installs on image upgrades (new vsix
    # version). Wrapped in { ... || true; } so an install failure neither
    # CrashLoops the pod nor (via `&&`/`||` left-associativity) masks a
    # failure of the preceding nss-wrapper commands. Silent breakage is
    # covered by the e2e extension-installed test. `timeout 60` bounds a
    # hung install (e.g. a wedged extensions-dir mount) so it can't stall
    # pod startup; timeout(1) is coreutils, present in the ubuntu base
    # image. `${CODE_EXTENSIONSDIR:+--extensions-dir "$CODE_EXTENSIONSDIR"}`
    # mirrors the --extensions-dir flag the vscode proxy entry
    # (images/nebi/jupyter_server_config.py) passes when CODE_EXTENSIONSDIR
    # is set, keeping the install location in sync with where code-server
    # actually reads extensions from.
    nss_cmds.append(
        '{ timeout 60 code-server --install-extension '
        '/opt/code-server-extensions/nebari-activity-reporter.vsix '
        '${CODE_EXTENSIONSDIR:+--extensions-dir "$CODE_EXTENSIONSDIR"} '
        '--force || true; }'
    )

    # The home PVC persists across spawns. A previous spawn with sharing
    # disabled may have created real group directories full of private files.
    # Only discard symlinks, including dangling ones after group access ends.
    REMOVE_SYMLINK_ONLY = (
        "[ -L /home/jovyan/shared ] && rm /home/jovyan/shared; true"
    )
    if groups and shared_storage_enabled:
        log.debug("nss-wrapper: symlinking ~/shared → %s (PVC-backed)", shared_storage_mount_prefix)
        # Keep conflicting files or directories on the same home PVC. A
        # unique private parent avoids clobbering backups from earlier toggles.
        nss_cmds.append(
            """if [ ! -L /home/jovyan/shared ] && [ -e /home/jovyan/shared ]; then
                if ! backup=$(mktemp -d /home/jovyan/shared-local.XXXXXX) ||
                   ! mv /home/jovyan/shared "$backup/"; then
                    [ -z "$backup" ] || rmdir "$backup"
                    echo "Cannot preserve local ~/shared. Refusing to replace it." >&2
                    exit 1
                fi
            fi"""
        )
        nss_cmds.append(f"ln -sfn {shlex.quote(shared_storage_mount_prefix)} /home/jovyan/shared")
    elif groups:
        log.debug("nss-wrapper: creating local ~/shared/<group> dirs (no PVC): %s", groups)
        nss_cmds.append(REMOVE_SYMLINK_ONLY)
        nss_cmds.append("mkdir -p /home/jovyan/shared")
        for group in groups:
            nss_cmds.append(f"mkdir -p /home/jovyan/shared/{group}")
    else:
        log.debug("nss-wrapper: no groups — clearing any stale symlink")
        nss_cmds.append(REMOVE_SYMLINK_ONLY)

    # Merge into existing lifecycle_hooks rather than replacing, so other
    # hooks (e.g. from future jhub-apps versions) are not silently overwritten.
    existing = dict(getattr(spawner, "lifecycle_hooks", None) or {})
    if "postStart" in existing:
        log.warning(
            "nss-wrapper: existing postStart lifecycle hook found for %s — overwriting",
            username,
        )
    spawner.lifecycle_hooks = {
        **existing,
        "postStart": {"exec": {"command": ["/bin/sh", "-c", " && ".join(nss_cmds)]}},
    }
    log.info("nss-wrapper: postStart lifecycle hook registered for %s", username)


# ---------------------------------------------------------------------------
# Workspace PVC helper
# ---------------------------------------------------------------------------

async def _ensure_workspace_pvc(spawner):
    """Create a per-user RWO PVC for nebi workspaces if it doesn't exist.

    KubeSpawner only manages one PVC natively (the home directory).  We
    create the second PVC here via the Kubernetes API, mirroring the same
    retry logic KubeSpawner uses internally.
    """
    username = spawner.user.name
    safe_chars = set(string.ascii_lowercase + string.digits)
    slug = escapism.escape(username, safe=safe_chars, escape_char='-').lower()
    pvc_name = f"nebi-workspaces-{slug}"
    namespace = spawner.namespace

    storage_class = get_config("custom.workspace-storage-class", "") or None
    storage_capacity = get_config("custom.workspace-storage-capacity", "20Gi")

    pvc = make_pvc(
        name=pvc_name,
        storage_class=storage_class,
        access_modes=["ReadWriteOnce"],
        selector=None,
        storage=storage_capacity,
        labels={
            "app": "nebi-workspaces",
            "hub.jupyter.org/username": slug,
        },
    )

    try:
        await spawner.api.create_namespaced_persistent_volume_claim(
            namespace=namespace,
            body=pvc,
        )
        log.info("Created workspace PVC %s in namespace %s", pvc_name, namespace)
    except ApiException as exc:
        if exc.status == 409:
            log.info("Workspace PVC %s already  exists", pvc_name)
        else:
            log.error("Failed to create workspace PVC %s: %s", pvc_name, exc)
            raise

    return pvc_name


# ---------------------------------------------------------------------------
# Pre-spawn hook orchestrator
# ---------------------------------------------------------------------------
# Chains the independent concerns: 
# 1. Nebi (credentials key, app environment)
# 2. workspace PVC
# 3. Resolve groups
# 5. shared storage mounts
# 4. NSS wrapper setup
# 
# Each is implemented as its own focused function above. The orchestrator always
# runs so NSS wrapper is active even without Nebi/shared.

log.info(
    "pre-spawn: Nebi server configured=%s, shared storage enabled=%s, mount prefix=%s",
    _nebi_server_configured, shared_storage_enabled, shared_storage_mount_prefix,
)


async def _pre_spawn_hook(spawner):
    """Orchestrate all pre-spawn setup: Nebi, shared storage, NSS wrapper."""
    username = spawner.user.name
    log.info("pre-spawn: starting hook for user %s", username)

    auth_state = await spawner.user.get_auth_state()
    if not auth_state:
        log.warning("pre-spawn: no auth_state for %s (DummyAuthenticator or auth state disabled)", username)
    else:
        log.debug("pre-spawn: auth_state keys for %s: %s", username, list(auth_state.keys()))

    # Expose PREFERRED_USERNAME for the singleuser pod (matches classic
    # nebari's 02-spawner.get_username_hook). The terminal prompt and any
    # downstream tooling read this env var.
    oauth_user = (auth_state or {}).get("oauth_user") or {}
    preferred_username = oauth_user.get("preferred_username") or username
    spawner.environment = {**spawner.environment, "PREFERRED_USERNAME": preferred_username}

    # 1. Enterprise CA bundle (non-fatal). Off by default; on only when the
    #    cluster runs trust-manager and the deployer/operator enables it. Runs
    #    BEFORE the Nebi step so the merge-ca-bundle init container is appended
    #    (and thus executes) before nebi-import, and so the ca-merged volume
    #    exists when nebi-import mounts it. The non-fatal guard lives here at the
    #    call site (unlike Nebi, which guards inside _nebi_pre_spawn_hook) since
    #    _setup_trust_bundle is synchronous.
    if _trust_bundle_enabled:
        try:
            _setup_trust_bundle(spawner)
            log.info("trust-bundle: CA merge configured for %s", username)
        except Exception:
            log.exception(
                "trust-bundle: setup FAILED for %s (pod will still spawn)", username,
            )
    else:
        log.debug("trust-bundle: disabled, skipping CA merge for %s", username)

    # 2. Nebi: the key for its stored credentials, and the import of an
    #    app's server project (non-fatal)
    _nebi_pre_spawn_hook(spawner)

    # 2. Workspace PVC — per-user RWO (non-fatal)
    log.debug("pre-spawn: ensuring workspace PVC for %s", username)
    try:
        workspace_pvc_name = await _ensure_workspace_pvc(spawner)
        workspaces_volume = {
            "name": "nebi-workspaces",
            "persistentVolumeClaim": {"claimName": workspace_pvc_name},
        }
        workspaces_volume_mount = {
            "name": "nebi-workspaces",
            "mountPath": "/var/lib/nebi/workspaces",
        }
        log.info("pre-spawn: workspace PVC %s configured for %s", workspace_pvc_name, username)
    except Exception:
        log.exception("pre-spawn: workspace PVC setup FAILED for %s", username)
        workspaces_volume = workspaces_volume_mount = None
    if workspaces_volume is not None:
        spawner.volumes.append(workspaces_volume)
    if workspaces_volume_mount is not None:
        spawner.volume_mounts.append(workspaces_volume_mount)

    # 2b. No Nebi server: an app builds its environment from the user's own
    #     workspace (non-fatal). After the workspace PVC, which it may read.
    if _local_nebi_workspaces:
        try:
            _add_local_workspace_container(spawner)
        except Exception:
            log.exception(
                "pre-spawn: local workspace setup FAILED for %s (pod will still spawn)", username,
            )

    # 3. Resolve groups from auth_state (stored by KeyCloakOAuthenticator)
    groups = _get_user_groups(auth_state)
    log.info("pre-spawn: user %s resolved groups: %s", username, groups)

    # 4. Shared group directory PVC mounts (only when RWX PVC is configured)
    if shared_storage_enabled:
        if groups:
            log.info("pre-spawn: setting up shared storage mounts for %s", username)
            try:
                await _setup_shared_storage(spawner, groups)
                log.info("pre-spawn: shared storage mounts configured for %s", username)
            except Exception:
                log.exception(
                    "pre-spawn: shared storage setup FAILED for %s (pod will still spawn)",
                    username,
                )
        else:
            log.info(
                "pre-spawn: shared storage enabled but user %s has no groups — skipping PVC mounts",
                username,
            )
    else:
        log.debug("pre-spawn: shared storage disabled, skipping PVC mounts for %s", username)

    # 5. NSS wrapper — always runs; independently guarded so shared storage
    #    failures never prevent whoami/id from showing the real username
    log.debug("pre-spawn: running NSS wrapper setup for %s", username)
    try:
        await _setup_nss_wrapper(spawner, username, groups)
        log.info("pre-spawn: NSS wrapper configured for %s", username)
    except Exception:
        log.exception("pre-spawn: NSS wrapper setup FAILED for %s", username)

    log.info("pre-spawn: hook complete for user %s", username)


c.KubeSpawner.pre_spawn_hook = _pre_spawn_hook
