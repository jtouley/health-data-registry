"""Branch hygiene: archive-tag, verify, then delete finished and inactive branches (issue #67).

Usage (from .github/workflows/branch-hygiene.yml; GH_TOKEN in the environment):
  python scripts/branch_hygiene.py run --repo OWNER/NAME [--dry-run] --report report.md --changes changes.md
  python scripts/branch_hygiene.py pr-closed --repo OWNER/NAME --branch B --sha SHA --pr N [--merged] --report r.md

`run` (the daily sweep, live unless --dry-run) reads every branch and decides to keep, archive or purge it.

Never touched: the default branch; a branch that is protected, by branch protection or by a ruleset that
restricts deletion (checked through the API for each branch, never assumed); the head or base of an open pull
request from this repository, and the pre-pr/<head> twin of an open pull request's head; dependabot/*; the
`keep` list in config/branch_keep.yaml; a name outside [A-Za-z0-9._/-]; and any branch pushed to or committed to
in the last 24 hours. A branch that is the base of an open pull request from a fork is not deleted either: it is
reported for a maintainer, so an outsider's pull request can't keep a branch silently. Open pull requests are
checked again right before each delete.

Archived (in this order): a CI probe branch (the `probes` patterns); a pre-pr/* or wip/* branch whose head
commit belongs only to closed pull requests (merged or abandoned); any branch with no push and no commit for
7 days. Purged: the `purge` list, deleted with no tag because its content must not stay in the repo (the
protections and the 24-hour rule still apply). One run deletes at most MAX_DELETES branches, purges first;
the rest wait for the next run. A run that GitHub rate-limits stops deleting and leaves the rest too.

Archiving a branch: create the annotated tag archive/<branch>/<YYYY-MM-DD> at its head (or reuse that tag; a
tag is never moved; if it already holds another commit, the tag is archive/<branch>/<YYYY-MM-DD>-<12-hex sha>),
read the tag back (and again, after short waits, if GitHub doesn't show a tag it just made yet) and check that it
resolves to the head, re-read the branch, its protection and its open pull requests, check it has not moved, and
only then delete it. A branch whose tag can't be verified, or that moved, became protected or gained an open pull
request, is reported and never deleted. Every step is idempotent.

`pr-closed` runs when a pull request closes: when it merged, it tags the head (the repository auto-deletes the
branch); either way it archives the pull request's pre-pr/<branch> twin, if the twin's head is the pull
request's head or an ancestor of it, and no other open pull request holds it. Every protection above applies,
the 24-hour rule included: a twin pushed to or committed to in the last 24 hours is left for the daily sweep,
which archives it once it is older (its pull request is closed).

Reports are Markdown (the tracking issue, the job summary): branch names are limited to [A-Za-z0-9._/-] and
free text loses backticks, @ and angle brackets, so a report can't format the issue or mention anyone.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import yaml

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = ROOT / "config" / "branch_keep.yaml"
INACTIVE = timedelta(days=7)
FRESH = timedelta(hours=24)
TWIN = "pre-pr/"
# Branch names this tool will act on: plain characters only, so a name is safe in a tag name, a URL path and
# a report. Any other name is kept and reported.
SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
SHA = re.compile(r"[0-9a-f]{40}")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
MAX_REPORT = 60_000  # GitHub caps an issue body at 65,536 characters
MAX_TAG_DEPTH = 5
GONE = "gone"  # check_deletable: the branch no longer exists
# At most this many branches deleted (archived or purged) per run, so one run's blast radius is small and a run
# stays well under GITHUB_TOKEN's 1,000 requests an hour and the limit on content-creating requests.
MAX_DELETES = 25
PAUSE = 2.0  # seconds between deletes in a live run (content-creating requests are limited per minute)
# GitHub's API can answer 404 for a ref it created a moment ago (a read served before the write reaches it): every
# merged pull request's run from 9 to 11 Dec 2026 created its tag and then failed to read it back. So a tag this
# run created (or found created meanwhile) is read back again after each of these waits (seconds, 15 in all, each
# above 0; a test checks) before it counts as missing.
READ_BACK_WAITS = (1.0, 2.0, 4.0, 8.0)
BODY_PEEK = 2048  # bytes of a refusal's body read to tell a secondary rate limit from a permission error
# A probe pattern with a glob must not match any of these ordinary names.
ORDINARY = ("main", "a", "x/y", "feat/x", "fix/x", "wip/x", "claude/x", "pre-pr/x", "pre-pr/feat/x", "ci/x")
GLOB = re.compile(r"[*?\[]")


class ApiError(Exception):
    """A GitHub API call that did not succeed; `status` is the HTTP status (0 when no response came)."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def rate_limited(status: int, headers: Any, body: str = "") -> bool:
    """True when a refusal is GitHub's rate limit (primary or secondary), not a permission error. A secondary
    limit can come back as a 403 with neither header, saying so only in its body ("secondary rate limit")."""
    if status == 429:
        return True
    return status == 403 and (
        headers.get("x-ratelimit-remaining") == "0"
        or headers.get("retry-after") is not None
        or "rate limit" in body.lower()
    )


