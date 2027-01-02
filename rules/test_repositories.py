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


def ingress(url, issuer="letsencrypt-prod"):
    return {"kind": "Ingress", "metadata": {"annotations": {"cert-manager.io/cluster-issuer": issuer}},
            "spec": {"rules": [{"host": url.removeprefix("https://")}]}}


def argocd():
    docs = argo_sources()
    server = "https://kubernetes.default.svc"
    for name in (*integrations.CHARTS, "root"):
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
    docs = {f"Application argocd/{name}": {"kind": "Application", "spec": {"source": {
        "repoURL": GITHUB.format(repo), "targetRevision": "main", "path": path}}}
        for name, (repo, path) in {**integrations.CHARTS, "root": ("homeserver", "apps")}.items()}
    return {**docs, "Ingress argocd/ui": ingress(integrations.ARGO),
            "ApplicationSet argocd/games": {"kind": "ApplicationSet", "spec": {
                "generators": [{"git": git}], "template": {"spec": {"source": source}},
                "syncPolicy": {"preserveResourcesOnDeletion": True}}},
            "ConfigMap argocd/argocd-rbac-cm": {"kind": "ConfigMap", "data": {"policy.default": ""}},
            "ConfigMap argocd/argocd-cmd-params-cm": {"kind": "ConfigMap", "data": {"server.insecure": "true"}},
            "ConfigMap argocd/argocd-cm": {"kind": "ConfigMap", "data": {
                "url": integrations.ARGO, "oidc.config": json.dumps({"clientID": "argocd", "issuer": integrations.DEX})}}}


def github(*orgs, callback=integrations.DEX + "/callback"):
    return {"type": "github", "config": {"redirectURI": callback, "orgs": [{"name": name} for name in orgs]}}


def dex(**change):
    config = {"issuer": integrations.DEX,
              "staticClients": [{"id": k, "redirectURIs": sorted(v)} for k, v in integrations.CALLBACKS.items()],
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
            "Deployment -/game": {"kind": "Deployment", "spec": {
                "strategy": {"type": "Recreate"}, "template": {"spec": {"volumes": volumes}}}}}


MONITORING = {
    "Prometheus monitoring/prom": {"kind": "Prometheus"},
    "Deployment monitoring/grafana": {"kind": "Deployment", "spec": {"template": {"spec": {
        "containers": [{"name": "grafana", "env": [{"name": "POD_IP"}]}, {"name": "sidecar"}]}}}},
    "Service monitoring/prom": {"kind": "Service", "metadata": {"name": "prom"}, "spec": {
        "selector": {"operator.prometheus.io/name": "prom"}, "ports": [{"name": "http-web", "port": 9090}]}},
    "ConfigMap monitoring/grafana": {"kind": "ConfigMap", "data": {
        "datasources.yaml": "datasources: [{type: prometheus, isDefault: true, url: 'http://prom.monitoring.svc:9090'}]",
        "grafana.ini": f"[server]\nroot_url = {integrations.GRAFANA}\n[auth.generic_oauth]\nenabled = true\nclient_id = grafana\n"
                       + "".join(f"{key} = {integrations.DEX}/{path}\n" for key, path in
                                 (("auth_url", "auth"), ("token_url", "token"), ("api_url", "userinfo")))}},
}


def homeserver():
    web = ingress(integrations.GITLAB)
    web["spec"]["tls"] = [{"hosts": ["gitlab.tilheini.ch"], "secretName": "gitlab-tls"}]
    pod = {"automountServiceAccountToken": False, "containers": [], "volumes": [{"persistentVolumeClaim": {"claimName": "gitlab"}}]}
    return {**argocd(), **dex(), **issuers(), "Ingress monitoring/grafana": ingress(integrations.GRAFANA), **MONITORING,
            "Ingress gitlab/gitlab": web,
            "PersistentVolumeClaim gitlab/gitlab": {"kind": "PersistentVolumeClaim", "metadata": {
                "annotations": {"argocd.argoproj.io/sync-options": "Prune=false,Delete=false"}}},
            "Deployment gitlab/gitlab": {"kind": "Deployment", "spec": {
                "strategy": {"type": "Recreate"}, "template": {"spec": pod}}}}


class Repositories(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(contextlib.chdir(folder))
        for chart in ("argocd", "cert-manager", "dex", "gitlab", "monitoring", "chart", "charts/vintage-story"):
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

    def test_each_single_break_fails(self):
        games_source = "/ApplicationSet argocd~1games/spec/template/spec/source"
        git = "/ApplicationSet argocd~1games/spec/generators/0/git"
        issuer = "/metadata/annotations/cert-manager.io~1cluster-issuer"
        cases = (
            ("homeserver", homeserver(), {
                "/Application argocd~1extra": {"kind": "Application"}, "/ApplicationSet argocd~1extra": {"kind": "ApplicationSet"},
                **{f"/Application argocd~1dex/spec/source/{k}": "other" for k in ("repoURL", "targetRevision", "path")},
                f"{git}/repoURL": "other", f"{git}/revision": "dev", f"{git}/directories": [{"path": "*"}],
                f"{games_source}/repoURL": "other", f"{games_source}/targetRevision": "dev", f"{games_source}/path": "charts/x",
                f"{games_source}/helm/valueFiles": [], "/ConfigMap argocd~1argocd-cm/data/url": "https://other",
                "/ConfigMap argocd~1argocd-cm/data/oidc.config": f"{{clientID: other, issuer: {integrations.DEX}}}",
                "/ApplicationSet argocd~1games/spec/syncPolicy": {}, "/ConfigMap argocd~1argocd-rbac-cm/data/policy.default": "role:admin",
                "/ConfigMap argocd~1argocd-cm/data/users.anonymous.enabled": "true",
                "/ConfigMap argocd~1argocd-cmd-params-cm/data/server.disable.auth": "true",
                "/Ingress argocd~1ui/spec/rules": [], "/Ingress dex~1dex/spec/rules": [], "/Ingress monitoring~1grafana/spec/rules": [],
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
                {"connectors": [github(integrations.ORG, callback="https://other")]}, {"connectors": [github()]},
                {"connectors": [github(integrations.ORG, "other")]},
                {"connectors": [github(integrations.ORG), {"type": "gitea", "config": {"orgs": [{"name": integrations.ORG}]}}]})),
        )
        for repo, docs, breaks in cases:
            self.check(repo, docs)
            for pointer, value in breaks.items():
                with self.subTest(repo=repo, pointer=pointer), self.assertRaises(SystemExit):
                    self.check(repo, JsonPointer(pointer).set(copy.deepcopy(docs), value, inplace=False))

    def test_the_chart_stays_where_argocd_reads_it(self):
        docs = {"Ingress website/web": ingress("https://tilheini.ch")}
        self.check("homeserver-cv", docs)
        Path("chart/Chart.yaml").unlink()
        with self.assertRaisesRegex(SystemExit, "chart path"):
            self.check("homeserver-cv", docs)
        for chart in ("argocd", "cert-manager", "dex", "gitlab", "monitoring"):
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
