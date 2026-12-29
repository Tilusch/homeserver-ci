# homeserver-ci

Shared checks for the private `homeserver` repository (Argo CD, cert-manager, Dex and monitoring), the games and the website. The applications keep their charts, values and render commands in their own repositories. This repository runs its checks on test manifests and deploys nothing.

## Rules

Read [AGENTS.md](AGENTS.md) before making changes. The `template` job uses [the shared action](rules/action.yml) with read-only access. The separate [report workflow](.github/workflows/report.yaml) can update a PR comment without checking out PR code.

| Check | What it covers |
| --- | --- |
| Workflow and source checks | actionlint, YAML syntax and duplicate keys, exact chart dependencies, resource limits explained in the closest README, Secret manifests and inline Argo CD overrides |
| Secret scan | Gitleaks checks the full Git history. A failed scan stops rendering and reporting. Rotate real credentials immediately and review individual fingerprints before suppressing a false positive in `.gitleaksignore`. [secrets.sh](rules/secrets.sh) selects the redacted local or GitHub format. |
| Render and compare | The PR and its exact base are rendered, each with the render command from its own workflow. Reports compare Kubernetes objects and redact Secret contents. They ask for a manual review when a PR changes its own `prepare` or `render` commands. |
| Schema validation | kubeconform checks built-in resources and custom resources using the rendered CRDs or public schemas. Missing schemas and incomplete reports fail. |
| Integration checks | [integrations.py](rules/integrations.py) checks repository-specific expectations, including application paths, sign-in callbacks, Prometheus discovery, issuers and game mods. |
| Protected settings | [integrations.py](rules/integrations.py) also rejects these mistakes, whatever the PR declares. Dex signs in only members of the GitHub organization, without local passwords. Argo CD requires a sign-in and its `policy.default` is at most `role:readonly`. Grafana has no anonymous access in `grafana.ini` or `env`. A Deployment with a PersistentVolumeClaim uses `Recreate` and one replica. Game volumes keep `Prune=false,Delete=false` and the games ApplicationSet keeps `preserveResourcesOnDeletion`. Other ways to open access, such as `policy.csv`, extra flags or `envFrom`, only appear in the report. |
| Permissions and isolation | [integrations.py](rules/integrations.py) also rejects wildcard permissions, broad bindings, a lower Pod Security level and namespaces without a default deny. See [Permissions and isolation](#permissions-and-isolation). |

Here the [workflow](.github/workflows/helm-template.yaml) compares the [valid fixture](rules/fixtures/valid.yaml) at both revisions. It contains a Widget CRD, a Widget and a Deployment. Their presence is checked explicitly. Python tests and [end-to-end checks](rules/selftest.sh) exercise failures including unknown fields, unavailable schemas, bad base revisions, a render command that hides objects and a synthetic token removed from the latest commit but present in history. Consumer PRs render their actual workloads.

### Permissions and isolation

These checks fail whatever the PR declares, and list every problem at once.

| Check | What fails |
| --- | --- |
| Permissions | A Role or ClusterRole with `*` in its API groups, resources, verbs or URLs. `WILDCARDS` lists the exact rules that Argo CD and Dex need. |
| Bindings | A binding to a user or group, to a role that the repository doesn't render, such as `cluster-admin`, or of a role in `WILDCARDS` to another service account. |
| Pod Security | An Application below its level in `POD_SECURITY`, or a rendered Namespace, because it overrides that level. A stricter level passes. |
| Network policies | A namespace with pods but without a policy that selects every pod for incoming and outgoing traffic. A policy that opens every pod to every peer on every port also fails, for example with `0.0.0.0/0` or an empty `namespaceSelector`. |

To allow an exception, change `WILDCARDS` or `POD_SECURITY` here first and explain it in the README of the consumer. A chart update that changes one of the listed wildcard rules fails until then. Named permissions, such as reading Secrets, and all other peers and ports of a policy only appear in the report.

The checks are our own because the exceptions depend on single rules and service accounts of upstream charts. Linters such as kube-linter skip a check for a whole object, not for a single rule.

## Expected changes

On `feature/*` PRs opened through a user account, you may omit the `Rendered diff` line even when the description contains the Claude Code footer. CI still renders both revisions and reports the changes. If you supply a declaration, CI checks it. Empty, duplicate and incorrect declarations fail.

The report starts with **Read these first** when a change goes beyond versions in a PersistentVolumeClaim, CRD, Application, Secret, RBAC object or the sign-in and role settings of Argo CD and Grafana (`SENSITIVE_KINDS` and `SENSITIVE_CONFIG` in [render_diff.py](rules/render_diff.py)). This line never fails the check.

On other branches, agents must declare the expected changes. CI recognizes `codex/`, `claude/` and `agent/` prefixes and the Claude Code footer. It ignores the footer in PRs from the Renovate app, because their release notes can quote it. Editing the description reruns the comparison.

- `Rendered diff: none` expects identical objects. Use this for changes to the checker that leave the valid fixture unchanged.
- `Rendered diff: versions` allows the limited replacements in [render_diff.py](rules/render_diff.py), including same-repository image versions, chart labels and existing CRD help text.
- `Rendered diff: Deployment web, Widget one` lists every changed, added or removed object. Include the namespace for ambiguous names.
- `Rendered diff: Deployment web /spec/replicas` also limits which fields may change. Copy all expected [JSON pointers](https://www.rfc-editor.org/rfc/rfc6901) for that object from the report, separated by spaces. A slash inside a key becomes `~1`, a tilde `~0`, a space `%20` and a comma `%2C`.

For a human PR the declaration is optional. Verify the commit printed in the report. Do not merge without a report for the current commit. For read-only tokens or long reports, read the comparison in the job summary of `template`. A PR controls its own workflow, so read `.github/workflows/` under **Files changed** whenever it differs in more than the pinned commits. Review configuration, RBAC and CRD changes before merging. Test the candidate checker in affected consumers to see its effect on real workloads.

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
  echo "checker=$checker"
)
```

Coding agents often start a new shell for each command. Repeat the printed line there. Review the checkout, the workflow's `prepare` and `render` commands and any project tests before trusting them. Use a disposable environment for unfamiliar branches. Run the following from the root of the repository under test.

```bash
mise trust "$checker/rules/mise.toml"
git fetch origin main
mise -C "$checker/rules" run --locked verify
```

The task reads the same workflow commands as CI. It also runs the Python suite and end-to-end checks when this repository tests itself. Prefix the last command with `EXPECTED_DIFF=none` to enforce no manifest changes, or use another expected declaration. The default base is `origin/main`. Set `BASE_SHA` to a full commit ID for an exact comparison.

## Using the checks from other repositories

The callers pin this repository by commit. It has to stay public while a public repository calls its workflows, because GitHub does not let public repositories call reusable workflows from private ones. The website is public.

## Smoke test

The [smoke workflow](.github/workflows/smoke.yaml) requests the four public HTTPS hosts every six hours and in pull requests that change it, without credentials. A failed run means that a service is down or answers with the wrong content. GitHub sends the mail to the person who last changed or re-enabled the schedule. Run it after a rollout from **Actions → Smoke test → Run workflow** or locally with `mise -C rules run --locked smoke`.

## Renovate lookup

[Renovate lookup](.github/workflows/renovate-lookup.yaml) checks dependency resolution on relevant changes and on a schedule. It runs the pinned Renovate image against a read-only checkout with a read-only token. The comparison and tests run separately. An unavailable registry can be retried from **Actions → Renovate lookup → Run workflow**.

The lookup checker comes from the exact workflow revision. It runs separately from the read-only dependency checkout. The lookup fails on dependency warnings, lookup errors, missing GitHub authentication or no resolved dependencies. Zero available updates is fine. This repository also verifies the mise installer digest and every tool declared in [mise.toml](rules/mise.toml). Keep the leading `v` on the installer release tag in [action.yml](rules/action.yml) and update the SHA-256 of the extracted Linux x64 binary with it.

## Protecting main

The [ruleset](.github/rulesets/main.json) requires a pull request and a passing `template` job from GitHub Actions. Storing this file does not activate it. Import it under **Settings → Rules → Rulesets** in a repository that needs it. GitHub enforces rulesets on private repositories only with a paid plan. Check the active rules before importing to avoid duplicates. Keep the automerge job optional. The website publishes a tested tag from its build workflow, so its branch policy needs to permit that update.

## Maintaining the shared checks

The Kubernetes version and the commit of the public CRD catalog are fixed in [verify.sh](rules/verify.sh). Raise both in a PR when you upgrade k3s, so that the checks match the cluster.

When changing a tool, review its source and checksums and refresh all four supported platforms.

```bash
mise -C rules lock -p linux-arm64,linux-x64,macos-arm64,macos-x64
```

1. Test the change here and in the affected consumers. Keep failing examples for new rules.
2. After owner review and merge, verify the target commit on `main` before approving updates in the consumer's Dependency Dashboard.
3. Update all three consumer references to the same full commit SHA. The action and report live in `.github/workflows/helm-template.yaml`. The lookup lives in `.github/workflows/renovate-lookup.yaml`. Keep the `# main` comments for Renovate.
4. Confirm the consumer's tests and rendered comparison. A pin-only change should report no changed objects. Each consumer stays on its current revision until its own PR merges.