def error_body(e: urllib.error.HTTPError) -> str:
    """The start of a refusal's body, for rate_limited; empty when it can't be read."""
    try:
        return e.read(BODY_PEEK).decode("utf-8", "replace")
    except (OSError, ValueError, AttributeError):
        return ""


class Api(Protocol):
    def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        """Call the API at `path` (starting with /) and return the decoded JSON (None for an empty body)."""
        ...


class GitHubApi:
    """The GitHub REST API over HTTPS with a token. Tests use a fake with the same `request` method."""

    def __init__(self, token: str, base: str = "https://api.github.com") -> None:
        if not base.startswith("https://"):
            raise ValueError("the GitHub API URL must use HTTPS")
        if not token:
            raise ValueError("no token: set GH_TOKEN")
        self.base = base.rstrip("/")
        self.token = token
        self.rate_limited = False  # set once GitHub rate-limits a call; apply() then stops deleting

    def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:  # pragma: no mutate
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(  # noqa: S310 - the base URL is checked to be HTTPS above
            self.base + path,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "branch-hygiene",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - HTTPS only, see above
                raw = resp.read()
        except urllib.error.HTTPError as e:
            limited = rate_limited(e.code, e.headers, error_body(e))
            if limited:
                self.rate_limited = True
            # Say so when it is the rate limit: a bare 403 reads like a missing permission.
            why = " (GitHub rate limit)" if limited else ""
            raise ApiError(e.code, f"{method} {path}: HTTP {e.code}{why}") from None
        except urllib.error.URLError as e:
            raise ApiError(0, f"{method} {path}: {e.reason}") from None
        except OSError as e:  # a read timeout or a dropped connection while reading the body
            raise ApiError(0, f"{method} {path}: {type(e).__name__}") from None
        return json.loads(raw) if raw else None


def q(name: str) -> str:
    """A ref name as a URL path segment (slashes kept, everything else quoted)."""
    return urllib.parse.quote(name, safe="/")


MAX_PAGES = 50  # 5,000 items: far more branches or pull requests than this repository has


def get_all(api: Api, path: str) -> list[Any]:
    """Every item of a paged list endpoint, 100 per page. A list longer than MAX_PAGES pages is an error, so a
    misbehaving API can't keep a run paging forever."""
    items: list[Any] = []
    sep = "&" if "?" in path else "?"
    for page in range(1, MAX_PAGES + 1):
        batch = api.request("GET", f"{path}{sep}per_page=100&page={page}")
        items.extend(batch)
        if len(batch) < 100:
            return items
    raise ApiError(0, f"GET {path}: more than {MAX_PAGES} pages")


def safe_name(name: str) -> bool:
    """True for a branch name this tool will act on (and write into a tag name and a report)."""
    return (
        SAFE_NAME.fullmatch(name) is not None
        and ".." not in name
        and "//" not in name
        and "/." not in name
        and not name.endswith((".", "/", ".lock"))
    )


def plain(text: str) -> str:
    """Free text (a reason or an error) on one line, with nothing that could format a report or mention."""
    return re.sub(r"[\r\n`@<>]|::", " ", text)[:300]


def shown(name: str) -> str:
    """A name as it may appear in a report: unsafe characters replaced, cut short."""
    return re.sub(r"[^A-Za-z0-9._/-]", "?", name)[:100]


def probe_pattern_ok(name: str) -> bool:
    """A probe pattern is an exact name, or a glob that names a probe after a fixed first path segment and that
    matches none of the ORDINARY names. A probe is archived after 24 hours, not 7 days, so a wide pattern would
    turn the 7-day rule into a 24-hour one for a whole namespace."""
    first = GLOB.search(name)
    if first is None:
        return True
    prefix = name[: first.start()]
    return (
        "probe" in name
        and "/" in prefix
        and not prefix.endswith("/")
        and not any(fnmatch.fnmatchcase(o, name) for o in ORDINARY)
    )


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


@dataclass(frozen=True)
class Config:
    keep: dict[str, str]  # glob -> reason
    purge: dict[str, str]  # exact name -> reason
    probes: dict[str, str]  # glob -> reason

    def kept_by(self, name: str) -> str | None:
        return next((r for p, r in self.keep.items() if fnmatch.fnmatchcase(name, p)), None)

    def probe(self, name: str) -> str | None:
        return next((r for p, r in self.probes.items() if fnmatch.fnmatchcase(name, p)), None)


SECTIONS = ("keep", "purge", "probes")


def load_config(path: Path) -> Config:
    """config/branch_keep.yaml. Strict: known lists only, every entry has a name and a reason, purge names exact."""
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict) or set(data) - set(SECTIONS):
        raise ValueError(f"{path}: only the lists {', '.join(SECTIONS)} are allowed")
    out: dict[str, dict[str, str]] = {s: {} for s in SECTIONS}
    for section in SECTIONS:
        for entry in data.get(section) or []:
            if not isinstance(entry, dict) or not entry.get("name") or not entry.get("reason"):
                raise ValueError(f"{path}: each `{section}` entry needs a name and a reason")
            name = str(entry["name"])
            if section == "purge" and not safe_name(name):
                raise ValueError(f"{path}: purge entry {shown(name)!r} is not a plain branch name")
            if section == "probes" and not probe_pattern_ok(name):
                raise ValueError(
                    f"{path}: probe pattern {name!r} is too wide: give it a fixed prefix past the first `/`,"
                    " and the word probe"
                )
            out[section][name] = str(entry["reason"])
    return Config(keep=out["keep"], purge=out["purge"], probes=out["probes"])


