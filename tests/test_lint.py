"""runner/appmonkey_runner/lint.py: the repository's linters run before the engine (fake swiftlint and gradlew)."""

from __future__ import annotations

import os
import shutil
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
echo "$APPMONKEY_LINT_PROJECTS|$APPMONKEY_LINT_TASKS" >> "$RECORD/gradle-env"
case " $* " in *" appmonkeyLint "*)
  if [ -n "$NO_INIT" ]; then echo "Task 'appmonkeyLint' not found in root project 'app'." >&2; exit 1; fi
  mkdir -p app/build/reports && echo '<issues/>' > app/build/reports/lint-results-debug.xml; exit 1;;
esac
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
    monkeypatch.setattr(lint, "run", lambda r, since, paths, log, env=None, changed=None: calls.append(("lint", paths)))
    monkeypatch.setattr(engine, "run", lambda cmd, *a, **k: calls.append(("engine", cmd)) or {"result": {}})
    monkeypatch.setattr(engine, "version", lambda: "fake")
    ctx = context.Context(provider="github", forge_url="https://github.com", repository="acme/app", event="review",
                          head_sha=repo["head"], base_sha=repo["base"], pr_number=7, head_ref="feature", base_ref="main")
    cli._review(ctx, repo["path"], True)
    assert calls == [("lint", ["App/Login.swift"]), ("engine", "analyze"), ("engine", "suggest")]
    calls.clear()
    cli._baseline(ctx, repo["path"], True)
    assert calls[0] == ("lint", None) and calls[1][0] == "engine"


def modules_repo(tmp_path: Path) -> Path:
    r = android_repo(tmp_path)
    for m in ("features/login/impl", "libraries/matrix/impl", "plugins"):
        (r / m).mkdir(parents=True)
        (r / m / "build.gradle.kts").write_text("plugins { alias(libs.plugins.android.library) }\n")
    (r / "plugins" / "settings.gradle.kts").write_text("")  # an included build: build logic
    return r


def test_the_gradle_projects_of_a_change(tmp_path):
    r = modules_repo(tmp_path)
    assert lint.gradle_projects(r, ["features/login/impl/src/main/kotlin/Login.kt", "libraries/matrix/impl/x.xml",
                                    "features/login/impl/build.gradle.kts", "README.md"]) == [
        ":features:login:impl", ":libraries:matrix:impl"]
    assert lint.gradle_projects(r, ["docs/notes.md", "README.md"]) == []
    # build logic: every module
    for build_logic in ("gradle/libs.versions.toml", "build.gradle.kts", "settings.gradle.kts", "gradle.properties",
                        "buildSrc/src/main/kotlin/Conventions.kt", "plugins/src/main/kotlin/Plugin.kt"):
        assert lint.gradle_projects(r, ["app/src/A.kt", build_logic]) is None, build_logic


def test_a_review_lints_only_the_changed_modules(tmp_path, env):
    r = modules_repo(tmp_path)
    logs = []
    res = lint.run(r, 0.0, [], logs.append, changed=["features/login/impl/src/main/kotlin/Login.kt", "README.md"])
    assert res["ran"] == ["detekt", "android-lint"]
    args = (env / "gradle-args").read_text().split()
    assert args[:3] == ["--continue", "--console=plain", "-I"] and args[4:] == ["appmonkeyLint"]
    assert args[3].endswith(".gradle") and not Path(args[3]).exists()  # the init script is removed afterwards
    assert (env / "gradle-env").read_text().strip() == ":features:login:impl|detekt,lint"
    assert any("gradle detekt lint in 1 changed module(s): :features:login:impl" in m for m in logs)
    # nothing in a Gradle module changed: no Gradle at all
    (env / "gradle-args").unlink()
    res = lint.run(r, 0.0, [], logs.append, changed=["docs/notes.md"])
    assert res["ran"] == [] and not (env / "gradle-args").exists()
    assert any("no changed file is in a Gradle module" in m for m in logs)


def test_a_build_logic_change_or_a_failing_init_script_lints_every_module(tmp_path, env, monkeypatch):
    r = modules_repo(tmp_path)
    lint.run(r, 0.0, [], lambda m: None, changed=["gradle/libs.versions.toml", "app/src/A.kt"])
    assert (env / "gradle-args").read_text().split() == ["--continue", "--console=plain", "detekt", "lint"]
    (env / "gradle-args").unlink()
    monkeypatch.setenv("NO_INIT", "1")
    logs = []
    lint.run(r, time.time() + 60, [], logs.append, changed=["app/src/A.kt"])  # the first run's reports are older
    runs = [ln.split() for ln in (env / "gradle-args").read_text().splitlines()]
    assert runs[0][-1] == "appmonkeyLint" and runs[1] == ["--continue", "--console=plain", "detekt", "lint"]
    assert any("changed-module selection did not load" in m for m in logs)


@pytest.mark.skipif(not shutil.which("gradle", path="/opt/homebrew/bin:/usr/local/bin:/usr/bin"),
                    reason="Gradle is not installed")
def test_the_init_script_with_real_gradle(tmp_path, monkeypatch):
    """detekt in every project (from the root, like Element X), lint in some; a JVM module and an unknown path."""
    gradle = shutil.which("gradle", path="/opt/homebrew/bin:/usr/local/bin:/usr/bin")
    p = tmp_path / "proj"
    for m in ("app", "libraries/matrix/impl", "jvmonly"):
        (p / m).mkdir(parents=True)
    (p / "settings.gradle").write_text('rootProject.name = "demo"\ninclude(":app", ":libraries:matrix:impl", ":jvmonly")\n')
    (p / "build.gradle").write_text('allprojects {\n  def m = layout.projectDirectory.file("ran-detekt").asFile\n'
                                    '  tasks.register("detekt") { doLast { m.text = "x" } }\n}\n')
    for m in ("app", "libraries/matrix/impl"):
        (p / m / "build.gradle").write_text('def m = layout.projectDirectory.file("ran-lint").asFile\n'
                                            'tasks.register("lint") { doLast { m.text = "x" } }\n')
    (p / "jvmonly" / "build.gradle").write_text("")
    init = tmp_path / "init.gradle"
    init.write_text(lint.GRADLE_INIT)
    for extra in ([], ["-Dorg.gradle.configureondemand=true"], ["--configuration-cache"]):
        for f in p.rglob("ran-*"):
            f.unlink()
        code, out, err = lint._run([gradle, "-q", "--console=plain", "-I", str(init), *extra, "appmonkeyLint"], p, 300,
                                   {"APPMONKEY_LINT_PROJECTS": ":libraries:matrix:impl,:jvmonly,:missing",
                                    "APPMONKEY_LINT_TASKS": "detekt,lint", "GRADLE_USER_HOME": str(tmp_path / "gh")})
        assert code == 0, err
        assert sorted(f.relative_to(p).as_posix() for f in p.rglob("ran-*")) == [
            "jvmonly/ran-detekt", "libraries/matrix/impl/ran-detekt", "libraries/matrix/impl/ran-lint"], extra
