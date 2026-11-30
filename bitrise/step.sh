#!/usr/bin/env bash
# Bitrise wrapper (step.yml, or a Script step that runs this file): maps Bitrise's build variables to the shared
# runner's APPMONKEY_* variables and runs scripts/appmonkey-ci.sh. Bitrise has no OIDC token for AppMonkey, so the
# upload is authenticated with the repository's upload token (the APPMONKEY_TOKEN secret, created on the AppMonkey
# dashboard: organisation settings, "CI tokens"). The token is passed on in the environment only, never printed.
#
# Step inputs (step.yml) arrive as lower-case variables; the APPMONKEY_* names work as well (Script step):
#   appmonkey_token / APPMONKEY_TOKEN       the upload token (a Bitrise secret)
#   server / APPMONKEY_SERVER               default https://api.appmonkey.ai
#   mode / APPMONKEY_MODE                   auto (default), review or baseline
#   default_branch / APPMONKEY_DEFAULT_BRANCH   default: origin's HEAD branch, as cloned
#   fail_on / APPMONKEY_FAIL_ON, dry_run / APPMONKEY_DRY_RUN (yes|no)
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../scripts/ci-lib.sh
. "$HERE/../scripts/ci-lib.sh"

am_truthy() { case "$(printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]')" in yes|true|1) return 0 ;; *) return 1 ;; esac; }

SRC="${BITRISE_SOURCE_DIR:-$PWD}"
cd "$SRC"

if ! am_parse_remote "${GIT_REPOSITORY_URL:-}"; then
  am_say "GIT_REPOSITORY_URL is not a git remote URL this step understands (https://host/owner/name or git@host:owner/name)"
  exit 2
fi
export APPMONKEY_PROVIDER=github
export APPMONKEY_FORGE_URL="${APPMONKEY_FORGE_URL:-https://$AM_REMOTE_HOST}"
export APPMONKEY_REPOSITORY="${APPMONKEY_REPOSITORY:-$AM_REMOTE_PATH}"
export APPMONKEY_SERVER="${server:-${APPMONKEY_SERVER:-https://api.appmonkey.ai}}"
export APPMONKEY_TOKEN="${appmonkey_token:-${APPMONKEY_TOKEN:-}}"
unset appmonkey_token
export APPMONKEY_FAIL_ON="${fail_on:-${APPMONKEY_FAIL_ON:-none}}"
export APPMONKEY_CACHE_DIR="${APPMONKEY_CACHE_DIR:-${TMPDIR:-/tmp}/appmonkey-cache}"
export APPMONKEY_DEFAULT_BRANCH="${default_branch:-${APPMONKEY_DEFAULT_BRANCH:-$(am_default_branch "$SRC" || true)}}"
export APPMONKEY_HEAD_SHA="${BITRISE_GIT_COMMIT:-$(git rev-parse HEAD)}"
export APPMONKEY_HEAD_REF="${BITRISE_GIT_BRANCH:-}"

mode="${mode:-${APPMONKEY_MODE:-auto}}"
if [ "$mode" = "auto" ]; then
  if [ -n "${BITRISE_PULL_REQUEST:-}" ]; then
    mode=review
  elif [ -n "$APPMONKEY_HEAD_REF" ] && [ "$APPMONKEY_HEAD_REF" = "$APPMONKEY_DEFAULT_BRANCH" ]; then
    mode=baseline
  else
    am_say "nothing to do: not a pull request build or a push to the default branch (${APPMONKEY_DEFAULT_BRANCH:-unknown; set default_branch})"
    exit 0
  fi
fi
export APPMONKEY_EVENT="$mode"

if [ "$mode" = "review" ]; then
  export APPMONKEY_PR_NUMBER="${APPMONKEY_PR_NUMBER:-${BITRISE_PULL_REQUEST:-}}"
  export APPMONKEY_BASE_REF="${APPMONKEY_BASE_REF:-${BITRISEIO_GIT_BRANCH_DEST:-}}"
  export APPMONKEY_PR_TITLE="${APPMONKEY_PR_TITLE:-$(printf '%s\n' "${BITRISE_GIT_MESSAGE:-}" | head -n 1)}"
  if [ -n "${BITRISEIO_PULL_REQUEST_REPOSITORY_URL:-}" ] \
      && ! am_same_repo "$BITRISEIO_PULL_REQUEST_REPOSITORY_URL" "$GIT_REPOSITORY_URL"; then
    export APPMONKEY_FORK=true  # the runner skips the upload (a fork's build must not use the repository's token)
  fi
  if [ -z "${APPMONKEY_BASE_SHA:-}" ]; then  # Bitrise names the target branch, not its commit
    APPMONKEY_BASE_SHA="$(am_branch_sha "$SRC" "$APPMONKEY_BASE_REF" || true)"
    if [ -z "$APPMONKEY_BASE_SHA" ]; then
      [ "${APPMONKEY_FORK:-}" = "true" ] && { am_say "skipped: pull request from a fork"; exit 0; }
      am_say "cannot find the target branch ${APPMONKEY_BASE_REF:-(BITRISEIO_GIT_BRANCH_DEST is empty)}"
      exit 2
    fi
  fi
  export APPMONKEY_BASE_SHA
fi

args=("${APPMONKEY_COMMAND:-$mode}")  # APPMONKEY_COMMAND=context prints what was mapped (no token)
if am_truthy "${dry_run:-${APPMONKEY_DRY_RUN:-no}}"; then
  args+=(--dry-run --output "${BITRISE_DEPLOY_DIR:-$SRC}/appmonkey-bundle.json")
fi
am_find_python || { am_say "Python 3.12+ is required (APPMONKEY_PYTHON)"; exit 2; }

exec bash "$HERE/../scripts/appmonkey-ci.sh" "${args[@]}" "$@"