@dataclass(frozen=True)
class RepoState:
    default_branch: str
    open_heads: frozenset[str]  # head branches of open pull requests from this repository
    open_bases: frozenset[str]  # base branches of open pull requests from this repository
    fork_bases: dict[str, int]  # base branch -> an open pull request into it from a fork


@dataclass(frozen=True)
class Decision:
    branch: str
    sha: str
    action: str  # keep | archive | purge | hold (would be deleted, but a maintainer must decide)
    reason: str
    committed_at: str = ""
    author: str = ""
    subject: str = ""


@dataclass(frozen=True)
class Outcome:
    branch: str
    action: str  # archived | purged | tagged | failed | kept | deferred | would-archive | would-purge
    detail: str
    tag: str = ""


def from_here(pull: dict[str, Any], repo: str) -> bool:
    """True when a pull request's head branch is in this repository (a deleted fork's head repo is None)."""
    head_repo = pull["head"].get("repo") or {}
    return bool(head_repo.get("full_name") == repo)


def read_state(api: Api, repo: str) -> RepoState:
    """The default branch and the open pull requests. A fork's head branch name says nothing about ours, so only
    pull requests from this repository protect a branch by name."""
    default = api.request("GET", f"/repos/{repo}")["default_branch"]
    pulls = get_all(api, f"/repos/{repo}/pulls?state=open")
    ours = [p for p in pulls if from_here(p, repo)]
    forks = [p for p in pulls if not from_here(p, repo)]
    return RepoState(
        default_branch=str(default),
        open_heads=frozenset(str(p["head"]["ref"]) for p in ours),
        open_bases=frozenset(str(p["base"]["ref"]) for p in ours),
        fork_bases={
            str(p["base"]["ref"]): int(p["number"]) for p in sorted(forks, key=lambda p: -int(p["number"]))
        },
    )


def exclusion(name: str, protected: bool, state: RepoState, cfg: Config) -> str | None:
    """Why a branch is never touched, or None. Checked before anything else, the purge list included."""
    if name == state.default_branch:
        return "default branch"
    if protected:
        return "protected branch"
    if name in state.open_heads:
        return "has an open pull request"
    if name in state.open_bases:
        return "base of an open pull request"
    if name.startswith(TWIN) and name[len(TWIN) :] in state.open_heads:
        return "pre-pr twin of an open pull request"
    if name.startswith("dependabot/"):
        return "dependabot branch"
    kept = cfg.kept_by(name)
    if kept is not None:
        return f"keep list: {kept}"
    if not safe_name(name):
        return "unusual branch name: left for a maintainer"
    return None


def deletion_rules(api: Api, repo: str, branch: str) -> str | None:
    """Why a ruleset forbids deleting the branch, or None. An unreadable answer counts as forbidden."""
    try:
        rules = api.request("GET", f"/repos/{repo}/rules/branches/{q(branch)}")
    except ApiError as e:
        return f"could not read the rulesets for the branch ({e})"
    if any(r.get("type") == "deletion" for r in rules):
        return "a ruleset forbids deleting it"
    return None


def open_pull(api: Api, repo: str, branch: str) -> str | None:
    """Why an open pull request now uses the branch (as head, as base, or its pre-pr/ twin's head), or None."""
    owner = repo.split("/")[0]
    heads = [branch] + ([branch[len(TWIN) :]] if branch.startswith(TWIN) else [])
    for h in heads:
        if api.request("GET", f"/repos/{repo}/pulls?state=open&head={q(owner)}:{q(h)}&per_page=1"):
            return "an open pull request uses it now" if h == branch else "its pull request is open again"
    if api.request("GET", f"/repos/{repo}/pulls?state=open&base={q(branch)}&per_page=1"):
        return "it is now the base of an open pull request"
    return None


