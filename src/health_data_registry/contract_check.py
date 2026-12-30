"""The contract-version check: every contract changed since the merge base carries the bump its class requires.

`python -m health_data_registry.contract_check --base <merge base>` (`make contract-versions`, CI's Checks job and
`make precheck`). It fails when:

  - a contract file (contracts/**/*.odcs.yaml) changed since the merge base without a higher version, or with a
    bump smaller than its most severe class allows (contract_changes.py, contracts/_change_classes.yaml);
  - a contract was renamed with its content changed and no bump (old and new files are paired by contract id), or
    a contract served from the open data hub was deleted;
  - a maintainer's compatibility decision covers a change whose class is not compatible;
  - a decision new since the merge base names a contract text git history doesn't hold, or claims a change class
    the texts it names don't have (CI reclassifies every new decision, so `decide` is never the only check); the
    texts are looked for in the working copy and the history of HEAD, and of each --also-history commit (the
    commit hook passes MERGE_HEAD while a merge is being committed, as HEAD does not hold main's history yet);
  - a catalog entry says reviewed with no review decision for its contract text (registry.decision_problems);
  - the owner-decision export lost or edited an event, or changed in a pull request that changes anything else;
  - contracts/_change_classes.yaml changed in a pull request that changes anything else;
  - the go-live config (control_plane/golive.yaml) or run export (control_plane/readiness_runs/) changed in a pull
    request that changes anything else (hard rule 17);
  - the research index's tag rules (control_plane/research_tags.yaml) or the live checks' config
    (control_plane/live_checks.yaml), the mutation run's sizing (control_plane/mutation.toml) or ingestion's limits
    (control_plane/ingestion.yaml) changed in a pull request that changes anything else (hard rule 16).

It prints a note, without failing, when a contract served from the open data hub (catalog `hosting: public`, at the
merge base or now) changes with no maintainer's decision letting it read the release built with the exact text it
replaces: hosted reads of it stop from the next tag until the decision lands (in a pull request of its own, after
this one) or a rebuilt release passes the gate.

Every classification uses the stricter of the merge base's contracts/_change_classes.yaml and the pull request's,
and a contract counts as hub-served when either side's catalog says so: a pull request never relaxes the rules it
is judged by. Git is read through the Trusted gate's reader (ratchet._git), with fixed arguments.

With no merge base it refuses, unless --allow-no-base says the caller (CI on main, nightly) has none on purpose.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from health_data_registry import contract_history
from health_data_registry.contract_changes import (
    CONFIG,
    CONTRACTS,
    ChangeConfig,
    classify,
    load_config,
    most_severe,
    notices,
    parse_config,
    problems,
)
from health_data_registry.registry import load_yaml

# The live checks' config (#526): the nightly live checks' retry wait, read by scripts/live_checks_nightly.py, kept in
# pull requests of its own (hard rule 16).
LIVE_CHECKS_CONFIG = PurePosixPath("control_plane/live_checks.yaml")
# The manual mutation run's sizing (#944), read by scripts/mutate_changed.py, kept in pull requests of its own.
MUTATION_CONFIG = PurePosixPath("control_plane/mutation.toml")
# Ingestion's limits (ADR 0029), read by landing.py, kept in pull requests of its own.
INGESTION_CONFIG = PurePosixPath("control_plane/ingestion.yaml")
# The abstract-to-paper rule's thresholds (ADR 0032), read by dbt.
MATCH_CONFIG = PurePosixPath("control_plane/openalex_match.yaml")


def _git(root: Path, *args: str) -> bytes:
    from health_data_registry.ratchet import _git as git  # the Trusted gate's one git reader (no GIT_* env)

    return git(root, *args)


def _commit(root: Path, ref: str) -> str:
    from health_data_registry.ratchet import _commit as commit

    return commit(root, ref)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def show(root: Path, commit: str, path: str) -> bytes | None:
    """A file's bytes at a commit; None when the commit has no such file. A git failure raises (GitError), so an
    error is never read as 'not there'."""
    if not _git(root, "ls-tree", commit, "--", path).strip():
        return None
    return _git(root, "show", f"{commit}:{path}")


def changed_files(root: Path, commit: str) -> list[tuple[str, str]]:
    """(status letter, path) for every file that differs between `commit` and the working tree."""
    out = _git(root, "diff", "--name-status", "--no-renames", commit).decode("utf-8")
    found = []
    for line in out.splitlines():
        status, _, name = line.partition("\t")
        if name:
            found.append((status[:1], name))
    return found


def _doc(data: bytes | None) -> dict[str, Any]:
    doc = load_yaml(data.decode("utf-8")) if data else None
    return dict(doc) if isinstance(doc, Mapping) else {}


def _is_contract(path: str) -> bool:
    p = PurePosixPath(path)
    return p.parts[:1] == (str(CONTRACTS),) and p.name.endswith(".odcs.yaml")


def hub_served(root: Path, commit: str | None = None) -> frozenset[str]:
    """The datasets the open data release carries (catalog `hosting: public`; the dataset id is its contract id),
    in the working tree or, given a commit, at that commit. Read from the catalog files alone, so the check runs
    even when another part of the registry doesn't load."""
    found = set()
    if commit is None:
        docs = [p.read_bytes() for p in sorted((root / "catalog").glob("*.yaml"))]
    else:
        names = _git(root, "ls-tree", "--name-only", commit, "--", "catalog/").decode("utf-8").split("\n")
        docs = [show(root, commit, n) or b"" for n in names if n.endswith(".yaml")]
    for data in docs:
        doc = _doc(data)
        if doc.get("hosting") == "public":
            found.add(str(doc.get("id") or ""))
    return frozenset(found - {""})


