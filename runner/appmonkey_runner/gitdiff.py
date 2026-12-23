"""What changed: files, line counts, the diff of each changed source file widened to its enclosing declarations,
the lines a review comment may point at, the file contents and a short history. Extracted from the cloud's
Reviewer/review.py and Server/server.py (same git invocations, so the cloud's review prompts stay identical)."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCE_SUFFIXES = (".swift", ".m", ".mm", ".h", ".kt", ".kts", ".java")
MAX_DIFF_CHARS = 20_000
MAX_FILE_BYTES = 256_000
FUNCTION_CONTEXT_MAX_FACTOR = 3  # widen hunks to whole declarations unless that adds 3x more than the change itself
SWIFT_FUNCNAME = (r"^[ \t]*((@\w+[ \t]+)*((private|fileprivate|internal|public|open|static|class|final|override|"
                  r"mutating|nonisolated|convenience|required|lazy|weak)[ \t]+)*"
                  r"(func|init|deinit|subscript|class|struct|enum|actor|protocol|extension|var)[ \t(<].*)$")
FIX_WORDS = re.compile(r"\b(fix|fixes|fixed|bug|crash|hotfix|regression)\b", re.I)
# Build files the cloud compares at the merge base and the head for the PR's release impact (permissions,
# entitlements, SDK / deployment targets, dependencies): the cloud's Publisher/impact.py release_kind().
RELEASE_FILE_NAMES = {"AndroidManifest.xml", "build.gradle", "build.gradle.kts", "Info.plist", "project.pbxproj",
                      "Package.swift", "Package.resolved", "Podfile.lock"}
RELEASE_FILE_SUFFIXES = (".versions.toml", "-Info.plist", ".entitlements", ".xcprivacy")
RELEASE_SKIP_DIRS = {"Pods", "build", ".build", "Carthage", "DerivedData", "node_modules", ".gradle"}


class GitError(RuntimeError):
    pass


def git(repo: Path, *args: str, check: bool = True, timeout: int = 300) -> str:
    res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, errors="replace",
                         timeout=timeout)
    if check and res.returncode != 0:
        raise GitError(f"git {' '.join(args[:3])}: {res.stderr.strip()[-500:]}")
    return res.stdout


def has_commit(repo: Path, sha: str) -> bool:
    return subprocess.run(["git", "-C", str(repo), "cat-file", "-e", f"{sha}^{{commit}}"],
                          capture_output=True).returncode == 0


def ensure_commit(repo: Path, sha: str, ref: str | None = None) -> None:
    """Fetches ``sha`` (CI checkouts are often shallow or single-branch)."""
    if has_commit(repo, sha):
        return
    for spec in ([sha] + ([f"+refs/heads/{ref}:refs/remotes/origin/{ref}"] if ref else [])):
        subprocess.run(["git", "-C", str(repo), "fetch", "--no-tags", "--quiet", "origin", spec], capture_output=True,
                       timeout=600)
        if has_commit(repo, sha):
            return
    raise GitError(f"commit {sha[:7]} is not available; fetch the full history (GitHub: actions/checkout with "
                   "fetch-depth: 0, GitLab: GIT_DEPTH: 0)")


def merge_base(repo: Path, base: str, head: str) -> str:
    """The merge base, deepening a shallow clone until there is one."""
    for _ in range(8):
        res = subprocess.run(["git", "-C", str(repo), "merge-base", base, head], capture_output=True, text=True)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
        if git(repo, "rev-parse", "--is-shallow-repository", check=False).strip() != "true":
            break
        subprocess.run(["git", "-C", str(repo), "fetch", "--no-tags", "--quiet", "--deepen=200", "origin"],
                       capture_output=True, timeout=600)
    raise GitError(f"no merge base of {base[:7]} and {head[:7]}; fetch the full history")


def changed_files(repo: Path, base: str, head: str) -> tuple[list[str], list[str], dict[str, dict]]:
    """(added/changed files, deleted files, {path: {"added", "removed"}}) of base..head."""
    changed = [p for p in git(repo, "diff", "--name-only", "-M", "--diff-filter=ACMR", base, head).splitlines() if p]
    deleted = [p for p in git(repo, "diff", "--name-only", "--diff-filter=D", base, head).splitlines() if p]
    stats = {}
    for line in git(repo, "diff", "--numstat", "-M", base, head).splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            stats[parts[2]] = {"added": int(parts[0]) if parts[0].isdigit() else None,
                               "removed": int(parts[1]) if parts[1].isdigit() else None}
    return changed, deleted, stats


LFS_POINTER = re.compile(rb"^version https://git-lfs\.github\.com/spec/v1\n(?:.*\n)*?size (\d+)", re.M)


def blob_sizes(repo: Path, base: str, head: str) -> dict[str, dict]:
    """{path: {"size", "base_size"?}} of the changed files in bytes (base_size only when the file existed at base,
    under its old name for a rename). A Git LFS pointer counts with the size of the file it points to."""
    entries = []
    for line in git(repo, "diff", "--raw", "--no-abbrev", "-M", "--diff-filter=ACMR", base, head).splitlines():
        meta, _, paths = line.partition("\t")
        fields = meta.split()
        if len(fields) < 5 or not paths:
            continue
        old_sha, new_sha = fields[2], fields[3]
        entries.append((paths.split("\t")[-1], None if set(old_sha) == {"0"} else old_sha, new_sha))
    shas = sorted({s for _, old, new in entries for s in (old, new) if s})
    if not shas:
        return {}
    res = subprocess.run(["git", "-C", str(repo), "cat-file", "--batch-check=%(objectname) %(objectsize)"],
                         input="\n".join(shas) + "\n", capture_output=True, text=True, timeout=300)
    sizes = {}
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].isdigit():
            sizes[parts[0]] = int(parts[1])
    small = [s for s in shas if sizes.get(s, 0) < 1024]
    if small:  # LFS pointers are about 130 bytes
        res = subprocess.run(["git", "-C", str(repo), "cat-file", "--batch"], input=("\n".join(small) + "\n").encode(),
                             capture_output=True, timeout=300)
        for m in re.finditer(rb"^([0-9a-f]{40,64}) blob (\d+)\n", res.stdout, re.M):
            body = res.stdout[m.end():m.end() + int(m.group(2))]
            if (lfs := LFS_POINTER.match(body)) is not None:
                sizes[m.group(1).decode()] = int(lfs.group(1))
    out = {}
    for path, old, new in entries:
        if new in sizes:
            out[path] = {"size": sizes[new], **({"base_size": sizes[old]} if old and old in sizes else {})}
    return out


def _git_diff(repo: Path, base: str, head: str, path: str, function_context: bool) -> str:
    args = ["-c", f"core.attributesFile={HERE / 'diff.gitattributes'}", "-c", f"diff.swift.xfuncname={SWIFT_FUNCNAME}",
            "diff", "--no-color", "--no-prefix", base]
    args += ["--function-context"] if function_context else ["--unified=6"]
    return git(repo, *args, head, "--", path)


def render_diff(diff: str) -> tuple[str, int]:
    """Unified diff -> lines prefixed with the line number in the file after the change ("  12 + added",
    "  13   context", "     - removed"). Returns (text, number of changed lines)."""
    out, new, changed = [], None, 0
    for line in diff.splitlines():
        if line.startswith("@@"):
            m = re.match(r"^@@ -\S+ \+(\d+)", line)
            new = int(m.group(1)) if m else new
            if out:
                out.append("      ...")
            continue
        if new is None or line.startswith("\\"):
            continue
        tag, text = line[:1], line[1:]
        if tag == "+":
            out.append(f"{new:>5} + {text}")
            new, changed = new + 1, changed + 1
        elif tag == "-":
            out.append(f"      - {text}")
            changed += 1
        else:
            out.append(f"{new:>5}   {text}")
            new += 1
    return "\n".join(out), changed


def review_diff(repo: Path, base: str, head: str, path: str) -> str | None:
    """The change of one file for the review prompt: hunks widened to the enclosing function/type, numbered."""
    text, changed = render_diff(_git_diff(repo, base, head, path, function_context=True))
    if not changed:
        return None
    if text.count("\n") + 1 > changed * FUNCTION_CONTEXT_MAX_FACTOR + 40:  # a one-line change inside a huge type
        text, changed = render_diff(_git_diff(repo, base, head, path, function_context=False))
    if len(text) > MAX_DIFF_CHARS:
        text = text[:MAX_DIFF_CHARS] + "\n      ... (truncated)"
    return text


def _hunk_lines(diff: str) -> set[int]:
    lines: set[int] = set()
    for m in re.finditer(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@", diff, flags=re.M):
        start, count = int(m.group(1)), int(m.group(2) or 1)
        lines.update(range(start, start + max(count, 1)))
    return lines


def changed_lines(repo: Path, base: str, head: str, path: str) -> list[int]:
    """Lines (in the file after the change) that were added or modified."""
    return sorted(_hunk_lines(git(repo, "diff", "--unified=0", base, head, "--", path)))


def commentable_lines(repo: Path, base: str, head: str, path: str, provider: str) -> list[int]:
    """Lines a review comment may point at: GitHub accepts any line shown in the PR diff (3 lines of context),
    GitLab only added/changed lines (context lines would also need the old line number)."""
    if provider == "github":
        return sorted(_hunk_lines(git(repo, "diff", "--unified=3", base, head, "--", path)))
    return changed_lines(repo, base, head, path)


def file_content(repo: Path, head: str, path: str) -> str | None:
    """The file at ``head`` (None when binary or larger than MAX_FILE_BYTES)."""
    res = subprocess.run(["git", "-C", str(repo), "show", f"{head}:{path}"], capture_output=True, timeout=120)
    if res.returncode != 0 or len(res.stdout) > MAX_FILE_BYTES or b"\0" in res.stdout[:8000]:
        return None
    return res.stdout.decode("utf-8", errors="replace")


def file_history(repo: Path, head: str, path: str, limit: int = 200) -> dict | None:
    """How often and why the file changed: commits, fix commits, authors, recent subjects."""
    log = git(repo, "log", f"-{limit}", "--format=%H%x1f%an%x1f%aI%x1f%s", head, "--", path, check=False)
    rows = [r.split("\x1f") for r in log.splitlines() if r.count("\x1f") == 3]
    if not rows:
        return None
    authors = list(dict.fromkeys(r[1] for r in rows))[:5]
    return {"commits": len(rows), "fix_commits": sum(1 for r in rows if FIX_WORDS.search(r[3])),
            "last_change": rows[0][2], "authors": authors, "recent_subjects": [r[3] for r in rows[:5]]}


def release_file(path: str) -> bool:
    parts = path.split("/")
    if any(p in RELEASE_SKIP_DIRS for p in parts[:-1]):
        return False
    return parts[-1] in RELEASE_FILE_NAMES or parts[-1].endswith(RELEASE_FILE_SUFFIXES)


def base_paths(repo: Path, base: str, head: str) -> dict[str, str | None]:
    """{head path: its path at base} for renamed / copied files, and {path: None} for added ones."""
    out: dict[str, str | None] = {}
    for line in git(repo, "diff", "--name-status", "-M", base, head).splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[0][:1] in ("R", "C"):
            out[parts[2]] = parts[1]
        elif len(parts) == 2 and parts[0] == "A":
            out[parts[1]] = None
    return out


def collect(repo: Path, base: str, head: str, provider: str) -> dict:
    """The "change" section of a review bundle."""
    changed, deleted, stats = changed_files(repo, base, head)
    origins = base_paths(repo, base, head) if any(release_file(p) for p in changed) else {}
    try:
        sizes = blob_sizes(repo, base, head)
    except (GitError, OSError, subprocess.SubprocessError):
        sizes = {}  # optional (the cloud's app size facts)
    files = []
    for path in changed:
        entry = {"path": path, **stats.get(path, {"added": None, "removed": None}), **sizes.get(path, {}),
                 "commentable": commentable_lines(repo, base, head, path, provider),
                 "changed_lines": changed_lines(repo, base, head, path)}
        if path.endswith(SOURCE_SUFFIXES):
            entry.update(source=True, diff=review_diff(repo, base, head, path),
                         content=file_content(repo, head, path), history=file_history(repo, head, path))
        if release_file(path):  # compared by the cloud (release impact): the file at head and at the merge base
            old = origins.get(path, path)
            entry.setdefault("content", file_content(repo, head, path))
            entry.update({"base_content": file_content(repo, base, old)} if old else {"new_file": True})
        files.append(entry)
    return {"base": base, "head": head, "files": files, "deleted": deleted}
