"""The ODPS data product (contracts/health-data-registry.odps.yaml): the hub's products and their output ports.

Two kinds of output port. A source port is one catalogued source; its contractId and version name the ODCS contract
it serves. The server shows the product and port with every source, and `export-public` writes them into each
release manifest. A data product's port (ADR 0020, proposed in PR #397: one curated view per port) names its `dataProduct`, one
of the products the file's `dataProducts` declares; its contractId is a model contract in contracts/models/, the dbt
view that serves it. No tool reads a product port yet, and the hub publishes none.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from health_data_registry.registry import load_yaml

if TYPE_CHECKING:
    from health_data_registry.registry import Contract

PRODUCT_FILE = Path("contracts") / "health-data-registry.odps.yaml"


@dataclass(frozen=True)
class Port:
    product_id: str
    product_version: str
    name: str
    contract_id: str
    version: str
    hosted: bool


def _custom(items: Any) -> dict[str, Any]:
    return {
        str(i["property"]): i.get("value") for i in items or [] if isinstance(i, dict) and "property" in i
    }


@dataclass(frozen=True)
class DataProduct:
    id: str
    name: str
    question: str


@dataclass(frozen=True)
class ProductPort:
    product: str
    name: str
    contract_id: str
    version: str


def _document(root: Path) -> dict[str, Any] | None:
    path = root / PRODUCT_FILE
    if not path.is_file():
        return None
    doc = load_yaml(path.read_text(encoding="utf-8")) or {}
    if doc.get("kind") != "DataProduct":
        raise ValueError(f"{path}: kind must be DataProduct")
    return dict(doc)


def load_products(root: Path) -> dict[str, DataProduct]:
    """The data products the file declares (its customProperties dataProducts), by id; empty without the file."""
    doc = _document(root) or {}
    out: dict[str, DataProduct] = {}
    for item in _custom(doc.get("customProperties")).get("dataProducts") or []:
        fields = item if isinstance(item, dict) else {}
        missing = [k for k in ("id", "name", "question") if not str(fields.get(k) or "").strip()]
        if missing:
            label = fields.get("id") or repr(item)
            raise ValueError(f"{PRODUCT_FILE}: data product {label} names no {', '.join(missing)}")
        product = DataProduct(str(fields["id"]), str(fields["name"]), str(fields["question"]))
        if product.id in out:
            raise ValueError(f"{PRODUCT_FILE}: data product {product.id} is declared twice")
        out[product.id] = product
    return out


def load_product_ports(root: Path) -> dict[str, ProductPort]:
    """The data products' output ports by contract id (each a model contract); refused when a port names a product
    the file doesn't declare."""
    doc = _document(root) or {}
    products = load_products(root)
    ports: dict[str, ProductPort] = {}
    for p in doc.get("outputPorts") or []:
        cp = _custom(p.get("customProperties"))
        if (
            "dataProduct" not in cp
        ):  # the same test load_ports uses, so every port is read by exactly one of them
            continue
        product = cp["dataProduct"]
        if product is None or str(product) not in products:
            raise ValueError(
                f"{PRODUCT_FILE}: port {p.get('name')} names an undeclared data product {product}"
            )
        port = ProductPort(
            str(product), str(p.get("name", "")), str(p.get("contractId", "")), str(p.get("version", ""))
        )
        if port.contract_id in ports:
            raise ValueError(f"{PRODUCT_FILE}: product port contract {port.contract_id} is declared twice")
        ports[port.contract_id] = port
    return ports


def load_ports(root: Path) -> dict[str, Port]:
    """The source output ports by contract id; empty when the registry has no product file (e.g. a test registry).
    A data product's port (one naming its dataProduct) is not a source port: load_product_ports reads those."""
    doc = _document(root)
    if doc is None:
        return {}
    ports: dict[str, Port] = {}
    for p in doc.get("outputPorts") or []:
        cp = _custom(p.get("customProperties"))
        if "dataProduct" in cp:
            continue
        port = Port(
            product_id=str(doc.get("id", "")),
            product_version=str(doc.get("version", "")),
            name=str(p.get("name", "")),
            contract_id=str(p.get("contractId", "")),
            version=str(p.get("version", "")),
            hosted=bool(cp.get("hosted", False)),
        )
        ports[port.contract_id] = port
    return ports


def port_view_columns(model: str, columns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A product port's dbt columns, for the view it is built as. A view takes no constraints (dbt-duckdb warns and
    drops them), so each column's not_null constraint, the only one generated, becomes a not_null data test there,
    an error like the constraint it replaces (#627's review)."""
    out = []
    for column in columns:
        col = {k: v for k, v in column.items() if k != "constraints"}
        if column.get("constraints"):
            col["data_tests"] = [
                {"not_null": {"name": f"{model}_{col['name']}_not_null"}},
                *col.get("data_tests", []),
            ]
        out.append(col)
    return out


def check_port_rows(
    port_id: str,
    cond: Mapping[str, Any],
    fact_id: str,
    facts: Mapping[str, Contract],
    source: Contract,
    resolve: Callable[[Any], Any],
) -> None:
    """Refuse a product port whose fact (fact_id, among the model contracts `facts`) is missing or is the port
    itself, or whose rowsWhere reads a column the fact doesn't declare or compares with `equals` a value outside the
    codes its source column's enum lists (the publisher's codebook), so a typo can't build an empty port. `resolve`
    reads a value declared elsewhere (transform_gen's sourceContract or catalog facts)."""
    if port_id == fact_id:
        raise ValueError(f"{port_id}: a product port reads its source's fact, never itself")
    fact = facts.get(fact_id)
    if fact is None:
        raise ValueError(f"{port_id}: sourceModel {fact_id} has no model contract in contracts/models/")
    leaves = [cond]
    while leaves:
        leaf = leaves.pop()
        if isinstance(leaf.get("all"), list):
            leaves += [c for c in leaf["all"] if isinstance(c, Mapping)]
            continue
        column = str(leaf.get("column"))
        if column not in fact.column_names:
            raise ValueError(f"{port_id}: rowsWhere reads {column}, which {fact_id} doesn't declare")
        field = fact.column(column).source_field
        codes = source.column(field).enum if field in source.column_names else ()
        if "equals" in leaf and codes and str(resolve(leaf["equals"])).strip() not in codes:
            raise ValueError(
                f"{port_id}: rowsWhere compares {column} with {leaf['equals']!r}, which is not one of the codes "
                f"{source.id} lists for {field} ({', '.join(codes)})"
            )
