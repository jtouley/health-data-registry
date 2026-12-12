"""The ODPS data product (contracts/health-data-registry.odps.yaml): the hub's products and their output ports.

Each output port is one catalogued source; its contractId and version name the ODCS contract it serves. The
server shows the product and port with every source, and `export-public` writes them into each release manifest.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from health_data_registry.registry import load_yaml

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


def _read(path: Path) -> dict[str, Any]:
    """An ODPS file as a mapping; a file that isn't YAML or isn't a mapping is a plain ValueError, never a
    traceback (hard rule 12)."""
    try:
        doc = load_yaml(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        raise ValueError(f"{path}: not readable YAML ({e.__class__.__name__}); check its indentation") from e
    if not isinstance(doc, dict):
        raise ValueError(f"{path}: an ODPS DataProduct is a mapping of fields, not a {type(doc).__name__}")
    return doc


def load_ports(root: Path) -> dict[str, Port]:
    """Output ports by contract id; empty when the registry has no product file (e.g. a test registry)."""
    path = root / PRODUCT_FILE
    if not path.is_file():
        return {}
    doc = _read(path)
    if doc.get("kind") != "DataProduct":
        raise ValueError(f"{path}: kind must be DataProduct")
    ports: dict[str, Port] = {}
    for p in doc.get("outputPorts") or []:
        cp = _custom(p.get("customProperties"))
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


# Topic data products (ADR 0020, proposed): one ODPS file per product in contracts/products/, whose output ports
# are data product views (transform_gen.VIEW) and whose input ports are the marts those views read. The hub
# product above stays one port per source until the per-model release (ADR 0020 migration step 6).
PRODUCTS_DIR = Path("contracts") / "products"


@dataclass(frozen=True)
class TopicPort:
    name: str
    contract_id: str
    version: str


@dataclass(frozen=True)
class Product:
    id: str
    name: str
    version: str
    question: str
    inputs: tuple[TopicPort, ...]
    outputs: tuple[TopicPort, ...]


def _topic_ports(path: Path, items: Any) -> tuple[TopicPort, ...]:
    if items is None:
        return ()
    if not isinstance(items, list) or not all(isinstance(p, dict) for p in items):
        raise ValueError(f"{path}: each port is a mapping with name, contractId and version")
    return tuple(
        TopicPort(str(p.get("name", "")), str(p.get("contractId", "")), str(p.get("version", "")))
        for p in items
    )


def load_products(root: Path) -> dict[str, Product]:
    """Every topic data product, by id; empty when the registry has none."""
    products: dict[str, Product] = {}
    for path in sorted((root / PRODUCTS_DIR).glob("*.odps.yaml")):
        doc = _read(path)
        if (
            not isinstance(doc, dict)
            or doc.get("kind") != "DataProduct"
            or doc.get("id") != path.name.removesuffix(".odps.yaml")
        ):
            raise ValueError(f"{path}: a DataProduct whose id is its file name")
        products[str(doc["id"])] = Product(
            id=str(doc["id"]),
            name=str(doc.get("name", "")),
            version=str(doc.get("version", "")),
            question=str(_custom(doc.get("customProperties")).get("question") or ""),
            inputs=_topic_ports(path, doc.get("inputPorts")),
            outputs=_topic_ports(path, doc.get("outputPorts")),
        )
    return products


def product_problems(products: dict[str, Product], models: dict[str, tuple[str, str | None]]) -> list[str]:
    """What is wrong with the topic products, given each model contract's (version, the mart it views or None).

    A product has at least one output port. Each port names its contract and is named after it. Each output port is a view at its contract's version, listed once and in
    one product only; each input port is a mart (not a view) at its contract's version, listed once, that one of the
    product's views reads; and every mart a product's views read is one of its input ports."""
    problems: list[str] = []
    owner: dict[str, str] = {}
    for product in products.values():
        if not product.question:
            problems.append(f"{product.id}: states the question it answers (customProperties question)")
        if not product.outputs:
            problems.append(f"{product.id}: has no output port, so it serves nothing")
        for kind, ports in (("input", product.inputs), ("output", product.outputs)):
            for n, port in enumerate(ports, 1):
                if not port.contract_id:
                    problems.append(
                        f"{product.id}: {kind} port {n} ({port.name or 'no name'}) names no contractId"
                    )
                elif port.name != port.contract_id:
                    problems.append(
                        f"{product.id}: {kind} port {port.name or n} must be named after its contract, "
                        f"{port.contract_id}"
                    )
        inputs = {p.contract_id for p in product.inputs}
        read = {models[p.contract_id][1] for p in product.outputs if p.contract_id in models}
        for port in product.inputs:
            if port.contract_id in models and models[port.contract_id][1] is not None:
                problems.append(f"{product.id}: input port {port.contract_id} is a view, not a mart")
            elif port.contract_id in models and port.contract_id not in read:
                problems.append(f"{product.id}: input port {port.contract_id} is read by none of its views")
        for kind, ports in (("input", product.inputs), ("output", product.outputs)):
            listed = [p.contract_id for p in ports]
            for twice in sorted({c for c in listed if listed.count(c) > 1}):
                problems.append(f"{product.id}: lists {kind} port {twice} more than once")
        for port in product.inputs + product.outputs:
            if not port.contract_id:
                continue
            if port.contract_id not in models:
                problems.append(f"{product.id}: {port.contract_id} has no model contract")
            elif models[port.contract_id][0] != port.version:
                problems.append(
                    f"{product.id}: {port.contract_id} is at {models[port.contract_id][0]}, not {port.version}"
                )
        for port in product.outputs:
            viewed = models.get(port.contract_id, ("", None))[1]
            if port.contract_id in models and viewed is None:
                problems.append(f"{product.id}: output port {port.contract_id} is not a data product view")
            if viewed is not None and viewed not in inputs:
                problems.append(
                    f"{product.id}: {port.contract_id} reads {viewed}, which is not an input port"
                )
            if port.contract_id in owner and owner[port.contract_id] != product.id:
                problems.append(
                    f"{port.contract_id} is an output port of both {owner[port.contract_id]} and {product.id}"
                )
            owner[port.contract_id] = product.id
    for orphan in sorted(c for c, (_v, viewed) in models.items() if viewed is not None and c not in owner):
        problems.append(f"{orphan}: a data product view that no product lists as an output port")
    return problems
