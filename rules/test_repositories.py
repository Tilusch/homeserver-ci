"""Every repository check: a valid render passes and each single break fails."""
import base64
import contextlib
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import integrations
from jsonpointer import JsonPointer

GITHUB = "https://github.com/Tilusch/{}.git"
PLATFORM_CHARTS = ("argocd", "cert-manager", "dex", "gitlab", "monitoring", "opencode")


def ingress(url, issuer="letsencrypt-prod"):
    return {"kind": "Ingress", "metadata": {"annotations": {"cert-manager.io/cluster-issuer": issuer}},
            "spec": {"rules": [{"host": url.removeprefix("https://")}]}}


def app(name, source):
    labels = {"pod-security.kubernetes.io/enforce": integrations.POD_SECURITY.get(name)}
    return {"source": source, "syncPolicy": {"managedNamespaceMetadata": {"labels": labels}}}


def default_deny(namespace=None):
    return {"kind": "NetworkPolicy", "metadata": {"namespace": namespace},
            "spec": {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]}}


def role(name):
    """A role that upstream needs, its binding and a role with named permissions."""
    kind, _, key = name.partition(" ")
    namespace, _, short = key.partition("/")
    account, rules = integrations.WILDCARDS[name]
    owner, _, user = account.partition("/")
    return {name: {"kind": kind, "metadata": {}, "rules": [*rules, {"apiGroups": [""], "resources": ["pods"], "verbs": ["get"]}]},
            f"{kind}Binding {key}": {"kind": f"{kind}Binding", "metadata": {"namespace": namespace.strip("-")},
                                     "roleRef": {"kind": kind, "name": short},
                                     "subjects": [{"kind": "ServiceAccount", "namespace": owner, "name": user}]}}


def argocd():
    docs = argo_sources()
    server = "https://kubernetes.default.svc"
    for name in (*PLATFORM_CHARTS, "website", "root"):
        spec = docs[f"Application argocd/{name}"]["spec"]
        spec["destination"] = {"server": server, "namespace": "argocd" if name == "root" else name}
        if name != "root":
            spec["source"]["helm"] = {"releaseName": name}
    game = docs["ApplicationSet argocd/games"]["spec"]["template"]
    game["metadata"] = {"name": "{{.path.basename}}"}
    game["spec"]["destination"] = {"server": server, "namespace": "{{.path.basename}}"}
    game["spec"]["source"]["helm"]["releaseName"] = "{{.path.basename}}"
    return docs


def argo_sources():
    source = {"repoURL": GITHUB.format("homeserver-games"), "targetRevision": "main", "path": "charts/{{.path.basename}}",
              "helm": {"valueFiles": ["../../games/{{.path.basename}}/values.yaml"]}}
    git = {"repoURL": GITHUB.format("homeserver-games"), "revision": "main", "directories": [{"path": "games/*"}]}
    sources = {name: ("homeserver", name) for name in PLATFORM_CHARTS}
    sources.update(website=("homeserver-cv", "chart"), root=("homeserver", "apps"))
    docs = {f"Application argocd/{name}": {"kind": "Application", "spec": app(name, {
        "repoURL": GITHUB.format(repo), "targetRevision": "main", "path": path})}
        for name, (repo, path) in sources.items()}
    return {**docs, "Ingress argocd/ui": ingress(integrations.ARGO),
            "ApplicationSet argocd/games": {"kind": "ApplicationSet", "spec": {
                "generators": [{"git": git}], "template": {"spec": app("games", source)},
                "syncPolicy": {"preserveResourcesOnDeletion": True}}},
            "ConfigMap argocd/argocd-rbac-cm": {"kind": "ConfigMap", "data": {"policy.default": ""}},
            "ConfigMap argocd/argocd-cmd-params-cm": {"kind": "ConfigMap", "data": {"server.insecure": "true"}},
            "ConfigMap argocd/argocd-cm": {"kind": "ConfigMap", "data": {
                "url": integrations.ARGO, "oidc.config": json.dumps({"clientID": "argocd", "issuer": integrations.DEX})}}}


def github(*orgs, callback=integrations.DEX + "/callback"):
    return {"type": "github", "config": {"redirectURI": callback, "orgs": [{"name": name} for name in orgs]}}


