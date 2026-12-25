"""A meeting that covers more than infectious disease (hard rule 11): a source whose catalog entry names
`infection_tags` serves only the abstracts that carry one, by the word rules of the day, to every reader, and keeps
every abstract in its store. Synthetic abstracts and synthetic word rules only."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path
from typing import Any

import duckdb
import pytest
import yaml
from dbt.adapters.duckdb.utils import SourceConfig

from health_data_registry import build_manifest as bm
from health_data_registry import dbt_raw, private, tools
from health_data_registry.query import Engine, QueryRefused
from health_data_registry.registry import INFECTION_ONLY_CAVEAT, Registry, RegistryError, load_registry
from tests.private_store_helpers import a_row

REPO = Path(__file__).resolve().parents[1]
ID = "apic_abstracts"
RULES_FILE = Path("control_plane/research_tags.yaml")
RULES = {
    "version": 1,
    "prior_work_area": "research_landscape",
    "tag_rules": {
        "condition_tags": {"zebra_fever": ["zebra fever"], "other_topic": ["heart"]},
        "design_tags": {"cohort": ["cohort"]},
        "data_source_tags": {"registry": ["registry"]},
    },
    "geography": {"places": ["Canada"], "case_sensitive": []},
    "named_data_sets": {"gbd": ["gbd"]},
}
BY_TITLE, BY_TEXT, OTHER = "10.1/title", "10.1/text", "10.1/other"
FIELDS = ["doi", "title", "condition_tags"]


def _rules(root: Path, zebra: str = "zebra fever") -> None:
    rules = yaml.safe_load(yaml.safe_dump(RULES))
    rules["tag_rules"]["condition_tags"]["zebra_fever"] = [zebra]
    (root / RULES_FILE).write_text(yaml.safe_dump(rules))


def _root(tmp_path: Path, **entry: Any) -> Path:
    """A registry of APIC's own entry, contract and semantic model, with synthetic word rules."""
    root = tmp_path / "registry"
    shutil.copytree(REPO / "control_plane", root / "control_plane")
    for rel in (f"contracts/{ID}.odcs.yaml", f"semantic/{ID}.yaml"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / rel, root / rel)
    doc = yaml.safe_load((REPO / f"catalog/{ID}.yaml").read_text(encoding="utf-8"))
    doc.update({"infection_tags": ["zebra_fever"], **entry})
    (root / "catalog").mkdir()
    (root / f"catalog/{ID}.yaml").write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True))
    _rules(root)
    return root


def _rows() -> list[dict[str, Any]]:
    """Stored as a harvest of an earlier day tagged them: no infection tag on the two that are about one, and one on
    the abstract that isn't."""
    return [
        a_row(BY_TITLE, title="Zebra fever in a cohort", condition_tags=""),
        a_row(BY_TEXT, title="A ward study", abstract_text="Patients with zebra fever.", condition_tags=""),
        a_row(OTHER, title="Heart failure", condition_tags="zebra_fever"),
    ]


@pytest.fixture
def tagged_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    found = _root(tmp_path)
    monkeypatch.setenv("HDR_REGISTRY", str(found))
    return found


def _stored(root: Path, tmp_path: Path) -> tuple[Registry, Path]:
    reg, lake = load_registry(root), tmp_path / "lake"
    private.write_rows(lake, reg.get(ID), "year=2025", _rows(), complete=True)
    return reg, lake


def _engine(reg: Registry, lake: Path) -> Engine:
    return Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)


def _served(reg: Registry, lake: Path) -> list[str]:
    out = _engine(reg, lake).query_sql(f"SELECT doi FROM {ID} ORDER BY doi")
    return [r[0] for r in out["rows"]]


def test_only_infection_abstracts_are_served_and_the_store_keeps_every_one(
    tagged_root: Path, tmp_path: Path
) -> None:
    reg, lake = _stored(tagged_root, tmp_path)
    stored = lake / "private" / ID / "year=2025.jsonl"
    before = stored.read_bytes()
    got = private.read_rows(lake, reg.get(ID))
    assert got is not None and {r["doi"] for r in got.rows} == {BY_TITLE, BY_TEXT} and got.complete
    # The served row carries the tags that selected it, not the ones stored.
    assert {r["condition_tags"] for r in got.rows} == {"zebra_fever"}
    assert _served(reg, lake) == sorted([BY_TITLE, BY_TEXT])
    assert _engine(reg, lake).manifest(ID).row_count == 2
    # The publish leak check still reads every held row, and nothing on disk changed.
    assert len(private.held_rows(lake, reg.get(ID))) == 3 and stored.read_bytes() == before


def test_every_answer_surface_says_the_selection_can_miss_abstracts(
    tagged_root: Path, tmp_path: Path
) -> None:
    reg, lake = _stored(tagged_root, tmp_path)
    entry = reg.get(ID).entry
    assert entry.served_by_infection_tag and entry.caveats.count(INFECTION_ONLY_CAVEAT) == 1
    assert entry.model_validate(entry.model_dump()).caveats == entry.caveats
    eng = _engine(reg, lake)
    assert any(INFECTION_ONLY_CAVEAT in c for c in eng.query_sql(f"SELECT doi FROM {ID}")["caveats"])
    assert INFECTION_ONLY_CAVEAT in str(tools.list_caveats(reg, source_id=ID))
    assert INFECTION_ONLY_CAVEAT in str(tools.describe_dataset(reg, ID, eng))


