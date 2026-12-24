"""A small synthetic registry and lake, shaped like a real surveillance table, for unit tests."""

from __future__ import annotations

import hashlib
import json
import os
import textwrap
import time
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import registry as registry_loader
from health_data_registry.registry import CONDITION_MATCHING, Registry, load_registry
from health_data_registry.store import RawFetch, build_snapshot, write_ndjson
from tests import (
    registry_cache,  # caches the real registry before any test module imports it (#1001)
    sharding,
)

# The discovery settings and the sitemap list are private (private_settings.py): tests read invented ones from a
# folder, and no token of the developer's or the runner's can send a test to the private dataset. Set here, before
# any test module reads.
os.environ["HDR_SETTINGS_DIR"] = str(Path(__file__).resolve().parent / "fixtures" / "settings")
os.environ.pop("HDR_PRIVATE_HF_TOKEN", None)


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--shard",
        default=None,
        metavar="K/N",
        help="collect and run only the test files of the Kth of N time-balanced shares (CI's test shards; tests/sharding.py)",
    )


@pytest.fixture(autouse=True, scope="session")
def _no_inherited_pytest_addopts() -> Iterator[None]:
    """CI passes --shard and --cov in PYTEST_ADDOPTS, so its gated pytest line stays as it is. Every process that
    runs tests (each xdist worker, or the one process without xdist) has read it by now; take it out of the
    environment while tests run, so a test that runs pytest itself, on a directory without this conftest, doesn't
    inherit options that mean nothing there. Not in pytest_configure: xdist starts its workers after that, and they
    read it from the environment."""
    with pytest.MonkeyPatch.context() as mp:
        mp.delenv("PYTEST_ADDOPTS", raising=False)
        yield


# This shard's share, worked out once per process (the controller and each xdist worker find the same files and
# read the same weights, so every one keeps the same share): (the files it runs, the files every shard was given).
SHARD_FILES = pytest.StashKey[tuple[frozenset[str], frozenset[str]]]()


def pytest_configure(config: pytest.Config) -> None:
    config.pluginmanager.register(registry_cache, "hdr-registry-cache")
    spec = config.getoption("--shard")
    if not spec:
        return
    try:
        shard, of = sharding.parse(spec)
    except ValueError as e:
        raise pytest.UsageError(str(e)) from e
    root = config.rootpath
    args = [a.split("::", 1)[0] for a in config.args] or list(config.getini("testpaths")) or ["."]
    roots = [(config.invocation_params.dir / a) for a in args]
    files = sharding.find_test_files(roots, config.getini("python_files"), root)
    weights = sharding.load_weights(Path(__file__).with_name("shard_weights.json"))
    keep, _ = sharding.split(files, shard, of, weights)
    config.stash[SHARD_FILES] = (frozenset(keep), frozenset(files))
    config.pluginmanager.register(sharding.FileTimes(), "hdr-file-times")


def _repo_path(path: Path, config: pytest.Config) -> str | None:
    try:
        return path.resolve().relative_to(config.rootpath.resolve()).as_posix()
    except ValueError:
        return None


def _other_shards(path: Path, config: pytest.Config) -> bool:
    """True only for a test file the split gave to another shard. A file the split never saw (one pytest finds that
    tests/sharding.py does not) belongs to no shard, so every shard runs it: a gap in the split runs a file twice,
    never not at all."""
    share = config.stash.get(SHARD_FILES, None)
    if share is None:
        return False
    keep, every = share
    name = _repo_path(path, config)
    return name is not None and name in every and name not in keep


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    """With --shard, a test file of another shard's share is never collected (its module is never imported), so
    each shard collects only its own files. Directories, conftest.py and anything that isn't a test file are left to
    pytest. pytest asks this only about files it finds in a folder, not files named on the command line; those are
    deselected below instead."""
    if collection_path.is_file() and _other_shards(collection_path, config):
        return True
    return None


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """With --shard, the tests of a file named on the command line that another shard owns are
    deselected, after -m and -k."""
    if config.stash.get(SHARD_FILES, None) is None:
        return
    rest = [item for item in items if _other_shards(Path(str(item.path)), config)]
    if rest:
        drop = set(map(id, rest))
        config.hook.pytest_deselected(items=rest)
        items[:] = [item for item in items if id(item) not in drop]


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """A shard whose share is empty passed: there were fewer test files than shards, and the other shards ran them
    all. A run that found no test file at all still ends with pytest's "no tests collected", and so does a shard
    whose files hold no test that -m or -k selects (it fails closed; CI's shards each hold dozens of files with
    offline tests, so -m "not network" never empties one)."""
    share = session.config.stash.get(SHARD_FILES, None)
    if share is None:
        return
    keep, every = share
    total = len(every)
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None:
        reporter.ensure_newline()
        reporter.write_line(
            f"Shard {session.config.getoption('--shard')}: ran {session.testscollected} tests from {len(keep)} of "
            f"the {total} test files."
        )
    if session.exitstatus == pytest.ExitCode.NO_TESTS_COLLECTED and total > 0 and not keep:
        session.exitstatus = pytest.ExitCode.OK


