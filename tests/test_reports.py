"""runner/appmonkey_runner/reports.py: the CI's own test and coverage reports in the bundle."""

from __future__ import annotations

import json
import os
import plistlib
import stat
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runner"))
sys.path.insert(0, str(ROOT / "tests"))

from appmonkey_runner import reports  # noqa: E402
from test_runner import github_env, repo, run_wrapper  # noqa: E402,F401  (the repo fixture)

KOVER = """<?xml version="1.0" ?>
<!DOCTYPE report PUBLIC "-//JACOCO//DTD Report 1.1//EN" "report.dtd">
<report name="Kover Gradle Plugin XML report for :app">
  <package name="com/acme/login">
    <class name="com/acme/login/Login" sourcefilename="Login.kt"><method name="run" desc="()V" line="3"/></class>
    <sourcefile name="Login.kt">
      <line nr="3" mi="0" ci="4" mb="0" cb="0"/>
      <line nr="4" mi="2" ci="0" mb="0" cb="0"/>
      <line nr="5" mi="0" ci="1" mb="1" cb="1"/>
      <line nr="9" mi="3" ci="0" mb="0" cb="0"/>
    </sourcefile>
  </package>
  <package name="com/acme/other"><sourcefile name="Other.kt"><line nr="1" mi="0" ci="1"/></sourcefile></package>
</report>
"""

COBERTURA = """<?xml version="1.0" ?>
<coverage line-rate="0.5"><sources><source>{root}</source></sources>
  <packages><package name="App"><classes>
    <class name="Login" filename="App/Login.swift"><lines>
      <line number="4" hits="2"/><line number="5" hits="0"/><line number="6" hits="0"/>
    </lines></class>
  </classes></package></packages>
</coverage>
"""

JUNIT = """<?xml version="1.0" encoding="UTF-8"?>
<testsuite name="com.acme.LoginTest" tests="5" failures="1" skipped="1">
  <testcase name="logsIn" classname="com.acme.LoginTest" time="0.1"/>
  <testcase name="rejectsEmpty" classname="com.acme.LoginTest">
    <failure message="expected:&lt;true&gt; but was:&lt;false&gt;">java.lang.AssertionError
      at com.acme.LoginTest.rejectsEmpty(LoginTest.kt:42)</failure>
  </testcase>
  <testcase name="ignored" classname="com.acme.LoginTest"><skipped/></testcase>
  <testcase name="network" classname="com.acme.LoginTest"><failure message="timeout"/></testcase>
  <testcase name="network" classname="com.acme.LoginTest"/>
  <testcase name="surefireRetry" classname="com.acme.LoginTest"><flakyFailure message="once"/></testcase>
</testsuite>
"""


@pytest.fixture(autouse=True)
def own_home(tmp_path, monkeypatch):
    """No Xcode DerivedData of this machine (Path.home() follows HOME); no APPMONKEY_* settings of the shell."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for k in [k for k in os.environ if k.startswith("APPMONKEY_")]:
        monkeypatch.delenv(k)


def test_derived_data_of_this_checkout_only(tmp_path):
    repo_dir = tmp_path / "app"
    repo_dir.mkdir()
    for name, workspace in (("App-abc", repo_dir / "App.xcodeproj"), ("Other-def", tmp_path / "other/O.xcodeproj")):
        project = tmp_path / "home/Library/Developer/Xcode/DerivedData" / name
        (project / "Logs/Test/Run.xcresult").mkdir(parents=True)
        (project / "info.plist").write_bytes(plistlib.dumps({"WorkspacePath": str(workspace)}))
    assert [p.parent.parent.parent.name for p in reports.xcresults(repo_dir, 0.0)] == ["App-abc"]


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_kover_coverage_of_the_changed_lines(tmp_path):
    write(tmp_path / "app/build/reports/kover/report.xml", KOVER)
    changed = {"app/src/main/java/com/acme/login/Login.kt": [4, 5, 6], "README.md": [1]}
    q = reports.collect(tmp_path, changed, 0.0, log=lambda m: None)
    cov = q["coverage"]
    assert cov["tools"] == ["kover"] and cov["reports"] == ["app/build/reports/kover/report.xml"]
    assert cov["files"] == {"app/src/main/java/com/acme/login/Login.kt": {
        "executable": 4, "covered": 2, "changed_executable": 2, "changed_covered": 1, "uncovered": [4]}}
    assert cov["not_in_report"] == []  # README.md is no source file
    assert "tests" not in q


def test_cobertura_lcov_and_files_the_report_lacks(tmp_path):
    write(tmp_path / "coverage.xml", COBERTURA.format(root=tmp_path))
    q = reports.collect(tmp_path, {"App/Login.swift": [5, 6, 7], "App/New.swift": [1]}, 0.0, log=lambda m: None)
    f = q["coverage"]["files"]["App/Login.swift"]
    assert (f["changed_executable"], f["changed_covered"], f["uncovered"]) == (2, 0, [5, 6])
    assert q["coverage"]["not_in_report"] == ["App/New.swift"]
    (tmp_path / "coverage.xml").unlink()
    write(tmp_path / "coverage/lcov.info", f"TN:\nSF:{tmp_path}/App/Login.swift\nDA:5,3\nDA:6,0\nend_of_record\n")
    q = reports.collect(tmp_path, {"App/Login.swift": [5, 6]}, 0.0, log=lambda m: None)
    assert q["coverage"]["tools"] == ["lcov"] and q["coverage"]["files"]["App/Login.swift"]["uncovered"] == [6]


def test_junit_results_failures_and_flaky_tests(tmp_path):
    write(tmp_path / "app/build/test-results/testDebugUnitTest/TEST-com.acme.LoginTest.xml", JUNIT)
    t = reports.collect(tmp_path, {}, 0.0, log=lambda m: None)["tests"]
    assert (t["total"], t["passed"], t["failed"], t["skipped"]) == (5, 3, 1, 1)
    (fail,) = t["failures"]
    assert fail["name"] == "rejectsEmpty" and fail["file"] == "LoginTest.kt" and fail["line"] == 42
    assert fail["message"] == "expected:<true> but was:<false>"
    assert [f["name"] for f in t["flaky"]] == ["network", "surefireRetry"]  # failed, then passed on a retry


def test_old_reports_and_switched_off_kinds_are_left_out(tmp_path, monkeypatch):
    report = write(tmp_path / "build/test-results/test/TEST-a.xml", JUNIT)
    old = time.time() - 3600
    os.utime(report, (old, old))
    assert reports.collect(tmp_path, {}, time.time() - 60, log=lambda m: None) is None  # a previous job's report
    os.utime(report, None)
    monkeypatch.setenv("APPMONKEY_TEST_RESULTS", "off")
    assert reports.collect(tmp_path, {}, time.time() - 60, log=lambda m: None) is None
    monkeypatch.setenv("APPMONKEY_TEST_RESULTS", "out/*.xml")
    write(tmp_path / "out/results.xml", JUNIT)
    assert reports.collect(tmp_path, {}, 0.0, log=lambda m: None)["tests"]["reports"] == ["out/results.xml"]


def test_broken_reports_are_warnings(tmp_path):
    write(tmp_path / "build/test-results/test/TEST-a.xml", "<testsuite><testcase")
    q = reports.collect(tmp_path, {}, 0.0, log=lambda m: None)
    assert q == {"warnings": [q["warnings"][0]]} and "TEST-a.xml" in q["warnings"][0]


def fake_xcrun(tmp_path, monkeypatch, coverage: dict, tests: dict):
    """An `xcrun` that answers xccov and xcresulttool like Xcode 16 does."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (tmp_path / "answers").mkdir()
    (tmp_path / "answers/list").write_text("\n".join(coverage) + "\n")
    (tmp_path / "answers/tests.json").write_text(json.dumps(tests))
    for i, (name, lines) in enumerate(coverage.items()):
        (tmp_path / f"answers/file{i}.json").write_text(json.dumps({name: lines}))
    cases = "\n".join(f'  *"--file {name} "*) cat "{tmp_path}/answers/file{i}.json" ;;'
                      for i, name in enumerate(coverage))
    script = bin_dir / "xcrun"
    script.write_text(f"""#!/bin/bash
args="$* "
case "$args" in
  *"--file-list"*) cat "{tmp_path}/answers/list" ;;
{cases}
  *"test-results tests"*) cat "{tmp_path}/answers/tests.json" ;;
  *) exit 1 ;;
esac
""")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")


