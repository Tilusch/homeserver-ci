# homeserver-ci

Shared checks for the [Argo CD root](https://github.com/Tilusch/homeserver-argocd), cert-manager, Dex, monitoring, games and the website. The applications keep their charts, values and render commands in their own repositories. This repository runs its checks on test manifests and deploys nothing.

## Rules

Read [AGENTS.md](AGENTS.md) before making changes. The `template` job uses [the shared action](rules/action.yml) with read-only access. The separate [report workflow](.github/workflows/report.yaml) can update a PR comment without checking out PR code.

| Check | What it covers |
| --- | --- |
| Workflow and source checks | actionlint, YAML syntax and duplicate keys, exact chart dependencies, documented resource limits, Secret manifests and inline Argo CD overrides |
| Secret scan | Gitleaks checks the full Git history. A failed scan stops rendering and reporting. Rotate real credentials immediately and review individual fingerprints before suppressing a false positive in `.gitleaksignore`. [secrets.sh](rules/secrets.sh) selects the redacted local or GitHub format. |
| Render and compare | The same render command runs against the PR and its exact base. Reports compare Kubernetes objects and redact Secret contents. |
| Schema validation | kubeconform checks built-in resources and custom resources using the rendered CRDs or public schemas. Missing schemas and incomplete reports fail. |
| Integration checks | [integrations.py](rules/integrations.py) checks repository-specific expectations, including application paths, sign-in callbacks, Prometheus discovery, issuers and game mods. |

Here the [workflow](.github/workflows/helm-template.yaml) compares the [valid fixture](rules/fixtures/valid.yaml) at both revisions. It contains a Widget CRD, a Widget and a Deployment. Their presence is checked explicitly. Python tests and [end-to-end checks](rules/selftest.sh) exercise failures including unknown fields, unavailable schemas, bad base revisions and a synthetic token removed from the latest commit but present in history. Consumer PRs render their actual workloads.

## Expected changes

On `feature/*` PRs opened through a user account, you may omit the `Rendered diff` line even when the description contains the Claude Code footer. CI still renders both revisions and reports the changes. If you supply a declaration, CI checks it. Empty, duplicate and incorrect declarations fail.

On other branches, agents must declare the expected changes. CI recognizes `codex/`, `claude/` and `agent/` prefixes and the Claude Code footer. Editing the description reruns the comparison.

- `Rendered diff: none` expects identical objects. Use this for changes to the checker that leave the valid fixture unchanged.
- `Rendered diff: versions` allows the limited replacements in [render_diff.py](rules/render_diff.py), including same-repository image versions, chart labels and existing CRD help text.
- `Rendered diff: Deployment web, Widget one` lists every changed, added or removed object. Include the namespace for ambiguous names.
- `Rendered diff: Deployment web /spec/replicas` also limits which fields may change. Copy all expected JSON pointers for that object from the report.

For a human PR the declaration is optional. Verify the commit printed in the report and review configuration, RBAC and CRD changes before merging. Test the candidate checker in affected consumers to see its effect on real workloads.

The version policy covers these changes to existing objects.

- Numeric version tags, commit tags or digests of the same container image, the `chart`, `helm.sh/chart` and `app.kubernetes.io/version` labels, and hexadecimal `checksum/` annotations.
- Image references in the Deployment flags `--acme-http01-solver-image`, `--prometheus-config-reloader` and `--thanos-default-base-image`, with the flag and image repository unchanged.
- The image tag or digest and version of a `monitoring.coreos.com/v1` Prometheus resource.
- A numeric `major.minor.patch` change to `GAME_VERSION` in the `vintage-story` Deployment's `server` container on the stable branch. Game updates still require a manual merge.
- Changes to existing help text in the OpenAPI schema of a v1 CRD. Validation, defaults and examples still require human review.

### Renovate and manual review

Bots and `renovate/` branches default to the version policy. They may declare only `versions` or `none`. In repositories that opt in to manual review, an update from the Renovate GitHub App on its own same-repository branch can exceed the version policy. The report identifies these changes for review. A wrong `none` declaration, a broken render, an invalid schema or another verification error still fails the required `template` job.

Keep the following settings together when enabling manual review in a consumer.

1. Set `platformAutomerge` to `false` in `renovate.json`. Leave test checks enabled and check any existing PRs for previously queued GitHub auto-merges.
2. Keep `template` required. Pass `renovate-review: 'true'` to the action and expose its `renovate_eligible` output. Add a separate **optional** `renovate-automerge` job that fails for Renovate unless this output is exactly `true`.
3. A red `renovate-automerge` check prevents Renovate from merging. When the required checks pass, the owner can review the report and merge the same PR manually. A green eligibility check still leaves the decision to the repository's package rules.

## Local verification

Use Git, Bash and mise with lockfile v5 support. Start at the root of the repository under test. Here set `checker="$PWD"`. To test an unpublished change in a consumer, set `checker` to the absolute path of your reviewed candidate checkout.

For a normal consumer check, fetch the revision pinned in its workflow. This example uses Mike Farah's yq v4.

```bash
checker=$(mktemp -d)
(
  set -eu
  workflow=.github/workflows/helm-template.yaml
  action=$(yq -er '.jobs.template.steps[] | select(.id == "checks") | .uses' "$workflow")
  [[ "$action" =~ ^Tilusch/homeserver-ci/rules@[0-9a-f]{40}$ ]]
  git init -q "$checker"
  git -C "$checker" fetch --depth=1 https://github.com/Tilusch/homeserver-ci.git "${action##*@}"
  git -C "$checker" checkout -q --detach FETCH_HEAD
)
```

Review the checkout, the workflow's `prepare` and `render` commands and any project tests before trusting them. Run the following from the root of the repository under test.

```bash
mise trust "$checker/rules/mise.toml"
git fetch origin main
mise -C "$checker/rules" run --locked verify
```

The task reads the same workflow commands as CI. It also runs the Python suite and end-to-end checks when this repository tests itself. Prefix the last command with `EXPECTED_DIFF=none` to enforce no manifest changes, or use another expected declaration. The default base is `origin/main`. Set `BASE_SHA` to a full commit ID for an exact comparison.

## Renovate lookup

[Renovate lookup](.github/workflows/renovate-lookup.yaml) checks dependency resolution on relevant changes and on a schedule. It runs the pinned Renovate image against a read-only checkout with a read-only token. The comparison and tests run separately. An unavailable registry can be retried from **Actions → Renovate lookup → Run workflow**.

The lookup checker comes from the exact workflow revision. It runs separately from the read-only dependency checkout. The lookup fails on dependency warnings, lookup errors, missing GitHub authentication or no resolved dependencies. Zero available updates is fine. This repository also verifies the mise installer digest and every tool declared in [mise.toml](rules/mise.toml). Keep the leading `v` on the installer release tag in [action.yml](rules/action.yml) and update the SHA-256 of the extracted Linux x64 binary with it.

## Protecting main

The [ruleset](.github/rulesets/main.json) requires a pull request and a passing `template` job from GitHub Actions. Storing this file does not activate it. Import it under **Settings → Rules → Rulesets** in a repository that needs it. Check the active rules before importing to avoid duplicates. Keep the automerge job optional. The website publishes a tested tag from its build workflow, so its branch policy needs to permit that update.

## Maintaining the shared checks

When changing a tool, review its source and checksums and refresh all four supported platforms.

```bash
mise -C rules lock -p linux-arm64,linux-x64,macos-arm64,macos-x64
```

1. Test the change here and in the affected consumers. Keep failing examples for new rules.
2. After owner review and merge, verify the target commit on `main` before approving updates in the consumer's Dependency Dashboard.
3. Update all three consumer references to the same full commit SHA. The action and report live in `.github/workflows/helm-template.yaml`. The lookup lives in `.github/workflows/renovate-lookup.yaml`. Keep the `# main` comments for Renovate.
4. Confirm the consumer's tests and rendered comparison. A pin-only change should report no changed objects. Each consumer stays on its current revision until its own PR merges.
