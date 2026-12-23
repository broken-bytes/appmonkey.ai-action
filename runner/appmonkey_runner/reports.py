"""Test results and code coverage the CI already produced, for the review (the bundle's "quality" section).

Nothing is run here: AppMonkey reads the reports the team's own test step wrote, so put the AppMonkey step after the
tests, in the same job (or download the reports there first). Supported:

  coverage  Kover and JaCoCo XML (Gradle), Cobertura XML, LCOV, and Xcode result bundles (.xcresult, read with
            `xcrun xccov` on macOS runners)
  tests     JUnit XML (Gradle, Maven Surefire, fastlane scan, most test runners) and Xcode result bundles (Xcode 16+,
            `xcrun xcresulttool get test-results tests`)

Only what concerns the change goes into the bundle: for each changed source file found in a coverage report, its
changed lines that tests executed and those they didn't, and the whole file's rate; for the tests, the totals, the
failed tests (name, message, file:line when the report has them) and the flaky ones (failed, then passed on a retry
in the same run). Reports older than the checkout are left out (a self-hosted runner's workspace may keep old ones).

APPMONKEY_COVERAGE / APPMONKEY_TEST_RESULTS: glob patterns relative to the checkout (comma- or newline-separated)
instead of the usual locations, "off" for none. APPMONKEY_XCRESULT: an .xcresult bundle anywhere (e.g. the
-resultBundlePath given to xcodebuild); without it, .xcresult bundles in the checkout and the newest in Xcode's
DerivedData are read.
"""

from __future__ import annotations

import fnmatch
import json
import os
import plistlib
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

# fnmatch's "*" crosses folders, so "a/*.xml" also matches a/b/c.xml; "**/" at the start also matches at the top.
COVERAGE_GLOBS = ("**/build/reports/kover/*.xml", "**/build/reports/jacoco/*.xml", "**/cobertura*.xml",
                  "**/coverage.xml", "**/lcov.info", "**/*.lcov")
TEST_GLOBS = ("**/build/test-results/*.xml", "**/build/outputs/androidTest-results/*.xml", "**/TEST-*.xml",
              "**/surefire-reports/*.xml", "**/report.junit", "**/*.junit.xml", "**/junit*.xml")
SKIP_DIRS = {".git", "node_modules", "Pods", "Carthage", ".gradle", ".idea", "SourcePackages", ".appmonkey-cache"}
SOURCE_SUFFIXES = (".swift", ".m", ".mm", ".h", ".kt", ".kts", ".java")
MAX_REPORTS = 200
MAX_REPORT_BYTES = 200_000_000
MAX_DEPTH = 14
MAX_FAILURES = 30
MAX_FLAKY = 30
MAX_UNCOVERED = 200
MESSAGE_MAX = 500
TIMEOUT = 300


def _patterns(env: str, default: tuple[str, ...]) -> tuple[str, ...] | None:
    value = (os.environ.get(env) or "").strip()
    if value.lower() == "off":
        return None
    return tuple(p.strip() for p in re.split(r"[,\n]", value) if p.strip()) or default


def checkout_time(repo: Path) -> float:
    """When the checkout was made (git writes these files on checkout / fetch); reports older than that are stale."""
    times = [p.stat().st_mtime for p in (repo / ".git" / "HEAD", repo / ".git" / "FETCH_HEAD", repo / ".git" / "index")
             if p.is_file()]
    return max(times) - 120 if times else 0.0


def find(repo: Path, patterns: tuple[str, ...], since: float, dirs: bool = False) -> list[Path]:
    """Files (or with ``dirs``, folders such as .xcresult bundles) in the checkout matching ``patterns`` ("**/" at the
    start: at any depth), modified after ``since``, newest first."""
    out: list[Path] = []
    root = str(repo)
    for current, subdirs, files in os.walk(root):
        rel = os.path.relpath(current, root)
        depth = 0 if rel == "." else rel.count(os.sep) + 1
        names = subdirs if dirs else files
        for name in names:
            path = name if rel == "." else f"{rel}/{name}".replace(os.sep, "/")
            if any(fnmatch.fnmatch(path, p) or (p.startswith("**/") and fnmatch.fnmatch(path, p[3:]))
                   for p in patterns):
                full = Path(current) / name
                try:
                    if full.stat().st_mtime >= since and (dirs or full.stat().st_size <= MAX_REPORT_BYTES):
                        out.append(full)
                except OSError:
                    pass
        subdirs[:] = [d for d in subdirs if d not in SKIP_DIRS and not d.endswith(".xcresult")
                      and depth < MAX_DEPTH]
        if len(out) >= MAX_REPORTS:
            break
    return sorted(out, key=lambda p: -p.stat().st_mtime)


