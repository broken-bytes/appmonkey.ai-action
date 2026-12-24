"""The linters a repository is set up for, run before the engine so their findings reach the review: SwiftLint
(a ``.swiftlint.yml`` and the ``swiftlint`` binary), detekt (its Gradle plugin) and Android Lint (Android Gradle
modules). A tool runs only when the repository uses it and no report of it from this job exists yet (the team's
own step already ran it). Reports go where the engine reads them: ``.appmonkey/reports/swiftlint.sarif``,
``<module>/build/reports/detekt/*.sarif`` and ``<module>/build/reports/lint-results*.xml`` (Android Lint's XML is
on by default; detekt's SARIF too). detekt reports of modules nested deeper than the engine looks are copied to
``.appmonkey/reports/``. A failing tool only logs a warning: findings make linters exit non-zero, and a missing
SDK or JDK must not stop the review.

APPMONKEY_LINT       auto (default): every tool the repository is set up for; off; or a comma-separated subset of
                     swiftlint, detekt, android-lint
APPMONKEY_LINT_TIMEOUT  seconds for the Gradle run (default 900); SwiftLint gets at most 300
APPMONKEY_SWIFTLINT  the swiftlint binary (default: on PATH)

Reviews lint only the changed Swift files with SwiftLint, and run the Gradle tasks only in the Gradle projects that
contain a changed file (an init script adds one task, ``appmonkeyLint``, that depends on them): a review uses
findings in changed files only, and linting every module of a large app took 14 of a 17-minute run (Element X
Android, 270 modules) and once starved the runner. A change to the build logic (settings, a root build file, the
version catalog, buildSrc or an included build) lints every module, as does the first analysis.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable

from . import reports

TOOLS = ("swiftlint", "detekt", "android-lint")
SWIFTLINT_CONFIGS = (".swiftlint.yml", ".swiftlint.yaml")
SWIFTLINT_TIMEOUT = 300
SWIFTLINT_MAX_PATHS = 2000
SWIFTLINT_REPORT = ".appmonkey/reports/swiftlint.sarif"
DETEKT_REPORTS = ("**/build/reports/detekt/*.sarif",)
ANDROID_LINT_REPORTS = ("**/build/reports/lint-results*.xml", "**/build/reports/lint-results*.sarif")
GRADLE_FILES = ("settings.gradle", "settings.gradle.kts", "build.gradle", "build.gradle.kts",
                "gradle/libs.versions.toml")
DETEKT_PLUGIN = re.compile(r"io\.gitlab\.arturbosch\.detekt|\bdev\.detekt\b|\bdetekt\s*\{|plugins\.detekt\b")
ANDROID_PLUGIN = re.compile(r"com\.android\.(application|library|dynamic-feature|test)\b|"
                            r"plugins\.android\.(application|library)\b|\bandroid(Application|Library)\b")


BUILD_LOGIC_DIRS = ("buildSrc", "build-logic", "gradle")
# Groovy, so it works with Groovy and Kotlin builds alike. evaluationDependsOn: with configure-on-demand the changed
# projects are otherwise not configured, and their tasks not found. Tested with configure-on-demand and the
# configuration cache (Gradle 9).
GRADLE_INIT = """// AppMonkey: run the lint tasks of the projects a pull request changed. A project that doesn't exist or has
// no such task is skipped (naming ":x:lint" on the command line would fail the whole build instead).
def wanted = (System.getenv("APPMONKEY_LINT_PROJECTS") ?: "").tokenize(",")
def names = (System.getenv("APPMONKEY_LINT_TASKS") ?: "").tokenize(",")
gradle.rootProject { root ->
    root.afterEvaluate {
        def found = []
        wanted.each { path ->
            def p = root.findProject(path)
            if (p == null) return
            root.evaluationDependsOn(path)
            names.each { n -> def t = p.tasks.findByName(n); if (t != null) found << t }
        }
        root.tasks.register("appmonkeyLint") { it.dependsOn(found) }
    }
}
"""


def gradle_projects(repo: Path, changed: list[str]) -> list[str] | None:
    """The Gradle projects (":features:login:impl") that contain a changed file: the nearest folder with a build file,
    named by its path (Gradle's default; settings that point projects elsewhere just find no project there). None
    when a change touches the build logic, so every module is linted."""
    out: set[str] = set()
    for rel in changed:
        parts = Path(rel).parts
        if not parts:
            continue
        if parts[0] in BUILD_LOGIC_DIRS or rel in GRADLE_FILES or rel == "gradle.properties":
            return None
        for depth in range(len(parts) - 1, 0, -1):  # a file in the root folder belongs to no module
            folder = repo.joinpath(*parts[:depth])
            if any((folder / s).is_file() for s in ("settings.gradle", "settings.gradle.kts")):
                return None  # an included build (build logic)
            if any((folder / b).is_file() for b in ("build.gradle", "build.gradle.kts")):
                out.add(":" + ":".join(parts[:depth]))
                break
    return sorted(out)


def selected(env: dict | None = None) -> set[str]:
    raw = (env if env is not None else os.environ).get("APPMONKEY_LINT", "auto").strip().lower()
    if raw in ("", "auto", "on", "true", "1"):
        return set(TOOLS)
    if raw in ("off", "false", "0", "none"):
        return set()
    return {t.strip() for t in raw.split(",") if t.strip() in TOOLS}


def _gradle_texts(repo: Path) -> str:
    """The root Gradle files and every module's build file (build-logic included)."""
    texts = []
    for name in GRADLE_FILES:
        p = repo / name
        if p.is_file():
            texts.append(p.read_text(errors="replace"))
    for p in reports.find(repo, ("*/build.gradle", "*/build.gradle.kts"), 0.0):  # fnmatch: "*" spans folders
        texts.append(p.read_text(errors="replace"))
    return "\n".join(texts)


def plan(repo: Path, tools: set[str], since: float, swift_paths: list[str] | None) -> dict:
    """What to run: {"swiftlint": [paths] or None (all), "gradle": [tasks]} plus "skipped": {tool: reason}."""
    out: dict = {"gradle": [], "skipped": {}}
    if "swiftlint" in tools:
        if not any((repo / c).is_file() for c in SWIFTLINT_CONFIGS):
            pass  # not set up: not worth a log line
        elif not (os.environ.get("APPMONKEY_SWIFTLINT") or shutil.which("swiftlint")):
            out["skipped"]["swiftlint"] = "swiftlint is not installed on this runner"
        elif (repo / SWIFTLINT_REPORT).is_file() and (repo / SWIFTLINT_REPORT).stat().st_mtime >= since:
            out["skipped"]["swiftlint"] = "its report from this job exists"
        elif swift_paths is not None and not swift_paths:
            pass  # no Swift file changed
        else:
            out["swiftlint"] = swift_paths
    gradle_tools = tools & {"detekt", "android-lint"}
    if gradle_tools and (repo / "gradlew").is_file():
        text = _gradle_texts(repo)
        if "detekt" in gradle_tools and DETEKT_PLUGIN.search(text):
            if reports.find(repo, DETEKT_REPORTS, since):
                out["skipped"]["detekt"] = "its reports from this job exist"
            else:
                out["gradle"].append("detekt")
        if "android-lint" in gradle_tools and ANDROID_PLUGIN.search(text):
            if reports.find(repo, ANDROID_LINT_REPORTS, since):
                out["skipped"]["android-lint"] = "its reports from this job exist"
            else:
                out["gradle"].append("lint")  # AGP 7+: the default variant of every Android module
    return out


def _run(cmd: list[str], cwd: Path, timeout: int, env: dict | None = None) -> tuple[int | None, str, str]:
    """(exit code or None on timeout, stdout, stderr); on timeout the whole process group is stopped. ``env``: added
    to the environment."""
    proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            errors="replace", start_new_session=True, env={**os.environ, **env} if env else None)
    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, out, err
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(10)
        except (OSError, subprocess.TimeoutExpired):
            os.killpg(proc.pid, signal.SIGKILL)
        out, err = proc.communicate()
        return None, out, err


