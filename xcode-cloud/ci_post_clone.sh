#!/usr/bin/env bash
# Xcode Cloud wrapper. Copy this file to ci_scripts/ci_post_clone.sh in your repository (or call it from your own
# ci_post_clone.sh) and add the secret environment variable APPMONKEY_TOKEN to the workflow: the repository's upload
# token from the AppMonkey dashboard (organisation settings, "CI tokens"); Xcode Cloud has no OIDC token for AppMonkey.
#
# It maps Xcode Cloud's CI_* variables to the shared runner's APPMONKEY_* variables and runs scripts/appmonkey-ci.sh.
# Copied on its own, it first fetches the runner (APPMONKEY_RUNNER_REPO at APPMONKEY_RUNNER_REF) and runs that copy of
# itself. Pull request builds are reviewed, builds of the default branch update the baseline, pull requests from forks
# are skipped. The token is passed on in the environment only, never printed.
#
# An AppMonkey problem does not fail your build unless APPMONKEY_REQUIRED=1 (or APPMONKEY_FAIL_ON finds a suggestion
# at that severity: exit 1). Other variables: APPMONKEY_SERVER (default https://api.appmonkey.ai), APPMONKEY_MODE
# (auto | review | baseline), APPMONKEY_DEFAULT_BRANCH (default: origin's HEAD branch), APPMONKEY_FAIL_ON,
# APPMONKEY_DRY_RUN (true | false), APPMONKEY_PYTHON.
# Test results and coverage: ci_post_clone runs before any test. Call this script from ci_post_xcodebuild.sh instead
# (or as well) to include them: after a test action it reads Xcode Cloud's result bundle ($CI_RESULT_BUNDLE_PATH).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
say() { printf '[appmonkey] %s\n' "$*" >&2; }

if [ ! -f "$HERE/../scripts/appmonkey-ci.sh" ] || [ ! -d "$HERE/../runner/appmonkey_runner" ]; then
  # Copied into the app's ci_scripts/: get the runner, then run its own copy of this script.
  RUNNER="${TMPDIR:-/tmp}/appmonkey-ci-runner"
  rm -rf "$RUNNER"
  if ! git clone --quiet --depth 1 --branch "${APPMONKEY_RUNNER_REF:-v1}" \
      "${APPMONKEY_RUNNER_REPO:-https://github.com/broken-bytes/appmonkey.ai-action.git}" "$RUNNER"; then
    say "could not download the AppMonkey runner"
    [ "${APPMONKEY_REQUIRED:-0}" = "1" ] && exit 3
    exit 0
  fi
  exec bash "$RUNNER/xcode-cloud/ci_post_clone.sh" "$@"
fi

# shellcheck source=../scripts/ci-lib.sh
. "$HERE/../scripts/ci-lib.sh"

SRC="${CI_PRIMARY_REPOSITORY_PATH:-$PWD}"
cd "$SRC"

run() {
  if [ -z "${APPMONKEY_REPOSITORY:-}" ] || [ -z "${APPMONKEY_FORGE_URL:-}" ]; then
    if ! am_parse_remote "$(git remote get-url origin 2>/dev/null || true)"; then
      am_say "cannot tell the repository from the clone's origin remote; set APPMONKEY_REPOSITORY and APPMONKEY_FORGE_URL"
      return 2
    fi
  fi
  export APPMONKEY_PROVIDER=github
  export APPMONKEY_FORGE_URL="${APPMONKEY_FORGE_URL:-https://$AM_REMOTE_HOST}"
  export APPMONKEY_REPOSITORY="${APPMONKEY_REPOSITORY:-$AM_REMOTE_PATH}"
  export APPMONKEY_SERVER="${APPMONKEY_SERVER:-https://api.appmonkey.ai}"
  if [ -n "${CI_RESULT_BUNDLE_PATH:-}" ] && [ -z "${APPMONKEY_XCRESULT:-}" ]; then
    export APPMONKEY_XCRESULT="$CI_RESULT_BUNDLE_PATH"  # ci_post_xcodebuild.sh after a test action
  fi
  export APPMONKEY_CACHE_DIR="${APPMONKEY_CACHE_DIR:-${TMPDIR:-/tmp}/appmonkey-cache}"
  export APPMONKEY_DEFAULT_BRANCH="${APPMONKEY_DEFAULT_BRANCH:-$(am_default_branch "$SRC" || true)}"

  local mode="${APPMONKEY_MODE:-auto}"
  if [ "$mode" = "auto" ]; then
    if [ -n "${CI_PULL_REQUEST_NUMBER:-}" ]; then
      mode=review
    elif [ -n "${CI_BRANCH:-}" ] && [ "$CI_BRANCH" = "$APPMONKEY_DEFAULT_BRANCH" ]; then
      mode=baseline
    else
      am_say "nothing to do: not a pull request build or a build of the default branch (${APPMONKEY_DEFAULT_BRANCH:-unknown; set APPMONKEY_DEFAULT_BRANCH})"
      return 0
    fi
  fi
  export APPMONKEY_EVENT="$mode"

  if [ "$mode" = "review" ]; then
    export APPMONKEY_PR_NUMBER="${APPMONKEY_PR_NUMBER:-${CI_PULL_REQUEST_NUMBER:-}}"
    export APPMONKEY_HEAD_SHA="${CI_PULL_REQUEST_SOURCE_COMMIT:-${CI_COMMIT:-}}"
    export APPMONKEY_HEAD_REF="${CI_PULL_REQUEST_SOURCE_BRANCH:-}"
    export APPMONKEY_BASE_REF="${CI_PULL_REQUEST_TARGET_BRANCH:-}"
    export APPMONKEY_BASE_SHA="${APPMONKEY_BASE_SHA:-${CI_PULL_REQUEST_TARGET_COMMIT:-$(am_branch_sha "$SRC" "$APPMONKEY_BASE_REF" || true)}}"
    if [ -n "${CI_PULL_REQUEST_SOURCE_REPO:-}" ] && [ -n "${CI_PULL_REQUEST_TARGET_REPO:-}" ] && \
       [ "$(printf '%s' "$CI_PULL_REQUEST_SOURCE_REPO" | tr '[:upper:]' '[:lower:]')" != \
         "$(printf '%s' "$CI_PULL_REQUEST_TARGET_REPO" | tr '[:upper:]' '[:lower:]')" ]; then
      export APPMONKEY_FORK=true  # the runner skips the upload (a fork's build must not use the repository's token)
    fi
  else
    export APPMONKEY_HEAD_SHA="${CI_COMMIT:-$(git rev-parse HEAD)}"
    export APPMONKEY_HEAD_REF="${CI_BRANCH:-}"
  fi

  local args=("${APPMONKEY_COMMAND:-$mode}")  # APPMONKEY_COMMAND=context prints what was mapped (no token)
  if [ "${APPMONKEY_DRY_RUN:-false}" = "true" ]; then
    args+=(--dry-run --output "${CI_DERIVED_DATA_PATH:-$SRC}/appmonkey-bundle.json")
  fi
  am_find_python || { am_say "Python 3.12+ is required (APPMONKEY_PYTHON)"; return 2; }
  bash "$HERE/../scripts/appmonkey-ci.sh" "${args[@]}" "$@"
}

status=0
run "$@" || status=$?
if [ "$status" -ne 0 ] && [ "$status" -ne 1 ] && [ "${APPMONKEY_REQUIRED:-0}" != "1" ]; then
  am_say "AppMonkey failed (exit $status); the build continues (APPMONKEY_REQUIRED=1 makes this fail the build)"
  exit 0
fi
exit "$status"
