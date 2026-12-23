# Run bundle v1

What the runner sends to the AppMonkey cloud: `POST <server>/v1/runs`, gzip-compressed JSON,
`Authorization: Bearer <OIDC token of the CI job>`, header `X-AppMonkey-Schema: appmonkey.run-bundle/1`.

The cloud verifies the token (issuer GitHub `https://token.actions.githubusercontent.com` or the GitLab instance,
audience `appmonkey`) and takes the repository from the token's claims (`repository` / `project_path`), never from
the bundle. CIs without OIDC (Bitrise, Xcode Cloud) send `Authorization: Bearer am_<upload token>` instead
(`APPMONKEY_TOKEN`): a per-repository token from the dashboard, which stands for that one repository. It then runs the AI steps (explanations, code review, fixes, group comparison), charges credits and
publishes the PR comments.

**Engine.** The runner gets the engine with the same token: `GET <server>/v1/engine` answers
`{"version", "platforms": {"linux-x64": {"sha256", "size"}, "darwin-arm64": {...}}}`, and
`GET <server>/v1/engine/<version>/<platform>` the archive (`.tar.gz` with `appmonkey-engine` and `licenses/`). The runner
checks the archive's sha256 against the manifest before unpacking, and caches it per version. Only repositories
AppMonkey serves get it (403 otherwise, e.g. a GitHub repository without the AppMonkey App).

**Preflight.** Before analysing, the runner sends `POST <server>/v1/runs/preflight` with the same token and a small
JSON body, `{"kind": "review" | "baseline", "context": {…as below…}}`. The cloud answers 200
`{"ok": true, "project", "default_branch", "baseline"}`, or refuses at once: 409 for a review when the default branch
has no baseline yet (its initial scan has not run), 422 for a baseline from a branch other than the project's default
branch, 401 / 403 as for uploads. The runner then exits 5 without analysing. When the cloud can't be asked (network,
an older cloud: 404), the runner goes ahead and the upload decides; uploads are checked the same way.

```jsonc
{
  "schema": "appmonkey.run-bundle/1",
  "kind": "review",                       // or "baseline"
  "created_at": "2026-11-28T17:00:00+00:00",
  "runner": {"version": "0.1.0"},
  "engine": {"version": "appmonkey-engine 0.1.0 build v1.2.0 (…)", "source": "appmonkey release v1.2.0"},
  "context": {
    "provider": "github", "forge_url": "https://github.com", "repository": "owner/app",
    "event": "review", "head_sha": "…", "head_ref": "feature", "base_sha": "…", "base_ref": "main",
    "pr_number": 12, "pr_title": "…", "pr_author": "…", "default_branch": "main", "fork": false,
    "server": "https://api.appmonkey.ai"
  },
  "change": {                             // review only
    "base": "<merge base>", "head": "<head sha>",
    "files": [
      {
        "path": "App/Login.swift", "added": 12, "removed": 3,
        "size": 5120, "base_size": 4870,      // bytes at head / at the merge base (left out for added files);
                                              // a Git LFS file counts with its real size
        "changed_lines": [10, 11, 12],        // added or modified lines (file after the change)
        "commentable": [7, 8, 9, 10, 11, 12, 13, 14, 15], // lines a PR comment may point at
        "source": true,                       // Swift, Objective-C, Kotlin or Java: the rest is set too
        "diff": "   10 + guard let …",         // hunks widened to the enclosing declaration, numbered (≤ 20,000 chars)
        "content": "…",                       // the file at head (≤ 256 KB, null for binary or larger files)
        "history": {"commits": 14, "fix_commits": 3, "last_change": "…", "authors": ["…"], "recent_subjects": ["…"]}
      },
      {
        "path": "app/src/main/AndroidManifest.xml", "added": 1, "removed": 0, "changed_lines": [5], "commentable": […],
        "content": "…",                       // build files (see below): the file at head
        "base_content": "…"                   // ... and at the merge base, or "new_file": true when it is new
      }
    ],
    "deleted": ["Old.swift"]
  },
  "engine_results": {                     // the engine's JSON documents
    "analyze": {"result": {"findings": […]}, …},
    "suggest": {"result": {"suggestions": […]}, …}
    // baseline: discover, analyze, profile, parity, suggest, history
  },
  "review_instructions": "…",             // review only, optional: see below
  "quality": {"coverage": {…}, "tests": {…}},   // optional: the CI's own test and coverage reports, see below
  "warnings": []
}
```

Build files (`AndroidManifest.xml`, `build.gradle(.kts)`, `*.versions.toml`, `Info.plist` / `*-Info.plist`,
`*.entitlements`, `*.xcprivacy`, `project.pbxproj`, `Package.swift`, `Package.resolved`, `Podfile.lock`; not under
`Pods/`, `build/`, ...) carry `content` and `base_content` (the file at the merge base; for a renamed file at its old
path) or `"new_file": true`. The cloud parses both with the engine's extractors for the PR's release impact
(permissions, entitlements, SDK / deployment targets, dependencies). Without `base_content` (older runners, binary or
large files) the file is not compared.

Limits: 25 MB uncompressed; above that, file contents are dropped (largest first, `"content_dropped": true`, with `base_content`).

The code graph's raw `nodes` and `relationships` (`engine_results.analyze.result.adapters[].nodes` / `.relationships`)
are always sent empty, with a warning naming how many entries were left out. For a large app they are nearly the
whole bundle (about 100 MB of 116 MB for a 4,600-file iOS app), and the cloud reads none of them: it uses the counts
in `analyze.result.graph` and the engine's `graph_insights`. The engine keeps the full graph in its state directory in
the CI cache.

`review_instructions` (optional, review only): the text of the repository's `.appmonkey/review.md` at
`context.base_sha`, the PR's target branch (`git cat-file blob $BASE_SHA:.appmonkey/review.md`), never at the head,
so a pull request can't change the rules it is reviewed by. At most 8,192 bytes of UTF-8: the runner cuts longer
files (at a line end, with a warning) and the cloud cuts the field the same way. Left out when the file doesn't
exist. Any other type than a string is refused (400). The cloud adds the parts that apply to each changed file to
that file's AI review prompt (format: the cloud's `Server/README.md`).

`quality` (optional): what the CI's own test step reported (`runner/appmonkey_runner/reports.py`). Nothing is run for
it; reports older than the checkout are ignored. Left out when no report was found.

```jsonc
"quality": {
  "coverage": {                              // review only: Kover / JaCoCo / Cobertura XML, LCOV, .xcresult
    "tools": ["kover"], "reports": ["app/build/reports/kover/report.xml"],
    "files": {                               // changed source files found in a report
      "app/src/main/java/com/acme/Login.kt": {
        "executable": 40, "covered": 31,     // the whole file
        "changed_executable": 12, "changed_covered": 7,
        "uncovered": [14, 15, 22, 23, 30]    // changed executable lines no test ran (at most 200)
      }
    },
    "not_in_report": ["app/src/main/java/com/acme/New.kt"]   // changed source files no report names
  },
  "tests": {                                 // JUnit XML, .xcresult (Xcode 16+)
    "tools": ["junit"], "reports": ["…"], "total": 512, "passed": 506, "failed": 2, "skipped": 4,
    "failures": [{"classname": "com.acme.LoginTest", "name": "rejectsEmpty", "message": "…", "file": "LoginTest.kt",
                  "line": 42}],              // at most 30; message at most 500 characters
    "flaky": [{"classname": "…", "name": "…", "message": "…"}]   // failed, then passed on a retry in this run
  },
  "warnings": ["coverage report report.xml: …"]
}
```
