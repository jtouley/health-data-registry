"""What the tests of MDHHS's PDF tables (HIV trends, STI trends) share: each source's made-up records in a private
store, as a fill leaves them, and the reads of them."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import duckdb

from health_data_registry import analysis, private, tools
from health_data_registry.adapters.extensions.label_columns import Args
from health_data_registry.live import LiveProvenance, load_live
from health_data_registry.query import Engine
from health_data_registry.registry import load_registry
from tests.adapters.helpers import fetch_of

ROOT = Path(__file__).resolve().parents[1]


def fixture_records(source: str) -> list[dict[str, Any]]:
    (path,) = (ROOT / "tests/fixtures/transform/raw_records" / source).glob("*.ndjson")
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def private_engine(lake: Path, *sources: str) -> Engine:
    """The server's engine over a private store holding each source's made-up records."""
    reg = load_registry(ROOT)
    for source in sources:
        records = fixture_records(source)
        private.write_records(
            lake, reg.get(source), "all", records, [fetch_of(records[0]["document_url"], source.encode())]
        )
    return Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)


def quality_of(eng: Engine, source: str, records: list[dict[str, Any]]) -> Any:
    con = duckdb.connect(":memory:")
    return load_live(
        con, eng.registry.get(source), records, provenance=LiveProvenance("test", ("0" * 64,))
    ).quality


def labels_written(eng: Engine, source: str) -> dict[str, tuple[Any, ...]]:
    """Each fixture line's label, and the place, sex, race and sex, age and exposure staging writes for it."""
    con = duckdb.connect(":memory:")
    load_live(
        con, eng.registry.get(source), fixture_records(source), provenance=LiveProvenance("test", ("0" * 64,))
    )
    query = f"SELECT DISTINCT row_label, place, sex, race_sex, age_group, exposure FROM {source}"
    return {r[0]: r[1:] for r in con.execute(query).fetchall()}


def unread_label_rules(eng: Engine, source: str) -> set[tuple[str, int]]:
    """The label_columns rules no fixture line is the first to match: (column, rule's place). A rule whose pattern
    stopped matching would fail silently: a warning gone, a group read as everyone."""
    (step,) = (e for e in eng.registry.get(source).entry.source.extensions if e.name == "label_columns")
    records = fixture_records(source)
    unread = set()
    for column, rules in Args.model_validate(step.args).columns.items():
        first = {
            next(
                (
                    i
                    for i, rule in enumerate(rules)
                    if all(re.fullmatch(p, r[f] or "") for f, p in rule.when.items())
                ),
                None,
            )
            for r in records
        }
        unread |= {(column, i) for i in range(len(rules)) if i not in first}
    return unread


def compared_by_race(
    eng: Engine, source: str, condition: str, group: str, other_group: str
) -> list[list[Any]]:
    got = analysis.compare_rates(
        eng.registry, eng, condition=condition, location="Michigan", year=2024, group_by="race", group=group,
        other_group=other_group, source_id=source, fmt="json",
    )  # fmt: skip
    assert isinstance(got, dict)
    return got["rows"]


def suggested(eng: Engine, question: str) -> dict[str, str]:
    """suggest_datasets' verdict on each source for a question."""
    out = tools.suggest_datasets(eng.registry, question, engine=eng, fmt="json")
    assert isinstance(out, dict)
    return {r[0]: r[1] for r in out["rows"]}