def _tail(text: str, n: int = 5) -> str:
    lines = [ln for ln in text.strip().splitlines() if ln.strip()]
    return " | ".join(lines[-n:])[-600:]


def run_swiftlint(repo: Path, paths: list[str] | None, log: Callable[[str], None]) -> bool:
    binary = os.environ.get("APPMONKEY_SWIFTLINT") or shutil.which("swiftlint") or "swiftlint"
    cmd = [binary, "lint", "--reporter", "sarif", "--quiet"]
    if paths is not None and len(paths) <= SWIFTLINT_MAX_PATHS:
        cmd += ["--force-exclude", *paths]  # the config's excluded paths still apply
    started = time.monotonic()
    try:
        code, out, err = _run(cmd, repo, SWIFTLINT_TIMEOUT)
    except OSError as e:
        log(f"warning: swiftlint could not run: {e}")
        return False
    if code is None:
        log(f"warning: swiftlint stopped after {SWIFTLINT_TIMEOUT} s")
        return False
    if not out.lstrip().startswith("{"):  # exit 2 with a report means violations; without one it failed
        log(f"warning: swiftlint wrote no SARIF report (exit {code}): {_tail(err or out)}")
        return False
    target = repo / SWIFTLINT_REPORT
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(out)
    log(f"swiftlint: {len(paths) if paths is not None else 'all'} file(s) in {time.monotonic() - started:.0f} s "
        f"-> {SWIFTLINT_REPORT}")
    return True


