"""Check the two ends of each integration against the same pinned expectations."""
import base64
import configparser
import json
import os
import re
import sys
from pathlib import Path

import yaml
from render_diff import agent_pr, objects, pull_request

# Repository, chart path. Each repo also verifies that its own charts exist.
CHARTS = {
    "argocd": ("homeserver", "argocd"),
    "cert-manager": ("homeserver", "cert-manager"),
    "dex": ("homeserver", "dex"),
    "gitlab": ("homeserver", "gitlab"),
    "monitoring": ("homeserver", "monitoring"),
    "opencode": ("homeserver", "opencode"),
    "website": ("homeserver-cv", "chart"),
}
ISSUERS = {"letsencrypt-prod": "acme-v02", "letsencrypt-staging": "acme-staging-v02"}
ORG = "jonesextra"
DEX = "https://dex.tilheini.ch"
ARGO = "https://argocd.tilheini.ch"
GRAFANA = "https://grafana.tilheini.ch"
GITLAB = "https://gitlab.tilheini.ch"
OPENCODE = "https://opencode.tilheini.ch"
OPENCODE_APP = "https://opencode-app.tilheini.ch"
OPENCODE_CALLBACK = OPENCODE + "/oauth2/callback"
HOSTS = {"homeserver": (ARGO, DEX, GITLAB, GRAFANA, OPENCODE, OPENCODE_APP), "homeserver-cv": ("https://tilheini.ch",)}
CALLBACKS = {
    "argocd": {ARGO + "/auth/callback", "http://localhost:8085/auth/callback"},
    "grafana": {GRAFANA + "/login/generic_oauth"},
    "opencode": {OPENCODE_CALLBACK},
}
# Upstream charts need these. Each role lists its only service account and its exact wildcard rules.
WILDCARDS = {
    "ClusterRole -/argocd-application-controller": ("argocd/argocd-application-controller", [
        {"apiGroups": ["*"], "resources": ["*"], "verbs": ["*"]}, {"nonResourceURLs": ["*"], "verbs": ["*"]}]),
    "ClusterRole -/argocd-server": ("argocd/argocd-server", [
        {"apiGroups": ["*"], "resources": ["*"], "verbs": ["delete", "get", "patch"]},
        {"apiGroups": ["*"], "resources": ["*/finalizers"], "verbs": ["update"]}]),
    "Role dex/dex": ("dex/dex", [{"apiGroups": ["dex.coreos.com"], "resources": ["*"], "verbs": ["*"]}]),
}
LEVELS = ("privileged", "baseline", "restricted")
# The lowest Pod Security level of each application, as explained in the README of homeserver.
POD_SECURITY = {"argocd": "restricted", "cert-manager": "restricted", "opencode": "restricted", "website": "restricted",
                "dex": "baseline", "games": "baseline", "gitlab": "baseline", "monitoring": "privileged"}
WORKLOADS = {"Alertmanager", "CronJob", "DaemonSet", "Deployment", "Job", "Pod", "Prometheus", "ReplicaSet", "StatefulSet"}


def require(ok, message):
    if not ok:
        raise SystemExit("Integration check failed: " + message)


def reject(problems):
    require(not problems, "".join(f"\n- {problem}" for problem in problems))


def roles(docs):
    for name, obj in docs.items():
        if obj["kind"] not in ("Role", "ClusterRole"):
            continue
        allowed = WILDCARDS.get(name, (None, []))[1]
        for rule in obj.get("rules") or []:
            # An asterisk in resourceNames is plain text and only narrows the rule.
            scope = [value for key in ("apiGroups", "resources", "verbs", "nonResourceURLs") for value in rule.get(key) or []]
            if rule not in allowed and any("*" in value for value in scope):
                yield (f"{name} has the wildcard rule {json.dumps(rule)}. Name its API groups, resources and verbs. "
                       "If an upstream chart needs it, add the exact rule to WILDCARDS in integrations.py.")
        if obj.get("aggregationRule"):
            yield f"{name} collects the rules of other roles, which can't be checked here. List its rules instead."


