"""#537: a generic series template names the catalog labels it serves (labels / except_labels), so a question about
one label binds only the templates that can answer it, never one whose metric filters it out by construction."""

from __future__ import annotations

import contextlib
import shutil
from pathlib import Path

import duckdb
import pytest
import yaml

from health_data_registry import tools
from health_data_registry.registry import (
    Dataset,
    GenericSeries,
    RegistryError,
    _check_left_out_labels,
    load_registry,
)

ROOT = Path(__file__).resolve().parents[1]
DS = "cdc_sti_state_rates"


def test_a_congenital_syphilis_question_binds_only_the_live_birth_rate() -> None:
    ds = load_registry(ROOT).get(DS)
    assert [s.metric for s in ds.condition_series("Congenital syphilis")] == [
        "state_congenital_syphilis_rate"
    ]
    for label in ds.entry.conditions.labels:
        if label != "Congenital syphilis":
            assert [s.metric for s in ds.condition_series(label)] == ["state_rate"], label


def test_the_rate_columns_unit_says_what_each_kind_of_row_is_counted_per() -> None:
    """One column holds rates per 100,000 population and, for congenital syphilis, per 100,000 live births: its
    unit, as describe_dataset gives it, names every base its measures declare."""
    reg = load_registry(ROOT)
    ds = reg.get(DS)
    bases = {m.unit for m in ds.semantic.measures if m.column == "rate"}
    assert len(bases) == 2
    out = tools.describe_dataset(reg, DS, fmt="json")
    assert isinstance(out, dict)
    (unit,) = [c["unit"] for c in out["columns"] if c["name"] == "rate"]
    assert unit.startswith("/100000 (") and all(base in unit for base in bases), unit


def test_a_template_without_labels_serves_every_label() -> None:
    g = GenericSeries(metric="m", measure="rate", time_dimension="year")
    assert g.serves("anything")
    assert not GenericSeries(metric="m", measure="rate", time_dimension="year", labels=["A"]).serves("B")
    assert not GenericSeries(metric="m", measure="rate", time_dimension="year", except_labels=["A"]).serves(
        "A"
    )
    with pytest.raises(ValueError, match="not both"):
        GenericSeries(metric="m", measure="rate", time_dimension="year", labels=["A"], except_labels=["B"])


def _with_templates(tmp_path: Path, templates: list[dict[str, object]], *, unnamed: str = "") -> Path:
    root = tmp_path / "repo"
    for d in ("catalog", "contracts", "semantic", "control_plane", "transform"):
        shutil.copytree(ROOT / d, root / d)
    path = root / "semantic" / f"{DS}.yaml"
    model = yaml.safe_load(path.read_text(encoding="utf-8"))
    model["generic_series"] = templates
    model["series"] = [s for s in model["series"] if s["condition"] != unnamed]
    path.write_text(yaml.safe_dump(model), encoding="utf-8")
    return root


def test_the_registry_refuses_a_label_no_catalog_lists_or_nothing_serves(tmp_path: Path) -> None:
    base = {"measure": "rate", "location_dimension": "place", "time_dimension": "year"}
    misspelt = [
        {**base, "metric": "state_rate", "except_labels": ["Congenital syphillis"]},
        {**base, "metric": "state_congenital_syphilis_rate", "labels": ["Congenital syphilis"]},
    ]
    with pytest.raises(RegistryError, match="doesn't list"):
        load_registry(_with_templates(tmp_path / "a", misspelt))
    unserved = [{**base, "metric": "state_congenital_syphilis_rate", "labels": ["Congenital syphilis"]}]
    # Every label the template leaves out still has a series of its own, so it is served.
    ds = load_registry(_with_templates(tmp_path / "b", unserved)).get(DS)
    assert ds.condition_series("Chlamydia") == []
    # With no template and no series named for it, the label is served by nothing: the load fails, naming it.
    with pytest.raises(RegistryError, match="no generic series serves 'Chlamydia', and no series of its own"):
        load_registry(_with_templates(tmp_path / "c", unserved, unnamed="Chlamydia"))


def _labels_its_metric_reads(ds: Dataset, g: GenericSeries) -> set[str]:
    """The catalogued labels left by the metric's filters on the condition column alone (a filter that also reads
    another column can't say a label is never there)."""
    dimension = ds.entry.conditions.dimension
    assert dimension is not None
    column = ds.semantic.dimension(dimension).column
    con = duckdb.connect()
    con.execute(f'CREATE TABLE labels ("{column}" VARCHAR)')
    con.executemany("INSERT INTO labels VALUES (?)", [[x] for x in ds.entry.conditions.labels])
    left = set(ds.entry.conditions.labels)
    for f in ds.semantic.metric(g.metric).filters:
        with contextlib.suppress(duckdb.BinderException):
            left &= {str(r[0]) for r in con.execute(f"SELECT * FROM labels WHERE {f}").fetchall()}
    return left


TEMPLATES = [(ds, g) for ds in load_registry(ROOT) for g in ds.semantic.generic_series]


@pytest.mark.parametrize(("ds", "g"), TEMPLATES, ids=lambda x: getattr(x, "id", getattr(x, "metric", None)))
def test_a_template_offers_no_label_its_metric_filters_out(ds: Dataset, g: GenericSeries) -> None:
    served = {x for x in ds.entry.conditions.labels if g.serves(x)}
    reads = _labels_its_metric_reads(ds, g)
    assert served <= reads
    if g.except_labels:  # and leaves out no label its metric does read
        assert served == reads


def test_a_label_left_out_by_mistake_fails_the_load() -> None:
    """Gonorrhea has series of its own, so only its metric's filters can show that the template should serve it."""
    semantic = load_registry(ROOT).get("cdc_atlasplus_sti").semantic
    _check_left_out_labels("x", semantic)
    g = next(x for x in semantic.generic_series if x.except_labels)
    wrong = g.model_copy(update={"except_labels": [*g.except_labels, "Gonorrhea"]})
    with pytest.raises(RegistryError, match="leaves out 'Gonorrhea'"):
        _check_left_out_labels("x", semantic.model_copy(update={"generic_series": [wrong]}))
