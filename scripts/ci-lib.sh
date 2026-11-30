# Helpers for the wrappers of CIs that don't describe the change as completely as GitHub Actions / GitLab CI do
# (bitrise/step.sh, xcode-cloud/ci_post_clone.sh). Sourced, not run. The wrappers still only map variables and then
# run scripts/appmonkey-ci.sh; nothing here prints a token or a remote URL (it may carry credentials).
# scripts/appmonkey-ci.sh sources it too, for am_install_osv (the OSV-Scanner download, at the end).

am_say() { printf '[appmonkey] %s\n' "$*" >&2; }

# am_parse_remote URL: sets AM_REMOTE_HOST and AM_REMOTE_PATH from a git remote URL
# (https://[user@]host[:port]/owner/name[.git], ssh://git@host[:port]/owner/name, git@host:owner/name.git).
am_parse_remote() {
  local u="${1:-}" host path
  u="${u%/}"
  u="${u%.git}"
  case "$u" in
    *://*) u="${u#*://}"; u="${u##*@}"; host="${u%%/*}"; path="${u#*/}" ;;
    *@*:*) u="${u#*@}"; host="${u%%:*}"; path="${u#*:}" ;;
    *) return 1 ;;
  esac
  host="${host%%:*}"
  [ -n "$host" ] && [ -n "$path" ] && [ "$path" != "$u" ] || return 1
  AM_REMOTE_HOST="$(printf '%s' "$host" | tr '[:upper:]' '[:lower:]')"
  AM_REMOTE_PATH="${path#/}"
}

# am_same_repo URL_A URL_B: true when both name the same host and repository (case-insensitive)
am_same_repo() {
  local a b
  am_parse_remote "$1" || return 1
  a="$AM_REMOTE_HOST/$AM_REMOTE_PATH"
  am_parse_remote "$2" || return 1
  b="$AM_REMOTE_HOST/$AM_REMOTE_PATH"
  [ "$(printf '%s' "$a" | tr '[:upper:]' '[:lower:]')" = "$(printf '%s' "$b" | tr '[:upper:]' '[:lower:]')" ]
}

# am_branch_sha REPO BRANCH: the commit of BRANCH on origin (fetched when the clone doesn't have it), else of the local
# branch; nothing when neither exists.
am_branch_sha() {
  local repo="$1" branch="$2"
  [ -n "$branch" ] || return 1
  if ! git -C "$repo" rev-parse --verify --quiet "refs/remotes/origin/$branch^{commit}" >/dev/null \
      && git -C "$repo" remote get-url origin >/dev/null 2>&1; then
    git -C "$repo" fetch --no-tags --quiet origin "+refs/heads/$branch:refs/remotes/origin/$branch" >/dev/null 2>&1 || true
  fi
  git -C "$repo" rev-parse --verify --quiet "refs/remotes/origin/$branch^{commit}" 2>/dev/null \
    || git -C "$repo" rev-parse --verify --quiet "refs/heads/$branch^{commit}" 2>/dev/null
}

# am_default_branch REPO: origin's default branch (origin/HEAD), when the clone knows it
am_default_branch() {
  local ref
  ref="$(git -C "$1" symbolic-ref --quiet --short refs/remotes/origin/HEAD 2>/dev/null)" || return 1
  printf '%s\n' "${ref#origin/}"
}

# am_find_python: exports APPMONKEY_PYTHON as a Python 3.12+ (the given one, python3.13 / python3.12 / python3 on the
# PATH, or Homebrew's python@3.12, installed when missing unless APPMONKEY_INSTALL_PYTHON=0: macOS images ship an older
# python3).
am_find_python() {
  local c
  for c in ${APPMONKEY_PYTHON:-} python3.13 python3.12 python3; do
    if command -v "$c" >/dev/null 2>&1 \
        && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null; then
      export APPMONKEY_PYTHON="$c"
      return 0
    fi
  done
  if [ "${APPMONKEY_INSTALL_PYTHON:-1}" = "1" ] && command -v brew >/dev/null 2>&1; then
    am_say "installing Python 3.12 with Homebrew (set APPMONKEY_PYTHON to use another one)"
    HOMEBREW_NO_AUTO_UPDATE=1 brew install --quiet python@3.12 >/dev/null 2>&1 || true
    c="$(brew --prefix python@3.12 2>/dev/null)/bin/python3.12"
    if [ -x "$c" ]; then
      export APPMONKEY_PYTHON="$c"
      return 0
    fi
  fi
  return 1
}

# ───────────────────────── OSV-Scanner (the engine's dependency audit) ─────────────────────────
# scripts/appmonkey-ci.sh calls am_install_osv for every wrapper. It downloads the pinned OSV-Scanner release for this
# OS and CPU, checks its sha256 against the checksums below, caches it in $APPMONKEY_CACHE_DIR/tools and registers it in
# $APPMONKEY_HOME/tools/manifest.json (the engine resolves tools from there). APPMONKEY_OSV=0 turns it off. A network or
# checksum problem never fails the run: it logs a warning, and the engine reports the audit as not available.
# Checksums: osv-scanner_SHA256SUMS of https://github.com/google/osv-scanner/releases/tag/v2.7.1 (matching the
# release's asset digests). To update, change the version and all four checksums together.
AM_OSV_VERSION="2.7.1"
AM_OSV_URL="https://github.com/google/osv-scanner/releases/download"

# am_osv_asset: the release asset for this machine (osv-scanner_<os>_<arch>), nothing when there is none
am_osv_asset() {
  local os arch
  case "$(uname -s)" in Linux) os=linux ;; Darwin) os=darwin ;; *) return 1 ;; esac
  case "$(uname -m)" in x86_64|amd64) arch=amd64 ;; arm64|aarch64) arch=arm64 ;; *) return 1 ;; esac
  printf 'osv-scanner_%s_%s\n' "$os" "$arch"
}