def configs(root: Path, base: str) -> list[ChangeConfig]:
    """The pull request's change-class config, and the merge base's when it has one: the check applies both."""
    out = [load_config(root)]
    old = show(root, base, CONFIG.as_posix())
    if old is not None:
        out.append(parse_config(load_yaml(old.decode("utf-8"))))
    return out


def isolation(changed: Sequence[tuple[str, str]], base_has: Mapping[str, bool]) -> list[str]:
    """The change-class config, the owner-decision export, the go-live config and run export, the tag rules
    (control_plane/research_tags.yaml), the live checks' config (control_plane/live_checks.yaml), the mutation
    run's sizing (control_plane/mutation.toml), ingestion's limits (control_plane/ingestion.yaml) and the
    abstract-to-paper thresholds (control_plane/openalex_match.yaml) each change only in a pull request of their
    own."""
    from health_data_registry import decisions, golive, research_tags

    paths = sorted({p for _, p in changed})
    out = []
    export = decisions.EXPORT_DIR.as_posix()
    runs = golive.EXPORT_DIR.as_posix()
    golive_config = golive.CONFIG_PATH.as_posix()
    tags_config = research_tags.CONFIG_PATH.as_posix()
    live_checks_config = LIVE_CHECKS_CONFIG.as_posix()
    mutation_config = MUTATION_CONFIG.as_posix()
    ingestion_config = INGESTION_CONFIG.as_posix()
    match_config = MATCH_CONFIG.as_posix()
    groups: dict[str, tuple[Callable[[str], bool], str]] = {
        CONFIG.as_posix(): (lambda p: p == CONFIG.as_posix(), "the change-class config"),
        export: (lambda p: p.startswith(export + "/"), "the owner-decision export"),
        runs: (lambda p: p.startswith(runs + "/"), "the go-live run export"),
        golive_config: (lambda p: p == golive_config, "the go-live config (hard rule 17)"),
        tags_config: (lambda p: p == tags_config, "the research index's tag rules (hard rule 16)"),
        live_checks_config: (lambda p: p == live_checks_config, "the live checks' config (hard rule 16)"),
        mutation_config: (lambda p: p == mutation_config, "the mutation run's sizing (hard rule 16)"),
        ingestion_config: (lambda p: p == ingestion_config, "ingestion's limits (hard rule 16)"),
        match_config: (lambda p: p == match_config, "the abstract-to-paper rule's thresholds (hard rule 16)"),
    }
    for key, (member, what) in groups.items():
        mine = [p for p in paths if member(p)]
        if not mine or not base_has.get(key, False):
            continue  # new in this pull request: nothing at the merge base to protect yet
        others = [p for p in paths if not member(p)]
        if others:
            out.append(
                f"{what} ({key}) changes only in a pull request that changes nothing else, so a maintainer reviews "
                f"it on its own; this one also changes {len(others)} other file(s): {', '.join(others[:5])}. Move "
                "it to a pull request of its own."
            )
    return out


