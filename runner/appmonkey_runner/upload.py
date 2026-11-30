"""Uploads a run bundle to the AppMonkey cloud: POST <server>/v1/runs, gzip JSON, authenticated with the CI's OIDC
token (no stored secret; the token says which repository and workflow sent it) or, on CIs without OIDC, the
repository's upload token (APPMONKEY_TOKEN, am_...). The token only ever goes into the Authorization header: it is
never logged, never put in the bundle, and removed from error messages."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

from .bundle import SCHEMA, encode

RETRY_STATUSES = (408, 425, 429, 500, 502, 503, 504)


class UploadError(RuntimeError):
    pass


class Refused(UploadError):
    """The cloud refused the run (e.g. no baseline yet): retrying or analysing would not help."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _redact(text: str, token: str | None) -> str:
    return text.replace(token, "***") if token else text


def preflight(server: str, token: str, kind: str, context: dict, timeout: int = 20) -> dict | None:
    """Asks the cloud before analysing whether it would accept this run: POST <server>/v1/runs/preflight. Returns its
    answer, or None when it could not be asked (network error, an older cloud without the endpoint): the run then goes
    ahead and the upload decides. Raises Refused for 409 (no baseline yet), 422 (not the default branch), 401 / 403."""
    body = json.dumps({"kind": kind, "context": context}).encode()
    req = urllib.request.Request(
        f"{server.rstrip('/')}/v1/runs/preflight", data=body, method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                 "User-Agent": "appmonkey-ci-runner"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 409, 422):
            raw = e.read()[:2000].decode("utf-8", "replace")
            try:
                message = json.loads(raw).get("error") or raw
            except ValueError:
                message = raw
            raise Refused(e.code, _redact(str(message), token)) from None
        return None
    except (urllib.error.URLError, TimeoutError, ValueError):
        return None


def upload(server: str, token: str, doc: dict, attempts: int = 4, timeout: int = 120) -> dict:
    """The cloud's answer ({"run": id, "url": ...}). Raises UploadError."""
    body = encode(doc)
    req = urllib.request.Request(
        f"{server.rstrip('/')}/v1/runs", data=body, method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Content-Encoding": "gzip",
                 "X-AppMonkey-Schema": SCHEMA, "User-Agent": f"appmonkey-ci-runner/{doc['runner']['version']}"})
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            detail = _redact(e.read()[:500].decode("utf-8", "replace"), token)
            if e.code not in RETRY_STATUSES or attempt == attempts:
                raise UploadError(f"upload failed: HTTP {e.code} {detail}") from None
            wait = float(e.headers.get("Retry-After") or 2 ** attempt)
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt == attempts:
                raise UploadError(f"upload failed: {_redact(str(e), token)}") from None
            wait = 2 ** attempt
        time.sleep(min(wait, 60))
    raise UploadError("upload failed")