# ───────────── coverage ─────────────


class Coverage:
    """Line hits per source file, as the reports name the files (absolute, relative or package paths)."""

    def __init__(self):
        self.files: dict[str, dict[int, int]] = {}
        self.tools: list[str] = []
        self.reports: list[str] = []

    def add(self, name: str, line: int, hits: int) -> None:
        lines = self.files.setdefault(name.replace("\\", "/"), {})
        lines[line] = max(lines.get(line, 0), hits)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_coverage_xml(path: Path, cov: Coverage) -> str | None:
    """JaCoCo / Kover (<report><package name="a/b"><sourcefile name="X.kt"><line nr ci>) or Cobertura (<coverage>
    <class filename><line number hits>). Returns the tool name, None for another kind of XML."""
    kind, package, sourcefile, sources = None, "", None, []
    for event, el in ET.iterparse(path, events=("start", "end")):
        tag = _local(el.tag)
        if event == "start":
            if kind is None:
                kind = {"report": "jacoco", "coverage": "cobertura"}.get(tag)
                if kind is None:
                    return None
            if kind == "jacoco":
                if tag == "package":
                    package = el.get("name") or ""
                elif tag == "sourcefile":
                    sourcefile = f"{package}/{el.get('name')}" if package else el.get("name")
            elif tag == "class" and kind == "cobertura":
                sourcefile = el.get("filename")
            continue
        if kind == "jacoco" and tag == "line" and sourcefile:
            cov.add(sourcefile, int(el.get("nr") or 0), int(el.get("ci") or 0))
        elif kind == "cobertura" and tag == "line" and sourcefile and el.get("number"):
            cov.add(sourcefile, int(el.get("number")), int(float(el.get("hits") or 0)))
        elif kind == "cobertura" and tag == "source" and el.text:
            sources.append(el.text.strip())
        elif tag in ("sourcefile", "class"):
            sourcefile = None
        if tag in ("line", "sourcefile", "class", "package"):
            el.clear()
    if kind == "jacoco":
        return "kover" if "kover" in str(path).lower() else "jacoco"
    if kind == "cobertura" and sources:  # filenames are relative to one of the <source> roots
        for name in list(cov.files):
            if not name.startswith("/"):
                for root in sources:
                    cov.files.setdefault(f"{root.rstrip('/')}/{name}", cov.files[name])
    return kind


def parse_lcov(path: Path, cov: Coverage) -> str:
    current = None
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if line.startswith("SF:"):
                current = line[3:].strip()
            elif line.startswith("DA:") and current:
                parts = line[3:].strip().split(",")
                if len(parts) >= 2 and parts[0].isdigit():
                    try:
                        hits = int(float(parts[1]))
                    except ValueError:
                        hits = 0
                    cov.add(current, int(parts[0]), hits)
            elif line.startswith("end_of_record"):
                current = None
    return "lcov"


