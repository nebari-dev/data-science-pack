"""Render tests for the opt-in NetworkPolicy toggles.

``templates/singleuser-integrations-egress.yaml`` and
``templates/hub-extra-networkpolicy.yaml`` add selector-based rules on top
of the z2jh subchart's hub and singleuser policies. These tests pin:

1. Defaults render nothing new, so existing installs see no change.
2. Each toggle renders exactly the policy it documents, selecting peers by
   namespace (and optional pod labels) and never by ipBlock, so the rules
   hold on CNIs where an ipBlock cannot match a pod IP.
3. Missing required fields fail the render instead of producing a policy
   that matches nothing.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
RELEASE = "data-science-pack"
NAMESPACE = "data-science"
PREFIX = "nebari-data-science-pack"


@pytest.fixture(scope="module")
def helm():
    path = shutil.which("helm")
    if path is None:
        pytest.skip("helm not on PATH")
    charts_dir = REPO_ROOT / "charts"
    if not (charts_dir.exists() and any(charts_dir.glob("jupyterhub-*.tgz"))):
        subprocess.run(
            [path, "dependency", "update", str(REPO_ROOT)],
            capture_output=True, text=True, check=True,
        )
    return path


def _render(helm, tmp_path, values: dict) -> subprocess.CompletedProcess:
    merged = {"keycloak": {"hostname": "keycloak.example.com"}, **values}
    values_file = tmp_path / "values.yaml"
    values_file.write_text(yaml.safe_dump(merged))
    return subprocess.run(
        [helm, "template", RELEASE, str(REPO_ROOT),
         "--namespace", NAMESPACE, "-f", str(values_file)],
        capture_output=True, text=True, check=False,
    )


def _policies(helm, tmp_path, values: dict) -> dict[str, dict]:
    proc = _render(helm, tmp_path, values)
    assert proc.returncode == 0, proc.stderr
    docs = [d for d in yaml.safe_load_all(proc.stdout) if d]
    return {
        d["metadata"]["name"]: d
        for d in docs
        if d.get("kind") == "NetworkPolicy"
    }


def _peer_namespaces(peers: list[dict]) -> list[str]:
    return [
        p["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"]
        for p in peers
    ]


def _assert_no_ipblock(policy: dict):
    for rule in policy["spec"].get("egress", []) + policy["spec"].get("ingress", []):
        for peer in rule.get("to", []) + rule.get("from", []):
            assert "ipBlock" not in peer, policy["metadata"]["name"]


BASELINE = {"hub", "proxy", "singleuser", f"{PREFIX}-singleuser-gateway-egress"}


def test_defaults_render_no_extra_policies(helm, tmp_path):
    assert set(_policies(helm, tmp_path, {})) == BASELINE


@pytest.mark.parametrize(
    "key, namespace, ports",
    [
        ("dask", "dask-gateway", [8786]),
        ("mlflow", "mlflow", [5000]),
        ("ray", "rayserve", [10001, 8265, 8000]),
    ],
)
def test_singleuser_egress_toggle(helm, tmp_path, key, namespace, ports):
    values = {"singleuser": {"networkPolicy": {key: {"enabled": True}}}}
    policies = _policies(helm, tmp_path, values)
    policy = policies[f"{PREFIX}-singleuser-{key}-egress"]

    spec = policy["spec"]
    assert policy["metadata"]["namespace"] == NAMESPACE
    assert spec["podSelector"]["matchLabels"] == {
        "app": "jupyterhub", "component": "singleuser-server",
    }
    assert spec["policyTypes"] == ["Egress"]
    (rule,) = spec["egress"]
    assert _peer_namespaces(rule["to"]) == [namespace]
    assert "podSelector" not in rule["to"][0]
    assert [p["port"] for p in rule["ports"]] == ports
    assert {p["protocol"] for p in rule["ports"]} == {"TCP"}
    _assert_no_ipblock(policy)


def test_singleuser_egress_pod_selector_and_overrides(helm, tmp_path):
    values = {"singleuser": {"networkPolicy": {"mlflow": {
        "enabled": True,
        "namespace": "tracking",
        "podSelector": {"app.kubernetes.io/name": "mlflow"},
        "ports": [5001],
    }}}}
    policy = _policies(helm, tmp_path, values)[f"{PREFIX}-singleuser-mlflow-egress"]
    (rule,) = policy["spec"]["egress"]
    assert _peer_namespaces(rule["to"]) == ["tracking"]
    assert rule["to"][0]["podSelector"]["matchLabels"] == {
        "app.kubernetes.io/name": "mlflow",
    }
    assert [p["port"] for p in rule["ports"]] == [5001]


def test_dask_toggle_admits_gateway_to_hub_api(helm, tmp_path):
    values = {"singleuser": {"networkPolicy": {"dask": {"enabled": True}}}}
    policy = _policies(helm, tmp_path, values)[f"{PREFIX}-hub-dask-ingress"]
    spec = policy["spec"]
    assert spec["podSelector"]["matchLabels"] == {"app": "jupyterhub", "component": "hub"}
    assert spec["policyTypes"] == ["Ingress"]
    (rule,) = spec["ingress"]
    assert _peer_namespaces(rule["from"]) == ["dask-gateway"]
    assert [p["port"] for p in rule["ports"]] == [8081]
    _assert_no_ipblock(policy)


def test_dask_hub_ingress_can_be_turned_off(helm, tmp_path):
    values = {"singleuser": {"networkPolicy": {"dask": {
        "enabled": True, "allowHubIngress": False,
    }}}}
    names = set(_policies(helm, tmp_path, values))
    assert f"{PREFIX}-singleuser-dask-egress" in names
    assert f"{PREFIX}-hub-dask-ingress" not in names


def test_hub_ingress_from_namespaces(helm, tmp_path):
    values = {"hub": {"networkPolicy": {"ingressFrom": [
        {"namespace": "monitoring",
         "podSelector": {"app.kubernetes.io/name": "prometheus"}},
        {"namespace": "observability"},
    ]}}}
    policy = _policies(helm, tmp_path, values)[f"{PREFIX}-hub-extra-ingress"]
    (rule,) = policy["spec"]["ingress"]
    assert _peer_namespaces(rule["from"]) == ["monitoring", "observability"]
    assert rule["from"][0]["podSelector"]["matchLabels"] == {
        "app.kubernetes.io/name": "prometheus",
    }
    assert "podSelector" not in rule["from"][1]
    assert [p["port"] for p in rule["ports"]] == [8081]
    _assert_no_ipblock(policy)


def test_hub_egress_to_keycloak(helm, tmp_path):
    values = {"hub": {"networkPolicy": {"allowEgressToKeycloak": True}}}
    policy = _policies(helm, tmp_path, values)[f"{PREFIX}-hub-keycloak-egress"]
    spec = policy["spec"]
    assert spec["podSelector"]["matchLabels"] == {"app": "jupyterhub", "component": "hub"}
    assert spec["policyTypes"] == ["Egress"]
    (rule,) = spec["egress"]
    assert _peer_namespaces(rule["to"]) == ["keycloak"]
    assert [p["port"] for p in rule["ports"]] == [8080]
    _assert_no_ipblock(policy)


def test_hub_egress_to_gateway_follows_singleuser_gateway_values(helm, tmp_path):
    values = {
        "hub": {"networkPolicy": {"allowEgressToGateway": True}},
        "singleuser": {"networkPolicy": {
            "gatewayNamespace": "gw", "gatewayName": "edge", "gatewayPort": 8443,
        }},
    }
    policy = _policies(helm, tmp_path, values)[f"{PREFIX}-hub-gateway-egress"]
    (rule,) = policy["spec"]["egress"]
    (peer,) = rule["to"]
    assert peer["namespaceSelector"]["matchLabels"] == {"kubernetes.io/metadata.name": "gw"}
    assert peer["podSelector"]["matchLabels"] == {
        "gateway.envoyproxy.io/owning-gateway-name": "edge",
    }
    assert [p["port"] for p in rule["ports"]] == [8443]


@pytest.mark.parametrize(
    "values, message",
    [
        ({"singleuser": {"networkPolicy": {"ray": {"enabled": True, "namespace": ""}}}},
         "singleuser.networkPolicy.ray.namespace must be set"),
        ({"singleuser": {"networkPolicy": {"mlflow": {"enabled": True, "ports": []}}}},
         "singleuser.networkPolicy.mlflow.ports must list"),
        ({"hub": {"networkPolicy": {"ingressFrom": [{"podSelector": {"a": "b"}}]}}},
         "hub.networkPolicy.ingressFrom[0].namespace must be set"),
    ],
)
def test_incomplete_config_fails_render(helm, tmp_path, values, message):
    proc = _render(helm, tmp_path, values)
    assert proc.returncode != 0
    assert message in proc.stderr
