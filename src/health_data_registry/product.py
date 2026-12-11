"""The ODPS data product (contracts/health-data-registry.odps.yaml): the hub's products and their output ports.

Two kinds of output port. A source port is one catalogued source; its contractId and version name the ODCS contract
it serves. The server shows the product and port with every source, and `export-public` writes them into each
release manifest. A data product's port (ADR 0020, proposed: one curated view per port) names its `dataProduct`, one
of the products the file's `dataProducts` declares; its contractId is a model contract in contracts/models/, the dbt
view that serves it. No tool reads a product port yet, and the hub publishes none.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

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
    doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if doc.get("kind") != "DataProduct":
        raise ValueError(f"{path}: kind must be DataProduct")
    return dict(doc)


def load_products(root: Path) -> dict[str, DataProduct]:
    """The data products the file declares (its customProperties dataProducts), by id; empty without the file."""
    doc = _document(root) or {}
    out: dict[str, DataProduct] = {}
    for item in _custom(doc.get("customProperties")).get("dataProducts") or []:
        product = DataProduct(str(item["id"]), str(item["name"]), str(item["question"]))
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
        product = _custom(p.get("customProperties")).get("dataProduct")
        if product is None:
            continue
        if str(product) not in products:
            raise ValueError(
                f"{PRODUCT_FILE}: port {p.get('name')} names an undeclared data product {product}"
            )
        port = ProductPort(
            str(product), str(p.get("name", "")), str(p.get("contractId", "")), str(p.get("version", ""))
        )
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
