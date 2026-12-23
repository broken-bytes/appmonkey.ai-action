"""runner/appmonkey_runner/lint.py: the repository's linters run before the engine (fake swiftlint and gradlew)."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "runner"))
sys.path.insert(0, str(ROOT / "tests"))

from appmonkey_runner import cli, context, engine, lint  # noqa: E402
from test_runner import repo  # noqa: E402,F401  (the repo fixture)

SARIF = '{"version": "2.1.0", "runs": [{"tool": {"driver": {"name": "SwiftLint"}}, "results": []}]}'
FAKE_SWIFTLINT = f"""#!/bin/sh
echo "$@" > "$RECORD/swiftlint-args"
echo '{SARIF}'
exit 2
"""
# Writes the reports the real tools would (detekt in a nested module too) and fails like a lint error does.
FAKE_GRADLEW = """#!/bin/sh
echo "$@" >> "$RECORD/gradle-args"
case " $* " in *" detekt "*)
  if [ -n "$NO_DETEKT" ]; then echo "Task 'detekt' not found in root project 'app'." >&2; exit 1; fi
  mkdir -p app/build/reports/detekt features/auth/login/build/reports/detekt
  echo '{"runs": []}' > app/build/reports/detekt/detekt.sarif
  echo '{"runs": []}' > features/auth/login/build/reports/detekt/detekt.sarif;;
esac
case " $* " in *" lint "*)
  mkdir -p app/build/reports && echo '<issues/>' > app/build/reports/lint-results-debug.xml;;
