"""appmonkey-runner: the CI half of AppMonkey (shared by GitHub and GitLab).

  python -m appmonkey_runner review     a pull/merge request: engine on the changed files + the change itself
  python -m appmonkey_runner baseline   a push to the default branch: full engine scan
  python -m appmonkey_runner auto       review or baseline, from APPMONKEY_EVENT
  python -m appmonkey_runner context    print the context the platform wrapper produced (no token)
  python -m appmonkey_runner local      before you push: the engine on your working tree's changes against the
                                        default branch (--base REF), printed here; nothing is uploaded

Options: --repo PATH (default .), --output FILE (also write the bundle there), --dry-run (don't upload),
--no-engine (skip the analysis engine: only the change; for trying the runner quickly),
--fail-on SEVERITY (review: exit 1 when a suggestion on the changed files has this severity or higher; none, info,
low, medium, high, critical; default none, or APPMONKEY_FAIL_ON), --sarif FILE (review: also write the suggestions
as SARIF 2.1.0, e.g. for GitHub code scanning; or APPMONKEY_SARIF).
Exit codes: 0 ok (or skipped, e.g. a fork), 1 suggestions at or above --fail-on (the results were still uploaded),
2 bad configuration, 3 engine or git failed, 4 upload failed, 5 refused by AppMonkey before the analysis (e.g. no
baseline of the default branch yet), 6 the engine could not be downloaded.
The engine is a compiled executable downloaded from AppMonkey with the job's token (engine_fetch.py), or
APPMONKEY_ENGINE_BIN.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import __version__, bundle, context, engine, engine_fetch, gitdiff, lint, reports, upload


def log(msg: str) -> None:
    print(f"[appmonkey] {msg}", file=sys.stderr, flush=True)


def _at_head(repo: Path, sha: str) -> None:
    """The engine analyses the working tree: make it the change's head (GitHub checks out a merge commit)."""
    if gitdiff.git(repo, "rev-parse", "HEAD", check=False).strip() == sha:
        return
    if gitdiff.git(repo, "status", "--porcelain", "--untracked-files=no", check=False).strip():
        raise gitdiff.GitError(f"the checkout has local changes and is not at {sha[:7]}; check out the head commit")
    gitdiff.git(repo, "-c", "advice.detachedHead=false", "checkout", "--quiet", "--detach", sha)
    log(f"checked out {sha[:7]}")


SEVERITIES = ("info", "low", "medium", "high", "critical")


def failing(doc: dict, threshold: str | None) -> list[dict]:
    """Suggestions of the review at or above ``threshold`` (none: nothing fails). The engine's suggest already
    keeps only suggestions on the changed files in a review."""
    if not threshold or threshold == "none":
        return []
    rank = SEVERITIES.index(threshold)
    sugg = (((doc.get("engine_results") or {}).get("suggest") or {}).get("result") or {}).get("suggestions") or []
    return [s for s in sugg if s.get("severity") in SEVERITIES and SEVERITIES.index(s["severity"]) >= rank]


def _review(ctx, repo: Path, use_engine: bool, sarif: str | None = None, since: float = 0.0) -> dict:
    gitdiff.ensure_commit(repo, ctx.head_sha, ctx.head_ref)
    _at_head(repo, ctx.head_sha)
    gitdiff.ensure_commit(repo, ctx.base_sha, ctx.base_ref)
    base = gitdiff.merge_base(repo, ctx.base_sha, ctx.head_sha)
    change = gitdiff.collect(repo, base, ctx.head_sha, ctx.provider)
    paths = [f["path"] for f in change["files"]]
    log(f"{len(paths)} changed files ({sum(1 for f in change['files'] if f.get('source'))} source), "
        f"{len(change['deleted'])} deleted, merge base {base[:7]}")
    results, warnings = {}, []
    if use_engine:  # the team's linters first: the engine reads their reports
        lint.run(repo, since, [p for p in paths if p.endswith(".swift")], log,
                 changed=paths + list(change.get("deleted") or []))
        scope = engine.snapshot_scope("review", ctx.pr_number, ctx.head_ref)
        for cmd in ("analyze", "suggest"):
            log(f"engine {cmd}")
            extra = ("--sarif", str(Path(sarif).resolve())) if (sarif and cmd == "suggest") else ()
            results[cmd] = engine.run(cmd, repo, snapshot=scope, changed=paths, repository_id=ctx.repository,
                                      untrusted=ctx.fork, extra=extra,
                                      lines={f["path"]: f.get("changed_lines") or [] for f in change["files"]}
                                      if cmd == "analyze" else None)
        if sarif:
            log(f"SARIF written to {sarif}")
    else:
        warnings.append("the analysis engine was skipped (--no-engine)")
    instructions, cut = bundle.review_instructions(repo, ctx.base_sha)  # from the target branch, never the head
    if instructions:
        log(f"team review instructions: {bundle.INSTRUCTIONS_FILE} at {ctx.base_sha[:7]}"
            + (f" (cut to {bundle.MAX_INSTRUCTIONS_BYTES} bytes)" if cut else ""))
    if cut:
        warnings.append(f"{bundle.INSTRUCTIONS_FILE} was cut to {bundle.MAX_INSTRUCTIONS_BYTES} bytes")
    quality = reports.collect(repo, {f["path"]: f.get("changed_lines") or [] for f in change["files"]}, since, log)
    return bundle.build(ctx, "review", results, change=change, engine_version=engine.version() if use_engine else None,
                        engine_source=bundle.engine_source(), warnings=warnings, review_instructions=instructions,
                        quality=quality)


