import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import gitlab
import integrations
import render_diff


MR = {"CI_PIPELINE_SOURCE": "merge_request_event", "CI_COMMIT_SHA": "a" * 40,
      "CI_MERGE_REQUEST_DIFF_BASE_SHA": "b" * 40, "CI_MERGE_REQUEST_SOURCE_BRANCH_NAME": "renovate/tools",
      "CI_PROJECT_ID": "7", "CI_MERGE_REQUEST_SOURCE_PROJECT_ID": "7", "CI_MERGE_REQUEST_PROJECT_ID": "7"}
OUTPUT = Path(".gitlab-report")


class GitLab(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(contextlib.chdir(folder))
        self.work = Path(folder)

    def test_bases(self):
        for changes, expected in (
                ({}, "b" * 40), ({"CI_MERGE_REQUEST_TARGET_BRANCH_SHA": "c" * 40}, "c" * 40),
                ({"CI_MERGE_REQUEST_PIPELINE_BASE_SHA": "d" * 40}, "d" * 40),
                ({"CI_PIPELINE_SOURCE": "push", "CI_COMMIT_BEFORE_SHA": "e" * 40}, "e" * 40),
                ({"CI_PIPELINE_SOURCE": "web", "CI_COMMIT_BEFORE_SHA": "0" * 40}, "")):
            env = MR | changes
            with self.subTest(changes=changes):
                gitlab.configure(env, self.work)
                self.assertEqual(env["BASE_SHA"], expected)

    def test_missing_or_partial_mr_metadata_fails_closed(self):
        for changes in ({"CI_MERGE_REQUEST_DESCRIPTION_IS_TRUNCATED": "true"},
                        {"CI_MERGE_REQUEST_SOURCE_BRANCH_NAME": ""}, {"CI_MERGE_REQUEST_DIFF_BASE_SHA": "0" * 40},
                        {"CI_MERGE_REQUEST_DIFF_BASE_SHA": "main"}):
            with self.subTest(changes=changes), self.assertRaises(SystemExit):
                gitlab.configure(MR | changes, self.work)

    def test_agent_declarations_reach_both_policies(self):
        env = MR | {"CI_MERGE_REQUEST_SOURCE_BRANCH_NAME": "codex/mods",
                    "CI_MERGE_REQUEST_DESCRIPTION": "Rendered diff: none\nExpected mods: one"}
        gitlab.configure(env, self.work)
        with mock.patch.dict(os.environ, env):
            request = render_diff.pull_request()
        self.assertEqual(render_diff.outcome(request, render_diff.Diff())[0], render_diff.PASSED)
        integrations.mod_changes([], [{"id": "one"}], request)
        with self.assertRaisesRegex(SystemExit, "unexpected set"):
            integrations.mod_changes([], [{"id": "two"}], request)

    def verify(self, pipeline, head=""):
        def mise(command, env):
            self.assertEqual(command, ["mise", "-C", "/checker/rules", "run", "--locked", "verify"])
            self.assertNotIn("CI_JOB_TOKEN", env)
            self.assertNotIn("GITHUB_OUTPUT", env)
            self.assertFalse(OUTPUT.exists())
            with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(io.StringIO()):
                comment = Path(env["RUNNER_TEMP"], "rules-render", "comment.md")
                comment.parent.mkdir()
                status = render_diff.main(["--comment", str(comment), "base", "head"])
                return subprocess.CompletedProcess(command, status)

        Path("base").write_text("")
        Path("head").write_text(head)
        with mock.patch.dict(os.environ, pipeline | {"CI_JOB_TOKEN": "unused", "GITHUB_OUTPUT": "unused"}, clear=True), \
                mock.patch.object(subprocess, "run", mise):
            return gitlab.verify(Path("/checker"))

    def test_only_the_redacted_report_survives_a_failed_comparison(self):
        self.assertNotEqual(self.verify(MR, "kind: Secret\nmetadata: {name: test}\ndata: {key: private-value}"), 0)
        self.assertEqual(list(OUTPUT.iterdir()), [OUTPUT / "comment.md"])
        report = (OUTPUT / "comment.md").read_text()
        self.assertIn("[redacted]", report)
        self.assertNotIn("private-value", report)

    def test_successful_version_check_yields_revision_only_in_the_same_project(self):
        self.assertEqual(self.verify(MR), 0)
        self.assertEqual((OUTPUT / "renovate-eligible").read_text().strip(), MR["CI_COMMIT_SHA"])

    def test_fork_cannot_get_eligibility(self):
        self.assertEqual(self.verify(MR | {"CI_MERGE_REQUEST_SOURCE_PROJECT_ID": "8"}), 0)
        self.assertFalse((OUTPUT / "renovate-eligible").exists())

    def test_push_gets_summary_without_eligibility(self):
        self.assertEqual(self.verify(MR | {"CI_PIPELINE_SOURCE": "push"}), 0)
        self.assertIn("Rendered manifests", (OUTPUT / "comment.md").read_text())
        self.assertFalse((OUTPUT / "renovate-eligible").exists())

    def test_scan_failure_publishes_nothing_and_missing_report_never_passes(self):
        with mock.patch.dict(os.environ, MR), mock.patch.object(subprocess, "run") as run:
            run.return_value.returncode = 1
            self.assertEqual(gitlab.verify(Path("/checker")), 1)
            run.return_value.returncode = 0
            with self.assertRaises(SystemExit):
                gitlab.verify(Path("/checker"))
        self.assertFalse(OUTPUT.exists())