def dex(opencode=None, **change):
    clients = [{"id": k, "redirectURIs": sorted(v)} for k, v in integrations.CALLBACKS.items() if k != "opencode"]
    clients.append({"id": "opencode", "secretEnv": "OPENCODE_CLIENT_SECRET",
                    "redirectURIs": ["https://opencode.tilheini.ch/oauth2/callback"], **(opencode or {})})
    config = {"issuer": integrations.DEX,
              "staticClients": clients,
              "connectors": [github(integrations.ORG)], **change}
    data = {"config.yaml": base64.b64encode(json.dumps(config).encode())}
    return {"Secret dex/dex": {"kind": "Secret", "data": data}, "Ingress dex/dex": ingress(integrations.DEX)}


def issuers():
    return {f"ClusterIssuer -/{name}": {"kind": "ClusterIssuer", "spec": {"acme": {
        "server": f"https://{host}.api.letsencrypt.org/directory"}}} for name, host in integrations.ISSUERS.items()}


def games():
    volumes = [{"name": "tmp", "emptyDir": {}}, {"name": "world", "persistentVolumeClaim": {"claimName": "world"}}]
    return {"ConfigMap -/vintage-story-config": {"kind": "ConfigMap", "data": {"mods.json": '[{"id": "one"}]'}},
            "PersistentVolumeClaim -/world": {"kind": "PersistentVolumeClaim", "metadata": {
                "annotations": {"argocd.argoproj.io/sync-options": "Prune=false,Delete=false"}}},
            "NetworkPolicy -/vintage-story": default_deny(),
            "Deployment -/game": {"kind": "Deployment", "metadata": {}, "spec": {
                "strategy": {"type": "Recreate"}, "template": {"spec": {"volumes": volumes}}}}}


MONITORING = {
    "Prometheus monitoring/prom": {"kind": "Prometheus", "metadata": {"namespace": "monitoring"}},
    "NetworkPolicy monitoring/default-deny": default_deny("monitoring"),
    "Deployment monitoring/grafana": {"kind": "Deployment", "metadata": {"namespace": "monitoring"}, "spec": {"template": {"spec": {
        "containers": [{"name": "grafana", "env": [{"name": "POD_IP"}]}, {"name": "sidecar"}]}}}},
    "Service monitoring/prom": {"kind": "Service", "metadata": {"name": "prom"}, "spec": {
        "selector": {"operator.prometheus.io/name": "prom"}, "ports": [{"name": "http-web", "port": 9090}]}},
    "ConfigMap monitoring/grafana": {"kind": "ConfigMap", "data": {
        "datasources.yaml": "datasources: [{type: prometheus, isDefault: true, url: 'http://prom.monitoring.svc:9090'}]",
        "grafana.ini": f"[server]\nroot_url = {integrations.GRAFANA}\n[auth.generic_oauth]\nenabled = true\nclient_id = grafana\n"
                       + "".join(f"{key} = {integrations.DEX}/{path}\n" for key, path in
                                 (("auth_url", "auth"), ("token_url", "token"), ("api_url", "userinfo")))}},
}


def opencode_ingress(host, paths, service, port):
    route = ingress("https://" + host)
    route["metadata"]["annotations"].update({"traefik.ingress.kubernetes.io/router.entrypoints": "websecure",
                                              "traefik.ingress.kubernetes.io/router.tls": "true"})
    route["spec"]["ingressClassName"] = "traefik"
    route["spec"]["tls"] = [{"hosts": [host]}]
    route["spec"]["rules"][0]["http"] = {"paths": [
        {"path": path, "pathType": "Prefix", "backend": {"service": {"name": service, "port": {"number": port}}}}
        for path in paths]}
    return route