def bindings(docs):
    for name, obj in docs.items():
        if obj["kind"] not in ("RoleBinding", "ClusterRoleBinding"):
            continue
        ref = obj["roleRef"]
        namespace = "-" if ref["kind"] == "ClusterRole" else obj["metadata"].get("namespace") or "-"
        role = f"{ref['kind']} {namespace}/{ref['name']}"
        if role not in docs:
            yield (f"{name} grants {ref['kind']} {ref['name']}, which this repository doesn't render, so its rules "
                   "can't be checked. Bind a role from this repository that names what it needs.")
        owner = WILDCARDS.get(role, (None,))[0]
        for subject in obj.get("subjects") or []:
            account = f"{subject.get('namespace')}/{subject['name']}"
            if subject["kind"] != "ServiceAccount":
                yield f"{name} gives access to the {subject['kind']} {subject['name']}. Bind the ServiceAccount that needs it."
            elif owner and account != owner:
                yield f"{name} gives the wildcard role {ref['name']} to {account}. Only {owner} may have it."


def every_pod(policy):
    return policy["kind"] == "NetworkPolicy" and not any((policy["spec"].get("podSelector") or {}).values())


def denies_by_default(policy):
    return every_pod(policy) and {"Ingress", "Egress"} <= set(policy["spec"].get("policyTypes") or [])


def every_peer(peer):
    block = peer.get("ipBlock")
    if block:
        return block["cidr"].endswith("/0") and not block.get("except")
    # A podSelector alone stays inside the namespace.
    return set(peer) != {"podSelector"} and not any(any((selector or {}).values()) for selector in peer.values())


def unrestricted(rule):
    # Peers and ports are alternatives, so one open entry opens the rule.
    peers, ports = rule.get("from") or rule.get("to") or [{}], rule.get("ports") or [{}]
    return any(every_peer(peer) for peer in peers) and any("port" not in port for port in ports)


def network_policies(docs):
    denied = {obj["metadata"].get("namespace") for obj in docs.values() if denies_by_default(obj)}
    open_to = {}
    for name, obj in docs.items():
        if every_pod(obj):
            rules = [rule for key in ("ingress", "egress") for rule in obj["spec"].get(key) or []]
            if any(unrestricted(rule) for rule in rules):
                yield f"{name} opens every pod in its namespace to every peer on every port. Name the pods, peers or ports."
        elif obj["kind"] in WORKLOADS and obj["metadata"].get("namespace") not in denied:
            open_to.setdefault(obj["metadata"].get("namespace") or "of the release", name)
    for namespace, name in open_to.items():
        yield (f"the namespace {namespace} runs {name} without a default deny. Add a NetworkPolicy with an empty "
               "podSelector and the policyTypes Ingress and Egress. Charts in homeserver include network-policies from lib/.")


def namespaces(docs):
    for name, obj in docs.items():
        if obj["kind"] == "Namespace":
            yield f"{name} overrides the Pod Security level from apps/ in homeserver. Remove it and let Argo CD create it."


def access(docs):
    return [*roles(docs), *bindings(docs), *network_policies(docs), *namespaces(docs)]


def pod_security(docs):
    for app in (*CHARTS, "games"):
        lowest = POD_SECURITY[app]
        spec = docs[f"{'ApplicationSet' if app == 'games' else 'Application'} argocd/{app}"]["spec"]
        if app == "games":
            spec = spec["template"]["spec"]
        metadata = (spec.get("syncPolicy") or {}).get("managedNamespaceMetadata") or {}
        level = (metadata.get("labels") or {}).get("pod-security.kubernetes.io/enforce")
        if level not in LEVELS[LEVELS.index(lowest):]:
            yield (f"{app} sets the Pod Security level {level}, but needs {lowest} or stricter. If its pods can't run with that, "
                   "explain the lower level in the README of homeserver and change POD_SECURITY in integrations.py.")


