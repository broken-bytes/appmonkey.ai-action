"""Gets the AppMonkey engine: a single compiled executable, downloaded from the AppMonkey cloud with the job's token
(GET <server>/v1/engine, then /v1/engine/<version>/<platform>), checked against its sha256 and cached in
APPMONKEY_CACHE_DIR/engine/<version>/ so later runs start without downloading. APPMONKEY_ENGINE_BIN points to an
engine executable instead (local runs, custom images)."""

from __future__ import annotations

import hashlib
import json
import os
import platform as _platform
import shutil
import stat
import tarfile
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

BINARY = "appmonkey-engine"


class FetchError(RuntimeError):
    pass


def current_platform() -> str:
    system = {"Linux": "linux", "Darwin": "darwin"}.get(_platform.system())
    machine = {"x86_64": "x64", "amd64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(_platform.machine().lower())
    if not system or not machine:
        raise FetchError(f"the AppMonkey engine is not built for {_platform.system()} {_platform.machine()}")
    return f"{system}-{machine}"


def _redact(text: str, token: str) -> str:
    return text.replace(token, "***") if token else text


def _open(url: str, token: str, timeout: int):
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "User-Agent": "appmonkey-ci-runner"})
    try:
        return urllib.request.urlopen(req, timeout=timeout)  # noqa: S310 (the configured AppMonkey server)
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read()[:2000] or b"{}").get("error") or ""
        except ValueError:
            detail = ""
        raise FetchError(_redact(f"engine download refused (HTTP {e.code}){': ' + detail if detail else ''}",
                                 token)) from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise FetchError(_redact(f"cannot reach AppMonkey to get the engine: {getattr(e, 'reason', e)}", token)) from None


def _extract(archive: Path, into: Path) -> Path:
    """Unpacks only the engine executable and its licence notices (no links, no paths outside the folder)."""
    with tarfile.open(archive, "r:gz") as tar:
        for m in tar.getmembers():
            parts = Path(m.name).parts
            if len(parts) < 2 or ".." in parts or m.name.startswith("/") or not (m.isfile() or m.isdir()):
                continue
            rel = Path(*parts[1:])  # drop the top folder appmonkey-engine-<version>-<platform>/
            if rel != Path(BINARY) and rel.parts[0] != "licenses":
                continue
            target = into / rel
            if m.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(m) as src, open(target, "wb") as dst:  # type: ignore[union-attr]
                shutil.copyfileobj(src, dst)
    binary = into / BINARY
    if not binary.is_file():
        raise FetchError("the engine archive has no appmonkey-engine executable")
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return binary


def ensure(server: str, token: str, cache_dir: Path, log=lambda m: None, timeout: int = 300) -> tuple[Path, str]:
    """(path of the engine executable, version). Raises FetchError."""
    override = (os.environ.get("APPMONKEY_ENGINE_BIN") or "").strip()
    if override:
        path = Path(override)
        if not (path.is_file() and os.access(path, os.X_OK)):
            raise FetchError(f"APPMONKEY_ENGINE_BIN is not an executable file: {override}")
        return path, "custom"
    if not server or not token:
        raise FetchError("the engine comes from AppMonkey and needs APPMONKEY_SERVER and a token "
                         "(or set APPMONKEY_ENGINE_BIN to an engine executable)")
    plat = current_platform()
    with _open(f"{server.rstrip('/')}/v1/engine", token, 60) as resp:
        manifest = json.loads(resp.read() or b"{}")
    version = str(manifest.get("version") or "")
    info = (manifest.get("platforms") or {}).get(plat)
    if not version or not isinstance(info, dict) or not isinstance(info.get("sha256"), str):
        raise FetchError(f"AppMonkey has no engine build for {plat} (version {version or '?'})")
    if not all(c.isalnum() or c in "._-" for c in version):
        raise FetchError(f"unexpected engine version {version!r}")
    home = cache_dir / "engine" / version / plat
    marker = home / ".sha256"
    binary = home / BINARY
    if binary.is_file() and marker.is_file() and marker.read_text().strip() == info["sha256"]:
        return binary, version
    log(f"downloading the AppMonkey engine {version} ({plat})")
    with tempfile.TemporaryDirectory(dir=cache_dir if cache_dir.is_dir() else None) as tmp:
        archive = Path(tmp) / "engine.tar.gz"
        digest = hashlib.sha256()
        with _open(f"{server.rstrip('/')}/v1/engine/{version}/{plat}", token, timeout) as resp, open(archive, "wb") as f:
            while chunk := resp.read(1 << 20):
                digest.update(chunk)
                f.write(chunk)
        if digest.hexdigest() != info["sha256"]:
            raise FetchError("the downloaded engine does not match its checksum; not running it")
        shutil.rmtree(cache_dir / "engine", ignore_errors=True)  # only one engine version stays cached
        staged = Path(tmp) / "engine"
        _extract(archive, staged)
        home.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(staged), str(home))
    marker.write_text(info["sha256"] + "\n")
    return binary, version
