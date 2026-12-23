#!/usr/bin/env bash
# GitHub Actions wrapper: maps GitHub's context (passed in by action.yml as GH_* / AM_* env) to the shared runner's
# APPMONKEY_* variables, fetches the OIDC token, and runs scripts/appmonkey-ci.sh. Nothing else lives here.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
say() { printf '[appmonkey] %s\n' "$*" >&2; }

export APPMONKEY_PROVIDER=github
export APPMONKEY_FORGE_URL="${GITHUB_SERVER_URL:-https://github.com}"
export APPMONKEY_REPOSITORY="${GITHUB_REPOSITORY:?GITHUB_REPOSITORY is not set}"
export APPMONKEY_SERVER="${AM_SERVER:-}"
export APPMONKEY_CACHE_DIR="${AM_CACHE_DIR:-${RUNNER_TEMP:-/tmp}/appmonkey-cache}"
export APPMONKEY_FAIL_ON="${AM_FAIL_ON:-none}"
[ -n "${AM_SARIF:-}" ] && export APPMONKEY_SARIF="$AM_SARIF"
[ -n "${AM_COVERAGE:-}" ] && export APPMONKEY_COVERAGE="$AM_COVERAGE"
[ -n "${AM_TEST_RESULTS:-}" ] && export APPMONKEY_TEST_RESULTS="$AM_TEST_RESULTS"
[ -n "${AM_XCRESULT:-}" ] && export APPMONKEY_XCRESULT="$AM_XCRESULT"
[ -n "${AM_LINT:-}" ] && export APPMONKEY_LINT="$AM_LINT"
[ -n "${AM_LINT_TIMEOUT:-}" ] && export APPMONKEY_LINT_TIMEOUT="$AM_LINT_TIMEOUT"
export APPMONKEY_HEAD_SHA="${GH_HEAD_SHA:-${GITHUB_SHA:-}}"
export APPMONKEY_HEAD_REF="${GH_HEAD_REF:-${GITHUB_REF_NAME:-}}"
# The workflow's `default-branch`, else the repository's: the branch pull requests are compared with.
export APPMONKEY_DEFAULT_BRANCH="${AM_DEFAULT_BRANCH:-${GH_DEFAULT_BRANCH:-}}"

mode="${AM_MODE:-auto}"
if [ "$mode" = "auto" ]; then
  case "${GH_EVENT_NAME:-}" in
    pull_request) mode=review ;;
    push | workflow_dispatch | schedule)  # a run on the default branch (by hand: the initial scan) updates the baseline
      if [ -n "$APPMONKEY_DEFAULT_BRANCH" ] && [ "$APPMONKEY_HEAD_REF" != "$APPMONKEY_DEFAULT_BRANCH" ]; then
        say "${GH_EVENT_NAME} on $APPMONKEY_HEAD_REF: only the default branch ($APPMONKEY_DEFAULT_BRANCH) updates the baseline"
        exit 0
      fi
      mode=baseline ;;
    pull_request_target)
      say "pull_request_target is not supported (it would run the PR's code with your secrets); use pull_request"
      exit 2 ;;
    *) say "nothing to do for the ${GH_EVENT_NAME:-unknown} event"; exit 0 ;;
  esac
fi
export APPMONKEY_EVENT="$mode"

if [ "$mode" = "review" ]; then
  export APPMONKEY_PR_NUMBER="${GH_PR_NUMBER:-}"
  export APPMONKEY_PR_TITLE="${GH_PR_TITLE:-}"
  export APPMONKEY_PR_AUTHOR="${GH_PR_AUTHOR:-}"
  export APPMONKEY_BASE_SHA="${GH_BASE_SHA:-}"
  export APPMONKEY_BASE_REF="${GH_BASE_REF:-}"
  if [ -n "${GH_HEAD_REPO:-}" ] && [ "$GH_HEAD_REPO" != "$GITHUB_REPOSITORY" ]; then
    export APPMONKEY_FORK=true
  fi
fi

args=("${APPMONKEY_COMMAND:-$mode}")  # APPMONKEY_COMMAND=context prints what was mapped (no token)
if [ "${AM_DRY_RUN:-false}" = "true" ]; then
  args+=(--dry-run --output "${GITHUB_WORKSPACE:-.}/appmonkey-bundle.json")
elif [ "${APPMONKEY_FORK:-}" != "true" ]; then
  # GitHub's OIDC token for the AppMonkey audience (the workflow needs `permissions: id-token: write`).
  if [ -z "${ACTIONS_ID_TOKEN_REQUEST_URL:-}" ] || [ -z "${ACTIONS_ID_TOKEN_REQUEST_TOKEN:-}" ]; then
    say "no OIDC token: add 'permissions: id-token: write' to the workflow (or job)"
    exit 2
  fi
  token_json="$(curl -fsS -H "Authorization: bearer $ACTIONS_ID_TOKEN_REQUEST_TOKEN" \
    "$ACTIONS_ID_TOKEN_REQUEST_URL&audience=${AM_AUDIENCE:-appmonkey}")"
  APPMONKEY_ID_TOKEN="$(printf '%s' "$token_json" | python3 -c 'import json, sys; print(json.load(sys.stdin)["value"])')"
  echo "::add-mask::$APPMONKEY_ID_TOKEN"
  export APPMONKEY_ID_TOKEN
  # The token expires minutes after it is issued; the runner fetches a fresh one before each call to AppMonkey.
  export APPMONKEY_ID_TOKEN_URL="$ACTIONS_ID_TOKEN_REQUEST_URL&audience=${AM_AUDIENCE:-appmonkey}"
  export APPMONKEY_ID_TOKEN_REQUEST="$ACTIONS_ID_TOKEN_REQUEST_TOKEN"
fi

exec bash "$HERE/../scripts/appmonkey-ci.sh" "${args[@]}" "$@"