def contract_texts(root: Path, path: str, version: str, *, rev: str = "HEAD") -> dict[str, bytes]:
    """Every distinct committed text of a contract file that carries `version`, by its sha256, from the history of
    `rev`. A version that once named more than one text gives more than one entry."""
    found: dict[str, bytes] = {}
    for sha in _git(root, "log", "--format=%H", rev, "--", path).decode().split():
        data = show(root, sha, path)
        if data is not None and str(_doc(data).get("version")) == version:
            found.setdefault(sha256_bytes(data), data)
    return found


def text_by_sha(root: Path, path: str, sha256: str, *, revs: Sequence[str] = ("HEAD",)) -> bytes | None:
    """The committed text of a contract file with this sha256, from the history of any of `revs`, or the working
    copy."""
    current = root / path
    if current.is_file() and sha256_bytes(current.read_bytes()) == sha256:
        return current.read_bytes()
    for sha in _git(root, "log", "--format=%H", *revs, "--", path).decode().split():
        data = show(root, sha, path)
        if data is not None and sha256_bytes(data) == sha256:
            return data
    return None


def contract_file(root: Path, contract_id: str) -> str | None:
    found = sorted((root / CONTRACTS).rglob(f"{contract_id}.odcs.yaml"))
    return found[0].relative_to(root).as_posix() if len(found) == 1 else None


def recheck_decisions(
    root: Path, new_events: Sequence[Any], rules: Sequence[ChangeConfig], *, revs: Sequence[str] = ("HEAD",)
) -> list[str]:
    """Reclassify every decision new since the merge base from the contract texts it names, with every config. The
    texts come from the working copy or the history of any of `revs`."""
    out = []
    for e in new_events:
        where = f"decision {e.seq} ({e.subject})"
        path = contract_file(root, e.contract_id)
        if path is None:
            out.append(f"{where}: no contract named {e.contract_id} under contracts/")
            continue
        new = text_by_sha(root, path, e.contract_sha256, revs=revs)
        if new is None or str(_doc(new).get("version")) != e.contract_version:
            out.append(
                f"{where}: git history holds no text of {path} at version {e.contract_version} with sha256 "
                f"{e.contract_sha256[:12]}...; commit the contract before recording a decision about it"
            )
            continue
        if e.kind != "contract_compatibility" or e.state != "compatible":
            continue
        old = text_by_sha(root, path, e.from_contract_sha256 or "", revs=revs)
        if old is None or str(_doc(old).get("version")) != e.from_version:
            out.append(
                f"{where}: git history holds no text of {path} at version {e.from_version} with sha256 "
                f"{(e.from_contract_sha256 or '')[:12]}..., so the change can't be checked"
            )
            continue
        for config in rules:
            change = classify(_doc(old), _doc(new), config)
            worst = most_severe(change, config)
            actual = worst.name if worst is not None else "metadata"
            if worst is not None and not worst.compatible:
                paths = ", ".join(p for p, c in change.paths.items() if c == worst.name)
                out.append(
                    f"{where}: the change it covers is {worst.name} ({paths}), which is never compatible; the "
                    "maintainer withdraws it"
                )
                break
            if actual != e.change_class:
                out.append(f"{where}: the change it covers is {actual}, not {e.change_class} as it says")
                break
    return out


def _pair(
    root: Path, base: str, changed: Sequence[tuple[str, str]]
) -> tuple[list[tuple[str, str]], list[str]]:
    """(old path, new path) for every contract changed, renamed (paired by contract id) or deleted (new path '')."""
    modified = [(p, p) for s, p in changed if s == "M" and _is_contract(p)]
    added = {
        str(_doc((root / p).read_bytes()).get("id") or ""): p
        for s, p in changed
        if s == "A" and _is_contract(p)
    }
    pairs, deleted = list(modified), []
    for s, p in changed:
        if s == "D" and _is_contract(p):
            cid = str(_doc(show(root, base, p)).get("id") or "")
            if cid and cid in added:
                pairs.append((p, added[cid]))
            else:
                deleted.append(cid or PurePosixPath(p).name.removesuffix(".odcs.yaml"))
    return sorted(pairs), deleted


def _readable_at(
    root: Path, commit: str, cid: str, version: str, text: Mapping[str, Any], config: ChangeConfig
) -> frozenset[tuple[str, str]]:
    """What `text` read without a decision from the earlier texts kept at `commit` (the merge base)."""
    folder = f"{contract_history.HISTORY.as_posix()}/{cid}/"
    names = _git(root, "ls-tree", "--name-only", commit, "--", folder).decode().split("\n")
    files = [(PurePosixPath(n).name, show(root, commit, n)) for n in names if n]
    return contract_history.readable_from(cid, version, text, config, files)


