"""The contract-version check: every contract changed since the merge base carries the bump its class requires.

`python -m health_data_registry.contract_check --base <merge base>` (`make contract-versions`, CI's Checks job and
`make precheck`). Every contract file (contracts/**/*.odcs.yaml) that changed since the merge base must

  - carry a higher version than the base (a change without a bump is refused);
  - bump by a size its most severe class allows (contract_changes.py and contracts/_change_classes.yaml: patch for
    metadata only; minor or major for rules or schema);
  - never be covered by an owner's compatibility decision across a class that is not compatible (hard rule 15: a
    change to what the raw layer holds needs a re-pull, never a decision);
  - when it is served from the open data hub (catalog `hosting: public`) and every class it changed is compatible,
    have an owner's compatibility decision from the version it replaces (decisions.py), so hosted reads of the
    release built with that version never break;

and the owner-decision export may only grow: every event the base holds is still there, unchanged and in its place.
Git is read through the Trusted gate's reader (ratchet._git), with fixed arguments.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

import yaml

from health_data_registry.contract_changes import CONTRACTS, classify, load_config, problems


def _git(root: Path, *args: str) -> str:
    from health_data_registry.ratchet import _git as git  # the Trusted gate's one git reader (no GIT_* env)

    return git(root, *args).decode("utf-8")


def changed_contracts(root: Path, base: str) -> list[Path]:
    """Contract files changed between the merge base and the working tree (added files are new, not changed)."""
    from health_data_registry.ratchet import _commit

    out = _git(root, "diff", "--name-status", "--no-renames", _commit(root, base), "--", str(CONTRACTS))
    paths = []
    for line in out.splitlines():
        status, _, name = line.partition("\t")
        p = Path(name)
        if status.startswith("M") and p.name.endswith(".odcs.yaml"):
            paths.append(p)
    return sorted(paths)


def at_base(root: Path, base: str, path: Path) -> str | None:
    from health_data_registry.ratchet import GitError, _commit

    try:
        return _git(root, "show", f"{_commit(root, base)}:{path.as_posix()}")
    except GitError:
        return None


def hub_served(root: Path) -> frozenset[str]:
    """The datasets the open data release carries (catalog `hosting: public`; the dataset id is its contract id).
    Read from the catalog files alone, so the check runs even when another part of the registry doesn't load."""
    found = set()
    for path in sorted((root / "catalog").glob("*.yaml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if isinstance(doc, Mapping) and doc.get("hosting") == "public":
            found.add(str(doc.get("id") or path.stem))
    return frozenset(found)


def check(root: Path, base: str) -> list[str]:
    """Every problem with the contract changes since `base`, in plain words."""
    from health_data_registry import decisions

    config = load_config(root)
    log = decisions.load_export(root)
    found: list[str] = []
    base_export = at_base(root, base, decisions.EXPORT_DIR / decisions.EVENTS_FILE)
    if base_export is not None:
        found += decisions.append_only(decisions.parse_events(base_export), log.events)
    hosted = hub_served(root)
    for path in changed_contracts(root, base):
        old_text = at_base(root, base, path)
        if old_text is None:
            continue
        old = yaml.safe_load(old_text) or {}
        new = yaml.safe_load((root / path).read_text(encoding="utf-8")) or {}
        change = classify(old, new, config)
        cid = change.contract_id
        found += problems(
            change,
            config,
            hub_served=cid in hosted,
            compatible_from=log.compatible_from(cid, change.new_version),
            decided_to_new=log.decided_to(cid, change.new_version),
        )
    return found


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    ap.add_argument(
        "--base", required=True, help="the merge base to compare with (empty: nothing to compare)"
    )
    ap.add_argument("--root", type=Path, default=Path.cwd())
    a = ap.parse_args(argv)
    if not a.base:
        print("contract versions: no merge base (a push to main or a scheduled run), so nothing to compare")
        return 0
    try:
        found = check(a.root, a.base)
    except (OSError, ValueError, RuntimeError, yaml.YAMLError) as e:
        print(f"contract versions: the check could not run ({e}); fix that and run it again", file=sys.stderr)
        return 1
    for line in found:
        print(f"FAIL {line}", file=sys.stderr)
    if not found:
        print("contract versions: every changed contract is bumped as its change class requires")
    return 1 if found else 0


def contract_text_at(root: Path, path: Path, version: str) -> str | None:
    """The contract file's text at `version`: the working copy if it holds that version, else the newest commit
    in the checkout's history that does. None when neither has it (or there is no git history)."""
    import yaml

    def version_of(text: str) -> str | None:
        try:
            doc = yaml.safe_load(text) or {}
        except yaml.YAMLError:
            return None
        return str(doc.get("version")) if isinstance(doc, Mapping) else None

    current = root / path
    if current.is_file():
        text = current.read_text(encoding="utf-8")
        if version_of(text) == version:
            return text
    from health_data_registry.ratchet import GitError, _git

    try:
        shas = _git(root, "log", "--format=%H", "--", path.as_posix()).decode().split()
        for sha in shas:
            text = _git(root, "show", f"{sha}:{path.as_posix()}").decode("utf-8")
            if version_of(text) == version:
                return text
    except (OSError, GitError):
        return None
    return None
    return None


if __name__ == "__main__":
    raise SystemExit(main())
