"""Check the GitLab entry points without needing a running GitLab instance."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]


def component(name):
    header, body = yaml.safe_load_all((ROOT / "templates" / f"{name}.yml").read_text())
    return header["spec"], body


class Components(unittest.TestCase):
    def test_mirror_exercises_the_revision_under_review(self):
        config = yaml.safe_load((ROOT / ".gitlab-ci.yml").read_text())
        self.assertIn({"if": '$CI_PIPELINE_SOURCE == "merge_request_event"'}, config["workflow"]["rules"])
        self.assertEqual(config["include"], [{"component": "$CI_SERVER_FQDN/$CI_PROJECT_PATH/checker-pipeline@$CI_COMMIT_SHA",
                                              "inputs": {"project": "$CI_PROJECT_PATH"}}])

    def test_umbrella_tasks_share_the_exact_revision_and_inputs(self):
        for name, children in {
            "pipeline": ["verify", "renovate-lookup"],
            "checker-pipeline": ["pipeline", "smoke"],
            "platform-pipeline": ["pipeline", "platform", "ansible"],
            "website-pipeline": ["pipeline", "website"],
        }.items():
            with self.subTest(name=name):
                spec, body = component(name)
                self.assertEqual(spec["component"], ["sha"])
                self.assertEqual(body["include"], [
                    {"component": "$CI_SERVER_FQDN/$[[ inputs.project ]]/" + task + "@$[[ component.sha ]]",
                     "inputs": {"project": "$[[ inputs.project ]]", "stage": "$[[ inputs.stage ]]"}} for task in children])

    def test_jobs_invoke_existing_checks_on_fresh_vms(self):
        runner = yaml.safe_load((ROOT / ".gitlab/runner.yml").read_text())[".homeserver-vm"]
        self.assertEqual(runner["variables"], {"GIT_DEPTH": "0", "GIT_STRATEGY": "clone"})
        self.assertEqual(runner["tags"], ["homeserver-vm"])
        setup = "\n".join(runner["before_script"])
        self.assertIn('rev-parse HEAD)" = "$CHECKER_SHA"', setup)
        self.assertIn("install --locked", setup)
        for task, commands in {
            "verify": ["rules/gitlab.py"],
            "renovate-lookup": ["--platform=local --dry-run=lookup", "rules/renovate_lookup.py", "/repo:ro"],
            "smoke": ["run --locked smoke"],
            "platform": ["unittest discover -s tests/k3s", "tests/k3s/platform.sh"],
            "ansible": ["mise -C ansible run test", "mise -C ansible exec -- tests/server.sh"],
            "website": ["docker buildx build --load", ".github/workflows/build.yaml", "bash -euo pipefail"],
        }.items():
            with self.subTest(task=task):
                spec, body = component(task)
                self.assertEqual(body["include"], [{"local": "/.gitlab/runner.yml"}])
                job = body["template" if task == "verify" else task]
                self.assertEqual(job["extends"], ".homeserver-vm")
                self.assertEqual(spec["component"], ["sha"])
                self.assertEqual(job["variables"]["CHECKER_SHA"], "$[[ component.sha ]]")
                self.assertEqual(job["stage"], "$[[ inputs.stage ]]")
                script = "\n".join(job["script"])
                subprocess.run(["bash", "-n"], input=setup + "\n" + script, text=True, check=True)
                for cmd in commands:
                    self.assertIn(cmd, script)
                self.assertNotRegex(script, r"git push|docker push|kubectl apply|--privileged")

    def test_eligibility_requires_the_current_report(self):
        _, config = component("verify")
        self.assertEqual(config["template"]["artifacts"]["paths"],
                         [".gitlab-report/comment.md", ".gitlab-report/renovate-eligible"])
        gate = config["renovate-automerge"]
        self.assertEqual(gate["needs"], ["template"])
        with tempfile.TemporaryDirectory() as folder:
            marker = Path(folder, ".gitlab-report/renovate-eligible")
            marker.parent.mkdir()
            for value, ok in ((None, False), ("b" * 40, False), ("a" * 40, True)):
                if value:
                    marker.write_text(value + "\n")
                result = subprocess.run(["bash", "-ec", "\n".join(gate["script"])], cwd=folder, capture_output=True,
                                        env={"PATH": os.environ["PATH"], "CI_COMMIT_SHA": "a" * 40})
                self.assertEqual(result.returncode == 0, ok)