def _history_problems(
    root: Path, commit: str, changed: Sequence[tuple[str, str]], rules: Sequence[ChangeConfig]
) -> tuple[list[str], list[str]]:
    """contracts/_history only ever grows, and only with real, readable earlier texts (contract_history.py, ADR 0026).
    Returns (problems, notes):

    - a file there is never edited, renamed or removed;
    - an added file is byte for byte a text its contract had in git, at a commit reachable from the merge base;
    - an added file reads as metadata-only to the contract as it now stands, under every config the check applies;
    - a change to the change-class config may not make any kept text newly readable without a decision: that would
      widen what the server serves with no one deciding it (the reviews of #999). A kept text it stops reading is
      only noted (#1004)."""
    found: list[str] = []
    notes: list[str] = []
    history = contract_history.HISTORY.as_posix() + "/"
    # Files not yet added to git are checked too, so the commit hook and a working copy see what CI will see.
    untracked = _git(root, "ls-files", "--others", "--exclude-standard", "--", history).decode().split("\n")
    changed = [*changed, *(("A", p) for p in untracked if p and ("A", p) not in changed)]
    for status, path in changed:
        if not path.startswith(history):
            continue
        if status != "A":
            found.append(
                f"{path}: an earlier contract text was changed or removed; these files are only ever added, byte for "
                "byte as the contract was, so that releases built with it stay readable"
            )
            continue
        parts = PurePosixPath(path).relative_to(history).parts
        cid = parts[0] if len(parts) == 2 else ""
        data = (root / path).read_bytes()
        blob = _git(root, "hash-object", "--", path).decode().strip()
        contract_path = contract_file(root, cid) if cid else None
        known = (
            set(
                _git(root, "log", "-m", commit, "--format=", "--raw", "--no-abbrev", "--", contract_path)
                .decode()
                .split()
            )
            if contract_path
            else set()
        )
        if blob not in known:
            found.append(
                f"{path}: not a text its contract ever had in git before this pull request; keep only earlier texts "
                "exactly as they were committed (git show <commit>:<contract path>)"
            )
            continue
        current_path = root / contract_path if contract_path else None
        if current_path is None or not current_path.is_file():
            continue
        current = _doc(current_path.read_bytes())
        version = str(current.get("version") or "")
        sha = sha256_bytes(data)
        for config in rules:
            if (str(_doc(data).get("version")), sha) not in contract_history.readable_without_decision(
                root, cid, version, current, config
            ):
                found.append(
                    f"{path}: the contract as it now stands doesn't read this text without a decision (the change since "
                    "it isn't only metadata, or the file's name doesn't match its text), so it would never be used; "
                    "don't add it"
                )
                break
    if len(rules) == 2:
        widened, notes = _config_change(root, *rules)
        found += widened
    return found, notes


def _config_change(root: Path, head: ChangeConfig, base_config: ChangeConfig) -> tuple[list[str], list[str]]:
    """(problems, notes) for the kept texts the two change-class configs read differently."""
    found: list[str] = []
    notes: list[str] = []
    folder = root / contract_history.HISTORY
    for cid_dir in sorted(folder.iterdir()) if folder.is_dir() else []:
        cpath = contract_file(root, cid_dir.name)
        if cpath is None or not (root / cpath).is_file():
            continue
        current = _doc((root / cpath).read_bytes())
        version = str(current.get("version") or "")
        by_head = contract_history.readable_without_decision(root, cid_dir.name, version, current, head)
        by_base = contract_history.readable_without_decision(
            root, cid_dir.name, version, current, base_config
        )
        # A model or control-plane contract is no source's data, so no release or private copy stops being read.
        served = PurePosixPath(cpath).parent.as_posix() == CONTRACTS.as_posix()
        for v, s in sorted(by_base - by_head) if served else []:
            notes.append(
                f"{cid_dir.name}: with this change-class config the server will stop reading data built with {v} "
                f"(sha256 {s[:12]}...) until a release is rebuilt (or, for a private source, its private copy is "
                "filled again), unless a decision covers it; main's config reads it without one"
            )
        for v, s in sorted(by_head - by_base):
            found.append(
                f"{cid_dir.name}: this change-class config would let the server read data built with {v} (sha256 "
                f"{s[:12]}...) without a decision, which main's config doesn't; a config change may never widen "
                "what is served without a decision on its own"
            )
    return found, notes