def test_an_xcode_result_bundle(tmp_path, monkeypatch):
    bundle = tmp_path / "out/Test.xcresult"
    bundle.mkdir(parents=True)
    monkeypatch.setenv("APPMONKEY_XCRESULT", str(bundle))
    fake_xcrun(tmp_path, monkeypatch, {f"{tmp_path}/App/Login.swift": [
        {"line": 4, "isExecutable": True, "executionCount": 2}, {"line": 5, "isExecutable": True, "executionCount": 0},
        {"line": 6, "isExecutable": False}], "/elsewhere/Other.swift": []}, {"testNodes": [
            {"nodeType": "Test Plan", "name": "App", "children": [{"nodeType": "Unit test bundle", "name": "AppTests",
             "children": [{"nodeType": "Test Suite", "name": "LoginTests", "children": [
                 {"nodeType": "Test Case", "name": "testLogin()", "result": "Passed"},
                 {"nodeType": "Test Case", "name": "testEmpty()", "result": "Failed", "children": [
                     {"nodeType": "Failure Message", "name": "LoginTests.swift:31: XCTAssertTrue failed"}]},
                 {"nodeType": "Test Case", "name": "testRetry()", "result": "Passed", "children": [
                     {"nodeType": "Repetition", "name": "First Run", "result": "Failed"},
                     {"nodeType": "Repetition", "name": "Retry 1", "result": "Passed"}]}]}]}]}]})
    q = reports.collect(tmp_path, {"App/Login.swift": [5, 6]}, 0.0, log=lambda m: None)
    assert q["coverage"]["tools"] == ["xcode"]
    assert q["coverage"]["files"]["App/Login.swift"] == {"executable": 2, "covered": 1, "changed_executable": 1,
                                                         "changed_covered": 0, "uncovered": [5]}
    t = q["tests"]
    assert (t["total"], t["failed"], [f["name"] for f in t["flaky"]]) == (3, 1, ["testRetry()"])
    assert t["failures"][0] == {"classname": "LoginTests", "name": "testEmpty()", "file": "LoginTests.swift",
                                "line": 31, "message": "LoginTests.swift:31: XCTAssertTrue failed"}


def test_the_review_bundle_carries_the_reports(repo):
    write(repo["path"] / "build/test-results/test/TEST-a.xml", JUNIT)
    res = run_wrapper("github", repo["path"], github_env(repo, AM_DRY_RUN="true"), "--no-engine")
    assert res.returncode == 0, res.stderr
    doc = json.loads((repo["path"] / "appmonkey-bundle.json").read_text())
    assert doc["quality"]["tests"]["failed"] == 1 and "tests: 5 (1 failed, 2 flaky, 1 skipped)" in res.stderr
