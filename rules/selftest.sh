#!/usr/bin/env bash
set -uo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
scratch="$(mktemp -d)" || exit 1
trap 'rm -rf -- "$scratch"' EXIT
failed=0

expect() {
  local title="$1" wanted="$2" needle="$3"
  shift 3
  local output status
  output="$(GITHUB_ACTIONS=false GITHUB_STEP_SUMMARY= GITHUB_EVENT_NAME= GITHUB_EVENT_PATH= \
    GITHUB_BASE_REF= BASE_SHA= EXPECTED_DIFF= RUNNER_TEMP="$scratch" "$@" 2>&1)"
  status=$?
  if [ "$status" -eq "$wanted" ] && printf '%s' "$output" | grep -q -- "$needle"; then
    echo "ok: $title"
  else
    echo "::error title=Self-test::$title: wanted exit $wanted and the text '$needle', got exit $status. $(printf '%s' "$output" | tail -n 3 | tr '\n' ' ')"
    failed=1
  fi
}

render() {
  RENDER="sed '$1' '$here/fixtures/valid.yaml'" bash "$here/verify.sh" --without-integrations
}

expect "valid manifests pass the schema validation" 0 "0 invalid" render ""
expect "a field that does not exist in a Deployment fails" 1 "Deployment web" render "s/replicas:/replicaz:/"
expect "a field that does not exist in a custom resource fails" 1 "Widget one" render "s/size: 3/sizee: 3/"

expect "an empty render fails validation" 1 "No rendered objects" render "d"
expect "a missing repository name fails instead of skipping the integration checks" 1 "Pass the repository name" bash "$here/verify.sh"

offline() {
  HTTPS_PROXY=http://127.0.0.1:9 RENDER="yq 'select(.kind != \"Deployment\")' '$here/fixtures/valid.yaml'" \
    bash "$here/verify.sh" --without-integrations
}
expect "a custom resource with its CRD needs no online schema" 0 "1 valid, 0 invalid" offline

missing_schema() {
  RENDER="printf 'apiVersion: selftest.example/v1\\nkind: Unregistered\\nmetadata:\\n  name: example\\n'" bash "$here/verify.sh" --without-integrations
}
expect "a missing schema fails validation" 1 "Unregistered" missing_schema

failed_validator() {
  kubeconform() {
    echo '{"resources":[{"kind":"ConfigMap","name":"web","version":"v1","status":"statusValid"}]}'
    return 9
  }
  export -f kubeconform
  RENDER="printf 'apiVersion: v1\\nkind: ConfigMap\\nmetadata:\\n  name: web\\n'" bash "$here/verify.sh" --without-integrations
}
expect "a nonzero exit fails even with a valid report" 1 "kubeconform exited with status 9" failed_validator

repository="$scratch/repository"
git init --quiet "$repository"
echo "name: clean" > "$repository/config.yaml"
git -C "$repository" add config.yaml
git -C "$repository" -c user.name=selftest -c user.email=selftest@example.com commit --quiet -m "clean"

compare() {
  (cd "$repository" && GITHUB_EVENT_NAME=pull_request GITHUB_BASE_REF=main BASE_SHA="$1" \
    RENDER='cat app.yaml' bash "$here/verify.sh" --without-integrations)
}
cp "$here/fixtures/valid.yaml" "$repository/app.yaml"
expect "a pull request needs its exact base commit" 1 "BASE_SHA" compare ""
expect "a broken base render fails the comparison" 1 "does not render" compare "$(git -C "$repository" rev-parse HEAD)"

git -C "$repository" add app.yaml
git -C "$repository" -c user.name=selftest -c user.email=selftest@example.com commit --quiet -m "add the fixture"
expect "a pull request without its metadata fails the comparison" 1 "The comparison failed" compare "$(git -C "$repository" rev-parse HEAD)"
sed -i.bak 's/replicas: 1/replicas: 2/' "$repository/app.yaml"
declared() {
  (cd "$repository" && BASE_SHA="$(git rev-parse HEAD)" EXPECTED_DIFF="$1" RENDER='cat app.yaml' bash "$here/verify.sh" homeserver-ci)
}
expect "a change that was declared as none fails" 1 "declared none, but 1 changed" declared none
expect "the declared change passes" 0 "as declared (Deployment web)" declared "Deployment web"
expect "a base without the render command gives a warning" 0 "fails or is missing" declared "Deployment web"

incomplete() {
  RENDER="printf 'apiVersion: v1\\nkind: ConfigMap\\nmetadata:\\n  name: web\\n'" bash "$here/verify.sh" homeserver-ci
}
expect "a failed integration check fails the run" 1 "CI fixture must include" incomplete

mkdir -p "$repository/.github/workflows"
workflow="$repository/.github/workflows/helm-template.yaml"
commit_workflow() {
  echo "jobs: {template: {steps: [{id: checks, with: {render: '$1'}}]}}" > "$workflow"
  git -C "$repository" add app.yaml "$workflow"
  git -C "$repository" -c user.name=selftest -c user.email=selftest@example.com commit --quiet -m "render: $1"
}
change_render() {
  (cd "$repository" && BASE_SHA="$(git rev-parse HEAD)" EXPECTED_DIFF=none GITHUB_STEP_SUMMARY=/dev/stdout \
    RENDER="$1" bash "$here/verify.sh" --without-integrations)
}
commit_workflow "cat app.yaml"
expect "a pull request cannot hide an object with its own render command" 1 "Removed: .Deployment -/web" \
  change_render "yq 'select(.kind != \"Deployment\")' app.yaml"
sed -i.bak 's/cat app.yaml/cat  app.yaml/' "$workflow"
expect "a changed render command asks for a manual review" 0 "Review the workflow by hand" change_render "cat  app.yaml"
sed -i.bak 's/cat  app/cat app/; s/with: {/with: {prepare: "true", /' "$workflow"
expect "a changed prepare command asks for a manual review" 0 "[*][*]Review the workflow by hand" change_render "cat app.yaml"
commit_workflow "false"
expect "a pull request can repair a render command that fails at the base" 0 "render command of the base fails" \
  change_render "cat app.yaml"

scan() {
  (cd "$repository" && bash "$here/secrets.sh")
}
expect "a history without secrets passes the secret scan" 0 "no findings" scan

token="ghp_$(head -c 400 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 36)"
echo "token: $token" > "$repository/config.yaml"
git -C "$repository" -c user.name=selftest -c user.email=selftest@example.com commit --quiet -am "leak"
echo "name: clean" > "$repository/config.yaml"
git -C "$repository" -c user.name=selftest -c user.email=selftest@example.com commit --quiet -am "remove it again"
expect "a token that was committed once fails the secret scan, even after its removal" 1 "config.yaml:1: \[secret\] possible secret" scan

failed_scan() {
  gitleaks() { return 2; }
  export -f gitleaks
  scan
}
expect "a scanner that crashes fails the secret scan" 1 "gitleaks exited with status 2" failed_scan

annotation() {
  local report
  report="$(GITHUB_ACTIONS=true scan)"
  [ "$?" -eq 1 ] && [[ "$report" != *"$token"* ]] && \
    [[ "$report" == *"::error file=config.yaml,line=1,title=secret::possible secret"* ]] && \
    [[ "$report" == *".gitleaksignore: $(git -C "$repository" rev-parse HEAD~1):config.yaml:"* ]] && echo "safe annotation"
}
expect "the annotation includes the fingerprint and hides the token" 0 "safe annotation" annotation

exit "$failed"
