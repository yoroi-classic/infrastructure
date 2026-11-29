"""Deployment guard and public-endpoint regression tests; no cluster credentials."""
import importlib.util
import copy
import json
import os
import io
from pathlib import Path
import sys
import subprocess
import tempfile
import unittest
from unittest.mock import patch, MagicMock
from urllib.error import HTTPError, URLError
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from helmfile_config import validate, write_github_env

spec = importlib.util.spec_from_file_location("verify_helmfile", ROOT / "scripts/verify-helmfile.py")
verify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verify)


spec = importlib.util.spec_from_file_location("check_render", ROOT / "scripts/check-helmfile-render.py")
check_render = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check_render)


def ready():
    config = yaml.safe_load((ROOT / "helmfile-app/values.yaml").read_text())["helmfile"]
    config["enabled"] = True
    config["kong"]["proxyService"] = "kong-gateway-proxy"
    config["cluster"]["project"] = "test-deployment-project"
    config["acme"]["email"] = "ops@example.invalid"
    config["image"]["tag"] = "sha-" + "1" * 40
    return config


def write_values(directory, config):
    (directory / "helmfile-app").mkdir()
    (directory / "helmfile-app/values.yaml").write_text(yaml.safe_dump({"helmfile": config}))


TOLERATIONS = [{"key": "kubernetes.io/arch", "operator": "Equal", "value": "arm64", "effect": "NoSchedule"}]


def rendered_fixture():
    """Minimal manifests for the boundary contract; actual chart rendering runs in CI."""
    documents = []
    ignore = {"external-dns.alpha.kubernetes.io/controller": "ignore",
              "external-dns.kubernetes.io/controller": "ignore"}
    for network in ("mainnet", "preprod"):
        labels = {"app.kubernetes.io/instance": "cardano-wallet-backend-" + network}
        documents.extend([
            {"kind": "Deployment", "metadata": {"labels": labels.copy()},
             "spec": {"template": {"metadata": {"labels": labels.copy()}, "spec": {"tolerations": copy.deepcopy(TOLERATIONS), "containers": [
                 {"name": "cardano-wallet-backend", "env": [{"name": "TRUST_PROXY", "value": "single-hop"}]}]}}}},
            {"kind": "NetworkPolicy", "spec": {"podSelector": {"matchLabels": labels.copy()},
                "policyTypes": ["Ingress"], "ingress": [{"from": [{
                    "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kong"}},
                    "podSelector": {"matchLabels": {"app.kubernetes.io/name": "gateway", "app.kubernetes.io/instance": "kong"}}}],
                    "ports": [{"protocol": "TCP", "port": 3010}]}]}},
            {"kind": "Ingress", "metadata": {"labels": labels.copy(), "annotations": {**ignore,
                "cert-manager.io/issuer": "morrowwallet-acme", "konghq.com/protocols": "https",
                "konghq.com/https-redirect-status-code": "308", "konghq.com/strip-path": "false"}},
             "spec": {"ingressClassName": "kong", "tls": [{"secretName": "morrowwallet-tls", "hosts": [
                 "api.morrowwallet.com" if network == "mainnet" else "api-preprod.morrowwallet.com"]}],
                 "rules": [{"host": "api.morrowwallet.com" if network == "mainnet" else "api-preprod.morrowwallet.com", "http": {"paths": [
                     {"path": "/", "pathType": "Prefix", "backend": {"service": {"name": "cardano-wallet-backend", "port": {"number": 80}}}}]}}]}},
            {"kind": "Issuer", "metadata": {"name": "morrowwallet-acme"}, "spec": {"acme": {"solvers": [
                {"http01": {"ingress": {"ingressClassName": "kong", "ingressTemplate": {"metadata": {"annotations": ignore.copy()}},
                                     "podTemplate": {"spec": {"tolerations": copy.deepcopy(TOLERATIONS)}}}}}]}}},
            {"kind": "Service", "metadata": {"name": "cardano-wallet-backend", "labels": labels.copy()},
             "spec": {"type": "ClusterIP", "selector": labels.copy(),
                      "ports": [{"port": 80, "targetPort": "http", "protocol": "TCP", "name": "http"}]}},
            {"kind": "ServiceAccount", "metadata": {"name": "cardano-wallet-backend", "labels": labels.copy()}},
        ])
    return documents


