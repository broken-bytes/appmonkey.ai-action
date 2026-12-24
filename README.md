# AppMonkey for CI

[AppMonkey](https://appmonkey.ai) reviews the pull requests of iOS, Android and Kotlin Multiplatform apps. This
repository is the part that runs in **your** CI: a GitHub Action, a GitLab CI template, a Bitrise step and an Xcode
Cloud script. They analyse the change on your runners with the AppMonkey engine and send the results (not your code) to
AppMonkey, which comments on the pull / merge request.

- **No code leaves your CI**: the engine runs in the job; only the findings and the changed lines go to AppMonkey.
- **No secret on GitHub and GitLab**: the job proves which repository it runs for with the CI's OIDC token.
- **The engine** is a single compiled executable. The runner downloads it from AppMonkey with the job's token, checks
  its sha256 and caches it, so later runs start at once. It needs no Python packages; the runner itself only needs
  Python 3.12+ and git.

## Use it

**GitHub Actions**: [`github/examples/appmonkey.yml`](github/examples/appmonkey.yml)

```yaml
permissions:
  contents: read
  id-token: write
steps:
  - uses: actions/checkout@v4
    with: { fetch-depth: 0, ref: "${{ github.event.pull_request.head.sha || github.sha }}" }
  - uses: broken-bytes/appmonkey.ai-action/github@v1
```

**GitLab CI**: [`gitlab/examples/.gitlab-ci.yml`](gitlab/examples/.gitlab-ci.yml)

```yaml
include:
  - remote: https://raw.githubusercontent.com/broken-bytes/appmonkey.ai-action/v1/gitlab/appmonkey.yml
```

**The default branch comes first.** AppMonkey compares every pull request with one branch: the **default branch**
(GitHub input `default-branch`, GitLab / Bitrise / Xcode Cloud `APPMONKEY_DEFAULT_BRANCH`; empty = the repository's
default branch). Its pushes update the baseline, AppMonkey's knowledge of the app. Its first run is the **initial
scan**: push to it, or start the workflow on it by hand (`workflow_dispatch`; a manual GitLab pipeline). Until that
scan finished, every pull request review is **refused at once**: the runner asks the cloud (`/v1/runs/preflight`)
before analysing and fails with exit code 5 ("no baseline yet"), so the job takes seconds, not minutes. The first
scan also fixes the project's default branch: baselines from other branches are refused (422) until it is changed in
the project's settings, after which the new branch needs its own initial scan. With GitHub, keep
`on.push.branches` and `default-branch` the same:

```yaml
on:
  pull_request:
  push: { branches: [main] }
  workflow_dispatch:
# ...
  - uses: broken-bytes/appmonkey.ai-action/github@v1
    with: { default-branch: main }
```

Pull/merge requests are reviewed; pushes to the default branch update the baseline. Authentication is the CI's OIDC
token (GitHub `id-token: write`, GitLab `id_tokens`): nothing secret to store. Other CIs use an upload token (below). Changes from forks are skipped (their
jobs get no trusted token).

**Bitrise and Xcode Cloud** have no OIDC token for AppMonkey, so they use an **upload token**: on the AppMonkey
dashboard, open your organisation's settings, "CI tokens", create a token for the repository and copy it (it is shown
once). Store it as the secret `APPMONKEY_TOKEN`. It stands for that one repository only; revoke it there when it may
have leaked. The wrappers support GitHub-hosted repositories, review pull requests, update the baseline from builds of
the default branch and skip pull requests from forks.

*Bitrise* ([`bitrise/step.yml`](bitrise/step.yml)): add `APPMONKEY_TOKEN` under Secrets (keep "Expose for pull
requests" off for forks), prefer a full (not shallow) clone in the Git Clone step (the runner fetches what it
misses otherwise), and add the step after Git Clone. As a Script step:

```yaml
- script@1:
    title: AppMonkey
    inputs:
      - content: |
          set -euo pipefail
          git clone --quiet --depth 1 --branch v1 https://github.com/broken-bytes/appmonkey.ai-action.git /tmp/appmonkey-runner
          bash /tmp/appmonkey-runner/bitrise/step.sh
```