def gradle_timeout() -> int:
    try:
        return max(60, int(os.environ.get("APPMONKEY_LINT_TIMEOUT", "900")))
    except ValueError:
        return 900


def run_gradle(repo: Path, tasks: list[str], since: float, log: Callable[[str], None],
               projects: list[str] | None = None) -> list[str]:
    """Runs the tasks in one Gradle invocation (--continue: a module's lint errors don't stop the others); returns
    the new reports' paths. ``projects``: only in these Gradle projects (GRADLE_INIT), else in every module."""
    timeout = gradle_timeout()
    started = time.monotonic()
    where = (f" in {len(projects)} changed module(s): {', '.join(projects[:6])}{' ...' if len(projects) > 6 else ''}"
             if projects is not None else "")
    log(f"gradle {' '.join(tasks)}{where} (up to {timeout} s; APPMONKEY_LINT=off skips it)")
    init = None
    if projects is not None:
        with tempfile.NamedTemporaryFile("w", suffix=".gradle", prefix="appmonkey-lint-", delete=False) as f:
            f.write(GRADLE_INIT)
            init = f.name
    try:
        return _gradle(repo, tasks, since, log, started, timeout, projects, init)
    finally:
        if init:
            os.unlink(init)


def _gradle(repo: Path, tasks: list[str], since: float, log: Callable[[str], None], started: float, timeout: int,
            projects: list[str] | None, init: str | None) -> list[str]:
    while True:
        if init:
            cmd = ["sh", "./gradlew", "--continue", "--console=plain", "-I", init, "appmonkeyLint"]
            env = {"APPMONKEY_LINT_PROJECTS": ",".join(projects or []), "APPMONKEY_LINT_TASKS": ",".join(tasks)}
        else:
            cmd, env = ["sh", "./gradlew", "--continue", "--console=plain", *tasks], None
        try:
            code, out, err = _run(cmd, repo, max(60, int(timeout - (time.monotonic() - started))), env)
        except OSError as e:
            log(f"warning: gradle could not run: {e}")
            return []
        if init and code and "appmonkeyLint" in (err or "") and re.search(r"not found|init script", err or "", re.I):
            log(f"gradle: the changed-module selection did not load ({_tail(err, 2)}); linting every module")
            init = None
            continue
        # A plugin in the version catalog or build-logic that no module applies: its task doesn't exist, and
        # Gradle then runs nothing. Run the other tasks.
        missing = [t for t in tasks if re.search(rf"Task '{t}' not found|task '{t}' not found|'{t}' is ambiguous",
                                                 err or "")]
        if code and missing and len(missing) < len(tasks):
            log(f"gradle: no {', '.join(missing)} task in this build; running {', '.join(set(tasks) - set(missing))}")
            tasks = [t for t in tasks if t not in missing]
            continue
        break
    found = [p.relative_to(repo).as_posix() for p in reports.find(repo, DETEKT_REPORTS + ANDROID_LINT_REPORTS, since)]
    took = f"{time.monotonic() - started:.0f} s"
    if code is None:
        log(f"warning: gradle stopped after {took} (APPMONKEY_LINT_TIMEOUT); {len(found)} report(s) written")
    elif code != 0:
        log(f"gradle exited with {code} after {took} (lint findings or a build problem): {_tail(err or out)}")
    log(f"lint reports: {', '.join(found) or 'none'}")
    # The engine reads detekt reports up to two module levels deep; deeper ones are copied next to the others.
    for rel in found:
        parts = rel.split("/")
        if rel.endswith(".sarif") and "detekt" in parts and parts.index("build") > 2:
            target = repo / ".appmonkey" / "reports" / ("detekt-" + "-".join(parts[:parts.index("build")]) + ".sarif")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(repo / rel, target)
    return found


def run(repo: Path, since: float, swift_paths: list[str] | None, log: Callable[[str], None],
        env: dict | None = None, changed: list[str] | None = None) -> dict:
    """Runs what plan() picks; returns {"ran": [...], "skipped": {tool: reason}} for the log. ``changed``: a review's
    changed paths (Gradle then lints only their modules); None lints every module."""
    tools = selected(env)
    if not tools:
        return {"ran": [], "skipped": {}}
    p = plan(repo, tools, since, swift_paths)
    for tool, why in p["skipped"].items():
        log(f"{tool}: skipped ({why})")
    ran = []
    if "swiftlint" in p and run_swiftlint(repo, p["swiftlint"], log):
        ran.append("swiftlint")
    if p["gradle"]:
        projects = gradle_projects(repo, changed) if changed is not None else None
        if projects == []:
            log("gradle lint: skipped (no changed file is in a Gradle module)")
        else:
            run_gradle(repo, p["gradle"], since, log, projects)
            ran += ["detekt" if t == "detekt" else "android-lint" for t in p["gradle"]]
    return {"ran": ran, "skipped": p["skipped"]}
