"""series_labels (#31): a named series is a generic template bound to a label, so it is defined once."""

from __future__ import annotations

import pytest

from health_data_registry.registry import Dataset, RegistryError, load_registry, with_labelled_series


def _nndss() -> Dataset:
    return next(ds for ds in load_registry() if ds.id == "cdc_nndss_weekly")


def test_each_label_reads_exactly_what_its_templates_read_under_its_clinical_name() -> None:
    ds = _nndss()
    sm = ds.semantic
    for label, shown in sm.series_labels.items():
        named = [s for s in sm.series if s.condition == label]
        scope = sm.label_scopes.get(label)  # the label's declared ages or births go on its series
        assert [s.model_dump() for s in named] == [
            (scope.apply(x) if scope else x).model_dump()
            for block in (False, True)
            for g in sm.generic_series
            if (g.week_dimension is not None) == block
            for x in [g.bind(label, ds.entry.conditions.dimension, shown)]
        ]
        assert {s.label for s in named} == {shown}


def test_a_label_the_catalog_does_not_list_is_refused() -> None:
    ds = _nndss()
    unbound = ds.semantic.model_copy(update={"series": [], "series_labels": {"Not a label": "x"}})
    with pytest.raises(RegistryError, match="which the catalog's conditions don't list"):
        with_labelled_series(ds.entry, unbound)


def test_a_label_with_a_hand_written_series_too_is_refused() -> None:
    ds = _nndss()
    with pytest.raises(RegistryError, match="both a series_labels entry and a named series"):
        with_labelled_series(ds.entry, ds.semantic)  # its series already hold the bound ones


def test_labels_need_templates_to_bind() -> None:
    ds = _nndss()
    bare = ds.semantic.model_copy(update={"series": [], "generic_series": []})
    with pytest.raises(RegistryError, match="needs generic_series"):
        with_labelled_series(ds.entry, bare)


def test_a_labelled_series_binds_only_the_templates_that_serve_its_label() -> None:
    """#31 with #537: a template that leaves a label out binds no named series for it."""
    ds = _nndss()
    label = next(iter(ds.semantic.series_labels))
    templates = [g.model_copy(update={"except_labels": [label]}) for g in ds.semantic.generic_series]
    kept = ds.semantic.series_labels
    other = [name for name in kept if name != label]
    unbound = ds.semantic.model_copy(update={"series": [], "generic_series": templates})
    bound = {s.condition for s in with_labelled_series(ds.entry, unbound).series}
    assert bound == set(other) and other