def test_find_prior_work_reads_the_served_rows(tagged_root: Path, tmp_path: Path) -> None:
    reg, lake = _stored(tagged_root, tmp_path)
    out = str(tools.find_prior_work(reg, _engine(reg, lake)))
    assert BY_TITLE in out and BY_TEXT in out and OTHER not in out


def test_a_changed_rule_applies_without_a_new_harvest(tagged_root: Path, tmp_path: Path) -> None:
    _, lake = _stored(tagged_root, tmp_path)
    other = tmp_path / "later"
    shutil.copytree(tagged_root, other)
    _rules(
        other, zebra="ward study"
    )  # the rules are read once per tagged_root and process, so a new tagged_root
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("HDR_REGISTRY", str(other))
        assert _served(load_registry(other), lake) == [BY_TEXT]


def test_rules_that_cannot_be_read_serve_nothing(tagged_root: Path, tmp_path: Path) -> None:
    reg, lake = _stored(tagged_root, tmp_path)
    broken = tmp_path / "broken"
    shutil.copytree(tagged_root, broken)
    (broken / RULES_FILE).write_text("version: 2\n")
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("HDR_REGISTRY", str(broken))
        with pytest.raises(QueryRefused, match="none are shown") as e:
            _engine(reg, lake).query_sql(f"SELECT doi FROM {ID}")
    assert e.value.code == "tag_rules_unavailable"


def test_a_store_with_no_infection_abstract_serves_no_rows(tagged_root: Path, tmp_path: Path) -> None:
    reg, lake = load_registry(tagged_root), tmp_path / "lake"
    private.write_rows(lake, reg.get(ID), "year=2025", [a_row(OTHER, title="Heart")], complete=True)
    assert _served(reg, lake) == []


def _source() -> SourceConfig:
    return SourceConfig(
        name="private_raw",
        identifier=ID,
        schema="private_raw",
        database=None,
        meta={"source_fields": FIELDS, "private_store": "rows", "live_only": False},
        tags=[],
    )


def _plugin(lake: Path, **config: str) -> list[tuple[Any, ...]]:
    plugin = dbt_raw.Plugin(name="hdr_raw", plugin_config={"lake": str(lake), **config})
    plugin.configure_connection(duckdb.connect())
    return sorted(plugin.load(_source()).fetchall())


def test_private_tier_dbt_reads_the_same_rows_with_the_stored_partitions_sha256(
    tagged_root: Path, tmp_path: Path
) -> None:
    _, lake = _stored(tagged_root, tmp_path)
    sha = hashlib.sha256((lake / "private" / ID / "year=2025.jsonl").read_bytes()).hexdigest()
    rows = _plugin(lake)
    assert [(r[0], r[2], r[4]) for r in rows] == [
        (BY_TEXT, "zebra_fever", sha),
        (BY_TITLE, "zebra_fever", sha),
    ]


def test_a_pinned_private_tier_build_reads_the_same_rows(tagged_root: Path, tmp_path: Path) -> None:
    reg, lake = _stored(tagged_root, tmp_path)
    inputs = bm.resolve_inputs(reg, lake, private_tier=True)
    copies = tmp_path / "copies"
    copies.mkdir()
    sql, warning = dbt_raw.private_pinned_sql(
        lake, ID, FIELDS, inputs, copies=copies, entry=dbt_raw.catalog_entry(tagged_root, ID)
    )
    assert warning is None
    assert sorted(r[0] for r in duckdb.connect().execute(sql).fetchall()) == [BY_TEXT, BY_TITLE]


def test_a_partition_that_changed_while_read_is_refused(tagged_root: Path, tmp_path: Path) -> None:
    _, lake = _stored(tagged_root, tmp_path)
    part = lake / "private" / ID / "year=2025.jsonl"
    with pytest.raises(dbt_raw.PinnedLoadRefused, match="changed while it was read"):
        dbt_raw.served_files(dbt_raw.catalog_entry(tagged_root, ID), [(part, "0" * 64)], tmp_path)


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ({"infection_tags": ["zebra_feber"]}, "no condition tag"),
        ({"infection_tags": []}, "at least 1 item"),
        ({"research_columns": None}, "needs portal: doi"),
    ],
)
def test_the_registry_refuses_a_selection_it_cannot_make(
    tmp_path: Path, entry: dict[str, Any], message: str
) -> None:
    with pytest.raises(RegistryError, match=message):
        load_registry(_root(tmp_path, **entry))


def test_the_sources_served_by_infection_tag_are_the_meetings_wider_than_infectious_disease() -> None:
    served = {ds.id for ds in load_registry(REPO) if ds.entry.served_by_infection_tag}
    assert served == {"acc_abstracts", "aha_abstracts", "asn_abstracts", "ats_abstracts", "chest_abstracts"}
