---
title: Architecture
description: How the proxy, hub, jhub-apps, user pods, and Nebi fit together.
---

## Components

```mermaid
flowchart TB
    User(["Browser"]) --> Proxy["proxy\n(configurable-http-proxy)"]
    Proxy --> Hub["hub\n(JupyterHub)"]
    Proxy --> Apps["jhub-apps\n(service)"]
    Hub --> Pod["user pod\n(notebook / jhub-app)"]
    Pod -->|"asks for the user's Keycloak token"| Hub
    Pod -->|"Nebi client: push, pull, import\nas the user"| Nebi["nebi-pack\n(namespace: nebi)"]
    Hub -->|"lists projects for the app form"| Nebi
    Pod --> Shared[("/shared/&lt;group&gt;\nRWX volume")]
```

- **proxy** — `configurable-http-proxy`, routes external traffic to the hub
  and to running user pods/apps.
- **hub** — JupyterHub, runs its own OAuth flow against Keycloak
  (`GenericOAuthenticator`/`KeyCloakOAuthenticator`) so it knows the
  authenticated user's identity, group memberships, and refresh token.
- **jhub-apps** — the companion service that lets users deploy and share
  data science applications (Streamlit, Panel, custom commands) alongside
  plain notebooks.
- **user pods** — spawned per-user notebook servers or jhub-apps. An init
  container copies the Nebi client (`nebi` and `nebi-web`) from the
  `nebi.image` into the pod so its version is controlled at deploy time
  rather than baked into the JupyterLab image.
- **nebi-pack** — the Nebi team server, deployed separately (its own Helm
  chart, own namespace). It accepts the user's own Keycloak access token:
  the hub's Keycloak client carries the Nebi audience scope, the hub hands
  the token to the user's pod (`/hub/api/nebi/server-token`), and the Nebi
  client in the pod connects with it. Nobody signs in twice. A
  `NetworkPolicy` opens hub → nebi egress on `nebi.port` (default `8460`)
  only when `nebi.internalURL` and `nebi.namespace` are set; the hub uses it
  to list the server's projects for the jhub-apps form.

## Nebari Operator integration

When `nebariapp.enabled: true`, the chart renders a `NebariApp` CRD (see
[NebariApp Integration](/nebariapp-integration/)). The Nebari Operator reads
it and provisions:

- The Gateway API `HTTPRoute` (and TLS listener/cert) for the hub's hostname.
- The Keycloak OIDC client the hub authenticates against.
- A card on the Nebari landing page, if `nebariapp.landingPage.enabled: true`.

## Shared storage

Per-group directories are mounted read-write-many into every user pod. See
[Shared Storage](/shared-storage/) for the StorageClass requirements and the
transitional in-cluster NFS mode.