CATALOG = """\
id: toy_cases
title: Toy notifiable condition cases by state and year
agency: CDC
publisher: Centers for Disease Control and Prevention
level: federal
country: US
research_areas: [infectious_disease]
years: {start: 2022, end: 2024}
geography: [nation, state]
shape: surveillance_series
grain: One row per reporting area, condition and year.
refresh: weekly
licence: {id: public-domain-us-federal, redistribution: true, terms_url: "https://www.cdc.gov/other/agencymaterials.html"}
hosting: public
citation: "CDC. Toy table. https://data.cdc.gov/d/toy0-toy0"
apa: {author: "Centers for Disease Control and Prevention", publisher: "U.S. Department of Health and Human Services"}
source:
  portal: socrata
  host: data.cdc.gov
  dataset: toy0-toy0
  landing_url: https://data.cdc.gov/d/toy0-toy0
  api_url: https://data.cdc.gov/resource/toy0-toy0.json
codebook_url: https://data.cdc.gov/d/toy0-toy0
caveats: [Counts for the latest year are provisional.]
gbd:
  location_column: reporting_area
  causes:
    - {condition: legionellosis, cause: Lower respiratory infections, pathogen: Legionella spp}
    - {condition: syphilis, cause: Syphilis}
contract: contracts/toy_cases.odcs.yaml
semantic_model: semantic/toy_cases.yaml
status: draft
"""

CONTRACT = """\
apiVersion: v3.0.2
kind: DataContract
id: toy_cases
version: 0.1.0
status: draft
customProperties:
  - {property: unreliableRule, value: {kind: none, description: "None stated (toy)."}}
  - {property: openQuestions, value: ["Is 'N' a true zero or not notifiable?"]}
schema:
  - name: toy_cases
    physicalName: toy_cases
    logicalType: object
    customProperties:
      - {property: totalRows, value: "reporting_area = 'US RESIDENTS'"}
      - {property: tableShape, value: surveillance_series}
      - property: conformedDimensions
        value:
          place:
            match: state_name
            matchOnly: true
            column: reporting_area
            places:
              US RESIDENTS: {key: USA, level: nation}
    properties:
      - name: reporting_area
        physicalType: VARCHAR
        logicalType: string
        required: true
        description: The state where the case lived, or US RESIDENTS for the national total.
        customProperties: [{property: role, value: dimension}, {property: sourceField, value: states}]
      - name: year
        physicalType: INTEGER
        logicalType: integer
        required: true
        description: MMWR year of report.
        customProperties: [{property: role, value: dimension}]
      - name: condition
        physicalType: VARCHAR
        logicalType: string
        required: true
        description: Notifiable condition.
        customProperties: [{property: role, value: dimension}, {property: sourceField, value: label}]
      - name: cases
        physicalType: BIGINT
        logicalType: integer
        description: Confirmed and probable cases reported that year.
        customProperties:
          - {property: role, value: measure}
          - {property: sourceField, value: m1}
          - {property: missingCodes, value: ["-", "N"]}
      - name: rate_per_100k
        physicalType: DOUBLE
        logicalType: number
        description: Cases per 100,000 residents, as published.
        customProperties: [{property: role, value: measure}, {property: sourceField, value: m2}]
"""

SEMANTIC = """\
dataset: toy_cases
version: 0.1.0
dimensions:
  - {name: state, column: reporting_area, type: categorical, non_additive: false, description: Reporting area}
  - {name: year, column: year, type: time, non_additive: false, description: MMWR year}
  - {name: condition, column: condition, type: categorical, non_additive: true, non_additive_reason: "each is a different condition", description: Condition}
measures:
  - {name: cases, column: cases, kind: count, unit: "1", description: reported cases}
  - {name: rate, column: rate_per_100k, kind: rate, unit: /100000, description: rate per 100k}
metrics:
  - {name: case_count, description: Reported cases, measure: cases, aggregation: sum, exclude_total_rows: true}
  - {name: case_rate, description: Published rate per 100k, measure: rate, aggregation: none, exclude_total_rows: false, uncertainty: none, uncertainty_reason: "The toy table gives no interval."}
series:
  - condition: legionellosis
    label: Legionellosis
    metric: case_count
    measure: cases
    filters: {condition: Legionellosis}
    location_dimension: state
    time_dimension: year
    case_status: confirmed and probable
    case_definition: CSTE 2005 (09-ID-04)
  - condition: legionellosis
    label: Legionellosis
    metric: case_rate
    measure: rate
    filters: {condition: Legionellosis}
    location_dimension: state
    time_dimension: year
  - condition: syphilis
    label: Syphilis
    metric: case_count
    measure: cases
    filters: {condition: Syphilis}
    location_dimension: state
    time_dimension: year
"""

