"""The run bundle: everything the cloud needs to finish a review without touching the repository.

schema "appmonkey.run-bundle/1" (docs/run-bundle-v1.md):
  {"schema", "kind": "review" | "baseline", "created_at", "runner": {"version"}, "engine": {"version", "source"},
   "context": {provider, forge_url, repository, event, head_sha, base_sha, ...},           (never the token)
   "change": {"base" (merge base), "head", "files": [...], "deleted": [...]},             (review only)
   "engine_results": {"analyze": {...}, "suggest": {...}}  (review)  or  {discover, analyze, ...} (baseline),
   "review_instructions": "..."  (review, optional: .appmonkey/review.md at context.base_sha, <= 8 KB),
   "quality": {"coverage": {...}, "tests": {...}}  (optional: the CI's own test and coverage reports, reports.py),
   "warnings": [...]}
"""

from __future__ import annotations

import datetime as dt
import gzip
import json
import subprocess
from pathlib import Path

from . import __version__

SCHEMA = "appmonkey.run-bundle/1"
MAX_BYTES = 25_000_000  # uncompressed; above this, file contents are dropped (largest first)
INSTRUCTIONS_FILE = ".appmonkey/review.md"
MAX_INSTRUCTIONS_BYTES = 8192  # UTF-8; the cloud caps the field the same way


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def build(ctx, kind: str, engine_results: dict, change: dict | None = None, engine_version: str | None = None,
          engine_source: str | None = None, warnings: list[str] | None = None,
          review_instructions: str | None = None, quality: dict | None = None) -> dict:
    doc = {"schema": SCHEMA, "kind": kind, "created_at": now(),
           "runner": {"version": __version__},
           "engine": {"version": engine_version, "source": engine_source},
           "context": ctx.public(), "engine_results": engine_results, "warnings": list(warnings or [])}
    if change is not None:
        doc["change"] = change
    if review_instructions:
        doc["review_instructions"] = review_instructions
    if quality:
        doc["quality"] = quality
    if left_out := drop_raw_graph(engine_results):
        doc["warnings"].append(f"the code graph's raw nodes and relationships ({left_out:,}) stayed in the CI; "
                               "analyze.result.graph and graph_insights summarise them")
    return shrink(doc)


RAW_GRAPH_KEYS = ("nodes", "relationships")


def drop_raw_graph(engine_results: dict) -> int:
    """Empties the code graph's raw nodes and relationships (analyze.result.adapters[].nodes / .relationships) and
    returns how many entries were left out. They are nearly all of a large app's bundle (about 100 MB of 116 MB for
    a 4,600-file iOS app, over the cloud's limit) and the cloud reads none of them: it uses the counts in
    analyze.result.graph and the engine's graph_insights, and the dashboard never loads them. The engine keeps its own
    copy in its state directory (the CI cache), so the next run is still incremental."""
    adapters = ((engine_results.get("analyze") or {}).get("result") or {}).get("adapters")
    left_out = 0
    for a in adapters if isinstance(adapters, list) else []:
        for key in RAW_GRAPH_KEYS if isinstance(a, dict) else ():
            if isinstance(a.get(key), list) and a[key]:
                left_out += len(a[key])
                a[key] = []
    return left_out


def cap_instructions(text: str) -> tuple[str, bool]:
    """(text cut to MAX_INSTRUCTIONS_BYTES of UTF-8, at a line end when possible; whether it was cut)."""
    data = text.encode("utf-8", "replace")
    if len(data) <= MAX_INSTRUCTIONS_BYTES:
        return text, False
    cut = data[:MAX_INSTRUCTIONS_BYTES]
    if (nl := cut.rfind(b"\n")) >= MAX_INSTRUCTIONS_BYTES // 2:
        cut = cut[:nl + 1]
    return cut.decode("utf-8", "ignore"), True


def review_instructions(repo: Path, base_sha: str) -> tuple[str | None, bool]:
    """(the team's .appmonkey/review.md at ``base_sha``, the PR's target branch, capped; whether it was cut).
    Never read from the head or the working tree: a pull request can't change the rules it is reviewed by.
    (None, False) without the file."""
    try:
        res = subprocess.run(["git", "-C", str(repo), "cat-file", "blob", f"{base_sha}:{INSTRUCTIONS_FILE}"],
                             capture_output=True, timeout=120)
    except subprocess.TimeoutExpired:
        return None, False
    text = res.stdout.decode("utf-8", "replace") if res.returncode == 0 else ""
    if not text.strip():
        return None, False
    return cap_instructions(text)


def shrink(doc: dict) -> dict:
    """Keeps the bundle under MAX_BYTES by dropping file contents (the cloud can still read diffs and engine
    results; it notes the dropped files)."""
    size = len(json.dumps(doc))
    if size <= MAX_BYTES or "change" not in doc:
        return doc
    files = sorted((f for f in doc["change"]["files"] if f.get("content")), key=lambda f: -len(f["content"]))
    for f in files:
        size -= len(json.dumps(f["content"])) + len(json.dumps(f.get("base_content") or ""))
        f["content"] = None
        f.pop("base_content", None)  # without the head version a build file can't be compared
        f["content_dropped"] = True
        if size <= MAX_BYTES:
            break
    doc["warnings"].append("file contents were left out to keep the bundle under the size limit")
    return doc


def encode(doc: dict) -> bytes:
    return gzip.compress(json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def write(doc: dict, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


_SOURCE: list[str] = []  # where the engine came from (set by the CLI after engine_fetch.ensure)


def set_engine_source(source: str) -> None:
    _SOURCE[:] = [source]


def engine_source() -> str | None:
    return _SOURCE[0] if _SOURCE else None