def check(root: Path, base: str, also_history: Sequence[str] = ()) -> tuple[list[str], list[str]]:
    """(every problem, every notice) with the contract changes since `base`, in plain words. Decisions are checked
    against the contract texts in the history of HEAD and of each commit in `also_history` (what a merge being
    committed brings in, MERGE_HEAD, whose history HEAD does not hold yet)."""
    from health_data_registry import decisions, golive, research_tags
    from health_data_registry.registry import RegistryError, load_registry

    commit = _commit(root, base)
    revs = ["HEAD", *(_commit(root, rev) for rev in also_history)]
    rules = configs(root, commit)
    log = decisions.load_export(root)
    found: list[str] = []
    notes: list[str] = []
    changed = changed_files(root, commit)
    events_path = (decisions.EXPORT_DIR / decisions.EVENTS_FILE).as_posix()
    base_export = show(root, commit, events_path)
    base_runs = show(root, commit, (golive.EXPORT_DIR / golive.EVENTS_FILE).as_posix())
    found += isolation(
        changed,
        {
            CONFIG.as_posix(): show(root, commit, CONFIG.as_posix()) is not None,
            decisions.EXPORT_DIR.as_posix(): base_export is not None,
            golive.EXPORT_DIR.as_posix(): base_runs is not None,
            golive.CONFIG_PATH.as_posix(): show(root, commit, golive.CONFIG_PATH.as_posix()) is not None,
            research_tags.CONFIG_PATH.as_posix(): show(root, commit, research_tags.CONFIG_PATH.as_posix())
            is not None,
            LIVE_CHECKS_CONFIG.as_posix(): show(root, commit, LIVE_CHECKS_CONFIG.as_posix()) is not None,
            MUTATION_CONFIG.as_posix(): show(root, commit, MUTATION_CONFIG.as_posix()) is not None,
            INGESTION_CONFIG.as_posix(): show(root, commit, INGESTION_CONFIG.as_posix()) is not None,
            MATCH_CONFIG.as_posix(): show(root, commit, MATCH_CONFIG.as_posix()) is not None,
        },
    )
    before = decisions.parse_events(base_export.decode("utf-8")) if base_export is not None else ()
    found += decisions.append_only(before, log.events)
    # The go-live run export only grows, as the decisions do (hard rule 17).
    try:
        runs_before = golive.parse_runs(base_runs.decode("utf-8")) if base_runs is not None else ()
        runs_now = golive.load_export(root).runs
        if len(runs_now) < len(runs_before) or any(
            a != b for a, b in zip(runs_before, runs_now, strict=False)
        ):
            found.append(
                "the go-live run export lost or changed a run; runs are never edited, only added. Write it again "
                "with `health-data-registry readiness export` from an ops log that holds every run"
            )
    except golive.GoLiveError as e:
        found.append(str(e))
    found += recheck_decisions(root, log.events[len(before) :], rules, revs=revs)
    hosted = hub_served(root) | hub_served(root, commit)
    # The earlier contract texts kept so metadata-only changes need no decision (contract_history.py) are never
    # edited or removed: a release built with one would stop being read, or be read against another text.
    history_found, history_notes = _history_problems(root, commit, changed, rules)
    found += history_found
    notes += history_notes
    pairs, deleted = _pair(root, commit, changed)
    for cid in deleted:
        if cid in hosted:
            found.append(
                f"{cid}: the contract of a dataset served from the open data hub was deleted, so hosted reads would "
                "have no contract to check against; take the dataset off the hub (catalog hosting) first"
            )
    for old_path, new_path in pairs:
        old_bytes = show(root, commit, old_path)
        new_bytes = (root / new_path).read_bytes()
        old, new = _doc(old_bytes), _doc(new_bytes)
        for config in rules:
            change = classify(old, new, config)
            cid = change.contract_id
            reads = log.compatible_from(cid, change.new_version, sha256_bytes(new_bytes))
            for line in problems(change, config, decided_to_new=log.decided_to(cid, change.new_version)):
                if line not in found:
                    found.append(line)
            old_sha = sha256_bytes(old_bytes or b"")
            # Hosted reads go on only if the new text reads everything the old text read: itself, the earlier texts a
            # decision let it read, and those kept in contracts/_history (the hub release may be built with any).
            new_reads = reads | contract_history.readable_without_decision(
                root, cid, change.new_version, new, config
            )
            old_reads = (
                {(change.old_version, old_sha)}
                | set(log.compatible_from(cid, change.old_version, old_sha))
                | set(_readable_at(root, commit, cid, change.old_version, old, config))
            )
            lost = sorted(old_reads - new_reads)
            reads_old = not lost
            bumped = change.old_version != change.new_version  # an unbumped change is already a problem above
            if old_bytes and bumped and contract_history.metadata_only(old, new, config):
                # Metadata only: no decision is needed (the maintainer's decision of 20 Dec 2026), but the earlier
                # text must ship with the package so releases built with it are still read (contract_history.py).
                kept = root / contract_history.history_path(cid, change.old_version, old_sha)
                if not kept.is_file() or kept.read_bytes() != old_bytes:
                    line = (
                        f"{cid}: this metadata-only change needs no decision, but releases built with "
                        f"{change.old_version} are read only if that exact text is kept: add it, unchanged, as "
                        f"{kept.relative_to(root).as_posix()} (git show {commit}:{old_path} > that file)"
                    )
                    if line not in found:
                        found.append(line)
            for line in notices(change, config, hub_served=cid in hosted, reads_old=reads_old):
                if line not in notes:
                    notes.append(line)
            if lost and cid in hosted and bumped:
                line = (
                    f"{cid}: {change.new_version} no longer reads data built with "
                    + ", ".join(f"{v} (sha256 {s[:12]}...)" for v, s in lost)
                    + ", which the text it replaces read; a hub release built with one of them stops being read"
                )
                if line not in notes:
                    notes.append(line)
    try:
        found += list(load_registry(root).decision_problems)
    except RegistryError as e:
        found.append(f"the registry doesn't load, so review decisions can't be checked: {e}")
    return found, notes


