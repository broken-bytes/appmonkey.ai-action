"""The run's context, from platform-neutral APPMONKEY_* variables only.

The platform wrappers (github/run.sh, gitlab/run.sh, bitrise/step.sh, xcode-cloud/ci_post_clone.sh) translate their
CI's variables into these; nothing in the shared runner reads GITHUB_*, CI_* or BITRISE_* itself.

  APPMONKEY_PROVIDER        github | gitlab
  APPMONKEY_FORGE_URL       https://github.com, https://gitlab.example.com
  APPMONKEY_REPOSITORY      owner/name (GitHub) or group/sub/project (GitLab)
  APPMONKEY_EVENT           review (a pull/merge request) | baseline (a push to the default branch)
  APPMONKEY_PR_NUMBER       PR number / MR iid (review)
  APPMONKEY_PR_TITLE, APPMONKEY_PR_AUTHOR
  APPMONKEY_BASE_SHA        the target branch's commit (review)
  APPMONKEY_BASE_REF        the target branch's name (review)
  APPMONKEY_HEAD_SHA        the commit to analyse
  APPMONKEY_HEAD_REF        its branch
  APPMONKEY_DEFAULT_BRANCH
  APPMONKEY_FORK            true when the change comes from a fork (then nothing is uploaded: no trusted token)
  APPMONKEY_SERVER          the AppMonkey cloud, e.g. https://api.appmonkey.ai
  APPMONKEY_ID_TOKEN        the CI's OIDC token for the AppMonkey audience (proves which repository is uploading)
  APPMONKEY_TOKEN           CIs without OIDC (Bitrise, Xcode Cloud): the repository's upload token (am_..., created on
                            the dashboard's organisation settings page); used only when there is no APPMONKEY_ID_TOKEN
"""

from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
EVENTS = ("review", "baseline")
PROVIDERS = ("github", "gitlab")


class ContextError(ValueError):
    pass


@dataclass
class Context:
    provider: str
    forge_url: str
    repository: str
    event: str
    head_sha: str
    head_ref: str | None = None
    base_sha: str | None = None
    base_ref: str | None = None
    pr_number: int | None = None
    pr_title: str | None = None
    pr_author: str | None = None
    default_branch: str | None = None
    fork: bool = False
    server: str | None = None
    id_token: str | None = None
    token: str | None = None  # APPMONKEY_TOKEN: an upload token, for CIs without OIDC

    @property
    def auth_token(self) -> str | None:
        """What the upload is authenticated with: the OIDC token, else the upload token."""
        return self.id_token or self.token

    def public(self) -> dict:
        """Everything but the tokens (goes into the bundle and the logs)."""
        d = asdict(self)
        d.pop("id_token")
        d.pop("token")
        return d


def _get(env, name: str) -> str | None:
    v = (env.get(f"APPMONKEY_{name}") or "").strip()
    return v or None


def from_env(env=None, event: str | None = None) -> Context:
    """The context from APPMONKEY_* variables; ``event`` overrides APPMONKEY_EVENT. Raises ContextError."""
    env = os.environ if env is None else env
    provider = (_get(env, "PROVIDER") or "").lower()
    if provider not in PROVIDERS:
        raise ContextError(f"APPMONKEY_PROVIDER must be one of {', '.join(PROVIDERS)} (got {provider or 'nothing'})")
    event = event or _get(env, "EVENT")
    if event not in EVENTS:
        raise ContextError(f"APPMONKEY_EVENT must be one of {', '.join(EVENTS)} (got {event or 'nothing'})")
    repository = _get(env, "REPOSITORY")
    if not repository or not re.fullmatch(r"[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)+", repository):
        raise ContextError(f"APPMONKEY_REPOSITORY must look like owner/name (got {repository or 'nothing'})")
    head = (_get(env, "HEAD_SHA") or "").lower()
    if not SHA_RE.match(head):
        raise ContextError("APPMONKEY_HEAD_SHA must be a full 40-character commit sha")
    ctx = Context(
        provider=provider,
        forge_url=(_get(env, "FORGE_URL") or ("https://github.com" if provider == "github" else "https://gitlab.com"))
        .rstrip("/"),
        repository=repository,
        event=event,
        head_sha=head,
        head_ref=_get(env, "HEAD_REF"),
        default_branch=_get(env, "DEFAULT_BRANCH"),
        fork=(_get(env, "FORK") or "").lower() in ("1", "true", "yes"),
        server=(_get(env, "SERVER") or "").rstrip("/") or None,
        id_token=_get(env, "ID_TOKEN"),
        token=_get(env, "TOKEN"),
    )
    if event == "review":
        base = (_get(env, "BASE_SHA") or "").lower()
        if not SHA_RE.match(base):
            raise ContextError("a review needs APPMONKEY_BASE_SHA (the target branch's commit, 40 characters)")
        number = _get(env, "PR_NUMBER")
        if not number or not number.isdigit():
            raise ContextError("a review needs APPMONKEY_PR_NUMBER")
        ctx.base_sha, ctx.base_ref, ctx.pr_number = base, _get(env, "BASE_REF"), int(number)
        ctx.pr_title, ctx.pr_author = _get(env, "PR_TITLE"), _get(env, "PR_AUTHOR")
    return ctx
