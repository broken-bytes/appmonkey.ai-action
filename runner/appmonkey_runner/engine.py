"""Runs the AppMonkey analysis engine on the checkout.

The engine is one compiled executable that AppMonkey provides (engine_fetch.py downloads it with the job's token and
checks its checksum); use() selects it before the analysis. Its incremental state lives in APPMONKEY_CACHE_DIR, which
the platform wrappers cache between runs.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

BASELINE_COMMANDS = ("discover", "analyze", "profile", "parity", "suggest", "history")


class EngineError(RuntimeError):
    pass


_BINARY: list[str] = []  # the engine command, set by use()


def use(binary: Path) -> None:
    _BINARY[:] = [str(binary)]


def _command() -> list[str]:
    if not _BINARY:
        raise EngineError("no AppMonkey engine selected (engine_fetch.ensure)")
    return list(_BINARY)


def cache_dir() -> Path:
    return Path(os.environ.get("APPMONKEY_CACHE_DIR") or Path.cwd() / ".appmonkey-cache").resolve()


def env(untrusted: bool) -> dict:
    """Never let SwiftPM run without its sandbox; for fork PRs no Package.swift manifest is executed at all."""
    e = {k: v for k, v in os.environ.items() if k != "SWIFTPM_DISABLE_SANDBOX" and not k.startswith("APPMONKEY_ID_")}
    if untrusted:
        e["APPMONKEY_DISABLE_SWIFT_TOOLCHAIN"] = "1"
    return e


_OPTIONS: dict[tuple[str, str, str], bool] = {}


def supports(cmd: str, option: str) -> bool:
    """Whether the selected engine knows an option: older engines reject options they don't know."""
    key = (_command()[0], cmd, option)
    if key not in _OPTIONS:
        try:
            res = subprocess.run([*_command(), cmd, "--help"], capture_output=True, text=True, errors="replace",
                                 timeout=120)
            _OPTIONS[key] = res.returncode == 0 and option in res.stdout
        except (OSError, subprocess.TimeoutExpired):
            _OPTIONS[key] = False
    return _OPTIONS[key]


def line_ranges(lines: list[int]) -> str:
    """[3, 4, 5, 9] -> "3-5,9" """
    out: list[str] = []
    for n in sorted(set(lines)):
        if out and n == int(out[-1].rsplit("-", 1)[-1]) + 1:
            out[-1] = f"{out[-1].split('-', 1)[0]}-{n}"
        else:
            out.append(str(n))
    return ",".join(out)


def version() -> str | None:
    try:
        res = subprocess.run([*_command(), "--version"], capture_output=True, text=True, timeout=120)
        return res.stdout.strip() or None
    except (OSError, subprocess.TimeoutExpired, EngineError):
        return None


def run(cmd: str, repo: Path, *, snapshot: str | None = None, changed: list[str] | None = None,
        repository_id: str | None = None, untrusted: bool = False, timeout: int = 1800,
        extra: tuple[str, ...] = (), lines: dict[str, list[int]] | None = None) -> dict:
    """One engine command; returns its JSON document ({"result": ..., ...}). ``extra``: more engine options
    (e.g. ``("--sarif", path)`` for suggest). ``lines``: the added or modified lines per changed file, passed to
    engines that know ``--changed-lines`` (they narrow the change's type chain to the changed code)."""
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / f"{cmd}.json"
        args = [*_command(), cmd, "--repo", str(repo), "-o", str(out)]
        if cmd != "history":
            args += ["--state-dir", str(cache_dir() / "engine-state")]
            try:  # the cache (virtualenv, engine state) may sit inside the checkout (GitLab caches only paths there)
                args += ["--exclude", f"{cache_dir().relative_to(repo.resolve()).as_posix()}/**"]
            except ValueError:
                pass
            if snapshot:
                args += ["--snapshot", snapshot]
            if repository_id:
                args += ["--repository-id", repository_id]
            if changed is not None:
                listing = Path(tmp) / "changed-files.txt"
                listing.write_text("\n".join(changed) + "\n", encoding="utf-8")
                args += ["--changed-files", f"@{listing}"]
                if lines and supports(cmd, "--changed-lines"):
                    ranges = Path(tmp) / "changed-lines.txt"
                    ranges.write_text("".join(f"{p}\t{line_ranges(lines[p])}\n" for p in changed if lines.get(p)),
                                      encoding="utf-8")
                    args += ["--changed-lines", f"@{ranges}"]
        args += list(extra)
        res = subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=timeout,
                             env=env(untrusted))
        if res.returncode not in (0, 1):  # 1 = blocking suggestions (only with --fail-on-blocking)
            raise EngineError(f"engine {cmd} exited {res.returncode}: {res.stderr.strip()[-1500:]}")
        return json.loads(out.read_text(encoding="utf-8"))


def snapshot_scope(event: str, pr_number: int | None, branch: str | None) -> str:
    if event == "review":
        return f"pr/{pr_number}"
    return "main" if not branch else "branch/" + re.sub(r"[^A-Za-z0-9._-]+", "-", branch)
