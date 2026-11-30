#!/usr/bin/env bash
# GitLab CI wrapper: maps GitLab's predefined variables to the shared runner's APPMONKEY_* variables and runs
# scripts/appmonkey-ci.sh. The OIDC token comes from the job's `id_tokens: APPMONKEY_ID_TOKEN` (gitlab/appmonkey.yml).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
say() { printf '[appmonkey] %s\n' "$*" >&2; }

export APPMONKEY_PROVIDER=gitlab
export APPMONKEY_FORGE_URL="${CI_SERVER_URL:-https://gitlab.com}"
export APPMONKEY_REPOSITORY="${CI_PROJECT_PATH:?CI_PROJECT_PATH is not set}"
# APPMONKEY_DEFAULT_BRANCH (the branch merge requests are compared with), else the project's default branch.
export APPMONKEY_DEFAULT_BRANCH="${APPMONKEY_DEFAULT_BRANCH:-${CI_DEFAULT_BRANCH:-}}"
export APPMONKEY_CACHE_DIR="${APPMONKEY_CACHE_DIR:-${CI_PROJECT_DIR:-$PWD}/.appmonkey-cache}"  # GitLab caches only paths in the project

mode="${APPMONKEY_MODE:-auto}"
if [ "$mode" = "auto" ]; then
  if [ "${CI_PIPELINE_SOURCE:-}" = "merge_request_event" ]; then
    mode=review
  elif [ -n "${CI_COMMIT_BRANCH:-}" ] && [ "$CI_COMMIT_BRANCH" = "$APPMONKEY_DEFAULT_BRANCH" ]; then
    mode=baseline
  else
    say "nothing to do: not a merge request pipeline or a push to the default branch ($APPMONKEY_DEFAULT_BRANCH)"
    exit 0
  fi
fi
export APPMONKEY_EVENT="$mode"

if [ "$mode" = "review" ]; then
  export APPMONKEY_PR_NUMBER="${CI_MERGE_REQUEST_IID:-}"
  export APPMONKEY_PR_TITLE="${CI_MERGE_REQUEST_TITLE:-}"
  export APPMONKEY_PR_AUTHOR="${GITLAB_USER_LOGIN:-}"
  export APPMONKEY_BASE_SHA="${CI_MERGE_REQUEST_DIFF_BASE_SHA:-${CI_MERGE_REQUEST_TARGET_BRANCH_SHA:-}}"
  export APPMONKEY_BASE_REF="${CI_MERGE_REQUEST_TARGET_BRANCH_NAME:-}"
  export APPMONKEY_HEAD_SHA="${CI_MERGE_REQUEST_SOURCE_BRANCH_SHA:-${CI_COMMIT_SHA:-}}"
  export APPMONKEY_HEAD_REF="${CI_MERGE_REQUEST_SOURCE_BRANCH_NAME:-}"
  if [ -n "${CI_MERGE_REQUEST_SOURCE_PROJECT_ID:-}" ] && \
     [ "$CI_MERGE_REQUEST_SOURCE_PROJECT_ID" != "${CI_MERGE_REQUEST_PROJECT_ID:-}" ]; then
    export APPMONKEY_FORK=true
  fi
else
  export APPMONKEY_HEAD_SHA="${CI_COMMIT_SHA:-}"
  export APPMONKEY_HEAD_REF="${CI_COMMIT_BRANCH:-}"
fi

args=("${APPMONKEY_COMMAND:-$mode}")
if [ "${APPMONKEY_DRY_RUN:-false}" = "true" ]; then
  args+=(--dry-run --output "${CI_PROJECT_DIR:-.}/appmonkey-bundle.json")
fi

exec bash "$HERE/../scripts/appmonkey-ci.sh" "${args[@]}" "$@"