class RenderBoundary(unittest.TestCase):
    def test_valid_boundary_and_rejected_regressions(self):
        check_render.check(ready(), rendered_fixture())
        for network in range(2):
            start = network * 6
            for change in ("missing-trust", "wrong-trust", "wrong-pod-labels", "wrong-policy-selector", "namespace-peer", "wrong-policy-type"):
                with self.subTest(network=network, change=change):
                    documents = rendered_fixture()
                    deployment, policy = documents[start:start + 2]
                    if change == "missing-trust":
                        deployment["spec"]["template"]["spec"]["containers"][0]["env"] = []
                    elif change == "wrong-trust":
                        deployment["spec"]["template"]["spec"]["containers"][0]["env"][0]["value"] = ""
                    elif change == "wrong-pod-labels":
                        deployment["spec"]["template"]["metadata"]["labels"]["app.kubernetes.io/instance"] = "other"
                    elif change == "wrong-policy-selector":
                        policy["spec"]["podSelector"]["matchLabels"]["absent-label"] = "other"
                    elif change == "namespace-peer":
                        del policy["spec"]["ingress"][0]["from"][0]["podSelector"]
                    else:
                        policy["spec"]["policyTypes"] = ["Egress"]
                    with self.assertRaises(ValueError):
                        check_render.check(ready(), documents)

    def test_backend_and_solver_pods_tolerate_the_node_taints(self):
        self.assertEqual(ready()["tolerations"], TOLERATIONS)
        for network in range(2):
            for target in ("backend", "solver"):
                for change in ("missing", "different"):
                    with self.subTest(network=network, target=target, change=change):
                        documents = rendered_fixture()
                        if target == "backend":
                            spec = documents[network * 6]["spec"]["template"]["spec"]
                        else:
                            spec = documents[network * 6 + 3]["spec"]["acme"]["solvers"][0]["http01"]["ingress"]["podTemplate"]["spec"]
                        if change == "missing":
                            del spec["tolerations"]
                        else:
                            spec["tolerations"][0]["value"] = "amd64"
                        with self.assertRaisesRegex(ValueError, "tolerate the bl-demeter node taints"):
                            check_render.check(ready(), documents)

    def test_unlabeled_extra_routes_and_resources_are_rejected(self):
        for kind in ("Ingress", "Issuer", "Certificate", "ServiceAccount"):
            with self.subTest(kind=kind):
                documents = rendered_fixture()
                documents.append({"kind": kind, "metadata": {"name": "unverified"}})
                with self.assertRaisesRegex(ValueError, "approved supporting resources"):
                    check_render.check(ready(), documents)

    def test_reject_tls_routing_and_public_service_regressions(self):
        for start in (0, 6):
            for change in ("class", "tls", "tls-host", "protocols", "redirect", "issuer", "solver-class", "target", "public-service", "external-ip", "service-selector"):
                with self.subTest(start=start, change=change):
                    documents = rendered_fixture()
                    route, service = documents[start + 2], documents[start + 4]
                    if change == "class":
                        route["spec"]["ingressClassName"] = "other"
                    elif change == "tls":
                        del route["spec"]["tls"]
                    elif change == "tls-host":
                        route["spec"]["tls"][0]["hosts"] = ["other.morrowwallet.com"]
                    elif change == "protocols":
                        route["metadata"]["annotations"]["konghq.com/protocols"] = "http"
                    elif change == "redirect":
                        del route["metadata"]["annotations"]["konghq.com/https-redirect-status-code"]
                    elif change == "issuer":
                        route["metadata"]["annotations"]["cert-manager.io/issuer"] = "other"
                    elif change == "solver-class":
                        documents[start + 3]["spec"]["acme"]["solvers"][0]["http01"]["ingress"]["ingressClassName"] = "other"
                    elif change == "target":
                        route["spec"]["rules"][0]["http"]["paths"][0]["backend"]["service"]["name"] = "other"
                    elif change == "public-service":
                        service["spec"]["type"] = "LoadBalancer"
                    elif change == "external-ip":
                        service["spec"]["externalIPs"] = ["192.0.2.1"]
                    else:
                        service["spec"]["selector"]["app.kubernetes.io/instance"] = "other"
                    with self.assertRaises(ValueError):
                        check_render.check(ready(), documents)

    def test_reject_policy_bypass_and_untrusted_ingress_variants(self):
        cases = ("relabelled_pod_and_service", "duplicate_trust_proxy", "catch_all_route", "external_dns_controller")
        for change in cases:
            with self.subTest(change=change):
                documents = rendered_fixture()
                if change == "relabelled_pod_and_service":
                    deployment, _, _, _, service, _ = documents[:6]
                    deployment["spec"]["template"]["metadata"]["labels"]["app.kubernetes.io/instance"] = "other"
                    service["spec"]["selector"]["app.kubernetes.io/instance"] = "other"
                elif change == "duplicate_trust_proxy":
                    deployment = documents[0]
                    deployment["spec"]["template"]["spec"]["containers"][0]["env"].append(
                        {"name": "TRUST_PROXY", "value": ""}
                    )
                elif change == "catch_all_route":
                    documents[2]["spec"]["defaultBackend"] = {
                        "service": {"name": "attacker", "port": {"number": 80}}
                    }
                else:
                    documents[2]["metadata"]["annotations"][
                        "external-dns.alpha.kubernetes.io/controller"
                    ] = "dns-controller"
                with self.assertRaises(ValueError):
                    check_render.check(ready(), documents)

    def test_reject_additional_policy_rules_peers_routes_and_solvers(self):
        for start in (0, 6):
            for change in ("unrestricted_policy_rule", "unrestricted_policy_peer", "hostless_route", "unchecked_dns_solver"):
                with self.subTest(start=start, change=change):
                    documents = rendered_fixture()
                    if change == "unrestricted_policy_rule":
                        documents[start + 1]["spec"]["ingress"].append({})
                    elif change == "unrestricted_policy_peer":
                        documents[start + 1]["spec"]["ingress"][0]["from"].append(
                            {"namespaceSelector": {}}
                        )
                    elif change == "hostless_route":
                        route = documents[start + 2]["spec"]["rules"][0]
                        documents[start + 2]["spec"]["rules"].append(
                            {"http": copy.deepcopy(route["http"])}
                        )
                    else:
                        hostname = ready()["deployments"]["mainnet" if start == 0 else "preprod"]["hostname"]
                        solver = {
                            "selector": {"dnsNames": [hostname]},
                            "dns01": {"cloudDNS": {}},
                        }
                        documents[start + 3]["spec"]["acme"]["solvers"].append(solver)
                    with self.assertRaises(ValueError):
                        check_render.check(ready(), documents)

    def test_reject_unrestricted_entries_before_the_expected_entries(self):
        for start in (0, 6):
            for change in ("unrestricted_policy_rule", "unrestricted_policy_peer", "hostless_route"):
                with self.subTest(start=start, change=change):
                    documents = rendered_fixture()
                    if change == "unrestricted_policy_rule":
                        documents[start + 1]["spec"]["ingress"].insert(0, {})
                    elif change == "unrestricted_policy_peer":
                        documents[start + 1]["spec"]["ingress"][0]["from"].insert(
                            0, {"namespaceSelector": {}}
                        )
                    else:
                        route = documents[start + 2]["spec"]["rules"][0]
                        documents[start + 2]["spec"]["rules"].insert(
                            0, {"http": copy.deepcopy(route["http"])}
                        )
                    with self.assertRaises(ValueError):
                        check_render.check(ready(), documents)

    def test_both_external_dns_controllers_ignore_application_and_solver(self):
        for start in (0, 6):
            for resource in ("application", "solver"):
                for key in ("external-dns.alpha.kubernetes.io/controller", "external-dns.kubernetes.io/controller"):
                    with self.subTest(start=start, resource=resource, key=key):
                        documents = rendered_fixture()
                        if resource == "application":
                            annotations = documents[start + 2]["metadata"]["annotations"]
                        else:
                            annotations = documents[start + 3]["spec"]["acme"]["solvers"][0]["http01"]["ingress"]["ingressTemplate"]["metadata"]["annotations"]
                        del annotations[key]
                        with self.assertRaisesRegex(ValueError, "external-dns"):
                            check_render.check(ready(), documents)


