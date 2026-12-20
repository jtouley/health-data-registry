"""dim_gbd_scope for the tools (#983): how the GBD cause or pathogen each catalog crosswalk names relates to the
observed condition, read from the mart dbt builds from each contract's gbdScope (transform_gen.dim_gbd_scope_sql).

The server never reads the mart from a hub release or a lake build. It runs the same generated SQL in an in-memory
DuckDB over the contracts it has installed, once per registry, as conditions.ConditionDim does for dim_condition.
So stdio and hosted read the same rows, and a release built with an earlier contract text (ADR 0026) is read with
the installed text's scope. The model contract is required: without it this raises at server start and in
validate, and nothing falls back to a scope read some other way.
"""

from __future__ import annotations

from typing import cast

import duckdb

from health_data_registry.conditions import model_contract
from health_data_registry.gbd_relation import Scope
from health_data_registry.registry import Registry

Row = tuple[str, str, str, str | None, Scope]


class ScopeDim:
    """dim_gbd_scope, materialised from the generated model SQL."""

    def __init__(self, registry: Registry) -> None:
        from health_data_registry import transform_gen as tg

        model = tg.DIM_GBD_SCOPE.stem
        contract = model_contract(registry.root, model)
        self.sql = tg.dim_gbd_scope_sql(registry, contract)
        scopes = set(dict(contract.column("scope").code_list))
        con = duckdb.connect(":memory:")
        try:
            con.execute(f"CREATE TABLE {model} AS {self.sql}")
            got = (
                con.table(model)
                .project('"dataset", "condition", "gbd_cause", "gbd_pathogen", "scope"')
                .fetchall()
            )
        finally:
            con.close()
        bad = sorted({str(r[4]) for r in got} - scopes)
        if bad:
            raise ValueError(f"dim_gbd_scope: scope {', '.join(bad)} is not in its contract's code list")
        self.rows: list[Row] = [cast(Row, tuple(r)) for r in got]
        self._by_key: dict[tuple[str, str], Scope] = {}
        for r in self.rows:
            if (r[0], r[1]) in self._by_key:
                raise ValueError(f"dim_gbd_scope: {r[0]} declares the scope of {r[1]!r} twice")
            self._by_key[(r[0], r[1])] = r[4]

    def scope(self, dataset: str, condition: str) -> Scope | None:
        """The declared scope of one source's crosswalk for a condition, or None where its contract declares none."""
        return self._by_key.get((dataset, condition))
