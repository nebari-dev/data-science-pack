---
title: Quick Start
description: Install the Data Science Pack and access JupyterHub.
---

## Install on a NIC-managed cluster (default)

NIC does not install software packs. It sets up ArgoCD and the platform's own apps; you add
an ArgoCD `Application` for this pack yourself. ArgoCD then renders and deploys the chart,
and the [Nebari Operator](https://github.com/nebari-dev/nebari-operator) turns its
`NebariApp` into routing, TLS and a Keycloak client. You don't run `helm` commands yourself.

Where the `Application` goes:

- **Your own GitOps path** (recommended): commit it to a directory you own, synced by your
  own app-of-apps, so changes are reviewed and versioned.
- **One-off:** `kubectl apply -n argocd -f data-science-pack.yaml`.

Do not put it in NIC's `apps/` folder in the GitOps repository. That folder holds NIC's
platform apps, synced by its root app under the `foundational` project, and
`nic deploy --regen-apps` regenerates it. See NIC's
[ArgoCD project scoping](https://github.com/nebari-dev/nebari-infrastructure-core/blob/main/docs/operations/argocd-project-scoping.md)
for the rule.

Two settings matter on a NIC cluster:

- `project: nebari-apps`. NIC creates this ArgoCD project for packs and locks down
  `default`, so an `Application` in `default` will not sync.
- A pinned `targetRevision`, the chart version to run. See [Upgrading](#upgrading).

```yaml
apiVersion: argoproj.io/v1alpha1
kind: Application
metadata:
  name: data-science-pack
  namespace: argocd
spec:
  project: nebari-apps
  source:
    repoURL: https://raw.githubusercontent.com/nebari-dev/helm-repository/gh-pages/
    chart: nebari-data-science-pack
    targetRevision: 0.1.7          # pin a released chart version
    helm:
      releaseName: data-science-pack   # the chart expects this release name
      values: |
        keycloak:
          hostname: keycloak.example.com
  destination:
    server: https://kubernetes.default.svc
    namespace: jupyterhub          # the derived hub OIDC client ID assumes this namespace
  # z2jh generates these values on every render; without this, ArgoCD sees
  # drift and restarts the hub and proxy on each sync.
  ignoreDifferences:
    - kind: Secret
      name: hub
      jsonPointers:
        - /data/hub.config.ConfigurableHTTPProxy.auth_token
        - /data/hub.config.JupyterHub.cookie_secret
        - /data/hub.config.CryptKeeper.keys
    - group: apps
      kind: Deployment
      name: hub
      jsonPointers:
        - /spec/template/metadata/annotations/checksum~1secret
    - group: apps
      kind: Deployment
      name: proxy
      jsonPointers:
        - /spec/template/metadata/annotations/checksum~1auth-token
  syncPolicy:
    managedNamespaceMetadata:
      labels:
        nebari.dev/managed: "true" # the operator ignores unlabeled namespaces
    automated:
      prune: true
      selfHeal: true
    syncOptions:
      - CreateNamespace=true
      - RespectIgnoreDifferences=true
```

This requires ArgoCD 3.0 or newer, whose bundled Helm is 3.17+. Earlier ArgoCD
releases ship Helm 3.16 or older and cannot render the chart. See
[Helm version](/admin-setup/#helm-version).

The values most deployers adjust, set under `helm.values` in the `Application`:

```yaml
keycloak:
  hostname: keycloak.example.com   # only field required for a zero-config deploy

nebariapp:
  enabled: true                    # register with the Nebari Operator via the NebariApp CRD
  hostname: ""                     # derived as hub.<base-domain-of-keycloak.hostname> when empty

sharedStorage:
  enabled: true
  storageClass: longhorn           # set on clusters with a native RWX StorageClass
```

## Install from the Helm repository

```bash
helm repo add nebari https://raw.githubusercontent.com/nebari-dev/helm-repository/gh-pages/
helm repo update
helm install data-science-pack nebari/nebari-data-science-pack
```

Also available as an OCI artifact (no `helm repo add` needed):

```bash
helm install data-science-pack oci://quay.io/nebari/charts/nebari-data-science-pack --version <version>
```

## Install from source

Requires Helm 3.17 or newer. See [Helm version](/admin-setup/#helm-version).

```bash
git clone https://github.com/nebari-dev/data-science-pack.git
cd data-science-pack
helm dependency update
helm install data-science-pack . --namespace default
```

## Access JupyterHub

```bash
kubectl port-forward svc/proxy-public 8000:80
```

Open <http://localhost:8000> — with the dummy authenticator, any
username/password works.

## Upgrading

A running pack never upgrades on its own. Deploying a new NIC version or re-running
`nic deploy` doesn't touch it either. The cluster stays on the chart version you installed until you
change that version yourself:

- **ArgoCD (NIC-managed clusters):** bump `targetRevision` in the pack's `Application`,
  commit it to your GitOps path (or re-run `kubectl apply` for a one-off install). ArgoCD
  syncs the new version.
- **Helm:** `helm repo update`, then
  `helm upgrade data-science-pack nebari/nebari-data-science-pack --version <version> --reuse-values`
  (add `--namespace` if you installed into one).

Before you bump, read the
[release notes](https://github.com/nebari-dev/data-science-pack/releases) for every version
between the one you run and the one you are moving to. They list changed defaults and any
steps an upgrade needs.

After the upgrade, restart the hub if the release notes say so. User servers started earlier
keep their old image and settings until they are stopped and started again.

## Local development

Prerequisites: [Docker](https://docs.docker.com/get-docker/),
[ctlptl](https://github.com/tilt-dev/ctlptl), [Tilt](https://docs.tilt.dev/install.html).

```bash
# Start local k3d cluster + Tilt dev loop
make up

# Tilt UI: http://localhost:10350
# JupyterHub: http://localhost:8000

# Tear down
make down
```