def _xcrun(*args: str) -> str | None:
    if not shutil.which("xcrun"):
        return None
    try:
        res = subprocess.run(["xcrun", *args], capture_output=True, text=True, errors="replace", timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return res.stdout if res.returncode == 0 else None


def parse_xccov(bundle: Path, cov: Coverage, wanted: list[str]) -> str | None:
    """Line coverage of the changed files from an .xcresult (``xcrun xccov``; macOS only)."""
    listing = _xcrun("xccov", "view", "--archive", "--file-list", str(bundle))
    if listing is None:
        return None
    found = False
    for name in (n.strip() for n in listing.splitlines() if n.strip()):
        if not any(name.endswith("/" + w) or name == w for w in wanted):
            continue
        out = _xcrun("xccov", "view", "--archive", "--file", name, "--json", str(bundle))
        try:
            doc = json.loads(out or "null")
        except ValueError:
            continue
        lines = next(iter(doc.values()), []) if isinstance(doc, dict) else doc if isinstance(doc, list) else []
        for ln in lines:
            if isinstance(ln, dict) and ln.get("isExecutable") and isinstance(ln.get("line"), int):
                cov.add(name, ln["line"], int(ln.get("executionCount") or 0))
                found = True
    return "xcode" if found else None


def _match(changed: list[str], name: str, repo: Path) -> str | None:
    """The changed file a coverage entry names: the same path (absolute in the checkout, or relative), else the
    only changed file ending in it (JaCoCo's package/File.kt)."""
    name = name.removeprefix("file://")
    if os.path.isabs(name):
        try:
            rel = Path(os.path.relpath(name, repo)).as_posix()
        except ValueError:
            rel = name
        if rel in changed:
            return rel
    if name in changed:
        return name
    ends = [c for c in changed if c.endswith("/" + name.lstrip("/"))]
    return ends[0] if len(ends) == 1 else None


def coverage_section(repo: Path, cov: Coverage, changed: dict[str, list[int]]) -> dict:
    paths = [p for p in changed if p.endswith(SOURCE_SUFFIXES)]
    files: dict[str, dict] = {}
    for name, lines in cov.files.items():
        path = _match(paths, name, repo)
        if path is None or path in files:
            continue
        executable = set(lines)
        covered = {n for n, h in lines.items() if h > 0}
        mine = set(changed.get(path) or []) & executable
        files[path] = {"executable": len(executable), "covered": len(covered), "changed_executable": len(mine),
                       "changed_covered": len(mine & covered),
                       "uncovered": sorted(mine - covered)[:MAX_UNCOVERED]}
    return {"tools": sorted(set(cov.tools)), "reports": cov.reports[:20], "files": files,
            "not_in_report": [p for p in paths if p not in files] if files else []}


# ───────────── test results ─────────────


class Tests:
    def __init__(self):
        self.outcomes: dict[tuple[str, str], list[str]] = {}  # (classname, name) -> outcomes in order
        self.messages: dict[tuple[str, str], dict] = {}
        self.reports: list[str] = []
        self.tools: list[str] = []

    def add(self, classname: str, name: str, outcome: str, failure: dict | None = None) -> None:
        key = (classname or "", name or "")
        self.outcomes.setdefault(key, []).append(outcome)
        if failure and key not in self.messages:
            self.messages[key] = failure

    def section(self) -> dict:
        failed, flaky, passed, skipped = [], [], 0, 0
        for key, results in self.outcomes.items():
            final = results[-1]
            if final == "failed" and "passed" not in results:
                failed.append(key)
            elif "failed" in results and "passed" in results or final == "flaky":
                flaky.append(key)
            elif final == "skipped":
                skipped += 1
            else:
                passed += 1
        entry = lambda key: {"classname": key[0], "name": key[1], **self.messages.get(key, {})}  # noqa: E731
        return {"tools": sorted(set(self.tools)), "reports": self.reports[:20], "total": len(self.outcomes),
                "passed": passed + len(flaky), "failed": len(failed), "skipped": skipped,
                "failures": [entry(k) for k in sorted(failed)[:MAX_FAILURES]],
                "flaky": [entry(k) for k in sorted(flaky)[:MAX_FLAKY]]}


def _message(el) -> dict:
    text = (el.get("message") or el.text or "").strip()
    out = {"message": re.sub(r"\s+", " ", text)[:MESSAGE_MAX]} if text else {}
    if m := re.search(r"([\w./-]+\.(?:swift|kt|java|m|mm)):(\d+)", (el.text or "") + " " + (el.get("message") or "")):
        out.update(file=m.group(1), line=int(m.group(2)))
    return out


def parse_junit(path: Path, tests: Tests) -> bool:
    """JUnit XML (<testsuites>/<testsuite>/<testcase> with <failure>, <error>, <skipped>, Surefire's <flakyFailure> /
    <rerunFailure>). A test listed twice in one run (Gradle's test-retry plugin) keeps every outcome."""
    root_seen = False
    for event, el in ET.iterparse(path, events=("start", "end")):
        if event == "start":
            if not root_seen:
                root_seen = True
                if _local(el.tag) not in ("testsuites", "testsuite"):
                    return False
            continue
        if _local(el.tag) != "testcase":
            continue
        children = {_local(c.tag): c for c in el}  # (an element without children is falsy: no `or` on them)
        failure = next((children[k] for k in ("failure", "error") if k in children), None)
        flaky = next((children[k] for k in ("flakyFailure", "flakyError", "rerunFailure") if k in children), None)
        if failure is not None:
            tests.add(el.get("classname"), el.get("name"), "failed", _message(failure))
        elif "skipped" in children:
            tests.add(el.get("classname"), el.get("name"), "skipped")
        elif flaky is not None:
            tests.add(el.get("classname"), el.get("name"), "flaky", _message(flaky))
        else:
            tests.add(el.get("classname"), el.get("name"), "passed")
        el.clear()
    return root_seen


_XC_RESULT = {"Passed": "passed", "Failed": "failed", "Skipped": "skipped", "Expected Failure": "passed"}


def parse_xcresult_tests(bundle: Path, tests: Tests) -> bool:
    """Xcode 16+ test results (``xcrun xcresulttool get test-results tests``): test cases, their repetitions
    (-retry-tests-on-failure) and failure messages."""
    out = _xcrun("xcresulttool", "get", "test-results", "tests", "--path", str(bundle))
    try:
        doc = json.loads(out or "null")
    except ValueError:
        return False
    if not isinstance(doc, dict):
        return False

    def walk(nodes, suite):
        for n in nodes or []:
            if not isinstance(n, dict):
                continue
            kind = n.get("nodeType")
            if kind == "Test Case":
                children = n.get("children") or []
                reps = [_XC_RESULT.get(c.get("result"), "passed") for c in children
                        if isinstance(c, dict) and c.get("nodeType") == "Repetition"]
                failure = next((c.get("name") for c in children
                                if isinstance(c, dict) and c.get("nodeType") == "Failure Message"), None)
                msg = {"message": re.sub(r"\s+", " ", failure)[:MESSAGE_MAX]} if failure else {}
                if failure and (m := re.match(r"([\w./ -]+\.swift):(\d+)", failure)):
                    msg.update(file=m.group(1).strip(), line=int(m.group(2)))
                # every repetition (-retry-tests-on-failure): failed, then passed is flaky (Tests.section)
                for r in reps or [_XC_RESULT.get(n.get("result"), "passed")]:
                    tests.add(suite, n.get("name") or "", r, msg if r == "failed" else None)
            else:
                walk(n.get("children"), n.get("name") if kind == "Test Suite" else suite)

    walk(doc.get("testNodes"), "")
    return True


# ───────────── collect ─────────────


def xcresults(repo: Path, since: float) -> list[Path]:
    if os.environ.get("APPMONKEY_XCRESULT"):
        p = Path(os.environ["APPMONKEY_XCRESULT"]).expanduser()
        return [p] if p.is_dir() else []
    found = find(repo, ("**/*.xcresult",), since, dirs=True)
    derived = Path.home() / "Library" / "Developer" / "Xcode" / "DerivedData"
    logs = []
    for project in derived.iterdir() if derived.is_dir() else ():
        # only this checkout's builds: a shared (self-hosted) Mac has other projects' results there too
        try:
            with open(project / "info.plist", "rb") as f:
                workspace = str(plistlib.load(f).get("WorkspacePath") or "")
        except (OSError, ValueError, plistlib.InvalidFileException):
            continue
        if workspace == str(repo) or workspace.startswith(str(repo) + os.sep):
            logs += [p for p in project.glob("Logs/Test/*.xcresult") if p.stat().st_mtime >= since]
    found += sorted(logs, key=lambda p: -p.stat().st_mtime)[:1]
    return found[:3]


def collect(repo: Path, changed: dict[str, list[int]], since: float, log=print) -> dict | None:
    """The bundle's "quality" section; None when no report was found. ``changed``: changed path -> changed lines
    (a baseline run has none: test results only). ``since``: checkout_time(), taken before the runner ran git."""
    out: dict = {}
    warnings: list[str] = []
    bundles = xcresults(repo, since)
    if changed and (patterns := _patterns("APPMONKEY_COVERAGE", COVERAGE_GLOBS)) is not None:
        cov = Coverage()
        for path in find(repo, patterns, since):
            try:
                tool = parse_lcov(path, cov) if path.suffix in (".info", ".lcov") else parse_coverage_xml(path, cov)
            except (ET.ParseError, OSError, ValueError) as e:
                warnings.append(f"coverage report {path.name}: {e}")
                continue
            if tool:
                cov.tools.append(tool)
                cov.reports.append(path.relative_to(repo).as_posix())
        sources = [p for p in changed if p.endswith(SOURCE_SUFFIXES)]
        for b in bundles:
            if parse_xccov(b, cov, sources):
                cov.tools.append("xcode")
                cov.reports.append(b.name)
        if cov.reports:
            out["coverage"] = coverage_section(repo, cov, changed)
            log(f"coverage: {', '.join(sorted(set(cov.tools)))} ({len(cov.reports)} report(s)), "
                f"{len(out['coverage']['files'])} changed file(s) covered")
    if (patterns := _patterns("APPMONKEY_TEST_RESULTS", TEST_GLOBS)) is not None:
        tests = Tests()
        for path in find(repo, patterns, since):
            try:
                if parse_junit(path, tests):
                    tests.tools.append("junit")
                    tests.reports.append(path.relative_to(repo).as_posix())
            except (ET.ParseError, OSError, ValueError) as e:
                warnings.append(f"test report {path.name}: {e}")
        for b in bundles:
            if parse_xcresult_tests(b, tests):
                tests.tools.append("xcode")
                tests.reports.append(b.name)
        if tests.outcomes:
            out["tests"] = tests.section()
            t = out["tests"]
            log(f"tests: {t['total']} ({t['failed']} failed, {len(t['flaky'])} flaky, {t['skipped']} skipped)")
    if warnings:
        out["warnings"] = warnings[:10]
    return out or None