def check_deletable(api: Api, repo: str, branch: str, sha: str) -> str | None:
    """Right before a delete: None when the branch still points at `sha`, nothing protects it and no open pull
    request uses it; GONE when it no longer exists; otherwise why it must be kept. Every error keeps the branch.

    The REST API has no compare-and-delete, so a push in the moment between this check and the delete is lost
    with the branch; the 24-hour rule makes that unlikely."""
    try:
        b = api.request("GET", f"/repos/{repo}/branches/{q(branch)}")
    except ApiError as e:
        return GONE if e.status == 404 else f"could not read the branch ({e})"
    if b.get("protected"):
        return "the branch is protected"
    head = str(b["commit"]["sha"])
    if head != sha:
        return f"the branch moved to {head}; kept"
    try:
        why = open_pull(api, repo, branch)
    except ApiError as e:
        return f"could not read its open pull requests ({e})"
    return why or deletion_rules(api, repo, branch)


def commit_info(api: Api, repo: str, sha: str) -> dict[str, str]:
    commit = api.request("GET", f"/repos/{repo}/commits/{sha}")["commit"]
    return {
        "committed_at": str(commit["committer"]["date"]),
        "author": str(commit["author"]["name"]),
        "subject": str(commit["message"]).split("\n", 1)[0][:200],
    }


def last_push(api: Api, repo: str, branch: str) -> datetime | None:
    """When the branch was last pushed to, created or moved (repository activity), or None if never recorded."""
    ref = urllib.parse.quote(f"refs/heads/{branch}", safe="")
    items = api.request("GET", f"/repos/{repo}/activity?ref={ref}&per_page=1&direction=desc")
    return parse_time(str(items[0]["timestamp"])) if items else None


def activity(api: Api, repo: str, branch: str, sha: str) -> tuple[dict[str, str], datetime]:
    """The head commit's details (date cut to the day) and the later of its commit time and the last push."""
    info = commit_info(api, repo, sha)
    pushed = last_push(api, repo, branch)
    active = max(t for t in (parse_time(info["committed_at"]), pushed) if t is not None)
    info["committed_at"] = info["committed_at"][:10]
    return info, active


def closed_pr(api: Api, repo: str, branch: str, sha: str) -> tuple[int, bool] | None:
    """(number, merged) of the latest pull request this commit belongs to, if it belongs to no open one.

    GET /commits/{sha}/pulls lists open and merged pull requests only, for a commit not on the default branch,
    so pull requests closed without merging are found by head branch: the branch itself and, for a pre-pr/
    twin, the branch it shadows, where the pull request's last head is this commit."""
    pulls = {int(p["number"]): p for p in api.request("GET", f"/repos/{repo}/commits/{sha}/pulls")}
    owner = repo.split("/")[0]
    for h in [branch] + ([branch[len(TWIN) :]] if branch.startswith(TWIN) else []):
        for p in get_all(api, f"/repos/{repo}/pulls?state=closed&head={q(owner)}:{q(h)}"):
            if str(p["head"]["sha"]) == sha:
                pulls[int(p["number"])] = p
    if not pulls or any(p.get("state") != "closed" for p in pulls.values()):
        return None
    last = pulls[max(pulls)]
    return int(last["number"]), bool(last.get("merged_at"))


def decide(
    api: Api, repo: str, branch: dict[str, Any], state: RepoState, cfg: Config, now: datetime
) -> Decision:
    d = classify(api, repo, branch, state, cfg, now)
    fork_pr = state.fork_bases.get(d.branch)
    if d.action in ("archive", "purge") and fork_pr is not None:
        reason = f"base of open pull request #{fork_pr} from a fork; a maintainer decides ({d.reason})"
        return Decision(d.branch, d.sha, "hold", reason, d.committed_at, d.author, d.subject)
    return d


def classify(
    api: Api, repo: str, branch: dict[str, Any], state: RepoState, cfg: Config, now: datetime
) -> Decision:
    name = str(branch["name"])
    sha = str(branch["commit"]["sha"])
    reason = exclusion(name, bool(branch.get("protected")), state, cfg)
    if reason is not None:
        return Decision(name, sha, "keep", reason)
    try:
        info, active = activity(api, repo, name, sha)
    except ApiError as e:
        return Decision(name, sha, "keep", f"could not read its last commit or push, so kept ({e})")
    if active > now - FRESH:
        return Decision(name, sha, "keep", "active in the last 24 hours", **info)
    if name in cfg.purge:
        return Decision(name, sha, "purge", f"purge list: {cfg.purge[name]}", **info)
    probe = cfg.probe(name)
    if probe is not None:
        return Decision(name, sha, "archive", f"CI probe branch ({probe})", **info)
    if name.startswith((TWIN, "wip/")):
        try:
            pr = closed_pr(api, repo, name, sha)
        except ApiError as e:
            return Decision(name, sha, "keep", f"could not read its pull requests, so kept ({e})", **info)
        if pr is not None:
            how = "merged" if pr[1] else "closed without merging"
            return Decision(name, sha, "archive", f"its pull request #{pr[0]} was {how}", **info)
    if active < now - INACTIVE:
        return Decision(name, sha, "archive", f"no push or commit since {active.date().isoformat()}", **info)
    return Decision(name, sha, "keep", f"active: last push or commit {active.date().isoformat()}", **info)