RECORDS = [
    {"states": "MICHIGAN", "year": "2022", "label": "Legionellosis", "m1": "300", "m2": "3.0"},
    {"states": "MICHIGAN", "year": "2023", "label": "Legionellosis", "m1": "310", "m2": "3.1"},
    {"states": "MICHIGAN", "year": "2024", "label": "Legionellosis", "m1": "N", "m2": ""},
    {"states": "OHIO", "year": "2023", "label": "Legionellosis", "m1": "400", "m2": "3.4"},
    {"states": "MICHIGAN", "year": "2023", "label": "Syphilis", "m1": "1000", "m2": "10.0"},
    {"states": "US RESIDENTS", "year": "2023", "label": "Legionellosis", "m1": "9000", "m2": "2.7"},
]


def write_registry(
    root: Path, *, catalog: str = CATALOG, contract: str = CONTRACT, semantic: str = SEMANTIC
) -> Path:
    for d in ("catalog", "contracts", "semantic"):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "catalog" / "toy_cases.yaml").write_text(textwrap.dedent(catalog))
    (root / "contracts" / "toy_cases.odcs.yaml").write_text(textwrap.dedent(contract))
    (root / "semantic" / "toy_cases.yaml").write_text(textwrap.dedent(semantic))
    # The project's condition-matching declaration, as the real registry has it (general words, misspellings).
    matching = Path(__file__).resolve().parents[1] / CONDITION_MATCHING
    (root / CONDITION_MATCHING).parent.mkdir(parents=True, exist_ok=True)
    (root / CONDITION_MATCHING).write_text(matching.read_text(encoding="utf-8"))
    # The research index's tag rules are control-plane config read from the registry root (research_tags.py), as in
    # a real registry: the reviewed file itself, so a synthetic registry tags and searches as the real one does.
    rules = Path(__file__).resolve().parents[1] / "control_plane" / "research_tags.yaml"
    (root / "control_plane").mkdir(exist_ok=True)
    (root / "control_plane" / "research_tags.yaml").write_text(
        rules.read_text(encoding="utf-8"), encoding="utf-8"
    )
    return root


def without_whole_load(reg: Registry, dataset_id: str) -> Registry:
    """A few synthetic rows are never a publisher's whole load: the contract's wholeLoad rules are set aside."""
    ds = reg.get(dataset_id)
    quality = tuple(r for r in ds.contract.quality if not r.whole_load)
    held = replace(ds, contract=replace(ds.contract, quality=quality))
    return replace(reg, datasets={**reg.datasets, dataset_id: held})


def raw_fetch(url: str, payload: object, when: datetime | None = None) -> RawFetch:
    body = json.dumps(payload).encode()
    return RawFetch(
        url=url,
        content=body,
        sha256=hashlib.sha256(body).hexdigest(),
        retrieved_at=when or datetime(2026, 11, 24, 12, 0, tzinfo=UTC),
    )


