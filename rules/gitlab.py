"""Adapt GitLab pipeline metadata to the shared verifier without GitHub credentials."""
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path


def commit(value):
    if not re.fullmatch("[0-9a-f]{40}", value) or value == "0" * 40:
        sys.exit("Missing or invalid GitLab comparison commit.")
    return value


def configure(env, work):
    env["RUNNER_TEMP"] = str(work)
    if env["CI_PIPELINE_SOURCE"] != "merge_request_event":
        previous = env.get("CI_COMMIT_BEFORE_SHA")
        # First pushes and manual pipelines have no previous commit. Use verify's origin/main default.
        env["BASE_SHA"] = commit(previous) if previous and previous != "0" * 40 else ""
        env["GITHUB_EVENT_NAME"] = "push"
        env["GITHUB_STEP_SUMMARY"] = str(work / "summary.md")
        return work / "summary.md", False

    if env.get("CI_MERGE_REQUEST_DESCRIPTION_IS_TRUNCATED") == "true":
        sys.exit("Shorten the MR description so all rendered diff and mod declarations can be checked.")
    branch = env.get("CI_MERGE_REQUEST_SOURCE_BRANCH_NAME")
    if not branch:
        sys.exit("Missing GitLab merge request source branch.")
    env["BASE_SHA"] = commit(env.get("CI_MERGE_REQUEST_PIPELINE_BASE_SHA")
                             or env.get("CI_MERGE_REQUEST_TARGET_BRANCH_SHA")
                             or env.get("CI_MERGE_REQUEST_DIFF_BASE_SHA", ""))
    # A GitLab branch or pipeline initiator cannot attest to the GitHub App's identity.
    request = {"head": {"ref": branch, "sha": commit(env["CI_COMMIT_SHA"])},
               "body": env.get("CI_MERGE_REQUEST_DESCRIPTION", "")}
    event = work / "event.json"
    event.write_text(json.dumps({"pull_request": request}))
    env.update(GITHUB_EVENT_NAME="pull_request", GITHUB_EVENT_PATH=str(event))
    project = env.get("CI_PROJECT_ID")
    same_project = project and project == env.get("CI_MERGE_REQUEST_SOURCE_PROJECT_ID") == env.get("CI_MERGE_REQUEST_PROJECT_ID")
    return work / "rules-render/comment.md", same_project and branch.startswith("renovate/")


def verify(checker):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GITHUB_")}
    for key in ("CI_JOB_TOKEN", "CI_REPOSITORY_URL", "CI_REGISTRY_PASSWORD", "CI_DEPENDENCY_PROXY_PASSWORD",
                "RENOVATE_REVIEW", "EXPECTED_DIFF", "EXPECTED_MODS"):
        env.pop(key, None)
    output = Path(".gitlab-report")
    with tempfile.TemporaryDirectory() as folder:
        report, renovate = configure(env, Path(folder))
        result = subprocess.run(["mise", "-C", str(checker / "rules"), "run", "--locked", "verify"], env=env)
        if report.is_file() and not report.is_symlink() and report.stat().st_size:
            output.mkdir()
            (output / "comment.md").write_bytes(report.read_bytes())
            if renovate and result.returncode == 0:
                (output / "renovate-eligible").write_text(env["CI_COMMIT_SHA"] + "\n")
        elif result.returncode == 0:
            sys.exit("The verifier returned no rendered comparison.")
        return result.returncode


if __name__ == "__main__":
    sys.exit(verify(Path(sys.argv[1]).resolve()))