def plan(api: Api, repo: str, cfg: Config, now: datetime) -> list[Decision]:
    state = read_state(api, repo)
    branches = get_all(api, f"/repos/{repo}/branches")
    return [decide(api, repo, b, state, cfg, now) for b in sorted(branches, key=lambda b: str(b["name"]))]


def tag_name(branch: str, day: str) -> str:
    return f"archive/{branch}/{day}"


def peel(api: Api, repo: str, tag: str) -> str | None:
    """The commit a tag resolves to, or None when the tag does not exist."""
    try:
        obj = api.request("GET", f"/repos/{repo}/git/ref/tags/{q(tag)}")["object"]
    except ApiError as e:
        if e.status == 404:
            return None
        raise
    for _ in range(MAX_TAG_DEPTH):
        if obj["type"] == "commit":
            return str(obj["sha"])
        if obj["type"] != "tag":
            raise ApiError(0, f"tag {tag} points at a {obj['type']}, not a commit")
        obj = api.request("GET", f"/repos/{repo}/git/tags/{obj['sha']}")["object"]
    raise ApiError(0, f"tag {tag} is nested too deeply")


def free_tag(api: Api, repo: str, branch: str, day: str, sha: str) -> str:
    """archive/<branch>/<day>, or with -<12-hex sha> added when that tag already holds another commit (a reused
    branch name, or a restored branch archived again the same day). Never moves a tag."""
    tag = tag_name(branch, day)
    got = peel(api, repo, tag)
    return tag if got in (None, sha) else f"{tag}-{sha[:12]}"


def read_back(api: Api, repo: str, tag: str, wait: Callable[[float], None]) -> str | None:
    """The commit a tag this run just created resolves to. A 404 (for the ref, or for the tag object it names)
    is read again after each of READ_BACK_WAITS, since GitHub can serve a read before its own write. None only
    when the ref is still missing after the last wait; a tag object still missing then is raised, as is any
    other error."""
    got = None
    delays = (0.0, *READ_BACK_WAITS)
    for i, delay in enumerate(delays):
        if delay:
            wait(delay)
        try:
            got = peel(api, repo, tag)
        except ApiError as e:
            if e.status != 404 or i == len(delays) - 1:
                raise
        if got is not None:
            break
    return got


def ensure_tag(
    api: Api, repo: str, tag: str, sha: str, message: str, wait: Callable[[float], None] | None = None
) -> str | None:
    """Create the annotated tag at `sha` unless it exists, then verify it resolves to `sha` (read_back allows for
    GitHub's lag in showing a ref it just created).

    Returns None when the tag is in place and verified, else why not (in plain words). Never moves a tag.
    """
    refused: ApiError | None = None
    try:
        if peel(api, repo, tag) is None:
            obj = api.request(
                "POST",
                f"/repos/{repo}/git/tags",
                {"tag": tag, "message": message, "object": sha, "type": "commit"},
            )
            try:
                api.request("POST", f"/repos/{repo}/git/refs", {"ref": f"refs/tags/{tag}", "sha": obj["sha"]})
            except ApiError as e:
                if e.status != 422:  # 422: the ref appeared meanwhile, or was refused; read_back decides
                    raise
                refused = e
            got = read_back(api, repo, tag, wait or time.sleep)
            if got is None:
                waited = f"{sum(READ_BACK_WAITS):g} seconds"
                if refused is not None:
                    return (
                        f"GitHub refused the tag {tag} ({refused}) and it was still not found after {waited}"
                    )
                return (
                    f"tag {tag} was created but still not found after waiting {waited}; the branch is kept. "
                    "Check the tag with git ls-remote, then run the job again"
                )
        else:
            got = peel(api, repo, tag)
    except ApiError as e:
        return f"could not create or read the tag {tag} ({e})"
    if got != sha:
        return f"tag {tag} resolves to {got or 'nothing'}, not the branch head {sha}"
    return None


def delete_branch(api: Api, repo: str, d: Decision) -> str | None:
    """Delete the branch if it still points at the planned commit and nothing protects it. None when deleted
    (or already gone), else why it was kept."""
    why = check_deletable(api, repo, d.branch, d.sha)
    if why == GONE:
        return None
    if why is not None:
        return why
    try:
        api.request("DELETE", f"/repos/{repo}/git/refs/heads/{q(d.branch)}")
    except ApiError as e:
        return f"could not delete the branch ({e})"
    return None