def _baseline(ctx, repo: Path, use_engine: bool, since: float = 0.0) -> dict:
    gitdiff.ensure_commit(repo, ctx.head_sha, ctx.head_ref)
    _at_head(repo, ctx.head_sha)
    results, warnings = {}, []
    if use_engine:
        lint.run(repo, since, None, log)
        for cmd in engine.BASELINE_COMMANDS:
            log(f"engine {cmd}")
            results[cmd] = engine.run(cmd, repo, repository_id=ctx.repository)
    else:
        warnings.append("the analysis engine was skipped (--no-engine)")
    return bundle.build(ctx, "baseline", results, engine_version=engine.version() if use_engine else None,
                        engine_source=bundle.engine_source(), warnings=warnings,
                        quality=reports.collect(repo, {}, since, log))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="appmonkey-runner", description=__doc__.split("\n")[0])
    p.add_argument("command", choices=("review", "baseline", "auto", "context", "local"))
    p.add_argument("--repo", default=".", help="the checkout (default: .)")
    p.add_argument("--output", help="also write the bundle (JSON) to this file")
    p.add_argument("--dry-run", action="store_true", help="build the bundle but don't upload it")
    p.add_argument("--no-engine", action="store_true", help="skip the analysis engine")
    p.add_argument("--fail-on", choices=("none",) + SEVERITIES, default=os.environ.get("APPMONKEY_FAIL_ON") or "none",
                   help="review: exit 1 when a suggestion on the changed files has this severity or higher")
    p.add_argument("--sarif", default=os.environ.get("APPMONKEY_SARIF") or None,
                   help="review: also write the suggestions as SARIF 2.1.0 to this file")
    p.add_argument("--base", help="local: the branch to compare with (default: origin's default branch)")
    p.add_argument("--version", action="version", version=f"appmonkey-ci-runner {__version__}")
    args = p.parse_args(argv)
    if args.fail_on not in ("none",) + SEVERITIES:  # APPMONKEY_FAIL_ON is not checked by argparse
        log(f"configuration: --fail-on / APPMONKEY_FAIL_ON must be none, {', '.join(SEVERITIES)} (got {args.fail_on!r})")
        return 2
    if args.command == "local":
        return _local(args)
    # Test and coverage reports must be newer than the checkout; taken before the runner's own git commands.
    since = reports.checkout_time(Path(args.repo).resolve())

    try:
        ctx = context.from_env(event=None if args.command in ("auto", "context") else args.command)
    except context.ContextError as e:
        log(f"configuration: {e}")
        return 2
    if args.command == "context":  # what the platform wrapper produced (the token only as present / missing)
        print(json.dumps({**ctx.public(), "id_token": "present" if ctx.id_token else None,
                          "token": "present" if ctx.token else None}, indent=2))
        return 0
    log(f"{ctx.event} of {ctx.provider}:{ctx.repository} at {ctx.head_sha[:7]}"
        + (f" ({'PR #' if ctx.provider == 'github' else 'MR !'}{ctx.pr_number})" if ctx.pr_number else ""))
    if ctx.fork and not args.dry_run:
        log("skipped: changes from forks get no trusted CI token, so AppMonkey can't accept their results")
        return 0
    if not args.dry_run and not (ctx.server and ctx.auth_token):
        log("configuration: uploading needs APPMONKEY_SERVER and APPMONKEY_ID_TOKEN (the CI's OIDC token) or "
            "APPMONKEY_TOKEN (an upload token from the dashboard) (or use --dry-run)")
        return 2

    if not args.dry_run:  # before minutes of analysis: would the cloud take this run at all?
        try:
            answer = upload.preflight(ctx.server, ctx.auth_token, ctx.event, ctx.public())
        except upload.Refused as e:
            log(f"refused by AppMonkey ({e.status}): {e}")
            return 5
        if answer is None:
            log("could not ask AppMonkey before the analysis; continuing (the upload decides)")
        elif answer.get("default_branch"):
            log(f"default branch: {answer['default_branch']}"
                + ("" if answer.get("baseline") else " (no baseline yet: this run is the initial scan)"))

    if not args.no_engine:
        try:
            binary, version = engine_fetch.ensure(ctx.server, ctx.auth_token, engine.cache_dir(), log)
        except engine_fetch.FetchError as e:
            log(str(e))
            return 6
        engine.use(binary)
        bundle.set_engine_source(f"appmonkey release {version}")
        log(f"engine {version}")

    repo = Path(args.repo).resolve()
    try:
        doc = (_review(ctx, repo, not args.no_engine, args.sarif, since) if ctx.event == "review"
               else _baseline(ctx, repo, not args.no_engine, since))
    except (gitdiff.GitError, engine.EngineError) as e:
        log(str(e))
        return 3
    if args.output:
        log(f"bundle written to {bundle.write(doc, Path(args.output))}")
    gate = failing(doc, args.fail_on) if ctx.event == "review" else []
    if args.dry_run:
        log(f"dry run: {len(bundle.encode(doc)):,} bytes (gzip) not uploaded")
        return _gate(gate, args.fail_on)
    try:
        answer = upload.upload(ctx.server, ctx.auth_token, doc)
    except upload.UploadError as e:
        log(str(e))
        return 4
    log(f"uploaded: {answer.get('url') or answer.get('run') or 'ok'}")
    return _gate(gate, args.fail_on)


