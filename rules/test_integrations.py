import base64
import json
import unittest
from pathlib import Path

import integrations


class Integrations(unittest.TestCase):
    def test_ci_checks_the_complete_fixture_without_a_chart(self):
        fixture = Path(__file__).parent / "fixtures" / "valid.yaml"
        docs = integrations.objects(fixture.read_text())
        integrations.check("homeserver-ci", docs, None)
        with self.assertRaisesRegex(SystemExit, "chart path"):
            integrations.check("unknown", docs, None)
        for key in docs:
            with self.subTest(missing=key), self.assertRaisesRegex(SystemExit, "CI fixture"):
                integrations.check("homeserver-ci", {k: v for k, v in docs.items() if k != key}, None)

    def test_datasource_resolves_to_the_prometheus_http_port(self):
        ini = """[server]
root_url = https://grafana.tilheini.ch
[auth.generic_oauth]
enabled = true
client_id = grafana
auth_url = https://dex.tilheini.ch/auth
token_url = https://dex.tilheini.ch/token
api_url = https://dex.tilheini.ch/userinfo
"""
        data = {"grafana.ini": ini}
        service = {
            "kind": "Service",
            "metadata": {"name": "monitoring-prometheus", "namespace": "monitoring"},
            "spec": {
                "selector": {"operator.prometheus.io/name": "prom"},
                "ports": [{"name": "http-web", "port": 9090}, {"name": "reloader-web", "port": 8080}],
            },
        }
        docs = {
            "ConfigMap monitoring/grafana": {"kind": "ConfigMap", "data": data},
            "Prometheus monitoring/prom": {"kind": "Prometheus"},
            "Service monitoring/monitoring-prometheus": service,
        }
        for host, port in (("kps-prometheus", 9090), ("monitoring-prometheus", 8080), ("monitoring-prometheus", 9090)):
            source = {"type": "prometheus", "isDefault": True, "url": f"http://{host}.monitoring.svc:{port}"}
            data["datasources.yaml"] = json.dumps({"datasources": [source]})
            if host == "monitoring-prometheus" and port == 9090:
                integrations.monitoring(docs)
            else:
                with self.assertRaisesRegex(SystemExit, "datasource"):
                    integrations.monitoring(docs)
        for change in ({"type": "loki"}, {"isDefault": False}, {"access": "direct"}):
            data["datasources.yaml"] = json.dumps({"datasources": [source | change]})
            with self.subTest(change=change), self.assertRaisesRegex(SystemExit, "datasource"):
                integrations.monitoring(docs)
        data["datasources.yaml"] = json.dumps({"datasources": [source, {"type": "loki", "url": "http://loki"}]})
        integrations.monitoring(docs)
        for line in ini.splitlines():
            if " = " in line:
                key = line.split(" = ")[0]
                data["grafana.ini"] = ini.replace(line, f"{key} = {'false' if key == 'enabled' else 'other'}")
                with self.subTest(setting=key), self.assertRaisesRegex(SystemExit, "OAuth"):
                    integrations.monitoring(docs)
        data["grafana.ini"] = ini
        del docs["Prometheus monitoring/prom"]
        with self.assertRaisesRegex(SystemExit, "datasource"):
            integrations.monitoring(docs)

    def test_dex_rejects_an_unregistered_redirect_without_printing_its_config(self):
        clients = [{"id": key, "redirectURIs": sorted(urls)} for key, urls in integrations.CALLBACKS.items()]
        clients[0]["redirectURIs"].append("https://unexpected.example.org")
        config = json.dumps({"issuer": integrations.DEX, "staticClients": clients}).encode()
        with self.assertRaisesRegex(SystemExit, "callbacks") as error:
            integrations.dex({"Secret dex/dex": {"data": {"config.yaml": base64.b64encode(config)}}})
        self.assertNotIn("unexpected.example.org", str(error.exception))

    def test_mod_scope_covers_changes_additions_and_removals(self):
        before = [{"id": "one", "version": "1"}, {"id": "old"}]
        after = [{"id": "one", "version": "2"}, {"id": "new"}]
        agent = {"head": {"ref": "codex/upgrade"}}
        for body in ("", "Expected mods: one, new"):
            with self.assertRaisesRegex(SystemExit, "mod"):
                integrations.mod_changes(before, after, {**agent, "body": body})
        integrations.mod_changes(before, after, {**agent, "body": "Expected mods: new, old, one"})
        with self.assertRaisesRegex(SystemExit, "at most one"):
            integrations.mod_changes(before, after, {**agent, "body": "Expected mods: new, old, one\nExpected mods: one"})
        with self.assertRaisesRegex(SystemExit, "unexpected set"):
            integrations.mod_changes(before, before, {**agent, "body": "Expected mods: one"})
        integrations.mod_changes(before, after, {"head": {"ref": "main"}, "body": ""})
        integrations.mod_changes(before, before, agent)
        with self.assertRaisesRegex(SystemExit, "duplicate"):
            integrations.mod_changes(before, after + [after[0]], agent)