def tag_message(d: Decision) -> str:
    return (
        f"Archive of branch {d.branch}\n\n"
        f"Last commit: {d.sha} {d.subject}\n"
        f"Author: {d.author}, committed {d.committed_at}\n"
        f"Reason: {d.reason}\n"
    )


def tag_and_check(
    api: Api, repo: str, branch: str, sha: str, day: str, message: str
) -> tuple[str, str | None]:
    """(tag, None) once a free archive tag holds `sha` and is verified, else (tag, why not)."""
    try:
        tag = free_tag(api, repo, branch, day, sha)
    except ApiError as e:
        tag = tag_name(branch, day)
        return tag, f"could not create or read the tag {tag} ({e})"
    return tag, ensure_tag(api, repo, tag, sha, message)


def archive(api: Api, repo: str, d: Decision, day: str) -> Outcome:
    """Tag, verify the tag, then delete. Any failure keeps the branch and says why."""
    tag, err = tag_and_check(api, repo, d.branch, d.sha, day, tag_message(d))
    if err is None:
        err = delete_branch(api, repo, d)
    return Outcome(d.branch, "failed" if err else "archived", err or d.reason, tag)


def older_tags(api: Api, repo: str, branch: str) -> str:
    """For a purged branch: the archive tags that still hold it (the purge removes only the branch)."""
    try:
        refs = api.request("GET", f"/repos/{repo}/git/matching-refs/tags/archive/{q(branch)}/")
    except ApiError as e:
        return f"; could not list its older archive tags ({e})"
    names = [str(r["ref"]).removeprefix("refs/tags/") for r in refs]
    return (
        f"; older archive tags still hold it, for a maintainer to remove: {', '.join(names)}" if names else ""
    )


def purge(api: Api, repo: str, d: Decision) -> Outcome:
    err = delete_branch(api, repo, d)
    if err:
        return Outcome(d.branch, "failed", err)
    return Outcome(d.branch, "purged", d.reason + older_tags(api, repo, d.branch))


def apply(
    api: Api,
    repo: str,
    decisions: list[Decision],
    day: str,
    dry_run: bool,
    *,
    out: list[Outcome] | None = None,
    log: Callable[[Outcome], None] | None = None,
    pause: Callable[[float], None] | None = None,
) -> list[Outcome]:
    """Carry out the plan, purges first, at most MAX_DELETES deletes, stopping if GitHub rate-limits the run.

    Each outcome is appended to `out` and passed to `log` as it happens, so a run that stops on an unexpected
    error still has the record of what it already deleted."""
    out = [] if out is None else out

    def record(o: Outcome) -> None:
        out.append(o)
        if log is not None:
            log(o)

    todo = [d for d in decisions if d.action == "purge"] + [d for d in decisions if d.action == "archive"]
    for d in decisions:
        if d.action == "hold":
            record(Outcome(d.branch, "failed", d.reason))
    for i, d in enumerate(todo):
        if i >= MAX_DELETES:
            record(
                Outcome(
                    d.branch, "deferred", f"left for the next run (at most {MAX_DELETES} a run): {d.reason}"
                )
            )
            continue
        if getattr(api, "rate_limited", False):
            record(Outcome(d.branch, "deferred", f"left for the next run (GitHub rate limit): {d.reason}"))
            continue
        if dry_run:
            if d.action == "archive":
                record(Outcome(d.branch, "would-archive", d.reason, tag_name(d.branch, day)))
            else:
                record(Outcome(d.branch, "would-purge", d.reason))
            continue
        if i and pause is not None:
            pause(PAUSE)
        record(archive(api, repo, d, day) if d.action == "archive" else purge(api, repo, d))
    return out


def with_commit(api: Api, repo: str, branch: str, sha: str, reason: str) -> Decision:
    """A Decision to archive `sha`, with the commit details for the tag message when they can be read."""
    try:
        info = commit_info(api, repo, sha)
        info["committed_at"] = info["committed_at"][:10]
    except ApiError:
        info = {}  # the tag message then lacks the commit details; the tag itself is what matters
    return Decision(branch, sha, "archive", reason, **info)


