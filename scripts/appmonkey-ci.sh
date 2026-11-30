#!/usr/bin/env bash
# The one entry point every platform wrapper calls (github/, gitlab/, bitrise/, xcode-cloud/): runs the shared runner,
# which downloads the AppMonkey engine (a single compiled executable, cached between runs) and does the rest.
#
#   scripts/appmonkey-ci.sh review|baseline|auto|context|local [--dry-run] [--output FILE] [--no-engine] [--repo PATH]
#
# It reads only APPMONKEY_* variables (see runner/appmonkey_runner/context.py); the wrappers set them.
#   APPMONKEY_PYTHON      Python 3.12+ for the runner (standard library only; default: python3)
#   APPMONKEY_CACHE_DIR   cache for the engine and its incremental state (default: ./.appmonkey-cache)
#   APPMONKEY_ENGINE_BIN  an engine executable to use instead of downloading it
#   APPMONKEY_OSV         1 (default) downloads the pinned OSV-Scanner for the dependency audit (scripts/ci-lib.sh); 0 skips it
#   APPMONKEY_HOME        where the engine looks up tools (default: ~/.appmonkey); OSV-Scanner is registered there
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${APPMONKEY_PYTHON:-python3}"
CACHE="${APPMONKEY_CACHE_DIR:-$PWD/.appmonkey-cache}"
export APPMONKEY_CACHE_DIR="$CACHE"

say() { printf '[appmonkey] %s\n' "$*" >&2; }
# shellcheck source=ci-lib.sh
. "$ROOT/scripts/ci-lib.sh"

command -v git >/dev/null || { say "git is required"; exit 2; }
command -v "$PY" >/dev/null || { say "Python 3.12+ is required (APPMONKEY_PYTHON)"; exit 2; }
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' \
  || { say "Python 3.12+ is required, found $("$PY" --version 2>&1)"; exit 2; }

# The cache must never become part of the analysed repository's history.
mkdir -p "$CACHE"
[ -f "$CACHE/.gitignore" ] || printf '*\n' > "$CACHE/.gitignore"

export PYTHONPATH="$ROOT/runner${PYTHONPATH:+:$PYTHONPATH}"
# OSV-Scanner for the engine's dependency audit; a download or checksum problem only logs a warning.
[ "${1:-}" = "context" ] || APPMONKEY_PYTHON="$PY" am_install_osv || true
exec "$PY" -m appmonkey_runner "$@"