def opencode():
    labels = {"app": "opencode-gateway"}
    main = {"name": "main", "ports": [{"name": "http", "containerPort": 4180}],
            "args": ["--alpha-config=/etc/opencode-access/proxy.yaml", "--authenticated-emails-file=/etc/opencode-access/owner-email",
                     "--redirect-url=https://opencode.tilheini.ch/oauth2/callback"]}
    proxy = {"providers": [{"provider": "oidc", "clientID": "opencode", "clientSecretFile": "/etc/opencode-access/client-secret",
                            "oidcConfig": {"issuerURL": integrations.DEX}}],
             "upstreamConfig": {"upstreams": [{"uri": "http://opencode:4096", "path": "/"}]}}
    return {"Ingress opencode/opencode": opencode_ingress("opencode.tilheini.ch", ["/"], "opencode-gateway", 4180),
            "Ingress opencode/opencode-app": opencode_ingress("opencode-app.tilheini.ch", ["/api", "/auth/connect"], "opencode", 4096),
            "ConfigMap opencode/opencode-gateway": {"kind": "ConfigMap", "data": {"proxy.yaml": json.dumps(proxy)}},
            "Service opencode/opencode": {"kind": "Service", "metadata": {"name": "opencode"},
                "spec": {"type": "ClusterIP", "ports": [{"port": 4096}]}},
            "NetworkPolicy opencode/default-deny": default_deny("opencode"),
            "Deployment opencode/opencode-gateway": {"kind": "Deployment", "metadata": {"namespace": "opencode"},
                "spec": {"selector": {"matchLabels": labels},
                "template": {"metadata": {"labels": labels}, "spec": {"containers": [main]}}}},
            "Service opencode/opencode-gateway": {"kind": "Service", "metadata": {"name": "opencode-gateway"},
                "spec": {"selector": labels, "ports": [{"port": 4180, "name": "http", "targetPort": 4180}]}}}


def homeserver():
    web = ingress(integrations.GITLAB)
    web["spec"]["tls"] = [{"hosts": ["gitlab.tilheini.ch"], "secretName": "gitlab-tls"}]
    pod = {"automountServiceAccountToken": False, "containers": [], "volumes": [{"persistentVolumeClaim": {"claimName": "gitlab"}}]}
    return {**argocd(), **dex(), **issuers(), **opencode(), "Ingress monitoring/grafana": ingress(integrations.GRAFANA), **MONITORING,
            **{name: obj for key in integrations.WILDCARDS for name, obj in role(key).items()},
            "NetworkPolicy gitlab/default-deny": default_deny("gitlab"),
            "Ingress gitlab/gitlab": web,
            "PersistentVolumeClaim gitlab/gitlab": {"kind": "PersistentVolumeClaim", "metadata": {
                "annotations": {"argocd.argoproj.io/sync-options": "Prune=false,Delete=false"}}},
            "Deployment gitlab/gitlab": {"kind": "Deployment", "metadata": {"namespace": "gitlab"}, "spec": {
                "strategy": {"type": "Recreate"}, "template": {"spec": pod}}}}