def pr_closed(
    api: Api, repo: str, branch: str, sha: str, pr: int, merged: bool, cfg: Config, now: datetime
) -> list[Outcome]:
    """A pull request closed: tag its head if it merged, and archive its pre-pr/<branch> twin."""
    day = now.date().isoformat()
    if not safe_name(branch) or SHA.fullmatch(sha) is None:
        return [Outcome(shown(branch), "failed", "unusual branch name or commit id: nothing done")]
    out: list[Outcome] = []
    if merged and branch not in cfg.purge:
        d = with_commit(api, repo, branch, sha, f"merged in pull request #{pr}")
        tag, err = tag_and_check(api, repo, branch, sha, day, tag_message(d))
        out.append(Outcome(branch, "failed" if err else "tagged", err or d.reason, tag))
    if branch.startswith(TWIN):
        return out
    twin = TWIN + branch
    try:
        head = api.request("GET", f"/repos/{repo}/branches/{q(twin)}")
    except ApiError as e:
        if e.status == 404:
            return out
        return [*out, Outcome(twin, "failed", f"could not read the twin branch ({e})")]
    try:
        state = read_state(api, repo)
    except ApiError as e:
        return [*out, Outcome(twin, "failed", f"could not read the open pull requests ({e})")]
    twin_sha = str(head["commit"]["sha"])
    reason = exclusion(twin, bool(head.get("protected")), state, cfg)
    if reason is not None:
        return [*out, Outcome(twin, "kept", reason)]
    try:
        # The twin holds only this pull request's commits when its head is the pull request's head or an
        # ancestor of it, whether the pull request merged or not.
        ours = twin_sha == sha or api.request("GET", f"/repos/{repo}/compare/{twin_sha}...{sha}").get(
            "status"
        ) in ("identical", "ahead")
        others = sorted(
            int(p["number"])
            for p in api.request("GET", f"/repos/{repo}/commits/{twin_sha}/pulls")
            if p.get("state") == "open" and int(p["number"]) != pr
        )
    except ApiError as e:
        return [*out, Outcome(twin, "failed", f"could not read the twin's pull requests ({e})")]
    if not ours:
        return [*out, Outcome(twin, "kept", f"its head is not a commit of pull request #{pr}")]
    if others:
        return [*out, Outcome(twin, "kept", f"its head is also in open pull request #{others[0]}")]
    try:
        info, active = activity(api, repo, twin, twin_sha)
    except ApiError as e:
        return [*out, Outcome(twin, "failed", f"could not read the twin's last commit or push ({e})")]
    if active > now - FRESH:
        return [*out, Outcome(twin, "kept", "active in the last 24 hours; the daily sweep archives it later")]
    how = "merged" if merged else "closed without merging"
    d = Decision(twin, twin_sha, "archive", f"pre-pr twin of pull request #{pr}, {how}", **info)
    return [*out, archive(api, repo, d, day)]


def restore_command(branch: str, tag: str) -> str:
    return (
        f'git fetch origin "refs/tags/{tag}:refs/tags/{tag}" && '
        f'git push origin "refs/tags/{tag}^{{commit}}:refs/heads/{branch}"'
    )


HEADINGS = {
    "archived": "Archived (tagged, verified, then deleted)",
    "purged": "Purged (deleted with no tag)",
    "tagged": "Tagged (merged pull request; GitHub deletes the branch)",
    "failed": "Not deleted: needs a maintainer",
    "deferred": "Left for the next run",
    "kept": "Kept",
    "would-archive": "Would archive (dry run: nothing changed)",
    "would-purge": "Would purge (dry run: nothing changed)",
}


def change_lines(outcomes: list[Outcome]) -> list[str]:
    lines: list[str] = []
    for action, heading in HEADINGS.items():
        rows = [o for o in outcomes if o.action == action]
        if not rows:
            continue
        lines += ["", f"### {heading}", ""]
        for o in rows:
            line = f"- `{shown(o.branch)}`: {plain(o.detail)}"
            if o.tag:
                line += f"; tag `{shown(o.tag)}`"
            lines.append(line)
            if o.action == "archived":
                lines.append(f"  - restore: `{restore_command(o.branch, o.tag)}`")
    return lines[1:]


def changes(outcomes: list[Outcome]) -> str:
    """Markdown for what a run did or would do; empty when nothing."""
    return "\n".join(change_lines(outcomes))


def fit(lines: list[str], budget: int) -> list[str]:
    """As many whole lines as fit in `budget` characters, then a note of how many were left out. Lines are cut
    whole, so no code span or HTML tag is ever left open."""
    used = 0
    for i, line in enumerate(lines):
        used += len(line) + 1
        if used > budget:
            return [
                *lines[:i],
                f"- ... and {len(lines) - i} more lines, cut short; the full list is in the run log",
            ]
    return lines


def counts(outcomes: list[Outcome]) -> str:
    n = {a: sum(o.action == a for o in outcomes) for a in ("archived", "purged", "failed", "deferred")}
    text = f"{n['archived']} archived, {n['purged']} purged, {n['failed']} not deleted (needs a maintainer)"
    return text + (f", {n['deferred']} left for the next run" if n["deferred"] else "")


def unused_keep(cfg: Config, decisions: list[Decision]) -> list[str]:
    """Keep entries that matched no branch: a typo there protects nothing, so the report shows them."""
    return [p for p in cfg.keep if not any(fnmatch.fnmatchcase(d.branch, p) for d in decisions)]