def applications(docs):
    apps = {**CHARTS, "root": ("homeserver", "apps")}
    expected_apps = {f"Application argocd/{name}" for name in apps} | {"ApplicationSet argocd/games"}
    require({name for name in docs if name.startswith(("Application ", "ApplicationSet "))} == expected_apps,
            "check the list of Argo CD applications and their sources in integrations.py")
    for app, (repo, path) in apps.items():
        spec = docs[f"Application argocd/{app}"]["spec"]
        render_target(spec, app, "argocd" if app == "root" else app)
        source = spec["source"]
        expected = f"https://github.com/Tilusch/{repo}.git"
        require((source["repoURL"], source["targetRevision"], source["path"]) == (expected, "main", path),
                f"{app} must read {expected} at main, path {path}")
    games = docs["ApplicationSet argocd/games"]["spec"]
    git = games["generators"][0]["git"]
    template = games["template"]
    game = "{{.path.basename}}"
    require(template.get("metadata", {}).get("name") == game, "name each game Application after its game directory")
    render_target(template["spec"], "games", game)
    source = template["spec"]["source"]
    require(git["repoURL"] == source["repoURL"] == "https://github.com/Tilusch/homeserver-games.git"
            and git["revision"] == source["targetRevision"] == "main"
            and git["directories"] == [{"path": "games/*"}]
            and source["path"] == "charts/{{.path.basename}}"
            and source["helm"]["valueFiles"] == ["../../games/{{.path.basename}}/values.yaml"],
            "games must pair each games/<name>/values.yaml with charts/<name> on main")
    require((games.get("syncPolicy") or {}).get("preserveResourcesOnDeletion") is True,
            "the games ApplicationSet must keep worlds when a game folder disappears (preserveResourcesOnDeletion)")


def render_target(spec, app, namespace):
    destination = spec.get("destination") or {}
    require(destination.get("server") == "https://kubernetes.default.svc" and not destination.get("name"),
            f"{app} must target the local Kubernetes API server")
    require(destination.get("namespace") == namespace, f"{app} must deploy to namespace {namespace}")
    require(not spec.get("sources"), f"{app} must use the single source checked in CI")
    helm = spec["source"].get("helm") or {}
    if app == "root":
        require(not helm, "root reads the apps directory without Helm")
        return
    require(helm.get("releaseName") == namespace, f"{app} must use the Helm release name {namespace} rendered in CI")
    if app != "games":
        require(not helm.get("valueFiles"), f"{app} must use the chart values rendered in CI")


def issuers(docs):
    for issuer, server in ISSUERS.items():
        url = docs[f"ClusterIssuer -/{issuer}"]["spec"]["acme"]["server"]
        require(url == f"https://{server}.api.letsencrypt.org/directory", f"wrong ACME server for {issuer}")


def certificates(docs, hosts):
    production = set()
    for obj in docs.values():
        if obj["kind"] != "Ingress":
            continue
        issuer = obj["metadata"].get("annotations", {}).get("cert-manager.io/cluster-issuer")
        require(issuer is None or issuer in ISSUERS, "Ingress references an unknown ClusterIssuer")
        for host in {"https://" + rule.get("host", "") for rule in obj["spec"].get("rules", [])} & set(hosts):
            require(issuer == "letsencrypt-prod", f"{host} must reference ClusterIssuer letsencrypt-prod")
            production.add(host)
    for host in hosts:
        require(host in production, f"missing Ingress for {host}")


def argocd_access(docs):
    cm = docs["ConfigMap argocd/argocd-cm"]["data"]
    oidc = yaml.safe_load(cm["oidc.config"])
    require(cm["url"] == ARGO and oidc["clientID"] == "argocd" and oidc["issuer"] == DEX,
            "Argo CD sign-in must match the Dex issuer and client")
    require(cm.get("users.anonymous.enabled") != "true"
            and docs["ConfigMap argocd/argocd-cmd-params-cm"]["data"].get("server.disable.auth") != "true",
            "Argo CD must require a sign-in")
    require(docs["ConfigMap argocd/argocd-rbac-cm"]["data"].get("policy.default") in (None, "", "role:readonly"),
            "Argo CD must not give more than role:readonly to everyone who signs in")


