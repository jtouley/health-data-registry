"""Earlier contract texts a contract may read without an owner decision: metadata-only changes (#999).

The maintainer's decision of 20 Dec 2026, relayed in the lead session (session_01TipAHLZan3wdSdyhFTcNzr): a contract
change whose every changed path is in a compatible change class (contracts/_change_classes.yaml; only `metadata` is
compatible) needs no owner compatibility decision. A hub release or lake snapshot built with the earlier text is read
by the newer one. Rules, terms and schema changes still need a release built with the new text, as before.

A lake manifest records only the contract version and sha256 it was built with, never the text, and the hosted
server has no git. So the earlier texts ship with the package, in
contracts/_history/<contract id>/<version>-<sha256>.yaml, one file per earlier text, byte for byte as it was in git.
A hub release carries the text beside its data too, which hub.py checks with readable_from when this folder has no
such text; releases made before that carry none. The check is computed at load, never trusted from a name or a label:

- the file's sha256 must equal the one in its name, and its id and version must match the name;
- its version must be lower than the installed contract's;
- the diff from it to the installed contract is classified with _change_classes.yaml, path by path, exactly as
  contract_check.py classifies a pull request, and accepted only when every changed path is in a compatible class.
  A path no rule names takes the default class (schema), so anything unclassified is refused.

Any doubt fails closed: an unreadable file, a name that doesn't parse, a mismatched sha256, a config that can't be
read. contract_check.py requires the history file in the same pull request as the metadata-only bump, so a release
built with the previous text is never left unreadable for want of it.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import yaml

from health_data_registry.contract_changes import (
    ChangeConfig,
    ChangeConfigError,
    classify,
    load_config,
    semver,
)
from health_data_registry.registry import RegistryError, load_yaml, parse_contract

logger = logging.getLogger(__name__)

HISTORY = Path("contracts") / "_history"
_NAME = re.compile(r"^(\d+\.\d+\.\d+)-([0-9a-f]{64})\.yaml$")


def history_path(contract_id: str, version: str, sha256: str) -> Path:
    """Where the earlier text of `contract_id` at `version` (with this sha256) is kept, relative to the root."""
    return HISTORY / contract_id / f"{version}-{sha256}.yaml"


def metadata_only(old: Mapping[str, Any], new: Mapping[str, Any], config: ChangeConfig) -> bool:
    """Every path that differs between the two contract texts is in a compatible change class (a bump that changes
    no path at all, only its version or a comment, qualifies too: the texts mean the same). The same classification
    contract_check.py applies to a pull request."""
    change = classify(old, new, config)
    return all(config.get(c).compatible for c in change.classes)


def kept_shas(root: Path, contract_id: str, version: str) -> frozenset[str]:
    """The sha256 of every text of `contract_id` at `version` kept in contracts/_history, readable or not."""
    names = (_NAME.fullmatch(p.name) for p in (root / HISTORY / contract_id).glob("*.yaml"))
    return frozenset(m[2] for m in names if m and m[1] == version)


def readable_without_decision(
    root: Path, contract_id: str, version: str, current: Mapping[str, Any], config: ChangeConfig | None = None
) -> frozenset[tuple[str, str]]:
    """The earlier (version, sha256) texts of `contract_id` that the installed text (`current`, at `version`) reads
    with no owner decision: each kept in contracts/_history, checked and classified here. Empty on any doubt."""
    folder = root / HISTORY / contract_id
    if not folder.is_dir():
        return frozenset()
    try:
        config = config or load_config(root)
    except ChangeConfigError as e:
        logger.warning("%s: earlier contract texts not read (%s)", contract_id, e)
        return frozenset()
    files: list[tuple[str, bytes | None]] = []
    for path in sorted(folder.iterdir()):
        try:
            files.append((path.name, path.read_bytes()))
        except OSError as e:
            logger.warning("%s: %s can't be read (%s), so it is not read", contract_id, path.name, e)
    return readable_from(contract_id, version, current, config, files)


def readable_from(
    contract_id: str,
    version: str,
    current: Mapping[str, Any],
    config: ChangeConfig,
    files: Iterable[tuple[str, bytes | None]],
) -> frozenset[tuple[str, str]]:
    """readable_without_decision over (file name, bytes) pairs, wherever they come from (the package, or a commit's
    tree for contract_check)."""
    try:
        now = semver(version)
    except ValueError as e:
        logger.warning("%s: earlier contract texts not read (%s)", contract_id, e)
        return frozenset()
    found: set[tuple[str, str]] = set()
    for name, data in files:
        m = _NAME.fullmatch(name)
        if data is None:
            continue
        if m is None or hashlib.sha256(data).hexdigest() != m[2]:
            logger.warning(
                "%s: %s is not a checked earlier contract text, so it is not read", contract_id, name
            )
            continue
        try:
            old = load_yaml(data.decode("utf-8"))
        except (UnicodeDecodeError, yaml.YAMLError):
            logger.warning("%s: %s doesn't parse, so it is not read", contract_id, name)
            continue
        if not isinstance(old, Mapping) or old.get("id") != contract_id or str(old.get("version")) != m[1]:
            logger.warning("%s: %s names another contract or version, so it is not read", contract_id, name)
            continue
        try:
            # The same strict parse a contract gets (one schema object, known roles): the classifier ignores the order
            # of keyed list items, which is safe only while every text holds a single schema object.
            parse_contract(old, expected_id=contract_id)
        except RegistryError as e:
            logger.warning("%s: %s isn't a valid contract (%s), so it is not read", contract_id, name, e)
            continue
        if semver(m[1]) >= now or not metadata_only(old, current, config):
            continue  # not earlier, or a change that needs a release built with the new text (or a decision)
        found.add((m[1], m[2]))
    return frozenset(found)