def report(
    decisions: list[Decision],
    outcomes: list[Outcome],
    *,
    dry_run: bool,
    run_url: str,
    day: str,
    unused: list[str] | None = None,
    stopped: str = "",
) -> str:
    mode = "dry run (nothing changed)" if dry_run else "live"
    kept = [d for d in decisions if d.action == "keep"]
    head = [
        f"Branch hygiene, {day}, {mode}. Run: {run_url or '(local)'}",
        "",
        f"{len(decisions)} branches: {counts(outcomes)}, {len(kept)} kept.",
        "",
    ]
    if stopped:
        head += [
            f"**The run stopped early ({plain(stopped)}).** Everything it deleted before stopping is listed below;"
            " the rest is left for the next run.",
            "",
        ]
    if unused:
        head += [
            f"Keep entries that matched no branch (a typo?): {', '.join(f'`{plain(p)}`' for p in unused)}",
            "",
        ]
    head += [
        "How it works and how to restore a branch: `docs/dev/branch-hygiene.md`. The archive tags themselves"
        " (`git ls-remote --tags origin 'archive/*'`) and the run's job summary are the record to restore from."
        " A restore is:",
        "",
        "```bash",
        restore_command("<branch>", "archive/<branch>/<date>"),
        "```",
        "",
    ]
    done = change_lines(outcomes) or ["Nothing to archive or purge today."]
    kept_rows = [f"- `{shown(d.branch)}`: {plain(d.reason)}" for d in kept]
    frame = ["", f"<details><summary>Kept: {len(kept)} branch(es)</summary>", "", "", "</details>"]
    budget = MAX_REPORT - sum(len(x) + 1 for x in head + frame) - 200
    done = fit(done, budget)
    kept_rows = fit(kept_rows, budget - sum(len(x) + 1 for x in done))
    body = [*head, *done, *frame[:3], *kept_rows, *frame[3:]]
    return "\n".join(body) + "\n"


def main(argv: list[str] | None = None, api_factory: Callable[[], Api] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="the daily sweep (live unless --dry-run)")
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--changes", type=Path, required=True, help="write what changed here (empty if nothing)")
    run.add_argument("--run-url", default="")
    pc = sub.add_parser("pr-closed", help="a pull request closed: tag a merged head, archive its pre-pr twin")
    pc.add_argument("--pr", type=int, required=True)
    pc.add_argument("--merged", action="store_true")
    pc.add_argument("--branch", required=True)
    pc.add_argument("--sha", required=True)
    for p in (run, pc):
        p.add_argument("--repo", required=True)
        p.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
        p.add_argument("--report", type=Path, required=True, help="write the Markdown report here")
    a = ap.parse_args(argv)
    if REPO.fullmatch(a.repo) is None:
        ap.error("--repo must be OWNER/NAME")
    cfg = load_config(a.config)
    api = (
        api_factory()
        if api_factory
        else GitHubApi(
            os.environ.get("GH_TOKEN", ""), os.environ.get("GITHUB_API_URL", "https://api.github.com")
        )
    )
    now = datetime.now(UTC)
    day = now.date().isoformat()

    if a.cmd == "run":
        decisions: list[Decision] = []
        outcomes: list[Outcome] = []
        stopped = ""
        try:
            decisions = plan(api, a.repo, cfg, now)
            apply(api, a.repo, decisions, day, a.dry_run, out=outcomes, log=log_outcome, pause=time.sleep)
        except Exception as e:  # noqa: BLE001 - the report must still record what was already deleted
            stopped = f"{type(e).__name__}: {e}"
            print(f"::error::the run stopped early: {plain(stopped)}")
        text = report(
            decisions,
            outcomes,
            dry_run=a.dry_run,
            run_url=a.run_url,
            day=day,
            unused=unused_keep(cfg, decisions) if decisions else [],
            stopped=stopped,
        )
        a.changes.write_text(changes(outcomes), encoding="utf-8")
        a.report.write_text(text, encoding="utf-8")
        print(counts(outcomes))
        # The sweep reports a branch it could not delete and goes on; a run that stopped early shows red.
        return 1 if stopped else 0
    outcomes = pr_closed(api, a.repo, a.branch, a.sha, a.pr, a.merged, cfg, now)
    for o in outcomes:
        log_outcome(o)
    text = f"Pull request #{a.pr} closed: {counts(outcomes)}.\n\n{changes(outcomes) or 'Nothing to do.'}\n"
    a.report.write_text(text, encoding="utf-8")
    print(counts(outcomes))
    # An event job that failed shows red.
    return 1 if any(o.action == "failed" for o in outcomes) else 0


def log_outcome(o: Outcome) -> None:
    """One line per outcome in the job log as it happens, and a warning for a branch that was not deleted."""
    print(f"{o.action}: {shown(o.branch)}: {plain(o.detail)}", flush=True)
    if o.action == "failed":
        print(f"::warning::{shown(o.branch)} was not deleted: {plain(o.detail)}", flush=True)


if __name__ == "__main__":
    sys.exit(main())