def dex(docs):
    config = yaml.safe_load(base64.b64decode(docs["Secret dex/dex"]["data"]["config.yaml"]))
    require(config["issuer"] == DEX, "Dex issuer differs from the consumer URLs")
    clients = config["staticClients"]
    require(len(clients) == len(CALLBACKS) and {c["id"]: set(c["redirectURIs"]) for c in clients} == CALLBACKS,
            "Dex clients and callbacks must match Argo CD, its CLI, Grafana and OpenCode")
    require(any(c["id"] == "opencode" and c.get("secretEnv") == "OPENCODE_CLIENT_SECRET"
                and not c.get("public") and "secret" not in c for c in clients),
            "Dex must read the OpenCode client secret from OPENCODE_CLIENT_SECRET")
    require(any(c["type"] == "github" and c["config"]["redirectURI"] == DEX + "/callback"
                for c in config["connectors"]), "GitHub sign-in must return to the Dex callback")
    # The report redacts this Secret, so it cannot show a lost restriction.
    require(all(c["type"] == "github" and [org["name"] for org in c["config"].get("orgs") or []] == [ORG]
                for c in config["connectors"])
            and not config.get("enablePasswordDB") and not config.get("staticPasswords"),
            f"Dex may only sign in members of the GitHub organization {ORG}")


def opencode_routes(docs):
    expected = {
        "Ingress opencode/opencode": (OPENCODE, {"/"}, "opencode-gateway", 4180),
        "Ingress opencode/opencode-app": (OPENCODE_APP, {"/api", "/auth/connect"}, "opencode", 4096),
    }
    hosts = {url.removeprefix("https://") for url, *_ in expected.values()}
    routes = {name for name, obj in docs.items() if obj["kind"] == "Ingress" and (
        name.startswith("Ingress opencode/") or any(rule.get("host") in hosts for rule in obj["spec"].get("rules", [])))}
    require(routes == expected.keys(), "OpenCode must have only the browser and native app Ingresses")
    for name, (url, prefixes, service, port) in expected.items():
        host = url.removeprefix("https://")
        annotations = docs[name]["metadata"]["annotations"]
        ingress = docs[name]["spec"]
        rules, tls = ingress["rules"], ingress.get("tls", [])
        require(ingress.get("ingressClassName") == "traefik" and not ingress.get("defaultBackend")
                and annotations.get("traefik.ingress.kubernetes.io/router.entrypoints") == "websecure"
                and annotations.get("traefik.ingress.kubernetes.io/router.tls") == "true"
                and len(tls) == 1 and tls[0]["hosts"] == [host] and len(rules) == 1 and rules[0]["host"] == host,
                f"serve {name} only on {url} via websecure")
        paths = rules[0]["http"]["paths"]
        require(len(paths) == len(prefixes) and {p["path"] for p in paths} == prefixes,
                f"{url} must serve only {', '.join(sorted(prefixes))}")
        ports = docs[f"Service opencode/{service}"]["spec"]["ports"]
        backends = [{"number": port}] + [{"name": p["name"]} for p in ports if p["port"] == port and "name" in p]
        require(all(p["pathType"] == "Prefix" and p["backend"]["service"]["name"] == service
                    and p["backend"]["service"]["port"] in backends for p in paths),
                f"route {url} only to {service} on port {port} using Prefix paths")


def opencode(docs):
    opencode_routes(docs)
    deployment = docs["Deployment opencode/opencode-gateway"]["spec"]
    pod = deployment["template"]
    service = docs["Service opencode/opencode-gateway"]["spec"]
    selector = service.get("selector")
    require(selector and selector == deployment["selector"]["matchLabels"]
            and selector.items() <= pod["metadata"]["labels"].items(),
            "the OpenCode gateway Service must select the OAuth2 Proxy pods")
    main = {c["name"]: c for c in pod["spec"]["containers"]}["main"]
    targets = {p["name"] for p in main.get("ports", []) if p["containerPort"] == 4180 and "name" in p}
    ports = [p for p in service["ports"] if p["port"] == 4180 and p.get("protocol", "TCP") == "TCP"]
    require(len(ports) == 1 and ports[0].get("targetPort", 4180) in {4180, *targets},
            "the OAuth2 Proxy Service must forward TCP port 4180 to the gateway")
    args = main["args"]
    required = {"--alpha-config=/etc/opencode-access/proxy.yaml", "--redirect-url=" + OPENCODE_CALLBACK,
                "--authenticated-emails-file=/etc/opencode-access/owner-email"}
    keys = {arg.partition("=")[0] for arg in required}
    require({arg for arg in args if arg.partition("=")[0] in keys} == required
            and not any(arg.startswith(("--skip-auth-", "--email-domain")) for arg in args),
            "OpenCode must use the Dex callback and owner email file without sign-in exceptions")
    proxy = yaml.safe_load(docs["ConfigMap opencode/opencode-gateway"]["data"]["proxy.yaml"])
    providers = proxy["providers"]
    require(len(providers) == 1 and providers[0]["provider"] == "oidc" and providers[0]["clientID"] == "opencode"
            and providers[0]["oidcConfig"]["issuerURL"] == DEX
            and providers[0].get("clientSecretFile") == "/etc/opencode-access/client-secret",
            "the OpenCode gateway must use the OpenCode client at the Dex issuer")
    upstreams = proxy["upstreamConfig"]["upstreams"]
    require(len(upstreams) == 1 and upstreams[0]["uri"] == "http://opencode:4096" and upstreams[0]["path"] == "/",
            "the OpenCode gateway must proxy only to the OpenCode server")
    server = docs["Service opencode/opencode"]["spec"]
    require(server.get("type", "ClusterIP") == "ClusterIP" and not server.get("externalIPs")
            and any(p["port"] == 4096 and p.get("protocol", "TCP") == "TCP" for p in server["ports"]),
            "keep the OpenCode server on an internal Service on port 4096")


