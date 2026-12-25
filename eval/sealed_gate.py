"""Whether the sealed TEST workflow runs after a refresh (#491): it spends money by itself, so this decides.

TEST is a regression test (the maintainer's decision of 9 Dec 2026 on #491): it runs once for a baseline, then only
when something that can move an answer has changed. `.github/workflows/sealed-test.yml` reads the refresh run, its
jobs and the use log with `gh`, and `decide` answers, in this order:

1. A re-run of a sealed run, a run that isn't the refresh on this repository's main, or a refresh that published no
   release: nothing.
2. TEST isn't registered in eval/sealed_test.toml (sealed_run.read_registration): nothing, "not set up yet".
3. This refresh already had a run (an intent in the log that no "unused" entry answers): nothing.
4. The fingerprint (`fingerprint`) equals the last scored run's, or one an invalid run tried: nothing.
5. Otherwise run.

The fingerprint is sha256 hashes only, never content, of the parts in `PARTS`, the answering model, the published
release's source bytes (its build.json) and the registered labels. It reads no secret and no sealed file.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from health_data_registry import golive, naming
from health_data_registry.build_manifest import canonical, read_manifest, sha256_file, transform_files
from health_data_registry.hub import newest_release

from .sealed_run import Registration, SealedRunError, label_set, read_registration

REFRESH_WORKFLOW = ".github/workflows/refresh.yml"
REFRESH_EVENTS = ("schedule", "workflow_dispatch")
# The step of refresh.yml that uploads the release: it succeeds only when a release was published
# (tests/test_sealed_gate.py holds these two names to refresh.yml).
PUBLISH_JOB = "Check and publish the release"
PUBLISH_STEP = "Publish the release and tag it on the open data hub"

# Each part of the fingerprint and the files (or folders) of the checkout it hashes. The server runs on nearly the
# whole package, so all of it counts. `dbt` is added by `fingerprint` (build_manifest.transform_files).
PARTS: Mapping[str, tuple[str, ...]] = {
    "answer_code": ("src/health_data_registry", "uv.lock"),
    "catalog": ("catalog",),
    "contracts": ("contracts",),
    "semantic": ("semantic",),
    "control_plane": (
        "control_plane/golive.yaml",
        "control_plane/owner_decisions",
        "control_plane/readiness_runs",
        "control_plane/research_tags.yaml",
    ),
    "driver": ("eval/drive.py", "eval/drive_prompt.md"),
}

HEX = re.compile(r"[0-9a-f]{64}")
INTENT = "sealed-test-intent"
USE = "sealed-test-use"
UNUSED = "sealed-test-unused"


@dataclass(frozen=True)
class Decision:
    run: bool
    reason: str
    fingerprint: str = ""
    label_set: str = ""
    ciphertext: str = ""
    refresh_run: int = 0


def published(run: Mapping[str, Any], jobs: Iterable[Mapping[str, Any]], *, repository: str) -> bool:
    """Whether `run` (the Actions API's run) is the refresh on this repository's main and published a release, by
    its jobs. The run's own conclusion isn't used: a refresh with one failed source still publishes."""
    head = run.get("head_repository")
    if (
        str(run.get("path", "")).partition("@")[0] != REFRESH_WORKFLOW
        or run.get("head_branch") != "main"
        or run.get("event") not in REFRESH_EVENTS
        or not isinstance(head, Mapping)
        or head.get("full_name") != repository
    ):
        return False
    return any(
        job.get("name") == PUBLISH_JOB
        and any(
            s.get("name") == PUBLISH_STEP and s.get("conclusion") == "success" for s in job.get("steps") or []
        )
        for job in jobs
    )


def _files(path: Path) -> Iterable[Path]:
    if path.is_file():
        return [path]
    return sorted(
        p for p in path.rglob("*") if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"
    )


def _digest(value: Any) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def data_of(build: Mapping[str, Any]) -> dict[str, Any]:
    """The publisher bytes each source of a release was built from. Snapshot ids and dates are left out: a refresh
    that pulls the same bytes again has changed no answer."""
    return {
        ds: {"raw_sha256": sorted(entry["raw_sha256"]), "partial": entry["partial"]}
        for ds, entry in build["pinned"]["inputs"].items()
    }


def fingerprint(
    root: Path, build: Mapping[str, Any], model: str, registration: Registration
) -> tuple[str, dict[str, str]]:
    """The fingerprint and its parts' hashes."""
    parts = {
        name: _digest(
            {p.relative_to(root).as_posix(): sha256_file(p) for n in names for p in _files(root / n)}
        )
        for name, names in PARTS.items()
    }
    parts["dbt"] = _digest(transform_files(root))
    parts["model"] = _digest(model)
    parts["data"] = _digest(data_of(build))
    parts["labels"] = _digest([registration.ciphertext_sha256, registration.labels_sha256])
    return _digest(parts), dict(sorted(parts.items()))


def _fields(line: str) -> dict[str, str]:
    return dict(w.split("=", 1) for w in line.split() if "=" in w)


def already(comments: Sequence[str], fp: str, refresh_run: str) -> str | None:
    """Why the use log says not to run, or None. `comments` are the log's bodies written by the workflow."""
    lines = [(c.split(maxsplit=1)[0], _fields(c)) for c in comments if c.strip()]
    unused = {f.get("run") for kind, f in lines if kind == UNUSED}
    if any(
        kind == INTENT and f.get("refresh") == refresh_run and f.get("run") not in unused for kind, f in lines
    ):
        return "This refresh already had a sealed run."
    scored = [f.get("fingerprint") for kind, f in lines if kind == USE and f.get("outcome") == "scored"]
    if scored and scored[-1] == fp:
        return "Nothing that can move an answer has changed since the last scored run."
    if any(kind == USE and f.get("outcome") == "invalid" and f.get("fingerprint") == fp for kind, f in lines):
        return "A run with this fingerprint was tried and was not valid to score; it is not retried."
    return None


def decide(
    root: Path,
    *,
    run: Mapping[str, Any],
    jobs: Sequence[Mapping[str, Any]],
    comments: Sequence[str],
    repository: str,
    attempt: str,
    release: Callable[[], Mapping[str, Any]],
    model: Callable[[], str],
    out: Callable[[str], None],
) -> Decision:
    """The module docstring's steps. `release` returns the published release's build.json and is called only once
    TEST is registered."""
    if attempt != "1":
        return Decision(False, "This is a re-run. A sealed run is never started or repeated by hand.")
    if not published(run, jobs, repository=repository):
        return Decision(False, "The refresh published no release.")
    registration = read_registration(root / "eval" / "sealed_test.toml")
    if registration is None:
        return Decision(
            False,
            "TEST is not set up yet: eval/sealed_test.toml does not register the ciphertext, its sha256 and the "
            "labels' sha256. Nothing was decrypted or spent.",
        )
    fp, parts = fingerprint(root, release(), model(), registration)
    for name, digest in parts.items():
        out(f"{name}: {digest}")
    out(f"fingerprint: {fp}")
    refresh_run = int(run["id"])
    why = already(comments, fp, str(refresh_run))
    return Decision(
        why is None,
        why or "Something that can move an answer changed, or no run has been scored yet.",
        fp,
        label_set(registration),
        registration.ciphertext,
        refresh_run,
    )


def answering_model(root: Path) -> str:
    ci = golive.load_config(root).ci
    if ci is None or not ci.answerer_model:
        raise SealedRunError("control_plane/golive.yaml has no ci block, so no answering model is named.")
    return ci.answerer_model


def published_build(owner: str | None = None, *, api: Any = None) -> dict[str, Any]:
    """build.json of the newest release on the public hub, read with no token."""
    if api is None:
        from huggingface_hub import HfApi

        api = HfApi(token=False)
    repo = naming.public_dataset(owner or naming.DEFAULT_OWNER)
    tags = {t.name: t.target_commit for t in api.list_repo_refs(repo, repo_type="dataset").tags}
    newest = newest_release(list(tags))
    if newest is None:
        raise SealedRunError(f"{repo} has no release tag, so there is no published data to fingerprint.")
    with tempfile.TemporaryDirectory() as tmp:
        got = api.hf_hub_download(
            repo, "build.json", repo_type="dataset", revision=tags[newest], local_dir=tmp
        )
        return read_manifest(Path(got))


def _jsonl(path: Path) -> list[Any]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def main(argv: Sequence[str] | None = None, *, release: Callable[[], Mapping[str, Any]] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m eval.sealed_gate", description=__doc__.splitlines()[0])
    ap.add_argument("--run", required=True, type=Path, help="the refresh run, as the Actions API gives it")
    ap.add_argument("--jobs", required=True, type=Path, help="its jobs, one JSON object per line")
    ap.add_argument(
        "--comments", required=True, type=Path, help="the use log's bodies, one JSON string per line"
    )
    ap.add_argument("--repository", required=True)
    ap.add_argument("--attempt", required=True, help="this sealed run's attempt")
    ap.add_argument("--root", type=Path, default=Path("."))
    a = ap.parse_args(argv)

    def out(text: str) -> None:
        sys.stdout.write(text + "\n")

    try:
        owner = naming.owner(env=naming.PUBLIC_OWNER_ENV)
        d = decide(
            a.root,
            run=json.loads(a.run.read_text(encoding="utf-8")),
            jobs=_jsonl(a.jobs),
            comments=_jsonl(a.comments),
            repository=a.repository,
            attempt=a.attempt,
            release=release or (lambda: published_build(owner)),
            model=lambda: answering_model(a.root),
            out=out,
        )
    except SealedRunError as exc:
        out(f"::error::{exc}")
        return 1
    except Exception as exc:
        out(f"::error::The sealed TEST check failed ({type(exc).__name__}); nothing was decrypted or spent.")
        return 1
    out(d.reason)
    if target := os.environ.get("GITHUB_OUTPUT"):
        with Path(target).open("a", encoding="utf-8") as fh:
            fh.write(f"run={str(d.run).lower()}\nfingerprint={d.fingerprint}\n")
            fh.write(f"label_set={d.label_set}\nciphertext={d.ciphertext}\nrefresh_run={d.refresh_run}\n")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as fh:
            fh.write(f"### Sealed TEST: {'runs' if d.run else 'does not run'}\n\n{d.reason}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
