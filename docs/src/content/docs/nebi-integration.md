---
title: Nebi integration
description: Wiring the Nebi environment manager into JupyterHub — images, OIDC clients, the single sign-in, and jhub-apps.
---

[Nebi](https://github.com/nebari-dev/nebi) is the environment manager users reach from
inside JupyterLab. It has two parts:

- **The Nebi team server** runs as its own service (`nebi-pack`, in its own namespace). It
  holds the projects a team shares, their versions, and who may see them.
- **The Nebi client** runs in every user's JupyterLab pod: `nebi-web`, the app behind the
  Nebi tile, and the `nebi` CLI. It builds environments with pixi on the user's own
  storage, and pushes to and pulls from the team server.

This chart ships the client into every user pod and connects it to the team server as the
user, with the sign-in the user already gave JupyterHub. There is no second sign-in.

This page is the administrator's side. For what users *do* with it once it works, see the
Nebi in JupyterLab page added by
[PR #204](https://github.com/nebari-dev/data-science-pack/pull/204).

:::note[Nebi is not NebariApp]
Similar names, unrelated things. **Nebi** is the environment manager described here.
**NebariApp** is the CRD the operator reconciles into routing and auth — see
[NebariApp Integration](/nebariapp-integration/).
:::

:::caution[This is Nebi's UX rework]
The chart pins a build of Nebi's `ux-rework-dev` branch, which has no release yet. The
client and the server from before the rework do not talk to those after it: deploy
[nebi-pack](https://github.com/nebari-dev/nebi-pack) from its matching branch.
:::

## What has to exist

1. **nebi-pack deployed**, in its own namespace (`nebi` by default), from
   [nebi-pack](https://github.com/nebari-dev/nebi-pack).
2. **The Nebi server's Keycloak client and its audience scope**, which nebi-pack registers
   in the realm with a post-install Job.
3. **Network reachability** — the hub must reach Nebi in-cluster, and user pods must reach
   it through the gateway.

This chart contributes the third and the wiring; it does not deploy Nebi itself.

## Minimum configuration

With `keycloak.hostname` set and nebi-pack installed under its default release name and
namespace, nothing else is required. The defaults derive:

| Value | Derived as |
|---|---|
| `nebi.remoteURL` | `https://<subdomains.nebi>.<base domain>` |
| `nebi.internalURL` | `http://nebi-pack-nebari-nebi-pack.<nebi.namespace>.svc.cluster.local` |
| Nebi OIDC client ID | `<nebi.namespace>-<nebi.releaseName>-nebari-nebi-pack-public` |
| Nebi audience scope | `<Nebi OIDC client ID>-audience` |
| Hub OIDC client ID | `jupyterhub-<release>-<chart>` |

Override any of them when your layout differs:

```yaml
nebi:
  namespace: nebi
  releaseName: nebi-pack
  remoteURL: https://nebi.example.com
  internalURL: http://nebi-pack-nebari-nebi-pack.nebi.svc.cluster.local
  audienceScope: ""   # default: <client ID>-audience
  port: 8460
```

:::caution[The derived client ID follows nebi-pack's namespace and *release* name]
`nebi.releaseName` is not this chart's release name — it is the Helm release nebi-pack was
installed under. Install nebi-pack under another name or namespace and these must match,
or set `jupyterhub.custom.nebi-client-id` to the client ID nebi-pack reports at
`<nebi URL>/api/v1/auth/config`. With a wrong client ID the hub hands out no token, and
its log says which audience the token has.
:::

## How the client reaches user pods

An init container copies `nebi` and `nebi-web` out of `nebi.image` into an `emptyDir`
mounted at `/opt/nebi/bin` in the user pod. The JupyterLab image has a copy of both baked
in too, which runs only when the init container is turned off.

That means the Nebi version is a deploy-time decision:

```yaml
nebi:
  image:
    repository: quay.io/nebari/nebi-web
    tag: "sha-456fc77"
    pullPolicy: IfNotPresent
```

Leaving `tag` empty disables the init container, and the copies baked into the JupyterLab
image run. It is pinned per chart release (`scripts/bump_image_tags.py` only handles the
JupyterLab images), so override it to test a PR build or to roll forward between chart
releases. Keep it on the same Nebi build as the server nebi-pack deploys.

The `nebi` on `PATH` (`/usr/local/bin/nebi`) is a small launcher from the JupyterLab
image. It runs the real CLI, and answers one command itself: `nebi workspace list --json`,
which `nb_nebi_kernels` and `jhub-app-proxy` still call and which the reworked CLI no
longer has. It prints the project list in the shape those two read.

The Nebi tile runs `nebi-web` behind `jupyter-server-proxy` at `<user URL>/nebi/`. The
proxy adds `nebi-web`'s session token to every request and passes the browser's `Host`
and `Origin` on unchanged; the spawner tells `nebi-web` the hub's public origin
(`NEBI_WEB_ALLOWED_ORIGINS`), which is the one origin it then accepts. `jupyterlab-launchpad`
listens for `nebi:job-completed` from it to refresh the kernel list as soon as an
environment is built.

## One sign-in

The Nebi server is an OIDC resource server: it accepts the access tokens of the realm's
Keycloak whose `aud` names its client, and issues none of its own. So the token JupyterHub
already holds for a user can be the user's credential for Nebi:

1. **The hub's Keycloak client takes the Nebi audience scope.** The chart adds it to
   `nebariapp.auth.scopes`, and nebari-operator assigns it to the hub's client as a
   default scope. Every access token Keycloak issues the hub then names the Nebi server in
   `aud`.
2. **The hub hands the user's pod that token.** `GET /hub/api/nebi/server-token` returns
   the user's current access token, refreshed first when it is about to expire. Only a
   token that belongs to the user and may enter one of the user's own servers
   (`access:servers`) may ask: each server's own API token, and the user's session. Such a
   token can already open a terminal in the user's server and use Nebi there, so the API
   gives it nothing new. The OAuth token a shared app gets for a visitor names the app's
   server, not one of the visitor's, and is refused.
3. **The pod connects Nebi with it.** When JupyterLab starts, `nebi-autoconnect` runs
   `nebi server connect <nebi URL> --token-stdin` with the token. Nebi then runs the same
   helper (`NEBI_SERVER_TOKEN_HELPER`) whenever the token is about to expire or the server
   refuses it, so the connection lasts as long as the user's JupyterHub session does.

The user opens the Nebi tile and is connected: the server's projects are there to import,
and their own projects can be pushed.

A user who signed in before the hub's client had the audience scope holds a token without
it. Their next token refresh (at most a few minutes later) carries it; until then the hub
hands out no token and their Nebi is not connected.

Nebi keeps the token and the user's registry passwords in a file in the user's home,
encrypted with a key the hub derives for that user and passes as `NEBI_SECRETS_KEY`. Inside
the pod the user can read both, as they can any credential of their own.

The key has to be the same at every spawn: Nebi refuses a file that was written with
another key. The hub derives it from a seed and the user's name. The seed is the `seed` key
of the Secret `nebi-secrets-seed` in the hub's namespace, which the hub creates at the
first spawn and never writes again. It is not part of the Helm release, so a sync, an
upgrade or an uninstall leaves it alone. Back it up with the users' home volumes: without
it, each user has to delete `~/.local/share/nebi/registry-secrets.json` and enter their
registry passwords again. To manage the seed yourself, set `NEBI_SECRETS_SEED` (32
characters or more) in the hub's environment, for example with `jupyterhub.hub.extraEnv`
from a Secret of your own.

The seed is deliberately not one of the hub's own keys. The JupyterHub chart generates
`cookie_secret` and the `CryptKeeper` key when it is rendered, so under Argo CD they change
whenever the chart is rendered again, and every change signs all users out and makes the
tokens the hub stored for them unreadable until they sign in again. Until a user does,
their pod gets no Nebi server token. Keep those keys stable: set them in the values, or
tell Argo CD to leave them as first created (`ignoreDifferences` on the `hub` Secret's
`hub.config.*` keys with the `RespectIgnoreDifferences=true` sync option).

Four inputs must all resolve for the hub to refresh a token:

| Input | Source |
|---|---|
| `keycloak-token-url` | derived from `keycloak.hostname` / `serviceHost` + realm |
| `nebi-client-id` | derived from `nebi.namespace` and `nebi.releaseName` |
| `jupyterhub-client-id` | derived from the release and chart names |
| `JUPYTERHUB_OIDC_CLIENT_SECRET` | env var from the operator-provisioned Secret |

The hub logs what it did:

```bash
kubectl -n data-science logs deploy/hub | grep -i "nebi-token\|nebi-envs"
```

## NetworkPolicy

Two paths, two policies.

**Hub → Nebi** is rendered automatically whenever `nebi.internalURL` and `nebi.namespace`
are both set (`hub-nebi-networkpolicy.yaml`), allowing egress to `nebi.port` in the Nebi
namespace. The jhub-apps environment selector lists the server's projects through it.

**User pods → Nebi** goes through the gateway, not the Service, because each user's Nebi
connects to the server at its external URL. That is what `singleuser.networkPolicy.allowEgressToGateway` (default
`true`) covers — an additional NetworkPolicy permitting egress to the Envoy Gateway pod:

```yaml
singleuser:
  networkPolicy:
    allowEgressToGateway: true
    gatewayNamespace: envoy-gateway-system
    gatewayName: nebari-gateway
    gatewayPort: 10443
```

Kubernetes unions egress rules across policies selecting the same pod, so both are additive
to the z2jh subchart's own policy.

## Project storage

Each user gets a dedicated RWO PVC, `nebi-workspaces-{slug}`, created by the spawner and
mounted at `/var/lib/nebi/workspaces`, where Nebi puts new projects (`NEBI_PROJECTS_DIR`):

```yaml
jupyterhub:
  custom:
    workspace-storage-class: ""     # empty = cluster default
    workspace-storage-capacity: "20Gi"
```

Pixi environments run 2–5 GiB each, so 20 GiB is a handful of environments, not dozens.
Size it against how many environments you expect a user to keep.

## Registries

The reworked Nebi client reads no config file, so `nebi.registries` and
`nebi.seedDefaultRegistry` are gone. A user adds an OCI registry in the Nebi tile or with
`nebi registry add`; its credentials are stored with the user's other Nebi secrets.

## jhub-apps and Nebi environments

jhub-apps offers a Nebi environment when deploying an app: the projects of the Nebi server
that the user can view, by name. The hub lists them as the user, with the user's own
token. At launch an init container connects the app pod's own Nebi to the server, runs
`nebi import --from-server <project>` into the pod's `emptyDir`, and installs the
environment there. Two things gate it:

- The chart auto-injects a Nebi card into `japps-config.additional_services` when
  `nebi.remoteURL` is set or derivable. Overriding `additional_services` replaces that
  default — re-include it if you add your own.
- `jupyterhub.custom.jhub-app-proxy-version` must be **≥ v0.2.3**. Older versions only
  activate conda environments and silently fall back to the base environment, so an app
  launched into a Nebi environment comes up missing its packages.

### Without a Nebi server

When nebi-pack is not deployed, turn the server integration off:

```yaml
nebi:
  remote:
    enabled: false
```

The automatic server connection and the Nebi card are switched off, and the environment
selector lists the user's own projects: the ones made in the Nebi tile inside JupyterLab,
or from a terminal with `nebi project create`. Each is offered as the directory that holds its
`pixi.toml`. The user's side is in
[Apps from your local Nebi environments](/apps-from-local-environments/).

- **The list comes from the user's main JupyterLab.** The projects live on the user's
  own volumes, which the hub cannot read, so the hub asks the running JupyterLab and saves
  the answer under `/srv/jupyterhub/nebi-envs/` on its own volume, both when the app form
  opens and when JupyterLab stops. While JupyterLab is stopped the selector offers that
  saved list. Projects are expected to be created and changed only from the main
  JupyterLab; a change made from anywhere else shows up once the main JupyterLab has run
  again. A user who has never started JupyterLab has an empty list. Starting or
  restarting an app does not need JupyterLab.
- **An app builds its own copy of the environment.** At launch an init container copies
  `pixi.toml` and `pixi.lock` out of that directory into the pod's own `emptyDir` and runs
  `pixi install` there, the same way an app built from a Nebi server project does. The
  app shares neither the installed environment nor the Nebi database with JupyterLab, so
  nothing here depends on a user's pods sharing a node. A change to the project reaches
  the app when the app is restarted.
- **A Panel app's project needs `bokeh-root-cmd` as well as `panel`**, because jhub-apps
  starts Panel through it.
- **Restart the hub after changing this value.** It only changes the hub's config files,
  which the hub reads at startup, and an upgrade that changes nothing else leaves the hub
  pod running: `kubectl rollout restart deployment/hub`.

## Behind a TLS-inspecting proxy

The init container that builds an app's Nebi environment makes its own outbound HTTPS calls
(`nebi import`, then `pixi install` from PyPI and conda). When
`jupyterhub.custom.trust-bundle-enabled` is on, it receives the merged CA bundle too — the
CA merge step is ordered before it, so the bundle is ready. See
[Values reference](/values-reference/#enterprise-ca-bundle).

## Troubleshooting

| Symptom | Check |
|---|---|
| No Nebi tile, or it does not start | `kubectl -n data-science exec <user-pod> -- ls /opt/nebi/bin`: empty means `nebi.image.tag` is empty or the init container failed. The Jupyter server log has `nebi-web`'s own output. |
| Nebi opens but is not connected to the server | In the pod: `nebi-server-token >/dev/null` says why the hub gave no token, and `nebi server status` says what Nebi holds. `nebi-autoconnect` connects again. |
| The hub answers 403 to `nebi-server-token` | The token is not a user's, or may not enter a server of that user: the built-in `server` role was replaced without `access:servers!server`. |
| The hub answers 503 to `nebi-server-token` | The hub log says which: the user has to sign in again, or the token's `aud` lacks the Nebi client ID (the hub's Keycloak client has no audience scope, or `nebi-client-id` does not match nebi-pack's client). |
| Nebi server answers 401 to a token with the right `aud` | The issuer differs: nebi-pack's `auth.oidc.issuerURL` must be the issuer Keycloak writes in the hub's tokens. |
| Empty environment dropdown in jhub-apps | `kubectl logs deploy/hub \| grep nebi-envs`. |
| Apps missing packages in a Nebi env | `jhub-app-proxy-version` below v0.2.3, or the app's `nebi-import` init container failed: `kubectl logs <app-pod> -c nebi-import`. |
| No Nebi kernels in the launcher | `nebi workspace list --json` in the pod must print the user's projects; it is what `nb_nebi_kernels` reads. |

```bash
# Are the binaries in the pod?
kubectl -n data-science exec <user-pod> -- nebi version

# Did the workspace PVC bind?
kubectl -n data-science get pvc -l app=nebi-workspaces

# What did the hub do?
kubectl -n data-science logs deploy/hub | grep -i "nebi-token"
```