def monitoring(docs):
    data = docs["ConfigMap monitoring/grafana"]["data"]
    sources = yaml.safe_load(data["datasources.yaml"])["datasources"]
    urls = set()
    for obj in docs.values():
        if obj["kind"] != "Service":
            continue
        name, namespace = obj["metadata"]["name"], obj["metadata"].get("namespace", "monitoring")
        target = obj["spec"].get("selector", {}).get("operator.prometheus.io/name")
        if f"Prometheus {namespace}/{target}" in docs:
            for port in obj["spec"]["ports"]:
                if port.get("name") == "http-web" and port.get("protocol", "TCP") == "TCP":
                    urls.add(f"http://{name}.{namespace}.svc:{port['port']}")
    require(any(s["type"] == "prometheus" and s.get("isDefault") is True and s["url"] in urls
                and s.get("access", "proxy") == "proxy" for s in sources),
            "Grafana's default datasource must use the rendered Prometheus Service and its HTTP port")
    ini = configparser.ConfigParser(interpolation=None)
    ini.read_string(data["grafana.ini"])
    auth = ini["auth.generic_oauth"]
    require(ini["server"]["root_url"] == GRAFANA and auth.getboolean("enabled") and auth["client_id"] == "grafana"
            and auth["auth_url"] == DEX + "/auth" and auth["token_url"] == DEX + "/token"
            and auth["api_url"] == DEX + "/userinfo", "Grafana OAuth must match the Dex client and endpoints")
    # Environment variables override grafana.ini.
    variables = {variable["name"] for obj in docs.values() if obj["kind"] == "Deployment"
                 for container in obj["spec"]["template"]["spec"]["containers"] for variable in container.get("env") or []}
    require(not ini.getboolean("auth.anonymous", "enabled", fallback=False) and "GF_AUTH_ANONYMOUS_ENABLED" not in variables,
            "Grafana must not allow anonymous access")


def volumes(docs):
    for name, obj in docs.items():
        if obj["kind"] == "Deployment" and any(
                "persistentVolumeClaim" in volume for volume in obj["spec"]["template"]["spec"].get("volumes") or []):
            require((obj["spec"].get("strategy") or {}).get("type") == "Recreate" and obj["spec"].get("replicas", 1) in (0, 1),
                    f"{name} mounts a PersistentVolumeClaim and must use the Recreate strategy with one replica")


def gitlab(docs):
    ingress = docs["Ingress gitlab/gitlab"]["spec"]
    host = GITLAB.removeprefix("https://")
    require(ingress.get("tls") == [{"hosts": [host], "secretName": "gitlab-tls"}]
            and [rule.get("host") for rule in ingress["rules"]] == [host],
            "GitLab must serve its public hostname over TLS")
    claim = docs["PersistentVolumeClaim gitlab/gitlab"]["metadata"]
    options = (claim.get("annotations") or {}).get("argocd.argoproj.io/sync-options", "").split(",")
    require({"Prune=false", "Delete=false"} <= set(options), "retain GitLab data on prune and deletion")
    pod = docs["Deployment gitlab/gitlab"]["spec"]["template"]["spec"]
    require(pod.get("automountServiceAccountToken") is False
            and any(v.get("persistentVolumeClaim", {}).get("claimName") == "gitlab" for v in pod.get("volumes", [])),
            "GitLab needs its retained claim and no API token")