esac
exit 1
"""


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    for k in [k for k in os.environ if k.startswith("APPMONKEY_")]:
        monkeypatch.delenv(k)
    record = tmp_path / "record"
    record.mkdir()
    monkeypatch.setenv("RECORD", str(record))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")  # no swiftlint of this machine
    return record


def script(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)
    return path


def android_repo(tmp_path: Path, detekt: bool = True) -> Path:
    r = tmp_path / "android"
    script(r / "gradlew", FAKE_GRADLEW)
    (r / "settings.gradle.kts").write_text('include(":app")\n')
    (r / "app").mkdir()
    (r / "app" / "build.gradle.kts").write_text("plugins { alias(libs.plugins.android.application) }\n")
    (r / "gradle").mkdir()
    (r / "gradle" / "libs.versions.toml").write_text(
        '[plugins]\nandroid-application = { id = "com.android.application", version = "8.7.0" }\n'
        + ('detekt = { id = "io.gitlab.arturbosch.detekt", version = "1.23.7" }\n' if detekt else ""))
    return r


def test_selection():
    assert lint.selected({}) == set(lint.TOOLS) and lint.selected({"APPMONKEY_LINT": "auto"}) == set(lint.TOOLS)
    assert lint.selected({"APPMONKEY_LINT": "off"}) == set()
    assert lint.selected({"APPMONKEY_LINT": "detekt, swiftlint, bogus"}) == {"detekt", "swiftlint"}


def test_swiftlint_on_the_changed_files(tmp_path, env, monkeypatch):
    r = tmp_path / "ios"
    r.mkdir()
    logs = []
    assert lint.run(r, 0.0, ["A.swift"], logs.append) == {"ran": [], "skipped": {}}  # no .swiftlint.yml
    (r / ".swiftlint.yml").write_text("disabled_rules: []\n")
    res = lint.run(r, 0.0, ["A.swift"], logs.append)
    assert res["skipped"] == {"swiftlint": "swiftlint is not installed on this runner"}
    monkeypatch.setenv("APPMONKEY_SWIFTLINT", str(script(tmp_path / "bin" / "swiftlint", FAKE_SWIFTLINT)))
    assert lint.run(r, 0.0, [], logs.append)["ran"] == []  # no Swift file changed
    assert lint.run(r, 0.0, ["App/A.swift", "App/B.swift"], logs.append)["ran"] == ["swiftlint"]
    assert (env / "swiftlint-args").read_text().split() == [
        "lint", "--reporter", "sarif", "--quiet", "--force-exclude", "App/A.swift", "App/B.swift"]
    assert (r / lint.SWIFTLINT_REPORT).read_text().strip() == SARIF  # exit 2 (violations) still gives the report
    res = lint.run(r, time.time() - 60, None, logs.append)
    assert res["skipped"] == {"swiftlint": "its report from this job exists"}
    lint.run(r, time.time() + 60, None, logs.append)  # a stale report: linted again, the whole project
    assert (env / "swiftlint-args").read_text().split() == ["lint", "--reporter", "sarif", "--quiet"]
    script(tmp_path / "bin" / "swiftlint", "#!/bin/sh\necho 'error: unknown reporter' >&2\nexit 1\n")
    assert lint.run(r, time.time() + 60, None, logs.append)["ran"] == []
    assert any("swiftlint wrote no SARIF report (exit 1): error: unknown reporter" in m for m in logs)


def test_gradle_runs_detekt_and_android_lint_once(tmp_path, env):
    r = android_repo(tmp_path)
    logs = []
    res = lint.run(r, 0.0, [], logs.append)
    assert res == {"ran": ["detekt", "android-lint"], "skipped": {}}
    assert (env / "gradle-args").read_text().split() == ["--continue", "--console=plain", "detekt", "lint"]
    assert any(m.startswith("gradle exited with 1") for m in logs)  # lint findings: a warning, not a failure
    # the nested module's detekt report is copied where the engine reads reports
    assert (r / ".appmonkey/reports/detekt-features-auth-login.sarif").is_file()
    assert not (r / ".appmonkey/reports/detekt-app.sarif").exists()
    # the reports exist now: nothing runs again
    res = lint.run(r, time.time() - 60, [], logs.append)
    assert res["ran"] == [] and set(res["skipped"]) == {"detekt", "android-lint"}


def test_a_detekt_plugin_nobody_applies(tmp_path, env, monkeypatch):
    monkeypatch.setenv("NO_DETEKT", "1")
    r = android_repo(tmp_path)
    logs = []
    lint.run(r, 0.0, [], logs.append)
    runs = (env / "gradle-args").read_text().splitlines()
    assert [ln.split()[2:] for ln in runs] == [["detekt", "lint"], ["lint"]]
    assert (r / "app/build/reports/lint-results-debug.xml").is_file()
    assert any("no detekt task in this build" in m for m in logs)


def test_not_set_up_or_turned_off(tmp_path, env):
    r = android_repo(tmp_path, detekt=False)
    assert lint.plan(r, set(lint.TOOLS), 0.0, [])["gradle"] == ["lint"]
    (r / "gradlew").unlink()
    assert lint.plan(r, set(lint.TOOLS), 0.0, [])["gradle"] == []  # no wrapper: no Gradle
    r = android_repo(tmp_path / "x")
    assert lint.run(r, 0.0, [], lambda m: None, env={"APPMONKEY_LINT": "off"}) == {"ran": [], "skipped": {}}
    assert not (env / "gradle-args").exists()


def test_a_hanging_tool_is_stopped(tmp_path):
    started = time.monotonic()
    code, _, _ = lint._run(["sh", "-c", "sleep 30 & wait"], tmp_path, 1)
    assert code is None and time.monotonic() - started < 15


def test_the_runner_lints_before_the_engine(repo, monkeypatch):
    calls = []
    monkeypatch.setattr(lint, "run", lambda r, since, paths, log, env=None: calls.append(("lint", paths)))
    monkeypatch.setattr(engine, "run", lambda cmd, *a, **k: calls.append(("engine", cmd)) or {"result": {}})
    monkeypatch.setattr(engine, "version", lambda: "fake")
    ctx = context.Context(provider="github", forge_url="https://github.com", repository="acme/app", event="review",
                          head_sha=repo["head"], base_sha=repo["base"], pr_number=7, head_ref="feature", base_ref="main")
    cli._review(ctx, repo["path"], True)
    assert calls == [("lint", ["App/Login.swift"]), ("engine", "analyze"), ("engine", "suggest")]
    calls.clear()
    cli._baseline(ctx, repo["path"], True)
    assert calls[0] == ("lint", None) and calls[1][0] == "engine"
