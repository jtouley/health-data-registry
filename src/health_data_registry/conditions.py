"""Condition lookups for the tools, read from dim_condition and dim_condition_link (the conformed condition dims).

dbt builds both models from the declarations: the catalog's condition labels and GBD pairings, the semantic models'
condition_synonyms, and the contracts' labelCrosswalk (transform_gen.dim_condition_sql, dim_condition_link_sql).
Until the server reads gate-passed builds (ADR 0020), it runs that same generated SQL in an in-memory DuckDB once
per registry and answers every lookup from the rows it returns; tests/test_conditions.py proves the text is the
one dbt runs. No condition fact is worked out here: name keys and words come from the dim's own columns.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb

from health_data_registry.registry import (
    Contract,
    Registry,
    code_root,
    default_root,
    parse_contract,
    spelling_key,
)
from health_data_registry.sql_quoting import quote_ident


@dataclass(frozen=True)
class Name:
    """One dim_condition row: a name a question may use, and the publisher's label it reads as."""

    dataset: str
    name: str
    label: str
    name_key: str
    name_words: str
    name_kind: str
    source: str
    quote: str | None
    note: str | None
    gbd_cause: str | None
    gbd_pathogen: str | None


@dataclass(frozen=True)
class Link:
    """One dim_condition_link row: a label the publisher used for a condition after an earlier one."""

    dataset: str
    earlier: str
    later: str
    relation: str
    evidence: str
    quote: str
    note: str


def model_contract(root: Path, model: str) -> Contract:
    """A dbt model's contract: under the registry's own root when it has one, else the repo checkout or the copy
    the wheel carries (as geo.py reads dim_place's)."""
    for base in (root, default_root(), code_root()):
        path = base / "contracts" / "models" / f"{model}.odcs.yaml"
        if path.is_file():
            import yaml

            return parse_contract(yaml.safe_load(path.read_text(encoding="utf-8")), expected_id=model)
    raise FileNotFoundError(f"contracts/models/{model}.odcs.yaml")


class ConditionDim:
    """dim_condition and dim_condition_link, materialised from the generated model SQL."""

    def __init__(self, registry: Registry) -> None:
        from health_data_registry import transform_gen as tg

        names = model_contract(registry.root, tg.DIM_CONDITION.stem)
        links = model_contract(registry.root, tg.DIM_CONDITION_LINK.stem)
        self.sql = {
            tg.DIM_CONDITION.stem: tg.dim_condition_sql(registry, names),
            tg.DIM_CONDITION_LINK.stem: tg.dim_condition_link_sql(registry, links),
        }
        con = duckdb.connect(":memory:")
        try:
            self.names = [Name(*r) for r in self._rows(con, tg.DIM_CONDITION.stem, names)]
            self.links = [Link(*r) for r in self._rows(con, tg.DIM_CONDITION_LINK.stem, links)]
        finally:
            con.close()
        self.label_kind = next(iter(dict(names.column("name_kind").code_list)))
        self.same_series = next(iter(dict(links.column("relation").code_list)))
        self._by_dataset: dict[str, list[Name]] = {}
        for n in self.names:
            self._by_dataset.setdefault(n.dataset, []).append(n)
        self.words = frozenset(w for n in self.names for w in n.name_words.split())

    def _rows(self, con: duckdb.DuckDBPyConnection, model: str, contract: Contract) -> list[tuple[Any, ...]]:
        con.execute(f"CREATE TABLE {model} AS {self.sql[model]}")
        return con.table(model).project(", ".join(quote_ident(c.name) for c in contract.columns)).fetchall()

    def of(self, dataset: str) -> list[Name]:
        """Every name of one source, its labels first, in catalog order."""
        return self._by_dataset.get(dataset, [])

    def labels(self, dataset: str) -> list[str]:
        return [n.label for n in self.of(dataset) if n.name_kind == self.label_kind]

    def exact(self, dataset: str, text: str) -> tuple[list[str], Name | None]:
        """The labels these words are, by spelling only: the publisher's own labels first; else the labels of the
        declared synonym they are (with that synonym's row)."""
        key = spelling_key(text)
        rows = [n for n in self.of(dataset) if n.name_key == key]
        own = [n.label for n in rows if n.name_kind == self.label_kind]
        if own:
            return own, None
        syn = [n for n in rows if n.name_kind != self.label_kind]
        return [n.label for n in syn], (syn[0] if syn else None)

    def links_of(self, dataset: str, label: str) -> list[Link]:
        return [x for x in self.links if x.dataset == dataset and label in (x.earlier, x.later)]