def worlds(docs):
    for name, obj in docs.items():
        if obj["kind"] == "PersistentVolumeClaim":
            options = (obj["metadata"].get("annotations") or {}).get("argocd.argoproj.io/sync-options", "").split(",")
            require({"Prune=false", "Delete=false"} <= set(options),
                    f"{name} holds a world and needs the sync options Prune=false,Delete=false")


def mods(docs):
    return json.loads(docs["ConfigMap -/vintage-story-config"]["data"]["mods.json"])


def mod_changes(before, after, request):
    old = {pin["id"]: pin for pin in before}
    new = {pin["id"]: pin for pin in after}
    require(len(new) == len(after), "duplicate Vintage Story mod ID")
    changed = {key for key in old.keys() | new.keys() if old.get(key) != new.get(key)}
    if changed:
        print("Changed Vintage Story mods: " + ", ".join(sorted(changed)))
    if request is None:
        expected = os.environ.get("EXPECTED_MODS")
    else:
        lines = re.findall(r"(?im)^Expected mods:[ \t]*(.*)$", request.get("body") or "")
        require(len(lines) <= 1, "use at most one Expected mods line")
        expected = lines[0] if lines else None
        if changed and agent_pr(request):
            require(expected, "declare the requested mod IDs with Expected mods: first, second")
    if expected is not None:
        require({item.strip() for item in expected.split(",")} == changed, "unexpected set of Vintage Story mod IDs")


def check(repo, docs, base):
    if repo == "homeserver-ci":
        expected = {"CustomResourceDefinition -/widgets.selftest.example", "Widget -/one", "Deployment -/web"}
        require(set(docs) == expected, "the CI fixture must include exactly the Widget CRD, Widget and Deployment")
        return
    volumes(docs)
    if repo == "homeserver-games":
        worlds(docs)
        require(Path("games").is_dir(), "missing games directory for the ApplicationSet")
        for game in Path("games").glob("*/"):
            require((game / "values.yaml").is_file() and Path("charts", game.name, "Chart.yaml").is_file(),
                    f"missing values or chart for {game}")
            # The render has no namespaces, so one game could hide that another one has no policy.
            require(denies_by_default(docs[f"NetworkPolicy -/{game.name}"]),
                    f"NetworkPolicy {game.name} must select every pod and list the policyTypes Ingress and Egress")
        reject(access(docs))
        pins = mods(docs)
        require(pins == yaml.safe_load(Path("games/vintage-story/values.yaml").read_text()).get("mods", []),
                "vintage-story-config must contain exactly the requested mods")
        mod_changes(mods(objects(base.read_text())) if base.is_file() else pins, pins, pull_request())
        return
    paths = [path for name, path in CHARTS.values() if name == repo]
    require(paths and all(Path(path, "Chart.yaml").is_file() for path in paths), f"check the Argo CD chart path for {repo}")
    certificates(docs, HOSTS[repo])
    if repo != "homeserver":
        reject(access(docs))
        return
    issuers(docs)
    applications(docs)
    reject([*access(docs), *pod_security(docs)])
    argocd_access(docs)
    dex(docs)
    gitlab(docs)
    monitoring(docs)
    opencode(docs)


if __name__ == "__main__":
    repo = sys.argv[1].rstrip("/").split("/")[-1].removesuffix(".git")
    try:
        head = Path(sys.argv[2])
        check(repo, objects(head.read_text()), head.with_name("base.yaml"))
    except KeyError as error:
        sys.exit(f"Integration check failed in {repo}: missing {error}")
    except (ValueError, TypeError, AttributeError, IndexError, yaml.YAMLError, configparser.Error):
        sys.exit(f"Integration check failed in {repo}: invalid rendered configuration")
    print(f"Integration checks passed for {repo}.")