class DeploymentGuards(unittest.TestCase):
    def test_ready_and_onboarding(self):
        validate(ready(), complete=True, require_enabled=True)
        config = ready()
        config["enabled"] = False
        validate(config, complete=True)
        with self.assertRaises(ValueError):
            validate(config, complete=True, require_enabled=True)

    def test_accept_well_formed_additional_tolerations(self):
        config = ready()
        config["tolerations"] += [
            {"key": "dedicated", "operator": "Equal", "value": "backend", "effect": "NoSchedule"},
            {"key": "node.kubernetes.io/unreachable", "operator": "Exists", "effect": "NoExecute", "tolerationSeconds": 30},
            {"operator": "Exists"},
            {"key": "dedicated", "value": "backend", "effect": "NoSchedule"},
            {"key": "dedicated", "operator": "Exists", "effect": "PreferNoSchedule"},
            {"key": "dedicated", "operator": "Equal", "value": "", "effect": "NoSchedule"},
        ]
        validate(config, complete=True, require_enabled=True)

    def test_non_mapping_toleration_is_a_validation_error(self):
        for item in (["key"], "dedicated=backend:NoSchedule"):
            with self.subTest(item=item):
                config = ready()
                config["tolerations"].append(item)
                with self.assertRaisesRegex(ValueError, "mapping|toleration fields"):
                    validate(config, complete=True, require_enabled=True)

    def test_reject_unsafe_targets_and_settings(self):
        changes = [
            (("enabled",), False),

            (("kong", "namespace"), "default"),
            (("kong", "ingressClass"), "traefik"),
            (("kong", "proxyService"), "replace-with-kong-proxy-service"),
            (("chart", "version"), ">=0.1.0"),
            (("chart", "version"), "0.1.3 || >=0.1.0"),
            (("image", "tag"), "sha-3f960be"),
            (("kong", "podSelector"), {"app.kubernetes.io/name": "gateway,app.kubernetes.io/instance=other"}),
            (("deployments", "mainnet", "namespace"), "morrowwallet-preprod"),
            (("deployments", "mainnet", "existingSecret"), {"projectId": "not-a-secret-name"}),
            (("cluster", "context"), "default"),
            (("cluster", "name"), "another-cluster"),
            (("cluster", "location"), "us-east1"),
            (("cluster", "project"), "valid-project\nINJECTED=yes"),
            (("cluster", "project"), "REPLACE_WITH_GCP_PROJECT"),
            (("kong", "podSelector"), {}),
            (("kong", "podSelector"), {"bad,label": "gateway"}),
            (("kong", "trustedCidrs"), ["10.0.0.0/8"]),
            (("chart", "source"), "/tmp/untrusted-chart"),
            (("image", "repository"), "example.invalid/backend"),
            (("image", "tag"), "latest"),
            (("image", "tag"), "sha-" + "0" * 40),
            (("acme", "email"), "REPLACE_WITH_ACME_EMAIL"),
            (("backendPort",), True),
            (("tolerations",), []),
            (("tolerations",), "kubernetes.io/arch=arm64"),
            (("tolerations",), [{}]),
            (("tolerations",), [{**TOLERATIONS[0], "value": "amd64"}]),
            (("tolerations",), [{**TOLERATIONS[0], "effect": "NoExecute"}]),
            (("tolerations",), [*TOLERATIONS, "dedicated=backend:NoSchedule"]),
            (("tolerations",), [*TOLERATIONS, {"key": "dedicated", "operator": "Exists", "efect": "NoSchedule"}]),
            (("tolerations",), [*TOLERATIONS, {"key": "dedicated", "operator": "Equal", "value": 5}]),
            (("tolerations",), [*TOLERATIONS, {"key": "dedicated", "operator": "In", "value": "backend"}]),
            (("tolerations",), [*TOLERATIONS, {"key": "dedicated", "operator": "Exists", "value": "backend"}]),
            (("tolerations",), [*TOLERATIONS, {"operator": "Equal", "value": "backend"}]),
            (("tolerations",), [*TOLERATIONS, {"key": "dedicated", "effect": "NoRun"}]),
            (("tolerations",), [*TOLERATIONS, {"key": "dedicated", "effect": "NoSchedule", "tolerationSeconds": 30}]),
            (("tolerations",), [*TOLERATIONS, {"key": "dedicated", "effect": "NoExecute", "tolerationSeconds": True}]),
            (("tolerations",), [*TOLERATIONS, {"key": "Example.com/dedicated", "operator": "Exists"}]),
            (("tolerations",), [*TOLERATIONS, {"key": "dedicated", "operator": "Equal", "value": "back end"}]),
            (("tolerations",), [*TOLERATIONS, {"effect": "NoSchedule"}]),
            (("tolerations",), [*TOLERATIONS, {"key": 0, "operator": "Exists"}]),
            (("tolerations",), [{"key": "dedicated", "operator": "Exists", "efect": "NoSchedule"}, *TOLERATIONS]),
            (("tolerations",), [*TOLERATIONS, {"key": "dedicated", "operator": "Exists", "tolerationSeconds": 30}]),
            (("tolerations",), [*TOLERATIONS, {"key": "dedicated", "effect": "NoSchedule", "tolerationSeconds": 0}]),
            (("tolerations",), [*TOLERATIONS, {"key": "example.com/a/dedicated", "operator": "Exists"}]),
            (("tolerations",), [*TOLERATIONS, {"key": ".".join(["a" * 63] * 3 + ["a" * 62]) + "/dedicated", "operator": "Exists"}]),
            (("tolerations",), [*TOLERATIONS, {"key": "a" * 64, "operator": "Exists"}]),
            (("deployments", "mainnet", "namespace"), "kong"),
            (("deployments", "mainnet", "hostname"), "api-preprod.morrowwallet.com"),
            (("deployments", "mainnet", "hostname"), "api.dmtr.demeter.run"),
            (("deployments", "mainnet", "hostname"), "-api.morrowwallet.com"),
            (("deployments", "mainnet", "hostname"), "a" * 64 + ".morrowwallet.com"),
            (("deployments", "mainnet", "replicas"), True),
            (("deployments", "mainnet", "replicas"), 3),
            (("deployments", "mainnet", "provider"), "unknown"),
            (("deployments", "mainnet", "provider"), "blockfrost"),
        ]
        for path, value in changes:
            with self.subTest(path=path, value=value):
                config = ready()
                target = config
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
                result = self.run_cli(config)
                self.assertNotEqual(result.returncode, 0, result.stdout)

    def test_reject_valid_deployments_for_an_unapproved_network(self):
        config = ready()
        preview = config["deployments"].pop("preprod")
        preview.update(namespace="morrowwallet-preview", hostname="api-preview.morrowwallet.com")
        config["deployments"]["preview"] = preview
        result = self.run_cli(config)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Configure mainnet and preprod", result.stderr)

    def run_cli(self, config, *options):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(yaml.safe_dump({"helmfile": config}))
            return subprocess.run([sys.executable, str(ROOT / "scripts/check-helmfile-config.py"),
                                   "--deploy", "--config", str(path), *options],
                                  capture_output=True, text=True)

    def test_cli_exports_and_identity_binding(self):
        with tempfile.TemporaryDirectory() as directory:
            env = Path(directory) / "github-env"
            result = self.run_cli(ready(), "--github-env", str(env), "--authenticated-project", "test-deployment-project")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("GKE_CONTEXT=bl-demeter\n", env.read_text())
            self.assertIn("KONG_PROXY_SERVICE=kong-gateway-proxy\n", env.read_text())
            result = self.run_cli(ready(), "--authenticated-project", "another-project")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("deployer service account's project", result.stderr)
        disabled = ready()
        disabled["enabled"] = False
        for options, allowed in (((), False), (("--operation", "apply"), False), (("--operation", "diff"), True)):
            with self.subTest(options=options):
                result = self.run_cli(disabled, *options)
                self.assertEqual(result.returncode == 0, allowed, result.stderr)
        config = ready()
        del config["chart"]["version"]
        result = self.run_cli(config)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("version", result.stderr)

    def test_identity_check_precedes_cluster_credentials(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/common-helmfile.yml").read_text())
        steps = workflow["jobs"]["helmfile"]["steps"]
        binding = next(i for i, step in enumerate(steps) if "--authenticated-project" in step.get("run", ""))
        credentials = next(i for i, step in enumerate(steps) if step.get("uses", "").startswith("google-github-actions/get-gke-credentials@"))
        self.assertLess(binding, credentials)
        self.assertIn("${{ steps.auth.outputs.project_id }}", steps[binding]["env"]["AUTHENTICATED_PROJECT"])

    def test_authenticated_project_binding(self):
        config = ready()
        validate(config, complete=True, authenticated_project=config["cluster"]["project"])
        for project in ("", "another-project"):
            with self.subTest(project=project), self.assertRaises(ValueError):
                validate(config, complete=True, authenticated_project=project)

    def test_env_write_is_atomic_on_newline_rejection(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "github-env"
            config = ready()
            config["cluster"]["project"] += "\nINJECTED=yes"
            with self.assertRaises(ValueError):
                write_github_env(config, path)
            self.assertFalse(path.exists())
            write_github_env(ready(), path)
            self.assertIn("GKE_CONTEXT=bl-demeter\n", path.read_text())


class GatewayPrerequisites(unittest.TestCase):
    def test_required_labels_cover_every_pod(self):
        def pod(labels):
            return {"metadata": {"labels": labels}, "spec": {"containers": [{"name": "proxy", "image": "kong:3.9", "env": [
                {"name": "KONG_TRUSTED_IPS", "value": "127.0.0.1,::1"}]}]}}
        admitted = {"app.kubernetes.io/name": "gateway", "app.kubernetes.io/instance": "kong", "app.kubernetes.io/component": "app"}
        def check(*pods):
            return subprocess.run([sys.executable, str(ROOT / "scripts/check-kong.py"), "--require-labels",
                                   "app.kubernetes.io/name=gateway,app.kubernetes.io/instance=kong"],
                                  input=json.dumps({"items": list(pods)}), capture_output=True, text=True)
        self.assertEqual(check(pod(admitted), pod(admitted)).returncode, 0)
        for outsider in ({**admitted, "app.kubernetes.io/instance": "other"},
                         {"app.kubernetes.io/name": "gateway"}, {}):
            for pods in ((pod(admitted), pod(outsider)), (pod(outsider), pod(admitted))):
                with self.subTest(outsider=outsider, outsider_first=pods[0]["metadata"]["labels"] is outsider):
                    result = check(*pods)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("must match kong.podSelector", result.stderr)
        unlabeled = pod({})
        del unlabeled["metadata"]["labels"]
        self.assertIn("must match kong.podSelector", check(unlabeled).stderr)
        # Required labels add to the gateway checks; they don't replace them.
        untrusted = pod(admitted)
        untrusted["spec"]["containers"][0]["env"][0]["value"] = "0.0.0.0/0"
        result = check(pod(admitted), untrusted)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Set gateway.env.trusted_ips", result.stderr)
        for empty in ("", ","):
            with self.subTest(require_labels=empty):
                result = subprocess.run([sys.executable, str(ROOT / "scripts/check-kong.py"), "--require-labels", empty],
                                        input=json.dumps({"items": [pod(admitted)]}), capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Kong prerequisite failed", result.stderr)

    def test_explicit_override_and_rejection_of_unverified_sources(self):
        proxy = {"name": "proxy", "image": "kong:3.9", "env": [
            {"name": "KONG_TRUSTED_IPS", "value": "127.0.0.1,::1"}]}
        def check(containers):
            pods = {"items": [{"spec": {"containers": [container]}} for container in containers]}
            return subprocess.run([sys.executable, str(ROOT / "scripts/check-kong.py")],
                                  input=json.dumps(pods), capture_output=True, text=True)
        for image in ("kong:3.9", "kong/kong-gateway:3.9", "docker.io/library/kong:3.9"):
            candidate = copy.deepcopy(proxy)
            candidate["image"] = image
            self.assertEqual(check([candidate]).returncode, 0)
        self.assertEqual(check([copy.deepcopy(proxy), copy.deepcopy(proxy)]).returncode, 0)
        untrusted_second_pod = copy.deepcopy(proxy)
        untrusted_second_pod["env"] = [{"name": "KONG_TRUSTED_IPS", "value": "0.0.0.0/0"}]
        self.assertNotEqual(check([copy.deepcopy(proxy), untrusted_second_pod]).returncode, 0)
        self.assertNotEqual(check([untrusted_second_pod, copy.deepcopy(proxy)]).returncode, 0)
        for change in ({"env": []},
                       {"env": [{"name": "KONG_TRUSTED_IPS", "value": "0.0.0.0/0"}]},
                       {"env": [{"name": "KONG_TRUSTED_IPS", "value": "127.0.0.1,::1"},
                                {"name": "KONG_TRUSTED_IPS", "value": "0.0.0.0/0"}]},
                       {"env": [{"name": "KONG_TRUSTED_IPS", "valueFrom": {"secretKeyRef": {"name": "test-only", "key": "trusted"}}}]},
                       {"envFrom": [{"configMapRef": {"name": "test-only"}}]},
                       {"command": ["sh", "-c", "kong start"]},
                       {"args": ["--conf", "/custom.conf"]},
                       {"image": "dockerXio/library/kong:3.9"},
                       {"image": "example.invalid/custom-kong:latest"},
                       {"image": "kong:5000/attacker/proxy:1"},
                       {"image": "attacker/kong:3.9"},
                       {"image": "kong/kong-gateway-fork:3.9"},
                       {"image": "kong@sha256:abc123"},
                       {"image": "kong"},
                       {"image": "registry.example.invalid/library/kong:3.9"},
                       {"image": "mirror.gcr.io/library/kong:3.9"},
                       {"image": "kong:5000/attacker/proxy"},
                       {"image": "kong:3.9:extra"},
                       # One near miss for each part of the official-image pattern.
                       {"image": "evildocker.io/library/kong:3.9"},
                       {"image": "docker.io.example.invalid/library/kong:3.9"},
                       {"image": "docker.io/docker.io/library/kong:3.9"},
                       {"image": "docker.io/library/nginx:1.27"},
                       {"image": "library/kongx:3.9"},
                       {"image": "library/library/kong:3.9"},
                       {"image": "kongx:3.9"},
                       {"image": "xkong:3.9"},
                       {"image": "attacker/kong-gateway:3.9"},
                       {"image": "kong:"},
                       {"image": "kong:3.9@latest"},
                       {"image": "kong@md5:" + "a" * 64},
                       {"image": "kong@sha256:" + "A" * 64},
                       {"image": "kongx/kong-gateway:3.9"},
                       {"image": "xkong/kong-gateway:3.9"},
                       {"image": "libraryx/kong:3.9"},
                       {"image": "xlibrary/kong:3.9"},
                       {"image": "docker.co/library/kong:3.9"},
                       {"env": [{"name": "KONG_TRUSTED_IPS", "value": "127.0.0.1,::1,0.0.0.0/0"}]}):
            with self.subTest(change=change):
                candidate = copy.deepcopy(proxy)
                candidate.update(change)
                result = check([candidate])
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Kong prerequisite failed", result.stderr)
        # Exactly one proxy container per pod, whatever else the pod runs.
        sidecar = {"name": "sidecar", "image": "example.invalid/sidecar:1"}
        untrusted_proxy = copy.deepcopy(untrusted_second_pod)
        for containers in ([sidecar], [copy.deepcopy(proxy), copy.deepcopy(proxy)],
                           [untrusted_proxy, copy.deepcopy(proxy)], [copy.deepcopy(proxy), untrusted_proxy]):
            with self.subTest(containers=[c["name"] for c in containers]):
                result = subprocess.run([sys.executable, str(ROOT / "scripts/check-kong.py")],
                                        input=json.dumps({"items": [{"spec": {"containers": containers}}]}),
                                        capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Expected the Kong chart's proxy container", result.stderr)
        result = subprocess.run([sys.executable, str(ROOT / "scripts/check-kong.py")],
                                input=json.dumps({"items": [{"spec": {"containers": [sidecar, copy.deepcopy(proxy)]}}]}),
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


class DeploymentWorkflow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        workflow = yaml.safe_load((ROOT / ".github/workflows/common-helmfile.yml").read_text())
        cls.workflow = workflow
        cls.steps = {step.get("name"): step for step in workflow["jobs"]["helmfile"]["steps"]}
        cls.order = [step.get("name") for step in workflow["jobs"]["helmfile"]["steps"]]

    def test_workload_identity_permissions_and_configuration(self):
        self.assertEqual(self.workflow["permissions"], {"contents": "read", "id-token": "write"})
        triggers = self.workflow.get("on", self.workflow.get(True))
        self.assertNotIn("secrets", triggers["workflow_call"])
        auth = self.steps["GKE authentication"]["with"]
        self.assertEqual(auth["workload_identity_provider"], "${{ vars.GCP_WORKLOAD_IDENTITY_PROVIDER }}")
        self.assertEqual(auth["service_account"], "${{ vars.GCP_SERVICE_ACCOUNT_EMAIL }}")
        self.assertNotIn("credentials_json", auth)
        validation = self.steps["Validate workload identity configuration"]
        self.assertLess(self.order.index(validation["name"]), self.order.index("GKE authentication"))
        self.assertIn("GCP_WORKLOAD_IDENTITY_PROVIDER", validation["run"])
        self.assertIn("GCP_SERVICE_ACCOUNT_EMAIL", validation["run"])
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            incomplete_configs = (
                ("GCP_WORKLOAD_IDENTITY_PROVIDER", "",
                 "deployer@example.iam.gserviceaccount.com"),
                ("GCP_SERVICE_ACCOUNT_EMAIL",
                 "projects/123/locations/global/workloadIdentityPools/ci/providers/github",
                 ""),
            )
            for expected_error, provider_value, account_value in incomplete_configs:
                with self.subTest(missing=expected_error):
                    result = self.run_step(
                        validation, directory,
                        GCP_WORKLOAD_IDENTITY_PROVIDER=provider_value,
                        GCP_SERVICE_ACCOUNT_EMAIL=account_value,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(expected_error, result.stdout)
            result = self.run_step(validation, directory,
                                   GCP_WORKLOAD_IDENTITY_PROVIDER="projects/123/locations/global/workloadIdentityPools/ci/providers/github",
                                   GCP_SERVICE_ACCOUNT_EMAIL="deployer@example.iam.gserviceaccount.com")
            self.assertEqual(result.returncode, 0, result.stderr)
        for filename in ("run-helmfile.yml", "test-helmfile.yml"):
            caller = yaml.safe_load((ROOT / ".github/workflows" / filename).read_text())
            self.assertEqual(caller["jobs"]["helmfile"]["permissions"],
                             {"contents": "read", "id-token": "write"})
            self.assertNotIn("secrets", caller["jobs"]["helmfile"])

    def test_disabled_deployments_allow_diff_and_reject_apply(self):
        for step_name in ("Prepare deployment configuration", "Verify the deployer service account project"):
            step = self.steps[step_name]
            self.assertIsNone(step.get("if"))
            self.assertFalse(step.get("continue-on-error", False))
            self.assertEqual(step["env"]["OPERATION"], "${{ inputs.arguments }}")
            credential_step = "GKE authentication" if step_name == "Prepare deployment configuration" else "Get bl-demeter credentials"
            self.assertLess(self.order.index(step_name), self.order.index(credential_step))
            for operation, allowed in (("apply", False), ("diff", True)):
                with self.subTest(step=step_name, operation=operation), tempfile.TemporaryDirectory() as name:
                    directory = Path(name)
                    (directory / "scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
                    config = ready()
                    config["enabled"] = False
                    write_values(directory, config)
                    result = self.run_step(
                        step,
                        directory,
                        OPERATION=operation,
                        GITHUB_ENV=str(directory / "github-env"),
                        AUTHENTICATED_PROJECT="test-deployment-project",
                    )
                    if allowed:
                        self.assertEqual(result.returncode, 0, result.stderr)
                    else:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn("Enable Helmfile only after setup is complete", result.stderr)

    def run_step(self, step, directory, **values):
        environment = dict(os.environ, PATH=str(directory) + os.pathsep + os.environ["PATH"],
                           GKE_CONTEXT="bl-demeter", KONG_PROXY_SERVICE="kong-gateway-proxy",
                           KONG_POD_SELECTOR="app.kubernetes.io/name=gateway", **values)
        return subprocess.run(["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", step["run"]],
                              cwd=directory, env=environment, capture_output=True, text=True)

    def test_prerequisites_enforce_gateway_trust(self):
        step = self.steps["Verify shared ingress prerequisites"]
        self.assertIsNone(step.get("if"))
        self.assertFalse(step.get("continue-on-error", False))
        self.assertLess(self.order.index("GKE authentication"), self.order.index("Set up Google Cloud CLI"))
        self.assertLess(self.order.index("Set up Google Cloud CLI"), self.order.index(step["name"]))
        self.assertLess(self.order.index(step["name"]), self.order.index("Run Helmfile"))
        self.assertNotIn("clusters describe", step["run"])
        for line in ("get ingressclass kong", "get crd issuers.cert-manager.io",
                     'wait pods -l "$KONG_POD_SELECTOR" --for=condition=Ready',
                     '--require-labels "$KONG_POD_SELECTOR"'):
            self.assertIn(line, step["run"])
        name, component = "app.kubernetes.io/name", "app.kubernetes.io/component"
        gateway = {name: "gateway", component: "app"}
        canary = {name: "canary", component: "app"}
        good, bad = "127.0.0.1,::1", "0.0.0.0/0"
        def pod(labels, trusted=good, ready=True):
            return {"labels": labels, "trusted": trusted, "ready": ready}
        cases = [
            ("Local", gateway, [pod(gateway)], None),
            ("Cluster", gateway, [pod(gateway)], "externalTrafficPolicy Local required"),
            ("Local", gateway, [pod(gateway, bad)], "Kong prerequisite failed"),
            # An untrusted kong.podSelector pod outside the proxy Service: only the first check sees it.
            ("Local", gateway, [pod(gateway), pod({name: "gateway", component: "admin"}, bad)], "Set gateway.env.trusted_ips"),
            # The Service also selects a canary outside kong.podSelector, so the label check rejects it.
            ("Local", {component: "app"}, [pod(gateway), pod(canary, bad)], "Kong prerequisite failed"),
            ("Local", {component: "app"}, [pod(gateway), pod(canary)], "must match kong.podSelector"),
            # A Service selector sharing kong.podSelector's key with another value selects only outsiders.
            ("Local", {name: "other"}, [pod(gateway), pod({name: "other"})], "must match kong.podSelector"),
            ("Local", {}, [pod(gateway)], "Kong proxy Service must select its gateway pods"),
            ("Local", {name: "other"}, [pod(gateway)], "No Kong gateway pods matched"),
            ("Local", gateway, [pod(gateway), pod(gateway, ready=False)], "timed out waiting"),
            # An unready kong.podSelector pod outside the Service selector still blocks the deploy.
            ("Local", gateway, [pod(gateway), pod({name: "gateway", component: "admin"}, ready=False)], "timed out waiting"),
        ]
        for policy, selector, pods, expected_error in cases:
            with self.subTest(policy=policy, selector=selector, pods=pods), tempfile.TemporaryDirectory() as directory_name:
                directory = Path(directory_name)
                (directory / "scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
                kubectl = directory / "kubectl"
                kubectl.write_text("#!" + sys.executable + "\n" + """
import json, os, re, sys
args = sys.argv[1:]
pods = json.loads(os.environ['TEST_PODS'])
def selected():
    selector = args[args.index('-l') + 1]
    requirements = []
    for item in selector.split(','):
        match = re.fullmatch(r'([^=,!]+)=([^=,]*)', item)
        if not match:
            sys.exit('unsupported label selector: ' + selector)
        requirements.append(match.groups())
    return [p for p in pods if all(p['labels'].get(key) == value for key, value in requirements)]
if 'service' in args:
    print(json.dumps({'metadata': {'name': 'kong-gateway-proxy'},
                      'spec': {'type': 'LoadBalancer', 'externalTrafficPolicy': os.environ['TEST_POLICY'],
                               'selector': json.loads(os.environ['TEST_SERVICE_SELECTOR'])},
                      'status': {'loadBalancer': {'ingress': [{'ip': '192.0.2.1'}]}}}))
elif 'wait' in args:
    matched = selected()
    if not matched:
        sys.exit('error: no matching resources found')
    if not all(p['ready'] for p in matched):
        sys.exit('error: timed out waiting for the condition')
elif 'pods' in args and 'get' in args:
    matched = selected()
    if args[-1].startswith('go-template='):
        print(len(matched))
    else:
        print(json.dumps({'items': [{'metadata': {'labels': p['labels']},
            'spec': {'containers': [{'name': 'proxy', 'image': 'kong:3.9',
            'env': [{'name': 'KONG_TRUSTED_IPS', 'value': p['trusted']}]}]}} for p in matched]}))
""")
                kubectl.chmod(0o700)
                result = self.run_step(step, directory, TEST_POLICY=policy, TEST_SERVICE_SELECTOR=json.dumps(selector),
                                       TEST_PODS=json.dumps(pods))
                if expected_error is None:
                    self.assertEqual(result.returncode, 0, result.stderr)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(expected_error, result.stderr)

    def test_every_apply_is_verified_after_the_operation(self):
        step = self.steps["Check rollout and certificates"]
        self.assertEqual(step["if"], "inputs.arguments == 'apply'")
        self.assertFalse(step.get("continue-on-error", False))
        self.assertLess(self.order.index("Run Helmfile"), self.order.index(step["name"]))
        self.assertEqual(step["run"].strip(), "python3 scripts/verify-helmfile.py")

    def test_published_render_is_checked_before_the_operation(self):
        step = self.steps["Render and validate published charts"]
        self.assertIsNone(step.get("if"))
        self.assertFalse(step.get("continue-on-error", False))
        self.assertLess(self.order.index(step["name"]), self.order.index("Run Helmfile"))
        for valid in (True, False):
            with self.subTest(valid=valid), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                (directory / "scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
                write_values(directory, ready())
                documents = rendered_fixture()
                if not valid:
                    documents[0]["spec"]["template"]["spec"]["containers"][0]["env"][0]["value"] = ""
                source = directory / "source.yaml"
                source.write_text(yaml.safe_dump_all(documents))
                helmfile = directory / "helmfile"
                helmfile.write_text("#!" + sys.executable + "\nfrom pathlib import Path\nimport os\nprint(Path(os.environ['TEST_RENDER']).read_text())\n")
                helmfile.chmod(0o700)
                result = self.run_step(step, directory, RUNNER_TEMP=name, TEST_RENDER=str(source))
                if valid:
                    self.assertEqual(result.returncode, 0, result.stderr)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("Require single-hop", result.stderr)

    def test_identity_step_uses_authenticated_identity_in_its_command(self):
        step = self.steps["Verify the deployer service account project"]
        self.assertEqual(step["env"]["AUTHENTICATED_PROJECT"], "${{ steps.auth.outputs.project_id }}")
        for authenticated, expected in (("test-deployment-project", 0), ("another-project", 1)):
            with self.subTest(authenticated=authenticated), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                (directory / "scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
                write_values(directory, ready())
                result = self.run_step(step, directory, AUTHENTICATED_PROJECT=authenticated,
                                       OPERATION="apply", GKE_PROJECT="test-deployment-project")
                if expected == 0:
                    self.assertEqual(result.returncode, 0, result.stderr)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("deployer service account's project", result.stderr)


class DeployOnMerge(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = yaml.safe_load((ROOT / ".github/workflows/run-helmfile.yml").read_text())
        cls.triggers = cls.workflow.get("on", cls.workflow.get(True))

    def test_merge_to_main_applies(self):
        self.assertEqual(self.triggers["push"]["branches"], ["main"])
        self.assertIn("helmfile-app/**", self.triggers["push"]["paths"])
        self.assertEqual(self.workflow["jobs"]["helmfile"]["with"]["arguments"],
                         "${{ github.event_name == 'push' && 'apply' || inputs.arguments }}")

    def test_deploy_waits_for_the_credential_free_switch(self):
        gate = self.workflow["jobs"]["enabled"]
        self.assertNotIn("permissions", gate)
        self.assertNotIn("secrets", gate)
        self.assertEqual(self.workflow["jobs"]["helmfile"]["needs"], "enabled")
        self.assertEqual(self.workflow["jobs"]["helmfile"]["if"],
                         "needs.enabled.outputs.enabled == 'true' || "
                         "(github.event_name == 'workflow_dispatch' && inputs.arguments == 'diff')")
        step = next(s for s in gate["steps"] if s.get("id") == "check")
        for enabled, expected in ((True, "enabled=true"), (False, "enabled=false"), ("yes", "enabled=false")):
            with self.subTest(enabled=enabled), tempfile.TemporaryDirectory() as name:
                directory = Path(name)
                config = ready()
                config["enabled"] = enabled
                write_values(directory, config)
                output = directory / "github-output"
                result = subprocess.run(["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", step["run"]],
                                        cwd=directory, env=dict(os.environ, GITHUB_OUTPUT=str(output)),
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(output.read_text().strip(), expected)

    def test_applies_are_serialized_and_never_cancelled(self):
        common = yaml.safe_load((ROOT / ".github/workflows/common-helmfile.yml").read_text())
        self.assertEqual(common["concurrency"],
                         {"group": "morrowwallet-helmfile-bl-demeter", "cancel-in-progress": False,
                          "queue": "max"})
        for job in common["jobs"].values():
            self.assertNotIn("concurrency", job)

    def test_each_run_deploys_the_current_tip_of_main(self):
        common = yaml.safe_load((ROOT / ".github/workflows/common-helmfile.yml").read_text())
        job = common["jobs"]["helmfile"]
        self.assertEqual(job["if"], "github.ref == 'refs/heads/main'")
        checkout = job["steps"][0]
        self.assertTrue(checkout["uses"].startswith("actions/checkout@"))
        self.assertEqual(checkout["with"]["ref"], "refs/heads/main")

    def test_no_approval_environment_or_decryption_key(self):
        for filename in ("common-helmfile.yml", "run-helmfile.yml", "test-helmfile.yml", "pr-helmfile.yml"):
            text = (ROOT / ".github/workflows" / filename).read_text()
            workflow = yaml.safe_load(text)
            with self.subTest(workflow=filename):
                self.assertNotIn("SOPS_AGE_KEY", text)
                for job in workflow["jobs"].values():
                    self.assertNotIn("environment", job)


class EndpointVerification(unittest.TestCase):
    def response(self, status=None, hostname="api.morrowwallet.com"):
        response = MagicMock()
        response.__enter__.return_value = response
        response.url = "https://" + hostname + "/v1/status"
        response.status = 200
        response.read.return_value = json.dumps(status or {"network": "mainnet", "provider": "koios", "chain": "ok"})
        return response

    def test_network_provider_and_redirect_mismatches_fail_without_retry(self):
        for status in ({"network": "preprod", "provider": "koios", "chain": "ok"},
                       {"network": "mainnet", "provider": "blockfrost", "chain": "ok"}):
            with self.subTest(status=status), patch.object(verify, "urlopen", return_value=self.response(status)) as get, patch.object(verify.time, "sleep"):
                with self.assertRaisesRegex(ValueError, "wrong network or provider"):
                    verify.check_endpoint("mainnet", ready()["deployments"]["mainnet"], "/v1/status")
                self.assertEqual(get.call_count, 1)
        with patch.object(verify, "urlopen", return_value=self.response(hostname="other.example")):
            with self.assertRaisesRegex(ValueError, "Unexpected HTTPS"):
                verify.check_endpoint("mainnet", ready()["deployments"]["mainnet"], "/health")
        downgraded = self.response()
        downgraded.url = "http://api.morrowwallet.com/health"
        with patch.object(verify, "urlopen", return_value=downgraded):
            with self.assertRaisesRegex(ValueError, "Unexpected HTTPS"):
                verify.check_endpoint("mainnet", ready()["deployments"]["mainnet"], "/health")

    def test_startup_tls_and_http_errors_retry_then_recover(self):
        errors = [URLError("certificate not ready"), HTTPError("https://api.morrowwallet.com", 503, "warming up", {}, None)]
        with patch.object(verify, "urlopen", side_effect=errors + [self.response()]) as get, patch.object(verify.time, "sleep") as sleep:
            verify.check_endpoint("mainnet", ready()["deployments"]["mainnet"], "/v1/status")
            self.assertEqual(get.call_count, 3)
            self.assertEqual(sleep.call_count, 2)

    def test_stale_chain_fails_after_bounded_retries_with_context(self):
        with patch.object(verify, "urlopen", return_value=self.response({"network": "mainnet", "provider": "koios", "chain": "stale"})) as get, patch.object(verify.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "mainnet /v1/status: Chain provider"):
                verify.check_endpoint("mainnet", ready()["deployments"]["mainnet"], "/v1/status", attempts=2)
            self.assertEqual(get.call_count, 2)

    def test_rollout_and_certificate_waits_precede_https(self):
        calls = []
        config = ready()
        config["deployments"] = {"mainnet": config["deployments"]["mainnet"]}
        with patch.object(verify.subprocess, "run", side_effect=lambda command, **kwargs: calls.append(command)), patch.object(verify, "check_endpoint", side_effect=lambda *args: calls.append(args[-1])), patch("sys.stdout", new=io.StringIO()):
            verify.verify(config)
        self.assertIn("deployment/cardano-wallet-backend", calls[0])
        self.assertIn("certificate/morrowwallet-tls", calls[1])
        self.assertEqual(calls[2:], ["/health", "/v1/status"])