def _default_base(repo: Path) -> str:
    """origin's default branch, else main / master (local or remote)."""
    head = gitdiff.git(repo, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD", check=False).strip()
    if head:
        return head
    for ref in ("origin/main", "origin/master", "main", "master"):
        if gitdiff.git(repo, "rev-parse", "--verify", "--quiet", ref + "^{commit}", check=False).strip():
            return ref
    raise gitdiff.GitError("no default branch found (origin/HEAD, main, master): pass --base REF")


def local_changes(repo: Path, base_ref: str) -> tuple[str, list[str]]:
    """(merge base, changed paths): committed, staged, unstaged and untracked changes since the merge base."""
    base = gitdiff.git(repo, "merge-base", base_ref, "HEAD").strip()
    tracked = gitdiff.git(repo, "diff", "--name-only", "--diff-filter=ACMR", base).split("\n")
    untracked = gitdiff.git(repo, "ls-files", "--others", "--exclude-standard").split("\n")
    return base, sorted({p for p in tracked + untracked if p.strip()})


def _local(args) -> int:
    repo = Path(args.repo).resolve()
    try:
        base_ref = args.base or _default_base(repo)
        base, paths = local_changes(repo, base_ref)
    except gitdiff.GitError as e:
        log(str(e))
        return 3
    log(f"{len(paths)} changed files since {base_ref} ({base[:7]})")
    if not paths:
        return 0
    extra = ("--sarif", str(Path(args.sarif).resolve())) if args.sarif else ()
    try:  # the engine comes from AppMonkey (APPMONKEY_SERVER + APPMONKEY_TOKEN) or APPMONKEY_ENGINE_BIN
        server = (os.environ.get("APPMONKEY_SERVER") or "https://api.appmonkey.ai").strip()
        engine.use(engine_fetch.ensure(server, (os.environ.get("APPMONKEY_TOKEN") or "").strip(),
                                       engine.cache_dir(), log)[0])
    except engine_fetch.FetchError as e:
        log(str(e))
        return 6
    try:
        doc = engine.run("suggest", repo, snapshot="local", changed=paths, extra=extra)
    except engine.EngineError as e:
        log(str(e))
        return 3
    sugg = ((doc.get("result") or {}).get("suggestions")) or []
    for s in sugg:
        loc = (s.get("locations") or [{}])[0]
        where = loc.get("path", "?") + (f":{loc['line']}" if loc.get("line") else "")
        print(f"{where}: [{s.get('severity')}] {s.get('title')}")
        if s.get("recommended_action"):
            print(f"    {s['recommended_action']}")
    log(f"{len(sugg)} suggestion{'s' if len(sugg) != 1 else ''}" + (f"; SARIF in {args.sarif}" if args.sarif else ""))
    return _gate(failing({"engine_results": {"suggest": doc}}, args.fail_on), args.fail_on)


def _gate(failed: list[dict], threshold: str) -> int:
    """Exit 1 (after the upload, so the review still appears) when suggestions reach --fail-on."""
    if not failed:
        return 0
    log(f"{len(failed)} suggestion{'s' if len(failed) != 1 else ''} at or above '{threshold}' (--fail-on):")
    for s in failed[:20]:
        loc = (s.get("locations") or [{}])[0]
        where = f"{loc.get('path', '?')}" + (f":{loc['line']}" if loc.get("line") else "")
        log(f"  [{s.get('severity')}] {s.get('title')} ({where})")
    return 1
