"""Shared validation for the scoped MorrowWallet deployment settings."""
import re
from pathlib import Path

DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
LABEL_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,61}[A-Za-z0-9])?")
# Every bl-demeter node carries this taint; pods without the toleration stay Pending.
ARM64_TOLERATION = {"key": "kubernetes.io/arch", "operator": "Equal", "value": "arm64", "effect": "NoSchedule"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def validate_label_key(key, message, prefix_message=None):
    parts = key.split("/")
    require(len(parts) <= 2 and LABEL_NAME.fullmatch(parts[-1]), message)
    if len(parts) == 2:
        require(len(parts[0]) <= 253 and all(DNS_LABEL.fullmatch(x) for x in parts[0].split(".")), prefix_message or message)


def validate_toleration(toleration):
    """Apply the Kubernetes Toleration field rules, so a typo fails here, not at apply."""
    require(isinstance(toleration, dict), "Write each toleration as a mapping")
    require(set(toleration) <= {"key", "operator", "value", "effect", "tolerationSeconds"}, "Use only Kubernetes toleration fields")
    key = toleration.get("key", "")
    operator = toleration.get("operator", "Equal")
    value = toleration.get("value", "")
    effect = toleration.get("effect", "")
    require(all(isinstance(x, str) for x in (key, operator, value, effect)), "Use string toleration fields")
    require(operator in {"Equal", "Exists"}, "Use the Equal or Exists toleration operator")
    require(effect in {"", "NoSchedule", "PreferNoSchedule", "NoExecute"}, "Use a Kubernetes taint effect")
    if key:
        validate_label_key(key, "Invalid toleration key")
    else:
        require(operator == "Exists", "A toleration without a key must use Exists")
    if operator == "Exists":
        require(value == "", "An Exists toleration takes no value")
    else:
        require(value == "" or LABEL_NAME.fullmatch(value), "Invalid toleration value")
    if "tolerationSeconds" in toleration:
        require(type(toleration["tolerationSeconds"]) is int, "Use integer tolerationSeconds")
        require(effect == "NoExecute", "tolerationSeconds applies only to NoExecute")


def validate(config, complete=False, require_enabled=False, authenticated_project=None):
    require(isinstance(config, dict), "Add helmfile settings to helmfile-app/values.yaml")
    try:
        cluster = config["cluster"]
        require(cluster["context"] == "bl-demeter", "Only bl-demeter is supported")
        require(cluster["name"] == "dmtr-cluster", "Use the bl-demeter cluster name")
        require(cluster["location"] == "us-central1", "Use the bl-demeter cluster location")
        require(isinstance(config["deployments"], dict), "Configure deployments as a mapping")
        require(set(config["deployments"]) == {"mainnet", "preprod"}, "Configure mainnet and preprod")
        require(config["kong"]["namespace"] == "kong", "Use the shared Kong namespace")
        require(config["kong"]["ingressClass"] == "kong", "Use the shared Kong ingress class")
        require("trustedCidrs" not in config["kong"], "Use single-hop trust; remove trustedCidrs")
        require(DNS_LABEL.fullmatch(config["kong"]["proxyService"]), "Set the Kong proxy Service name")
        labels = config["kong"]["podSelector"]
        require(isinstance(labels, dict) and bool(labels), "Set the Kong gateway pod selector")
        for key, value in labels.items():
            require(isinstance(key, str) and isinstance(value, str), "Use string Kong pod labels")
            validate_label_key(key, "Invalid Kong label name", "Invalid Kong label prefix")
            require(LABEL_NAME.fullmatch(value), "Invalid Kong label value")
        require(isinstance(config["tolerations"], list) and ARM64_TOLERATION in config["tolerations"],
                "Tolerate the bl-demeter arm64 node taint")
        for toleration in config["tolerations"]:
            validate_toleration(toleration)
        require(type(config["backendPort"]) is int and 0 < config["backendPort"] < 65536, "Set an integer backend port")
        require(re.fullmatch(r"[0-9]+[.][0-9]+[.][0-9]+", config["chart"]["version"]), "Pin a chart version")
        require(config["chart"]["source"] == "oci://ghcr.io/yoroi-classic/charts/cardano-wallet-backend", "Use the published backend chart")
        require(config["image"]["repository"] == "ghcr.io/yoroi-classic/cardano-wallet-backend", "Use the backend image repository")
        require(re.fullmatch(r"sha-[0-9a-f]{40}", config["image"]["tag"]), "Pin a full image commit tag")
        hosts = set()
        for network, app in config["deployments"].items():
            require(app["namespace"] == "morrowwallet-" + network, "Use the MorrowWallet network namespace")
            host = app["hostname"]
            require(isinstance(host, str) and host.endswith(".morrowwallet.com") and DNS_LABEL.fullmatch(host[:-len(".morrowwallet.com")]), "Use a valid morrowwallet.com hostname")
            hosts.add(host)
            require(type(app["replicas"]) is int and app["replicas"] == 1, "Review quotas and shared state before scaling")
            require(app["provider"] in {"koios", "blockfrost"}, "Use a supported chart provider")
            require(isinstance(app["existingSecret"], str), "Use a Secret name, not credential values")
            require(app["provider"] != "blockfrost" or app["existingSecret"], "Blockfrost requires an existing Secret")
        require(len(hosts) == 2, "Use distinct mainnet and preprod hostnames")
        require(type(config["enabled"]) is bool, "Set a boolean Helmfile enabled flag")
        if require_enabled:
            require(config["enabled"] is True, "Enable Helmfile only after setup is complete")
        if complete:
            require(config["kong"]["proxyService"] != "replace-with-kong-proxy-service", "Set the actual Kong proxy Service name")
            require(config["image"]["tag"] != "sha-" + "0" * 40, "Set a published image commit tag")
            require(re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", cluster["project"]), "Set the GKE project")
            require(re.fullmatch(r"[^@\s]+@[^@\s]+[.][^@\s]+", config["acme"]["email"]), "Set the ACME contact email")
        if authenticated_project is not None:
            require(bool(authenticated_project) and cluster["project"] == authenticated_project, "The configured project must match the deployer service account's project")
    except (KeyError, TypeError) as error:
        raise ValueError("Missing or malformed Helmfile configuration: " + str(error)) from error


def write_github_env(config, path):
    values = {"GKE_" + key.upper(): config["cluster"][key] for key in ("project", "name", "location", "context")}
    values["KONG_PROXY_SERVICE"] = config["kong"]["proxyService"]
    values["KONG_POD_SELECTOR"] = ",".join(key + "=" + value for key, value in sorted(config["kong"]["podSelector"].items()))
    for value in values.values():
        require(isinstance(value, str) and "\n" not in value and "\r" not in value, "Invalid cluster setting")
    with Path(path).open("a") as output:
        for key, value in values.items():
            output.write(key + "=" + value + "\n")


def validate_gateway(pods, required_labels=None):
    """Require an explicit environment override with the standard Kong entrypoint.

    Kubernetes explicit env overrides envFrom, and Kong env overrides kong.conf.
    Reject envFrom/custom entrypoints here rather than read shared credentials or
    accept an unverified startup configuration. With required_labels, every pod
    must also carry those labels (the backend NetworkPolicy admits only them).
    """
    require(bool(pods.get("items")), "No Kong gateway pods matched")
    for pod in pods["items"]:
        if required_labels:
            labels = pod["metadata"].get("labels") or {}
            require(all(labels.get(key) == value for key, value in required_labels.items()),
                    "Every pod behind the Kong proxy Service must match kong.podSelector")
        containers = [c for c in pod["spec"]["containers"] if c["name"] == "proxy"]
        require(len(containers) == 1, "Expected the Kong chart's proxy container")
        proxy = containers[0]
        require(re.fullmatch(r"(?:docker\.io/)?(?:library/kong|kong|kong/kong-gateway)(?::[A-Za-z0-9_.-]+|@sha256:[0-9a-f]{64})", proxy["image"]), "Use the standard official Kong image for the verified entrypoint")
        require(not proxy.get("command") and not proxy.get("args"), "Custom Kong entrypoints require review before deployment")
        require(not proxy.get("envFrom"), "Unverified Kong envFrom configuration is unsupported")
        trusted = [e for e in proxy.get("env", []) if e["name"] == "KONG_TRUSTED_IPS"]
        require(len(trusted) == 1 and trusted[0].get("value") == "127.0.0.1,::1" and "valueFrom" not in trusted[0],
                "Set gateway.env.trusted_ips explicitly to 127.0.0.1,::1 through Blink Labs infrastructure")