@pytest.fixture(autouse=True)
def _isolated_read_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No test reads the user's cache, a real hub, or a publisher at run time unless it asks to."""
    monkeypatch.setenv("HDR_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("HDR_HUB", "off")  # the default public hub is never read by an offline test
    monkeypatch.delenv("HF_TOKEN", raising=False)
    monkeypatch.setenv("HDR_FETCH_AT_RUN_TIME", "0")
    monkeypatch.delenv("HDR_CONTROL_PLANE", raising=False)  # owner decisions: the export beside the registry
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data-home"))  # the default lake: never the user's own


@pytest.fixture(autouse=True)
def _golive_gate_passed(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests of everything but the go-live gate (hard rule 17) run with every synthetic dataset already through it,
    so a synthetic registry needs no review decisions, sealed runs or dbt models of its own. tests/test_golive.py
    asks for `golive_enforced` and runs the real gate."""
    if "golive_enforced" in request.fixturenames:
        return
    from health_data_registry import golive

    monkeypatch.setattr(golive, "assess", lambda ds, state: golive.GoLive(True))
    monkeypatch.setattr(golive, "load_state", lambda root: golive.State())
    monkeypatch.setattr(golive, "sets_problems", lambda root: [])
    monkeypatch.setattr(golive, "at_release", lambda ds, root: ds.golive)


@pytest.fixture
def golive_enforced() -> None:
    """The real go-live gate, as production runs it (see _golive_gate_passed)."""


@pytest.fixture(autouse=True)
def _toy_live_models(monkeypatch: pytest.MonkeyPatch) -> None:
    """A toy live-only source in a test's own registry gets its staging and intermediate models compiled here, from
    its contract, exactly as `make contracts` compiles the real ones into live_models.yml (transform_gen.live_sql),
    and a mart that passes intermediate through, with the row-count check such a mart carries (live.mart_rules): a
    toy has no mart model contract. A catalogued source always
    reads the committed file, whose marts come from contracts/models (tests/test_live_models.py)."""
    from health_data_registry import live
    from health_data_registry import transform_gen as tg

    packaged = live.models_for

    def models_for(ds: Any) -> list[dict[str, Any]]:
        if ds.id in live.compiled_models():
            return packaged(ds)
        texts = (tg.staging_sql(ds), tg.intermediate_sql(ds))
        layers = [
            {"name": f"{layer}_{ds.id}", "materialized": m, "sql": tg.live_sql(ds, text)}
            for (layer, _folder, m), text in zip(tg.LIVE_LAYERS, texts, strict=True)
        ]
        return [
            *layers,
            {
                "name": f"fct_{ds.id}",
                "materialized": "table",
                "sql": f'select * from "int_{ds.id}"',
                "checks": [
                    {
                        "id": f"fct_{ds.id}_rows_match_int_{ds.id}",
                        "severity": "error",
                        "test": "rows_match",
                        "compare": f"int_{ds.id}",
                    }
                ],
            },
        ]

    monkeypatch.setattr(live, "models_for", models_for)


@pytest.fixture(autouse=True)
def _no_straggler_outlives_its_test() -> Iterator[None]:
    """A helper a test left running past its deadline (a slow fake download) is a straggler, which poisons every
    hosted guard; wait for it here so it can't fail whichever test runs next (mutmut runs tests in its own order)."""
    from health_data_registry import deadline

    yield
    end = time.monotonic() + 10
    while deadline.stragglers() and time.monotonic() < end:
        time.sleep(0.02)


@pytest.fixture(scope="module")
def catalogue() -> Registry:
    """The repository's own registry, loaded once a module: the checkout's, whatever HDR_REGISTRY says, and
    through the module so the session's cache of it (registry_cache) is used."""
    return registry_loader.load_registry(registry_cache.REPO)


@pytest.fixture
def registry(tmp_path: Path) -> Registry:
    return load_registry(write_registry(tmp_path / "reg"))


@pytest.fixture
def lake(tmp_path: Path, registry: Registry) -> Path:
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "page.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(
        lake,
        registry.get("toy_cases"),
        [raw_fetch("https://data.cdc.gov/resource/toy0-toy0.json", RECORDS)],
        [f],
    )
    return lake


# A synthetic code state for builds made in tests: the registry roots tests write are not git checkouts.
TEST_CODE = {"commit": "0" * 40, "uv_lock_sha256": "1" * 64, "uncommitted_sha256": None}
TEST_ENGINES = {"python": "3.12.0", "dbt-core": "1.12.7", "dbt-duckdb": "1.10.0", "duckdb": "1.4.0"}


def pin_toy_build(registry: Registry, lake: Path) -> dict[str, Any]:
    """The pinned part of a build of `lake`, with a minimal dbt project in the registry root if it has none."""
    from health_data_registry import build_manifest as bm

    project = registry.root / bm.DBT_PROJECT
    if not project.is_file():
        project.parent.mkdir(parents=True, exist_ok=True)
        project.write_text("name: toy\nvars:\n  near_zero_ytd_max: 1\n")
    return bm.pin(registry, lake, code=TEST_CODE, engine_versions=TEST_ENGINES)


def pass_toy_build(registry: Registry, lake: Path, *, servable: bool = True) -> str:
    """Record a build of `lake` that passed (or was held by) the gate, as the gate writes it; returns its id."""
    from health_data_registry import build_manifest as bm
    from health_data_registry import release_gate as rg

    pinned = pin_toy_build(registry, lake)
    build = rg.Build(
        build_id=bm.build_id_of(pinned),
        generated_at="2026-11-25T12:00:00Z",
        dbt_version="1.12.7",
        invocation_id="inv-toy",
        models_built=1,
        tests_passed=1,
        passed=[{"test": "toy_cases_has_rows", "node": "test.toy.toy_cases_has_rows.1"}],
        rule_errors=[] if servable else [{"test": "toy_cases_codes", "error": "could not run"}],
    )
    bm.write_manifest(lake, bm.manifest_of(pinned, build))
    if servable:
        bm.point_latest(lake, build.build_id)
    return build.build_id
