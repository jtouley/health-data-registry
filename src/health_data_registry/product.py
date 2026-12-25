"""The ODPS data product (contracts/health-data-registry.odps.yaml): the hub's products and their output ports.

Each output port is one catalogued source; its contractId and version name the ODCS contract it serves. The
server shows the product and port with every source, and `export-public` writes them into each release manifest.

`make contracts` writes every port that repeats another file (product_files): the hub's output ports from the
catalog and contracts, and each topic product's input ports and output versions from its views' contracts.
"""

from __future__ import annotations

import textwrap
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from health_data_registry.registry import Registry, load_yaml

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


# The ports `make contracts` writes sit between these two lines; the rest of an ODPS file is written by hand.
PORTS_START = (
    "# BEGIN generated ports (make contracts writes them: change the catalog or the contracts, never here)"
)
PORTS_END = "# END generated ports"


def _block(key: str, ports: list[dict[str, Any]]) -> str:
    body = yaml.safe_dump(ports, sort_keys=False, allow_unicode=True, width=10_000)
    return f"{key}:\n" + textwrap.indent(body, "  ")


def _with_ports(path: Path, text: str, block: str) -> str:
    """The file with its generated ports, between the two marker lines, replaced by `block`."""
    head, start, rest = text.partition(PORTS_START + "\n")
    _, end, tail = rest.partition(PORTS_END + "\n")
    if not end:
        raise ValueError(
            f"{path}: its generated ports go between these two lines, each exactly as here: "
            f"{PORTS_START!r} and {PORTS_END!r}"
        )
    return head + start + block + end + tail


def _with_versions(path: Path, text: str, versions: Mapping[str, str]) -> str:
    """The file with each output port's version replaced by its contract's, however the port is written."""
    doc = yaml.compose(text, Loader=yaml.SafeLoader)
    ports = {k.value: v for k, v in doc.value}.get("outputPorts") if doc else None
    found = ports.value if isinstance(ports, yaml.SequenceNode) else []
    for port in reversed(found):  # from the last, so the places of the ones before it stay right
        fields = {k.value: v for k, v in port.value}
        named = str(fields["contractId"].value) if "contractId" in fields else ""
        if named not in versions:
            continue  # product_problems says so
        if "version" not in fields or not fields["version"].value:
            raise ValueError(f"{path}: output port {named} has no version; add `version: {versions[named]}`")
        at = fields["version"]
        text = text[: at.start_mark.index] + versions[named] + text[at.end_mark.index :]
    return text


def hub_ports(registry: Registry) -> list[dict[str, Any]]:
    """The hub product's output ports: one per source the hub hosts or lists, which is every one without a private
    store (publish.public_sources). A listed source's port gives its catalog tier too."""
    return [
        {
            "name": ds.id,
            "description": ds.entry.summary or ds.entry.title,
            "type": "tables",
            "version": ds.contract.version,
            "contractId": ds.contract.id,
            "customProperties": [{"property": "hosted", "value": ds.entry.hosted}]
            + ([] if ds.entry.hosted else [{"property": "tier", "value": ds.entry.tier}]),
        }
        for ds in registry
        if ds.entry.tier != "private"
    ]


def _with_pii(text: str, pii: bool) -> str:
    """The file with `pii` in the product's `tags` or out of them; its other tags stay, in their order."""
    doc = yaml.compose(text, Loader=yaml.SafeLoader)
    found = next(((k, v) for k, v in doc.value if k.value == "tags"), None) if doc else None
    key, node = found if found else (None, None)
    tags = [] if node is None else [str(n.value) for n in node.value]
    if pii == ("pii" in tags):
        return text
    kept = [t for t in tags if t != "pii"] + (["pii"] if pii else [])
    flow = node is not None and bool(node.flow_style)
    body = yaml.safe_dump({"tags": kept}, default_flow_style=None if flow else False, width=10_000).rstrip(
        "\n"
    )
    if key is None or node is None:
        return f"{text}{body}\n"
    end = node if flow or not node.value else node.value[-1]  # a block list's own end runs past its items
    return text[: key.start_mark.index] + body + text[end.end_mark.index :]


def product_files(
    registry: Registry, models: Mapping[str, tuple[str, str | None]], pii: frozenset[str] = frozenset()
) -> dict[Path, str]:
    """Every ODPS file with its generated ports, given each model contract's (version, the mart it views or None).
    A product is tagged `pii` while a contract behind one of its ports has a column tagged `pii` (``pii`` names the
    model contracts that have one; the sources' are read here), and is never tagged `not_pii`.

    A topic product lists its output ports by hand (which views answer its question, each in its own words). Their
    versions, and the input ports (the marts those views read, in the order they are first read), are written here.
    """
    root, out = registry.root, {}
    if (root / PRODUCT_FILE).is_file():
        text = (root / PRODUCT_FILE).read_text(encoding="utf-8")
        ports = _block("outputPorts", hub_ports(registry))
        personal = any(
            "pii" in c.tags for ds in registry if ds.entry.tier != "private" for c in ds.contract.columns
        )
        out[PRODUCT_FILE] = _with_ports(PRODUCT_FILE, _with_pii(text, personal), ports)
    for product in load_products(root).values():
        path = PRODUCTS_DIR / f"{product.id}.odps.yaml"
        versions = {name: version for name, (version, _mart) in models.items()}
        text = _with_versions(path, (root / path).read_text(encoding="utf-8"), versions)
        views = [models.get(p.contract_id, ("", None))[1] for p in product.outputs]
        read = dict.fromkeys(mart for mart in views if mart in models)
        inputs = [{"name": m, "version": models[m][0], "contractId": m} for m in read if m is not None]
        personal = any(p.contract_id in pii for p in product.outputs) or any(i["name"] in pii for i in inputs)
        out[path] = _with_ports(path, _with_pii(text, personal), _block("inputPorts", inputs))
    return out