or, after that clone, as a step with inputs (`server`, `mode`, `default_branch`, `fail_on`, `analyzers`, `dry_run`):
`- path::/tmp/appmonkey-runner/bitrise: { inputs: [ { fail_on: high } ] }`. The step maps `GIT_REPOSITORY_URL`,
`BITRISE_PULL_REQUEST`, `BITRISE_GIT_COMMIT`, `BITRISE_GIT_BRANCH` and `BITRISEIO_GIT_BRANCH_DEST` (the target
branch's commit is looked up in the clone, fetched when missing); a pull request whose
`BITRISEIO_PULL_REQUEST_REPOSITORY_URL` is another repository is a fork. Python 3.12+ comes from the stack, else
Homebrew.

*Xcode Cloud* ([`xcode-cloud/ci_post_clone.sh`](xcode-cloud/ci_post_clone.sh)): copy the file to
`ci_scripts/ci_post_clone.sh` in your repository (`chmod +x`), and add `APPMONKEY_TOKEN` to the workflow's
environment as a secret. It downloads the runner (`APPMONKEY_RUNNER_REF`, default `v1`), maps `CI_PULL_REQUEST_NUMBER`,
`CI_PULL_REQUEST_SOURCE_COMMIT` / `_TARGET_COMMIT`, the source and target branches, `CI_BRANCH` and `CI_COMMIT`, takes
the repository from the clone's `origin` (or `APPMONKEY_REPOSITORY` and `APPMONKEY_FORGE_URL`), and treats a different
`CI_PULL_REQUEST_SOURCE_REPO` as a fork. Python 3.12 is installed with Homebrew when the image's `python3` is older. An
AppMonkey problem never fails your build unless `APPMONKEY_REQUIRED=1` (or `APPMONKEY_FAIL_ON` finds a suggestion).
Xcode Cloud runs the script once per action; the cloud accepts the same head only once.

Set `APPMONKEY_DEFAULT_BRANCH` (Bitrise input `default_branch`) when the clone doesn't know origin's default branch;
without it, only pull requests are reviewed.

**Block merges on findings:** `fail-on` (GitHub input) / `APPMONKEY_FAIL_ON` (GitLab variable) fails the job when a
suggestion on the changed files has that severity or higher (`none`, `info`, `low`, `medium`, `high`, `critical`;
default `none`). The results are uploaded first, so the review still appears. Make the job a required check to block
the merge.

**SARIF:** `sarif-file: appmonkey.sarif` (GitHub) / `APPMONKEY_SARIF` writes the review's suggestions as SARIF 2.1.0,
e.g. for GitHub code scanning (needs `security-events: write`; on private repositories GitHub Advanced Security):

```yaml
  - uses: broken-bytes/appmonkey.ai-action/github@v1
    with: { fail-on: high, sarif-file: appmonkey.sarif }
  - uses: github/codeql-action/upload-sarif@v3
    if: always()
    with: { sarif_file: appmonkey.sarif }
```

**Dependency audit (OSV-Scanner):** the runner downloads a pinned [OSV-Scanner](https://github.com/google/osv-scanner)
release (2.7.1, Linux and macOS, x64 and arm64) from its GitHub release, checks its sha256 against the checksums pinned
in [`scripts/ci-lib.sh`](scripts/ci-lib.sh), caches it in the cache directory (`tools/`) and registers it in
`$APPMONKEY_HOME/tools/manifest.json` (default `~/.appmonkey`), where the engine finds it. The engine then reports known
vulnerabilities in your lockfiles (`Package.resolved`, Gradle lockfiles, ...) as "dependency-audit" suggestions on the
lockfile. A failed download or checksum check never fails the job: it logs a warning and the audit is skipped.
`APPMONKEY_OSV=0` (job variable / environment) turns the download off.

**Tests and coverage:** put the AppMonkey step after your tests, in the same job. It reads the reports they wrote
(nothing is run): Kover / JaCoCo / Cobertura XML, LCOV and Xcode result bundles for coverage, JUnit XML (Gradle,
Surefire, fastlane scan) and result bundles (Xcode 16+) for test results. Only the changed files' coverage and the
test totals, failures and flaky tests (failed, then passed on a retry) are sent. Reviews then name the changed
lines no test runs, the merge risk counts them, and failing or flaky tests show up in the summary. Reports from before
the checkout are ignored. Other locations: `coverage`, `test-results` and `xcresult` (GitHub inputs) /
`APPMONKEY_COVERAGE`, `APPMONKEY_TEST_RESULTS` (globs, or `off`) and `APPMONKEY_XCRESULT`. Xcode Cloud: run the script
from `ci_post_xcodebuild.sh` to include its test results.

```yaml
  - run: ./gradlew koverXmlReport testDebugUnitTest
  - uses: broken-bytes/appmonkey.ai-action/github@v1
```

**Linters:** before the analysis the runner runs the linters the repository is set up for, unless the job already
wrote their reports: SwiftLint (a `.swiftlint.yml` and `swiftlint` installed; reviews lint only the changed Swift
files), detekt (its Gradle plugin) and Android Lint (Android Gradle modules), in one `./gradlew --continue` run.
Reviews run detekt and lint only in the Gradle modules that contain a changed file (all modules when the change
touches the build logic: settings, root build files, the version catalog, `buildSrc` or an included build); the
first analysis lints every module. Their findings join the review. Lint findings never fail the job; a missing JDK or Android SDK only logs a
warning, so for Android put the step after your build setup (`actions/setup-java`). `lint: off` (GitHub input) /
`APPMONKEY_LINT=off` turns it off, `lint: swiftlint` picks tools, `lint-timeout` / `APPMONKEY_LINT_TIMEOUT` limits
the Gradle run (default 900 s).

**Before you push:** `scripts/appmonkey-ci.sh local [--base REF] [--fail-on high]` runs the engine on your branch's
changes (committed, staged, unstaged and new files) against the default branch and prints the suggestions. Nothing is
uploaded. It gets the engine with an upload token (`APPMONKEY_TOKEN`), or uses `APPMONKEY_ENGINE_BIN`. Use it as a git
`pre-push` hook with `--fail-on`.

## Layout

| Path | What |
| :--- | :--- |
| `runner/appmonkey_runner/` | **Shared** runner (Python 3.12+, standard library only): context, git diff, engine download and run, bundle, upload |
| `scripts/appmonkey-ci.sh` | **Shared** entry point every wrapper calls |
| `github/` | GitHub wrapper: `action.yml` (composite action) and `run.sh` (maps GitHub's context, fetches the OIDC token) |
| `gitlab/` | GitLab wrapper: `appmonkey.yml` (include template) and `run.sh` (maps GitLab's variables) |
| `bitrise/` | Bitrise wrapper: `step.yml` and `step.sh` (maps Bitrise's variables; upload token) |
| `xcode-cloud/` | Xcode Cloud wrapper: `ci_post_clone.sh` (maps Xcode Cloud's `CI_*` variables; upload token) |
| `scripts/ci-lib.sh` | Helpers for the wrappers: remote URLs, the target branch's commit, Python 3.12+; the pinned OSV-Scanner download |
| `docs/run-bundle-v1.md` | What the runner sends to AppMonkey |

The wrappers only translate their platform's variables into `APPMONKEY_*` variables
([`context.py`](runner/appmonkey_runner/context.py) lists them); everything else is shared.
`APPMONKEY_COMMAND=context` makes a wrapper print what it mapped (without the token).

**Exit codes:** 0 ok (or skipped, e.g. a fork) · 1 findings at or above `fail-on` (the results were still sent) ·
2 configuration · 3 analysis or git failed · 4 upload failed · 5 refused by AppMonkey before the analysis (e.g. no
baseline of the default branch yet) · 6 the engine could not be downloaded.

## Develop

```sh
python3 -m pytest tests     # wrappers + runner end to end on a temporary repository, against local fake servers

# Try it on a checkout without uploading; the engine comes from AppMonkey (upload token) or APPMONKEY_ENGINE_BIN:
APPMONKEY_PROVIDER=github APPMONKEY_REPOSITORY=acme/app APPMONKEY_EVENT=review APPMONKEY_PR_NUMBER=1 \
APPMONKEY_BASE_SHA=$(git rev-parse origin/main) APPMONKEY_HEAD_SHA=$(git rev-parse HEAD) \
APPMONKEY_SERVER=https://api.appmonkey.ai APPMONKEY_TOKEN=am_... \
  scripts/appmonkey-ci.sh review --dry-run --output bundle.json
```

## License

MIT, see [LICENSE](LICENSE). The AppMonkey engine the runner downloads is not part of this repository and comes with
its own terms.
