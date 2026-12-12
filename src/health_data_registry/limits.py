"""control_plane/limits.yaml: how often the hosted server takes tool calls (and, in later sections, other operating
bounds), read strictly.

Control-plane config (hard rule 16, the maintainer's update of 12 Dec 2026): the thresholds live in that file, never
as constants in code, and it changes only in a pull request that changes nothing else (contract_check.isolation).
Read strictly, as golive.Config is: a missing or mistyped key, or a value that would turn a limit off (0, a negative
number, inf, nan, text), stops the server from starting in plain words rather than leaving a limit at a guess.
None of these limits how much an answer holds (the maintainer's decision of 12 Dec 2026).
"""

from __future__ import annotations

import functools
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CONFIG_PATH = Path("control_plane/limits.yaml")


class LimitsError(ValueError):
    """control_plane/limits.yaml can't be used; the message says what to fix."""


@functools.cache
def _document(root: Path) -> dict[str, Any]:
    import yaml

    from health_data_registry.registry import load_yaml  # registry imports widely; read it only when needed

    path = root / CONFIG_PATH
    try:
        doc = load_yaml(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError) as e:
        raise LimitsError(f"{CONFIG_PATH} can't be read ({type(e).__name__}); restore it from main.") from e
    if not isinstance(doc, dict) or doc.get("version") != 1:
        raise LimitsError(f"{CONFIG_PATH} is not a version 1 limits file; restore it from main.")
    return doc


def section(
    name: str, whole: frozenset[str], numbers: frozenset[str], root: Path | None = None
) -> dict[str, float]:
    """One section of the file, with exactly these keys: each a positive, finite number, a whole one in `whole`."""
    from health_data_registry.registry import default_root

    doc = _document((root or default_root()).resolve())
    got = doc.get(name)
    keys = whole | numbers
    if not isinstance(got, dict) or set(got) != keys:
        have = sorted(map(str, got)) if isinstance(got, dict) else []
        raise LimitsError(
            f"{CONFIG_PATH}: '{name}' must have exactly {', '.join(sorted(keys))}; it has {', '.join(have) or 'none'}."
        )
    out: dict[str, float] = {}
    for key, value in got.items():
        ok = (
            isinstance(value, int if key in whole else int | float)  # a whole number is written as one: 10000
            and not isinstance(value, bool)
            and math.isfinite(value)
            and value > 0
        )
        if not ok:
            need = "a whole number of at least 1" if key in whole else "a positive number"
            raise LimitsError(f"{CONFIG_PATH}: {name}.{key} must be {need}; it is {value!r}.")
        out[key] = float(value)
    return out


@dataclass(frozen=True)
class RateLimits:
    """rate_limits: tool calls a minute (bursts up to that many), and the rate-limit buckets kept in memory."""

    per_session: float
    sessionless: float
    overall: float
    max_keys: int
    min_keys: int


def rate_limits(root: Path | None = None) -> RateLimits:
    got = section(
        "rate_limits",
        whole=frozenset({"max_keys", "min_keys"}),
        numbers=frozenset({"per_session", "sessionless", "overall"}),
        root=root,
    )
    out = RateLimits(
        per_session=got["per_session"],
        sessionless=got["sessionless"],
        overall=got["overall"],
        max_keys=int(got["max_keys"]),
        min_keys=int(got["min_keys"]),
    )
    if out.max_keys < out.min_keys:
        raise LimitsError(
            f"{CONFIG_PATH}: rate_limits.max_keys ({out.max_keys:,}) is below min_keys ({out.min_keys:,})."
        )
    # The rules the file states, checked wherever it is read: one conversation, or the calls without a session id,
    # can't use up what everyone shares; and leaving the session header out never gets more than a conversation.
    for name, rate in (("per_session", out.per_session), ("sessionless", out.sessionless)):
        if rate >= out.overall:
            raise LimitsError(
                f"{CONFIG_PATH}: rate_limits.{name} ({rate:g}) must be below overall ({out.overall:g})."
            )
    if out.sessionless > out.per_session:
        raise LimitsError(
            f"{CONFIG_PATH}: rate_limits.sessionless ({out.sessionless:g}) must not be above per_session "
            f"({out.per_session:g})."
        )
    return out


@dataclass(frozen=True)
class LiveReads:
    """live_reads: when a question reads two or more sources live, the most seconds each read may take of the call's
    deadline, and how many publisher hosts are read at once (query.Engine.prefetch_live)."""

    read_s: float
    workers: int


def live_reads(root: Path | None = None) -> LiveReads:
    got = section("live_reads", whole=frozenset({"workers"}), numbers=frozenset({"read_s"}), root=root)
    return LiveReads(read_s=got["read_s"], workers=int(got["workers"]))