# am_osv_sha256 ASSET: the pinned sha256 of a release asset of $AM_OSV_VERSION
am_osv_sha256() {
  case "$1" in
    osv-scanner_darwin_amd64) echo b8420d5485ba792626315f1bf9a5a2046e971d38eea75bf9090c38852dbc3b1b ;;
    osv-scanner_darwin_arm64) echo b22c02877a811c8f78956e8643efa554932b7378f590d13f8e97d4e9448a29f3 ;;
    osv-scanner_linux_amd64) echo fb7dab19a8bd9bbe5c3189f09d4b7ee1820c9553a23bac202648a56efd2f6ee8 ;;
    osv-scanner_linux_arm64) echo 983d22fbad9724514e3fcc6acc83b5fa64c5ffa6b0d9f510028f22c1b223ff81 ;;
    *) return 1 ;;
  esac
}

# am_osv_manifest set PATH VERSION SHA256 | remove: adds or removes the osv-scanner entry in
# $APPMONKEY_HOME/tools/manifest.json, keeping other entries. `remove` only drops an entry this script wrote.
am_osv_manifest() {
  "${APPMONKEY_PYTHON:-python3}" - "${APPMONKEY_HOME:-$HOME/.appmonkey}/tools/manifest.json" "$@" <<'PY'
import json, os, sys, tempfile
path, action, *args = sys.argv[1:]
try:
    with open(path) as f:
        doc = json.load(f)
    if not isinstance(doc, dict):
        doc = {}
except (OSError, ValueError):
    doc = {}
tools = doc.get("tools") if isinstance(doc.get("tools"), dict) else {}
if action == "set":
    tools["osv-scanner"] = {"path": args[0], "version": args[1], "sha256": args[2], "installed_by": "appmonkey-ci"}
elif isinstance(tools.get("osv-scanner"), dict) and tools["osv-scanner"].get("installed_by") == "appmonkey-ci":
    del tools["osv-scanner"]
else:
    sys.exit(0)
doc["tools"] = tools
os.makedirs(os.path.dirname(path), exist_ok=True)
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".manifest-")
with os.fdopen(fd, "w") as f:
    json.dump(doc, f, indent=2)
os.replace(tmp, path)
PY
}

# am_file_sha256 FILE
am_file_sha256() {
  "${APPMONKEY_PYTHON:-python3}" -c 'import hashlib, sys
h = hashlib.sha256()
with open(sys.argv[1], "rb") as f:
    for b in iter(lambda: f.read(1 << 20), b""):
        h.update(b)
print(h.hexdigest())' "$1"
}

# am_download URL FILE: curl when available (python:3.12-slim has none), else Python's urllib
am_download() {
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL --connect-timeout 15 --max-time 300 --retry 2 -o "$2" "$1"
  else
    "${APPMONKEY_PYTHON:-python3}" -c 'import shutil, sys, urllib.request
with urllib.request.urlopen(sys.argv[1], timeout=60) as r, open(sys.argv[2], "wb") as f:
    shutil.copyfileobj(r, f)' "$1" "$2"
  fi
}

# am_install_osv: see above. Always returns 0.
am_install_osv() {
  if [ "${APPMONKEY_OSV:-1}" = "0" ]; then
    am_osv_manifest remove >/dev/null 2>&1 || true
    return 0
  fi
  local asset sha cache dir bin tmp got
  if ! asset="$(am_osv_asset)"; then
    am_say "warning: no OSV-Scanner release for $(uname -s)/$(uname -m); the dependency audit is skipped"
    return 0
  fi
  sha="$(am_osv_sha256 "$asset")" || return 0
  cache="${APPMONKEY_CACHE_DIR:-$PWD/.appmonkey-cache}"
  dir="$cache/tools/osv-scanner-$AM_OSV_VERSION"
  bin="$dir/$asset"
  if [ ! -f "$bin" ] || [ "$(am_file_sha256 "$bin" 2>/dev/null)" != "$sha" ]; then
    mkdir -p "$dir" 2>/dev/null || true
    [ -f "$cache/.gitignore" ] || printf '*\n' > "$cache/.gitignore" 2>/dev/null || true
    tmp="$dir/.download-$$"
    rm -f "$tmp" "$bin"
    am_say "downloading OSV-Scanner $AM_OSV_VERSION (cached in $dir)"
    if ! am_download "$AM_OSV_URL/v$AM_OSV_VERSION/$asset" "$tmp" >/dev/null 2>&1; then
      rm -f "$tmp"
      am_osv_manifest remove >/dev/null 2>&1 || true
      am_say "warning: could not download OSV-Scanner; the dependency audit is skipped (APPMONKEY_OSV=0 turns this off)"
      return 0
    fi
    got="$(am_file_sha256 "$tmp" 2>/dev/null || true)"
    if [ "$got" != "$sha" ]; then
      rm -f "$tmp"
      am_osv_manifest remove >/dev/null 2>&1 || true
      am_say "warning: OSV-Scanner download failed its checksum check (expected $sha, got ${got:-nothing}); the dependency audit is skipped"
      return 0
    fi
    chmod 755 "$tmp" && mv -f "$tmp" "$bin" || { rm -f "$tmp"; return 0; }
  fi
  am_osv_manifest set "$bin" "$AM_OSV_VERSION" "$sha" >/dev/null 2>&1 \
    || am_say "warning: could not register OSV-Scanner in ${APPMONKEY_HOME:-$HOME/.appmonkey}/tools/manifest.json; the dependency audit is skipped"
  return 0
}