# The refspec creates origin/main: in a single-branch clone, `git fetch origin main` writes only FETCH_HEAD.
MAIN_REFSPEC = "+main:refs/remotes/origin/main"


def _is_shallow(root: Path) -> bool:
    try:
        return _git(root, "rev-parse", "--is-shallow-repository").strip() == b"true"
    except (OSError, RuntimeError):
        return False  # not a git checkout; the failure itself already says what is wrong


def _say_if_shallow(root: Path) -> None:
    """After a failure in a shallow clone, say so: history that is cut off makes findings that aren't true."""
    if _is_shallow(root):
        print(
            "contract versions: this clone is shallow, so git history is cut off and the result above may be wrong; "
            f"run `git fetch --unshallow origin {MAIN_REFSPEC}`, then `make contract-versions` again.",
            file=sys.stderr,
        )


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    ap.add_argument("--base", required=True, help="the merge base to compare with")
    ap.add_argument(
        "--allow-no-base",
        action="store_true",
        help="pass when --base is empty (CI on main and nightly, which have no merge base on purpose)",
    )
    ap.add_argument("--root", type=Path, default=Path.cwd())
    ap.add_argument(
        "--also-history",
        action="append",
        default=[],
        metavar="COMMIT",
        help="another commit whose history holds contract texts a decision may name (the commit hook passes each "
        "MERGE_HEAD while a merge is being committed); repeatable",
    )
    a = ap.parse_args(argv)
    if not a.base:
        if a.allow_no_base:
            print(
                "contract versions: no merge base (a push to main or a scheduled run), so nothing to compare"
            )
            return 0
        shallow = _is_shallow(a.root)
        fetch = f"git fetch {'--unshallow ' if shallow else ''}origin {MAIN_REFSPEC}"
        why = "this clone is shallow, so git history is cut off. " if shallow else ""
        print(
            f"contract versions: no merge base, so the check could not run. {why}Run `{fetch}`, then "
            "`make contract-versions` again.",
            file=sys.stderr,
        )
        return 1
    try:
        found, notes = check(a.root, a.base, a.also_history)
    except (OSError, ValueError, RuntimeError, yaml.YAMLError) as e:
        print(
            f"contract versions: the check could not run ({e}). Check that --base names a commit this checkout "
            "has, then run `make contract-versions` again.",
            file=sys.stderr,
        )
        _say_if_shallow(a.root)
        return 1
    for line in notes:
        print(f"note {line}")
    for line in found:
        print(f"FAIL {line}", file=sys.stderr)
    if not found:
        print("contract versions: every changed contract is bumped as its change class requires")
        return 0
    _say_if_shallow(a.root)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
