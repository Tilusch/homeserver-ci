# Working on homeserver-ci

## Before editing

- State the expected behavior, how to verify it and which rendered resources could change. Include a failing case for a bug fix.
- Review the affected consumers, workflow commands, tests and mise configuration before execution. Create a fresh branch from `main` using GitVersion naming conventions (e.g. `feature/<name>` or `hotfix/<name>`).
- Prefer maintained tools and their native settings. Explain new custom code and cover both success and failure cases.
- Keep the shared action read-only. Agents and sandboxes get no credentials, cluster access or access to Secrets. Preserve report redaction and keep the write permission for comments in the separate report workflow.

## Application checks

- Keep application-specific instructions in each consumer. Verify the application sources and chart paths in [integrations.py](rules/integrations.py) when adding or moving a deployment. Keep Dex clients, callbacks, issuers, game profiles and the Grafana datasource consistent across repositories.
- Keep the required `template` job and the separate Renovate eligibility check. A branch name alone never grants the Renovate exception.
- Review tool URLs and checksums in the lockfile. Keep the action, report and lookup pinned to the same reviewed CI commit in each consumer.

## Verification and delivery

Run from the repository root with a reviewed checkout.

```bash
checker="$PWD"
mise trust "$checker/rules/mise.toml"
git fetch origin main
EXPECTED_DIFF=none mise -C "$checker/rules" run --locked verify
```

- The comparison covers the valid fixture. For intentional fixture changes, set `EXPECTED_DIFF` to the expected objects or `versions` as described in the [README](README.md#expected-changes).
- On `feature/*` PRs opened through a user account, the `Rendered diff` declaration is optional. Other agent PRs must include exactly one declaration. CI checks every supplied expectation. Use `Rendered diff: none` for tooling and workflow changes that leave the fixture unchanged. Inspect the actual comparison.
- Test consumer-facing changes in the affected repositories using the candidate checker. Verify the render commands and tests in each consumer before running them. Report the commands, results and any missing checks.
- Open a PR for owner review. Coding agents must never push to main, merge, publish releases or deploy. Update consumers through separate PRs pinned to a reviewed commit.