class Repositories(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(contextlib.chdir(folder))
        for chart in (*PLATFORM_CHARTS, "chart", "charts/vintage-story"):
            Path(chart).mkdir(parents=True, exist_ok=True)
            Path(chart, "Chart.yaml").touch()
        # In CI the tests see the description of the current pull request.
        self.enterContext(mock.patch.dict(os.environ))
        for name in ("GITHUB_EVENT_PATH", "EXPECTED_MODS"):
            os.environ.pop(name, None)
        Path("games/vintage-story").mkdir(parents=True)
        Path("games/vintage-story/values.yaml").write_text("mods: [{id: one}]")

    def check(self, repo, docs):
        integrations.check(repo, docs, Path("base.yaml"))

    def test_render_targets_match_the_consumer_workflows(self):
        docs = argocd()
        integrations.applications(docs)
        game = "/ApplicationSet argocd~1games/spec/template"
        root = "/Application argocd~1root/spec"
        targets = [f"/Application argocd~1{name}/spec" for name in integrations.CHARTS] + [game + "/spec"]
        changes = {
            **{p + "/destination/namespace": "other" for p in targets + [root]},
            **{p + "/destination/server": "https://other.invalid" for p in targets + [root]},
            **{p + "/source/helm/releaseName": "other" for p in targets},
            game + "/metadata/name": "other",
            root + "/source/helm": {"releaseName": "other"},
            "/Application argocd~1monitoring/spec/source/helm/valueFiles": ["other.yaml"],
            "/Application argocd~1dex/spec/sources": [{"path": "other"}],
        }
        for path, value in changes.items():
            with self.subTest(path=path), self.assertRaises(SystemExit):
                integrations.applications(JsonPointer(path).set(docs, value, inplace=False))

    def test_opencode_requires_the_gateway_on_every_browser_path(self):
        docs = homeserver()
        route = "/Ingress opencode~1opencode/spec"
        paths = route + "/rules/0/http/paths"
        service = "/Service opencode~1opencode-gateway/spec"
        args = "/Deployment opencode~1opencode-gateway/spec/template/spec/containers/0/args"
        direct = {"service": {"name": "opencode", "port": {"number": 4096}}}
        changes = {
            route + "/tls": [], route + "/defaultBackend": direct,
            paths + "/0/backend": direct, paths + "/0/backend/service/port": {"number": 4096},
            paths + "/-": {"path": "/api", "pathType": "Prefix", "backend": direct},
            "/Ingress opencode~1other": ingress("https://other"), "/Ingress other~1alternate": ingress(integrations.OPENCODE),
            "/Service opencode~1opencode/spec/type": "LoadBalancer", "/Service opencode~1opencode/spec/ports/0/port": 8080,
            service + "/selector": {"app": "opencode"}, service + "/ports/0/targetPort": 4096,
            service + "/ports/0/port": 4096, args + "/-": "--skip-auth-route=^/",
            **{args + f"/{index}": "--other" for index in range(3)},
        }
        self.check("homeserver", docs)
        for pointer, value in changes.items():
            with self.subTest(pointer=pointer), self.assertRaises(SystemExit):
                self.check("homeserver", JsonPointer(pointer).set(docs, value, inplace=False))
        JsonPointer(paths + "/0/backend/service/port").set(docs, {"name": "http"})
        JsonPointer(service + "/ports/0/targetPort").set(docs, "http")
        self.check("homeserver", docs)

    def test_opencode_native_app_allows_only_the_password_protected_api_and_connect_paths(self):
        docs = homeserver()
        route = "/Ingress opencode~1opencode-app"
        paths = route + "/spec/rules/0/http/paths"
        annotations = route + "/metadata/annotations/"
        changes = {
            annotations + "cert-manager.io~1cluster-issuer": "letsencrypt-staging",
            annotations + "traefik.ingress.kubernetes.io~1router.entrypoints": "web",
            annotations + "traefik.ingress.kubernetes.io~1router.tls": "false",
            route + "/spec/tls/0/hosts": ["opencode.tilheini.ch"],
            route + "/spec/rules/0/host": "opencode.tilheini.ch",
            paths + "/0/path": "/", paths + "/1/path": "/auth", paths + "/0/pathType": "Exact",
            paths + "/0/backend/service/name": "opencode-gateway", paths + "/1/backend/service/port": {"number": 4180},
            paths + "/-": {"path": "/", "pathType": "Prefix", "backend": {"service": {"name": "opencode", "port": {"number": 4096}}}},
            "/Ingress other~1alternate": ingress(integrations.OPENCODE_APP),
        }
        for pointer, value in changes.items():
            with self.subTest(pointer=pointer), self.assertRaises(SystemExit):
                self.check("homeserver", JsonPointer(pointer).set(docs, value, inplace=False))
        del docs["Ingress opencode/opencode-app"]
        with self.assertRaisesRegex(SystemExit, "missing Ingress"):
            self.check("homeserver", docs)

    def test_opencode_gateway_matches_the_dex_issuer_and_internal_service(self):
        docs = homeserver()
        data = docs["ConfigMap opencode/opencode-gateway"]["data"]
        proxy = json.loads(data["proxy.yaml"])
        changes = {
            "/providers/0/oidcConfig/issuerURL": "https://other", "/providers/0/clientID": "grafana",
            "/providers/0/clientSecretFile": "/other", "/providers/0/provider": "github",
            "/upstreamConfig/upstreams/0/uri": "http://opencode-worker:8090", "/upstreamConfig/upstreams/0/path": "/other",
            "/upstreamConfig/upstreams/-": {"uri": "http://other", "path": "/api"},
        }
        for pointer, value in changes.items():
            data["proxy.yaml"] = json.dumps(JsonPointer(pointer).set(proxy, value, inplace=False))
            with self.subTest(pointer=pointer), self.assertRaises(SystemExit):
                self.check("homeserver", docs)

    def test_each_single_break_fails(self):
        games_source = "/ApplicationSet argocd~1games/spec/template/spec/source"
        git = "/ApplicationSet argocd~1games/spec/generators/0/git"
        issuer = "/metadata/annotations/cert-manager.io~1cluster-issuer"
        cases = (
            ("homeserver", homeserver(), {
                "/Application argocd~1extra": {"kind": "Application"}, "/ApplicationSet argocd~1extra": {"kind": "ApplicationSet"},
                **{f"/Application argocd~1{name}/spec/source/{k}": "other"
                   for name in PLATFORM_CHARTS for k in ("repoURL", "targetRevision", "path")},
                f"{git}/repoURL": "other", f"{git}/revision": "dev", f"{git}/directories": [{"path": "*"}],
                f"{games_source}/repoURL": "other", f"{games_source}/targetRevision": "dev", f"{games_source}/path": "charts/x",
                f"{games_source}/helm/valueFiles": [], "/ConfigMap argocd~1argocd-cm/data/url": "https://other",
                "/ConfigMap argocd~1argocd-cm/data/oidc.config": f"{{clientID: other, issuer: {integrations.DEX}}}",
                "/ApplicationSet argocd~1games/spec/syncPolicy": {}, "/ConfigMap argocd~1argocd-rbac-cm/data/policy.default": "role:admin",
                "/ConfigMap argocd~1argocd-cm/data/users.anonymous.enabled": "true",
                "/ConfigMap argocd~1argocd-cmd-params-cm/data/server.disable.auth": "true",
                "/Ingress argocd~1ui/spec/rules": [], "/Ingress dex~1dex/spec/rules": [], "/Ingress monitoring~1grafana/spec/rules": [],
                "/Ingress opencode~1opencode" + issuer: "letsencrypt-staging",
                "/Application argocd~1gitlab/spec/source/path": "other",
                "/Ingress gitlab~1gitlab" + issuer: "letsencrypt-staging",
                "/Ingress gitlab~1gitlab/spec/rules": [], "/Ingress gitlab~1gitlab/spec/tls": [],
                "/PersistentVolumeClaim gitlab~1gitlab/metadata/annotations": {},
                "/Deployment gitlab~1gitlab/spec/template/spec/volumes": [],
                "/Deployment gitlab~1gitlab/spec/template/spec/automountServiceAccountToken": True,
                "/Ingress dex~1dex" + issuer: "letsencrypt-staging"}),
            ("homeserver", homeserver(), {"/ConfigMap argocd~1argocd-cm/data/oidc.config": "{clientID: argocd, issuer: other}"}),
            ("homeserver", homeserver(), {f"/ClusterIssuer -~1{name}/spec/acme/server": "https://other" for name in integrations.ISSUERS}),
            ("homeserver-cv", {"Ingress website/web": ingress("https://tilheini.ch"), "Ingress website/other": ingress("https://x")}, {
                "/Ingress website~1web" + issuer: "letsencrypt-staging", "/Ingress website~1other" + issuer: "unknown",
                "/Ingress website~1web/spec/rules": []}),
            ("homeserver", homeserver(), {
                "/ConfigMap monitoring~1grafana/data/datasources.yaml": "datasources: []",
                "/ConfigMap monitoring~1grafana/data/grafana.ini":
                    MONITORING["ConfigMap monitoring/grafana"]["data"]["grafana.ini"] + "[auth.anonymous]\nenabled = true\n",
                "/Deployment monitoring~1grafana/spec/template/spec/containers/0/env/0/name": "GF_AUTH_ANONYMOUS_ENABLED",
                "/Deployment monitoring~1grafana/spec/template/spec/volumes": [{"persistentVolumeClaim": {}}]}),
            ("homeserver-games", games(), {
                "/ConfigMap -~1vintage-story-config/data/mods.json": "[]", "/Deployment -~1game/spec/strategy": {}, "/Deployment -~1game/spec/replicas": 2,
                "/Deployment -~1game/spec/strategy/type": "RollingUpdate", "/PersistentVolumeClaim -~1world/metadata": {},
                "/PersistentVolumeClaim -~1world/metadata/annotations/argocd.argoproj.io~1sync-options": "Delete=false",
                "/PersistentVolumeClaim -~1world/metadata/annotations": {"argocd.argoproj.io/sync-options": "Prune=false"}}),
            *(("homeserver", homeserver(), {"/Secret dex~1dex": dex(**change)["Secret dex/dex"]}) for change in (
                {"issuer": "https://other"}, {"enablePasswordDB": True}, {"staticPasswords": [{"email": "a@example.org"}]},
                {"opencode": {"redirectURIs": ["https://other"]}}, {"opencode": {"secretEnv": "OTHER"}},
                {"opencode": {"public": True}},
                {"connectors": [github(integrations.ORG, callback="https://other")]}, {"connectors": [github()]},
                {"connectors": [github(integrations.ORG, "other")]},
                {"connectors": [github(integrations.ORG), {"type": "gitea", "config": {"orgs": [{"name": integrations.ORG}]}}]})),
        )
        for repo, docs, breaks in cases:
            self.check(repo, docs)
            for pointer, value in breaks.items():
                with self.subTest(repo=repo, pointer=pointer), self.assertRaises(SystemExit):
                    self.check(repo, JsonPointer(pointer).set(copy.deepcopy(docs), value, inplace=False))

    def test_access_stays_limited(self):
        admin = {"apiGroups": ["*"], "resources": ["*"], "verbs": ["*"]}
        server, dex_role = "/ClusterRole -~1argocd-server", "/Role dex~1dex"
        controller, binding = "/ClusterRoleBinding -~1argocd-application-controller", "/RoleBinding dex~1dex"
        policy, level = "/NetworkPolicy monitoring~1default-deny/spec", "syncPolicy/managedNamespaceMetadata/labels/pod-security.kubernetes.io~1enforce"
        everyone = {"kind": "Group", "name": "system:authenticated"}
        other = {"kind": "ServiceAccount", "namespace": "monitoring", "name": "grafana"}
        cases = (
            (f"{server}/rules/0", admin, "argocd-server has the wildcard rule"),
            (f"{dex_role}/rules/1/verbs", ["*"], "dex has the wildcard rule"),
            (f"{dex_role}/rules/1/resources", ["pods/*"], "dex has the wildcard rule"),
            ("/ClusterRole -~1new", {"kind": "ClusterRole", "rules": [admin]}, "new has the wildcard rule"),
            (f"{dex_role}/aggregationRule", {"clusterRoleSelectors": [{}]}, "collects the rules"),
            (f"{binding}/roleRef", {"kind": "ClusterRole", "name": "cluster-admin"}, "grants ClusterRole cluster-admin"),
            (f"{binding}/metadata/namespace", "monitoring", "grants Role dex"),
            (f"{binding}/subjects/0", everyone, "Group system:authenticated"),
            (f"{controller}/subjects/0", other, "monitoring/grafana. Only argocd/argocd-application-controller"),
            (f"{policy}/podSelector", {"matchLabels": {"app": "x"}}, "monitoring runs Prometheus monitoring/prom"),
            (f"{policy}/policyTypes", ["Ingress"], "without a default deny"),
            *((f"{policy}/{key}", [rule], "to every peer") for key, rule in (
                ("egress", {}), ("ingress", {"from": []}), ("ingress", {"from": [{}]}), ("egress", {"to": [{}]}),
                ("egress", {"to": [{"ipBlock": {"cidr": "0.0.0.0/0"}}]}), ("ingress", {"from": [{"ipBlock": {"cidr": "::/0"}}]}),
                ("ingress", {"from": [{"namespaceSelector": {}}]}), ("ingress", {"from": [{"namespaceSelector": {}, "podSelector": {}}]}),
                ("ingress", {"from": [{"podSelector": {}}, {"namespaceSelector": {}}]}),
                ("egress", {"ports": [{"protocol": "TCP"}]}), ("egress", {"ports": [{"port": 443}, {"protocol": "UDP"}]}))),
            ("/Namespace -~1dex", {"kind": "Namespace"}, "overrides the Pod Security level"),
            (f"/Application argocd~1argocd/spec/{level}", "privileged", "needs restricted or stricter"),
            (f"/Application argocd~1dex/spec/{level}", None, "level None, but needs baseline"),
            (f"/Application argocd~1gitlab/spec/{level}", "privileged", "gitlab sets"),
            (f"/Application argocd~1opencode/spec/{level}", "baseline", "opencode sets"),
            ("/Application argocd~1website/spec/syncPolicy", None, "website sets"),
            (f"/ApplicationSet argocd~1games/spec/template/spec/{level}", "privileged", "games sets"),
        )
        self.check("homeserver", homeserver())
        for pointer, value, reason in cases:
            docs = JsonPointer(pointer).set(copy.deepcopy(homeserver()), value, inplace=False)
            with self.subTest(pointer=pointer, value=value), self.assertRaisesRegex(SystemExit, reason):
                self.check("homeserver", docs)
        for pointer, value in ((f"/Application argocd~1dex/spec/{level}", "restricted"),
                               (f"{policy}/egress", [
                                   {"ports": [{"port": 443}]}, {"to": [{"podSelector": {}}]},
                                   {"to": [{"namespaceSelector": {}, "podSelector": {"matchLabels": {"app": "x"}}}]},
                                   {"to": [{"namespaceSelector": {"matchLabels": {"name": "x"}}}]},
                                   {"to": [{"ipBlock": {"cidr": "0.0.0.0/0", "except": ["10.0.0.0/8"]}}]},
                                   {"to": [{"ipBlock": {"cidr": "10.0.0.0/8"}}]}]),
                               (f"{dex_role}/rules/1/resourceNames", ["issuers.cert-manager.io/*"])):
            with self.subTest(allowed=pointer):
                self.check("homeserver", JsonPointer(pointer).set(homeserver(), value, inplace=False))

    def test_operator_workloads_need_isolation_without_rendered_statefulsets(self):
        for kind in ("Alertmanager", "Prometheus"):
            docs = {f"{kind} monitoring/example": {"kind": kind, "metadata": {"namespace": "monitoring"}}}
            with self.subTest(kind=kind):
                self.assertIn("without a default deny", next(integrations.network_policies(docs)))
                docs["NetworkPolicy monitoring/default-deny"] = default_deny("monitoring")
                self.assertEqual(list(integrations.network_policies(docs)), [])

    def test_every_access_problem_is_reported_at_once(self):
        docs = homeserver()
        docs["RoleBinding dex/dex"]["roleRef"] = {"kind": "ClusterRole", "name": "cluster-admin"}
        docs["Application argocd/argocd"]["spec"]["syncPolicy"] = {}
        del docs["NetworkPolicy monitoring/default-deny"]
        with self.assertRaisesRegex(SystemExit, "(?s)cluster-admin.*default deny.*argocd sets"):
            self.check("homeserver", docs)

    def test_each_game_and_the_website_deny_traffic_by_default(self):
        website = {"Ingress website/web": ingress("https://tilheini.ch"), "Deployment -/website": {
            "kind": "Deployment", "metadata": {}, "spec": {"template": {"spec": {}}}}}
        self.check("homeserver-cv", {**website, "NetworkPolicy -/website": default_deny()})
        with self.assertRaisesRegex(SystemExit, "default deny"):
            self.check("homeserver-cv", website)
        docs = {**games(), "NetworkPolicy -/other": default_deny()}
        docs["NetworkPolicy -/vintage-story"]["spec"]["policyTypes"] = ["Egress"]
        with self.assertRaisesRegex(SystemExit, "vintage-story must select every pod"):
            self.check("homeserver-games", docs)

    def test_the_chart_stays_where_argocd_reads_it(self):
        docs = {"Ingress website/web": ingress("https://tilheini.ch")}
        self.check("homeserver-cv", docs)
        Path("chart/Chart.yaml").unlink()
        with self.assertRaisesRegex(SystemExit, "chart path"):
            self.check("homeserver-cv", docs)
        for chart in PLATFORM_CHARTS:
            Path(chart, "Chart.yaml").unlink()
            with self.subTest(missing=chart), self.assertRaisesRegex(SystemExit, "chart path"):
                self.check("homeserver", homeserver())
            Path(chart, "Chart.yaml").touch()
        self.check("homeserver", homeserver())

    def test_a_game_needs_its_values_and_its_chart(self):
        for file in ("games/vintage-story/values.yaml", "charts/vintage-story/Chart.yaml"):
            text = Path(file).read_text()
            Path(file).unlink()
            with self.subTest(missing=file), self.assertRaises(SystemExit):
                self.check("homeserver-games", games())
            Path(file).write_text(text)

    def test_an_agent_must_declare_a_mod_change(self):
        Path("base.yaml").write_text("kind: ConfigMap\nmetadata: {name: vintage-story-config}\ndata: {mods.json: '[]'}")
        Path("event.json").write_text(json.dumps({"pull_request": {"head": {"ref": "claude/mods"}}}))
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_PATH": "event.json"}), self.assertRaisesRegex(SystemExit, "Expected mods"):
            self.check("homeserver-games", games())

    def test_the_command_fails_on_missing_or_malformed_objects(self):
        broken = "kind: Ingress\nmetadata: {name: web}\nspec: null"
        for text, reason in (("", "missing Ingress"), (broken, "invalid rendered configuration")):
            Path("head.yaml").write_text(text)
            result = subprocess.run([sys.executable, integrations.__file__, "https://github.com/Tilusch/homeserver.git", "head.yaml"],
                                    capture_output=True, text=True, check=False)
            with self.subTest(reason=reason):
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertRegex(result.stderr, "Integration check failed.*" + reason)
