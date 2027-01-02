"""Command line: serve [--http], refresh, fetch, fill-private, build-private-marts, discover, export-public, check-contracts, validate, eval,
publication-outlook, choose-output-format, sitemaps snapshot, dashboard-scan, harvest-doi, crawl-listing, pin-build, digest-build, gate,
decide, caps-report, and the analysis tools."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, get_args

from health_data_registry import access_audit
from health_data_registry.registry import (
    CatalogEntry,
    Dataset,
    Hosting,
    Registry,
    RegistryError,
    load_registry,
    load_yaml,
    sources_without_place,
)
from health_data_registry.store import FetchLog, lake_root

if TYPE_CHECKING:
    from health_data_registry.query import Engine


def _fetcher(registry: Registry, log: FetchLog | None = None):  # type: ignore[no-untyped-def]
    from health_data_registry.crawl import fetcher, shared_robots

    # One access policy for the whole command: the pace and any block hold across every dataset it reads.
    return fetcher(registry, log, robots=shared_robots(registry))


def _retry_waits(root: Path, source: str | None) -> list[float]:
    """The waits before a passing publisher error is tried again, for one named source (a refresh's own job): none
    for a run over many, or where there is no control plane."""
    from health_data_registry.landing import ingestion

    config = ingestion(root)
    return [] if config is None or source is None else config.crawl.retry_waits_s


def refresh(
    registry: Registry, ids: Sequence[str], *, max_rows: int | None, lake: Path, waits: Sequence[float] = ()
) -> int:
    from health_data_registry.crawl import LiveOnly, refresh_dataset
    from health_data_registry.quality import expected_ids, sample_blocked_message
    from health_data_registry.retries import say_refused

    failed = 0
    for dataset_id in ids:
        try:
            ds = registry.get(dataset_id)
            get = _fetcher(registry, FetchLog(lake, ds.id))  # one for every try: its pace and blocks hold
            m = refresh_dataset(ds, lake, get, max_rows=max_rows, waits=waits)
        except LiveOnly as e:  # restricted terms: never in the public lake; the server serves it
            print(f"skip {dataset_id}: {e}")
            continue
        except Exception as e:  # report and carry on with the next dataset
            failed += 1
            print(f"FAIL {dataset_id}: {e}", file=sys.stderr)
            say_refused(e)
            continue
        # A development sample is kept even when a blocking check fails on it, but the command still fails.
        if m.partial and (
            why := sample_blocked_message(dataset_id, m.quality, expected=expected_ids(ds.contract))
        ):
            failed += 1
            print(f"FAIL {dataset_id}: {why}", file=sys.stderr)
            continue
        print(f"ok   {dataset_id}: {m.row_count} rows, snapshot {m.snapshot_id}")
    return 1 if failed else 0


def parse(registry: Registry, dataset_id: str, *, lake: Path) -> int:
    from health_data_registry.crawl import parse_landed

    try:
        m = parse_landed(registry.get(dataset_id), lake)
    except Exception as e:
        print(f"FAIL {dataset_id}: {e}", file=sys.stderr)
        return 1
    print(f"ok   {dataset_id}: {m.row_count} rows, snapshot {m.snapshot_id}")
    return 0


# The commands that work on one named source: fetch it, or read its saved responses again.
ONE_SOURCE: dict[str, Callable[[Registry, argparse.Namespace, Path], int]] = {
    "fetch": lambda registry, a, lake: refresh(
        registry, [a.source], max_rows=a.max_rows, lake=lake, waits=_retry_waits(registry.root, a.source)
    ),
    "parse": lambda registry, a, lake: parse(registry, a.source, lake=lake),
}


def discover(registry: Registry, out: Path, previous: Path | None, settings: Path | None = None) -> int:
    from health_data_registry import private_settings

    with (
        private_settings.quiet_logs()
    ):  # the fetch code's warnings quote hosts, and this command's log is public
        return _discover(registry, out, previous, settings)


def _discover(registry: Registry, out: Path, previous: Path | None, settings: Path | None) -> int:
    """The weekly discovery job (discovery.py, ADR 0025): list the portals, mark what the catalog holds, screen what
    is new or changed when GEMINI_API_KEY is set, and write the run to ``out``. The key is never printed."""
    from health_data_registry import discovery, private_settings
    from health_data_registry.fetch import FetchRefused

    try:
        config = discovery.load_config(settings)
        candidates, rows, report = discovery.run(
            config,
            discovery.known_ids(ds.entry for ds in registry),
            discovery.read_previous(previous),
            os.environ.get(discovery.KEY_ENV) or None,
            fields=discovery.catalog_fields(registry),
        )
    except (discovery.DiscoveryError, private_settings.SettingsUnavailable) as e:
        print(f"Discovery stopped: {e}", file=sys.stderr)  # neither quotes a setting
        return private_settings.SETTINGS_FAILED
    except FetchRefused as e:
        print(f"Discovery stopped: a fetch was refused ({e.code}).", file=sys.stderr)
        return 1
    except Exception as e:  # a traceback's message could quote a setting: the type and the line only
        print(f"Discovery stopped: {private_settings.where(e)}.", file=sys.stderr)
        return 1
    discovery.write_run(out, config, candidates, rows, report)
    print(
        f"Listed {report.listed} datasets ({report.known} already in the catalog); screened {report.screened}, kept "
        f"{report.kept_from_last_run} earlier answers, {report.not_screened} not screened yet, {report.screen_errors} "
        f"with no usable answer; {report.tokens} tokens. Written to {out}."
    )
    if report.listing_wait_seconds:
        print(
            f"The listings waited {report.listing_wait_seconds:g} s for busy catalog pages, out of the run's "
            f"{config.max_run_minutes} minutes.",
            file=sys.stderr,
        )
    for note in report.public_notes:
        print(note, file=sys.stderr)
    return 0


def fill_private(
    registry: Registry, dataset_id: str, *, only: Sequence[str] | None, lake: Path, if_due: bool = False
) -> int:
    """Read a private-store source's pages into its own private store, a partition at a time (private_fill)."""
    from health_data_registry.access import CrawlStopped
    from health_data_registry.private import PrivateRefused
    from health_data_registry.private_fill import fill

    try:
        ds = registry.get(dataset_id)
        get = _fetcher(registry, FetchLog(lake, ds.id))
        summary = fill(lake, ds, get, only=only or None, if_due=if_due)
    except (PrivateRefused, CrawlStopped, ValueError) as e:  # CrawlStopped: another crawler holds the host
        print(f"FAIL {dataset_id}: {e}", file=sys.stderr)
        return 1
    if summary.not_due is not None:
        print(f"ok   {dataset_id}: last read {summary.not_due}, so no read is due yet; nothing was fetched")
        return 0
    print(f"ok   {dataset_id}: {len(summary.written)} partitions stored, {summary.rows} records")
    for warning in summary.warnings:  # a GitHub annotation in the fill workflow
        print(f"::warning::{dataset_id}: {warning}")
    if only:  # private.read_rows reads a local store before the hub's, whatever it holds
        print(
            f"note {dataset_id}: this lake's private store now holds only the partitions filled here, and a server "
            "on this lake reads it instead of the private hub copy; delete it to read the hub copy again"
        )
    for name, why in summary.unread.items():
        print(f"FAIL {dataset_id}: partition {name} couldn't be read: {why}", file=sys.stderr)
    if summary.stale is not None:
        print(f"FAIL {dataset_id}: {summary.stale}", file=sys.stderr)
    if summary.failed is not None:
        print(
            f"FAIL {dataset_id}: stopped at partition {summary.failed}: {summary.reason}; the partitions before it "
            "are stored, and the next run reads it again",
            file=sys.stderr,
        )
        return 1
    return 1 if summary.unread or summary.stale else 0


def _missing_place_or_apa(registry: Registry) -> int:
    missing_place = sources_without_place(registry)
    if missing_place:
        print(
            f"FAIL {', '.join(missing_place)}: the source contract does not say how its place labels reach "
            "dim_place (conformedDimensions.place)",
            file=sys.stderr,
        )
        return 1
    missing_apa = [ds.id for ds in registry if ds.entry.apa is None]
    if missing_apa:
        print(
            f"FAIL {', '.join(missing_apa)}: no apa block, so no APA citation can be built; add apa.author "
            "(and apa.publisher where it isn't the author)",
            file=sys.stderr,
        )
        return 1
    return 0


def build_private_marts(registry: Registry, dataset_id: str, *, lake: Path) -> int:
    """Save the marts that read a private-store source, built from its stored reads (derived_marts.py)."""
    from health_data_registry.derived_marts import materialize
    from health_data_registry.private import PrivateRefused

    try:
        written = materialize(lake, registry, dataset_id)
    except (PrivateRefused, KeyError, ValueError) as e:
        print(f"FAIL {dataset_id}: {e}", file=sys.stderr)
        return 1
    print(f"ok   {dataset_id}: marts written: {', '.join(written) or 'none (unchanged, or none reads it)'}")
    return 0


def private_command(registry: Registry, a: argparse.Namespace) -> int:
    """The private-store jobs: ingest (ingest.py), fill a source's reads, or build the marts over them."""
    if a.cmd == "host-state":
        from health_data_registry import ingest

        return ingest.fetch_host_state(ingest.client(), Path(a.to))
    if a.cmd in ("ingest", "ingest-jobs"):
        return ingest_command(registry, a)
    if a.cmd == "build-private-marts":
        return build_private_marts(registry, a.dataset, lake=lake_root())
    return fill_private(registry, a.dataset, only=a.only, lake=lake_root(), if_due=a.if_due)


def ingest_command(registry: Registry, a: argparse.Namespace) -> int:
    """The config-driven ingest job (ingest.py): the job list, or one source's run."""
    import json

    from health_data_registry import ingest

    if a.cmd == "ingest-jobs":
        names = ingest.jobs(registry, a.kind, scheduled=a.scheduled)
        if a.unread:
            names = ingest.unread_jobs(registry, lake_root(), names)
        print(f"sources={json.dumps(names)}")
        return 0
    return ingest.command(registry, lake_root(), a.dataset, years=a.years, scheduled=a.scheduled,
                          store=not a.no_store, max_requests=a.max_requests, unread=a.unread)  # fmt: skip


def _outside_odcs(root: Path) -> bool:
    """Print how the contracts fit the official ODCS schema (odcs_schema.py); True when one doesn't."""
    from health_data_registry.odcs_schema import API_VERSION, SchemaUnusable, check_contracts

    try:
        problems, count = check_contracts(root)
    except SchemaUnusable as e:
        problems, count = [str(e)], 0
    for line in problems:
        print(f"FAIL ODCS schema: {line}", file=sys.stderr)
    if not problems:
        print(f"ok   ODCS schema {API_VERSION}: {count} contracts checked")
    return bool(problems)


def _contracts_unfit(registry: Registry) -> bool:
    return bool(_missing_place_or_apa(registry)) or _outside_odcs(registry.root)


def _check_condition_labels(registry: Registry, engine: Engine) -> int:
    """Each local snapshot's condition labels against the catalog's list, a line a source; returns how many fail."""
    from health_data_registry.build_manifest import checks_qualify
    from health_data_registry.tools import unlisted_condition_labels

    failed = 0
    for ds_id, extra in unlisted_condition_labels(registry, engine).items():
        if extra is None:
            print(f"skip {ds_id}: no local snapshot, so its condition labels weren't checked")
        elif isinstance(extra, str):
            failed += 1
            print(f"FAIL {ds_id}: {extra}", file=sys.stderr)
        elif extra:
            qualifies = checks_qualify()
            failed += not qualifies
            print(
                f"{'warn' if qualifies else 'FAIL'} {ds_id}: the snapshot has condition labels the catalog doesn't "
                "list: " + "; ".join(repr(x) for x in extra),
                file=sys.stdout if qualifies else sys.stderr,
            )
        else:
            print(f"ok   {ds_id}: every condition label in the snapshot is catalogued")
    return failed


def validate(registry: Registry, lake: Path) -> int:
    """Every entry loaded and cross-checked (load_registry did that); then each local snapshot's condition labels
    against the catalog's list, as answers show them. A label the catalog doesn't list fails: add it from the
    publisher's codebook. In the release build (HDR_CHECKS_QUALIFY) it only warns, so it holds no source's release:
    the data check issue names the source, and dbt's flag_unmapped_labels queues the label."""
    from health_data_registry.query import Engine
    from health_data_registry.transform_gen import model_contracts

    for ds in registry:
        print(
            f"ok   {ds.id}: contract {ds.contract.version} ({ds.entry.status}), {len(ds.semantic.metrics)} metrics"
        )
        if ds.entry.source.portal is not None:
            print(
                f"warn {ds.id}: source.portal is the older name of source.type and is read for one more release; "
                f"write type: {ds.entry.source.kind}"
            )
    if _contracts_unfit(registry):
        return 1
    try:
        models = model_contracts(registry.root)
    except RegistryError as e:
        print(f"FAIL {e}", file=sys.stderr)
        return 1
    for path, contract in models:
        print(f"ok   {contract.id}: model contract {contract.version} ({path})")
    # The condition dims the tools look names up in: a synonym kind outside dim_condition's code list fails here,
    # not at question time.
    try:
        dim = registry.conditions
    except (RegistryError, ValueError) as e:
        print(f"FAIL condition dims: {e}", file=sys.stderr)
        return 1
    print(f"ok   condition dims: {len(dim.names)} names, {len(dim.links)} label links")
    try:
        scopes = registry.gbd_scopes
    except (RegistryError, ValueError, FileNotFoundError) as e:
        print(f"FAIL dim_gbd_scope: {e}", file=sys.stderr)
        return 1
    print(f"ok   dim_gbd_scope: {len(scopes.rows)} declared scopes")
    # Topic data products (contracts/products/): each port against the model contracts.
    from health_data_registry.product import load_products, product_problems
    from health_data_registry.transform_gen import mart_view, ports_of, view_mart

    try:
        products = load_products(registry.root)
        bad = product_problems(products, ports_of(models))
    except ValueError as e:
        bad = [str(e)]
    # Each view against its mart, as `make contracts` checks it: labels, columns, source_id, conformed dimensions.
    by_id = {c.id: c for _p, c in models}
    for _p, contract in models:
        if mart_view(contract) is not None:
            try:
                view_mart(contract, by_id, registry)
            except ValueError as e:
                bad.append(str(e))
    if bad:
        for why in bad:
            print(f"FAIL data products: {why}", file=sys.stderr)
        return 1
    print(f"ok   data products: {len(products)} checked")
    # The server reads no decisions from a damaged export, and shows a catalog review no decision records as a
    # draft; validate fails on either (decisions.py, registry.decision_problems).
    from health_data_registry.decisions import DecisionError, export_dir

    if registry.decision_problems:
        for why in registry.decision_problems:
            print(f"FAIL owner decisions: {why}", file=sys.stderr)
        return 1
    log = registry.decisions
    try:
        where = export_dir(registry.root)
    except DecisionError as e:
        print(f"FAIL owner decisions: {e}", file=sys.stderr)
        return 1
    if not (where / "manifest.json").is_file():
        print(
            f"warn owner decisions: no export found at {where}, so nothing is decided (every contract a draft)"
        )
    else:
        print(f"ok   owner decisions: {len(log.events)} recorded, {len(log.in_force())} in force ({where})")
    # The go-live checks (golive.py, hard rule 17): an unreadable config or run export makes nothing pass; validate
    # fails on it, and on a run whose question set isn't registered in control_plane/readiness_runs/sets.jsonl for that contract.
    from health_data_registry import golive

    if registry.golive_problems:
        for why in registry.golive_problems:
            print(f"FAIL go-live checks: {why}", file=sys.stderr)
        return 1
    if bad := golive.sets_problems(registry.root):
        for why in bad:
            print(f"FAIL go-live checks: {why}", file=sys.stderr)
        return 1
    hosted = [ds for ds in registry if ds.entry.hosted]  # the release publishes these; count only them
    live = sum(ds.golive.ready for ds in hosted)
    print(f"ok   go-live checks: {live} passed, {len(hosted) - live} not passed yet (published, with a note)")
    engine = Engine(registry=registry, lake=lake, hub=None, fetch_at_run_time=False)
    from health_data_registry.format_choice import RubricError, load_rubric

    failed = 0
    try:
        rubric = load_rubric()
        print(f"ok   format rubric {rubric.version} ({rubric.status}), sha256 {rubric.sha256[:12]}")
    except RubricError as e:
        failed += 1
        print(f"FAIL format rubric: {e}", file=sys.stderr)
    from health_data_registry import research_tags

    try:
        tag_rules = research_tags.tables()
        print(
            f"ok   research index tag rules ({research_tags.CONFIG_PATH}): {len(tag_rules['PLACE_NAMES'])} places"
        )
    except research_tags.ResearchTagsError as e:
        failed += 1
        print(f"FAIL research index tag rules: {e.detail}", file=sys.stderr)
    failed += _check_condition_labels(registry, engine)
    return 1 if failed else 0


def _code_state(registry: Registry, commit: str | None) -> dict[str, Any]:
    """The checkout's commit, uv.lock and uncommitted changes, read with the Trusted gate's git helper."""
    from health_data_registry.build_manifest import code_state
    from health_data_registry.ratchet import _git

    return code_state(registry.root, git=_git, commit=commit)


def pin_build(a: Any) -> int:
    """Before dbt runs: resolve each stored source's LATEST once and write the build's pinned part, which the
    dbt_raw plugin then reads instead of LATEST (HDR_BUILD_PIN). Prints the build id: with --id-only, the id alone
    on standard output (for DBT_ENV_CUSTOM_ENV_HDR_BUILD_ID) and the summary on standard error."""
    import os

    from health_data_registry import build_manifest as bm

    try:
        registry = load_registry()
        pinned = bm.pin(
            registry,
            lake_root(),
            code=_code_state(registry, a.commit or os.environ.get("GITHUB_SHA")),
            live_only_fixtures=a.live_only_fixtures,
            private_tier=a.private_tier,
        )
        build_id = bm.write_pin(a.out, pinned)
    except (RegistryError, bm.BuildManifestError) as e:
        print(f"The build was not pinned: {e}.", file=sys.stderr)
        return 1
    info = sys.stderr if a.id_only else sys.stdout
    print(f"Pinned {build_id} in {a.out}:", file=info)
    for line in bm.summary(pinned):
        print(line, file=info)
    if pinned["code"]["uncommitted_sha256"]:
        print("Note: the checkout has uncommitted changes, so this build can't be published.", file=info)
    if a.id_only:
        print(build_id)
    return 0


def keep_mart(a: Any) -> int:
    """After a lookup's stores are sent home: build its private mart with dbt and keep it (openalex_marts.py)."""
    import os

    from huggingface_hub import HfApi

    from health_data_registry import build_manifest as bm
    from health_data_registry import openalex_marts, private, private_settings

    token = os.environ.get(private.HF_TOKEN_ENV, "").strip()
    if not token:
        print(f"{private.HF_TOKEN_ENV} is not set, so no saved copy can be kept.", file=sys.stderr)
        return 1
    try:
        registry = load_registry()
        code = _code_state(registry, os.environ.get("GITHUB_SHA"))
        ds = registry.get(a.dataset)
        with private_settings.quiet_logs():  # this log is public, and a hub warning quotes an address
            said = openalex_marts.keep(registry, lake_root(), ds, HfApi(token=token), code=code)
    except (bm.BuildManifestError, openalex_marts.MartRefused) as e:
        print(f"::error::The mart wasn't saved: {e}.", file=sys.stderr)
        return 1
    except Exception as e:  # anything else could name a private address: only its type and line are said
        print(f"::error::The mart wasn't saved: {private_settings.where(e)}.", file=sys.stderr)
        return 1
    print("\n".join(said))
    return 0


def digest_build(a: Any) -> int:
    """After dbt runs: write the content digest of every table the build wrote (build_manifest.output_digest), which
    the gate records in build.json and checks again at confirm (#538)."""
    from health_data_registry import build_manifest as bm

    try:
        run = bm.run_identity(a.target)
        digest = bm.write_outputs(a.out, bm.output_digest(_transform_db(a.db), **run))
    except (OSError, bm.BuildManifestError) as e:
        print(f"The build's tables were not digested: {e}.", file=sys.stderr)
        return 1
    print(f"Digested the build's tables in {a.out} (sha256 {digest}).")
    return 0


def _transform_db(given: Path | None) -> Path:
    """The build's DuckDB file: --db, else $HDR_TRANSFORM_DB as dbt reads it (dbt runs in transform/, so a relative
    value is relative to transform/), else dbt's default, transform/target/transform.duckdb."""
    if given is not None:
        return given
    value = os.environ.get("HDR_TRANSFORM_DB", "target/transform.duckdb")
    path = Path(value)
    return path if path.is_absolute() else Path("transform") / path


def _outputs_or_problem(a: Any, problems: list[str], build_id: str) -> dict[str, Any] | None:
    """The digest of the tables the build wrote (`digest-build`), checked against this build and its run record
    (release_gate.digest_problems), or None with the reason in `problems`, which holds the build."""
    from health_data_registry import build_manifest as bm
    from health_data_registry.release_gate import digest_problems

    try:
        outputs = bm.read_outputs(a.outputs or a.target / bm.OUTPUTS_FILE)
    except bm.BuildManifestError as e:
        problems.append(str(e))
        return None
    found = digest_problems(a.target, outputs, build_id)
    problems.extend(found)
    return None if found else outputs


def gate(a: Any) -> int:
    """The release gate: the expected models and tests come from the contracts; the build id from the pin made
    before dbt ran, which must match the pin made here from this checkout and lake. Anything unreadable holds the
    release."""
    import os

    from health_data_registry import build_manifest as bm
    from health_data_registry.release_gate import (
        GateInputMissing,
        expected_from,
        hold,
        run,
        run_confirm,
    )

    ops = a.ops or lake_root() / "ops"
    lake = lake_root()
    try:
        registry = load_registry()
        expected = expected_from(registry)
    except (RegistryError, GateInputMissing, ValueError) as e:
        if not a.confirm:
            bm.clear_latest(lake)
        print(f"The release is held: the contracts could not be read ({e}).", file=sys.stderr)
        return 1
    try:
        pinned = bm.read_pin(a.pin or a.target / bm.PIN_FILE)
        # This job's own engines (it installs the same uv.lock), so the pin's are checked, not taken on trust; only
        # the Python patch version is the pin's.
        here = bm.pin(
            registry,
            lake,
            code=_code_state(registry, a.commit or os.environ.get("GITHUB_SHA")),
            engine_versions={**bm.engines(), "python": pinned["engines"]["python"]},
        )
    except bm.BuildManifestError as e:
        reason = f"The release is held: {e}."
        if not a.confirm:
            bm.clear_latest(lake)
        hold(ops, reason)
        print(reason, file=sys.stderr)
        return 1
    problems = [
        f"the build read other inputs than this checkout and lake hold ({', '.join(diff)})"
        for diff in [bm.differences(pinned, here)]
        if diff
    ]
    if pinned["code"]["uncommitted_sha256"]:
        problems.append("the build ran on uncommitted code, and only a build of a commit can be published")
    outputs = _outputs_or_problem(a, problems, bm.build_id_of(pinned))
    if a.confirm:
        ok, message = run_confirm(
            a.target,
            ops,
            a.confirm,
            expected=expected,
            inputs=pinned,
            problems=problems,
            lake=lake,
            outputs=outputs,
        )
    else:
        from health_data_registry.release_gate import golive_summary

        ok, message = run(
            a.target,
            ops,
            expected=expected,
            inputs=pinned,
            run_date=a.run_date,
            problems=problems,
            lake=lake,
            golive=golive_summary(registry),
            outputs=outputs,
        )
    print(message, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


def export_public(
    registry: Registry,
    to: str,
    *,
    lake: Path,
    run_date: str | None,
    tag_file: Path | None = None,
    build: str | None = None,
    left_out: Sequence[str] = (),
) -> int:
    from health_data_registry.publish import PublishCheckFailed, export_public

    try:
        result = export_public(registry, lake, to, run_date=run_date, build=build, left_out=left_out)
    except PublishCheckFailed as e:
        print(f"export stopped: {e}", file=sys.stderr)
        return 1
    for line in result.summary():
        print(line)
    if tag_file is not None and result.tag:  # only a hub upload is tagged; the gate confirms this exact tag
        tag_file.write_text(result.tag + "\n", encoding="utf-8")
    return 0


def _drift(ds: Dataset, reads: Sequence[str], served: set[str]) -> str:
    """Why the next load would refuse the fields the publisher serves today: one the load reads is gone, or a staging
    step's layout check says no (a pivot: a year column its layout doesn't list). Empty when it would read them."""
    from health_data_registry.adapters.extensions import ExtensionLayoutRefused
    from health_data_registry.history import METADATA
    from health_data_registry.staging import staged_source

    # What the registry adds to a stored read, and what only its stored reads hold, is never asked of the publisher.
    history = ds.entry.history
    ours = METADATA | set(history.retired_fields if history else ())
    missing = sorted(set(reads) - served - ours)
    if missing:
        return f"publisher no longer serves {', '.join(missing)}"
    try:
        staged_source(ds.entry, "raw", served)
    except ExtensionLayoutRefused as e:
        return str(e)
    return ""


def _served_line(reads: Sequence[str], contract_fields: Sequence[str]) -> str:
    """What a passing drift check checked, naming the contract fields it didn't (a staging step makes them)."""
    made = sorted(set(contract_fields) - set(reads))
    unchecked = f"; not checked, because a staging step makes them: {', '.join(made)}" if made else ""
    return f"all {len(set(reads))} fields it reads are served{unchecked}"


def _drift_skip(entry: CatalogEntry) -> str | None:
    """Why the drift check doesn't ask the publisher about this source; None when it does."""
    from health_data_registry import history
    from health_data_registry.adapters import capabilities

    if entry.private_store == "records" and (entry.history is None or history.of_report_files(entry)):
        return "filled by its own job, which checks what it reads; its publisher isn't asked a second time"
    if capabilities(entry).checks_layout_on_read:
        return "its adapter type checks the publisher's layout on every read"
    if getattr(entry.source.config(), "listing", None) is not None:
        return (
            "a listing of item pages, not read here. Its own crawl stops on a reply that isn't the publisher's "
            "item page, and leaves a field it can't read empty, named in parse_problems"
        )
    return None


def check_contracts(registry: Registry, hosting: str | None = None, source: str | None = None) -> int:
    """Does each publisher still serve every field its contract reads? (The weekly drift check.)

    With `hosting`, only the sources whose catalog entry declares that hosting. With `source`, only that one: the
    weekly refresh checks each source beside its own fetch, so one that changed costs only its own pull; one whose
    adapter checks the layout on every read was checked by that fetch, so it passes here. A source read as a
    listing of item pages is skipped too: its contract's fields are made from the saved pages, by its own crawl.
    Otherwise a run that reads no publisher at all (nothing selected, or every source selected skipped) fails
    rather than pass having checked nothing."""
    from health_data_registry.adapters import publisher_fields
    from health_data_registry.staging import raw_fields

    which = f"with hosting: {hosting}" if hosting else "in the catalog"
    datasets = [ds for ds in registry if hosting is None or ds.entry.hosting == hosting]
    if source is not None:
        datasets = [ds for ds in datasets if ds.id == source]
        which = f"named {source}"
    if not datasets:
        print(f"FAIL no source {which}, so there is nothing to check", file=sys.stderr)
        return 1
    from health_data_registry.retries import again, fetch_passing, say_refused

    get = _fetcher(registry)
    waits = _retry_waits(registry.root, source)
    bad = 0
    read = 0
    for ds in datasets:
        why = _drift_skip(ds.entry)
        if why is not None:
            print(f"skip {ds.id}: {why}")
            continue
        read += 1
        try:
            served = again(
                partial(publisher_fields, ds.entry, get), waits, fetch_passing, what=ds.id,
                between=getattr(get, "new_try", None),
            )  # fmt: skip
        except Exception as e:
            bad += 1
            print(f"FAIL {ds.id}: could not read publisher metadata: {e}", file=sys.stderr)
            say_refused(e)
            continue
        # The raw fields a load reads: the contract's own, except those a staging extension makes (a pivot's
        # year), and the fields each extension reads in their place.
        reads = raw_fields(ds.entry, [c.source_field for c in ds.contract.columns])
        if changed := _drift(ds, reads, served):
            bad += 1
            print(f"DRIFT {ds.id}: {changed}", file=sys.stderr)
        else:
            print(f"ok   {ds.id}: {_served_line(reads, [c.source_field for c in ds.contract.columns])}")
    if not read and source is None:
        print(f"FAIL every source {which} was skipped, so no publisher was checked", file=sys.stderr)
        return 1
    return 1 if bad else 0


def harvest_doi(
    registry: Registry,
    conference: str,
    *,
    year: int | None,
    max_records: int | None,
    enrich: bool,
    lake: Path,
) -> int:
    """One conference year's DOI-published abstracts into its private store (doi_harvest.py)."""
    from health_data_registry.adapters.doi_abstracts import ApiLayoutError
    from health_data_registry.doi_harvest import HarvestRefused, harvest
    from health_data_registry.fetch import FetchRefused
    from health_data_registry.private import PrivateRefused

    try:
        summary = harvest(registry, lake, conference, year=year, max_records=max_records, enrich=enrich)
    except (HarvestRefused, PrivateRefused, ApiLayoutError) as e:
        print(f"harvest stopped: {e}", file=sys.stderr)
        return 1
    except FetchRefused as e:
        print(f"harvest stopped: {e.message}", file=sys.stderr)
        return 1
    for line in summary.lines():
        print(line)
    return 0


def parse_years(text: str | None) -> list[int] | None:
    """--years: a year (2025) or a range (2022-2026); None for every year the catalog lists."""
    if text is None or not text.strip():
        return None
    first, sep, last = text.strip().partition("-")
    try:
        lo, hi = int(first), int(last) if sep else int(first)
    except ValueError:
        raise ValueError(f"Give a year (2025) or a range of years (2022-2026), not {text!r}") from None
    if lo > hi:
        raise ValueError(f"The range {text!r} runs backwards; give it as first-last, e.g. 2022-2026")
    if hi - lo >= MAX_YEARS_SPAN:  # checked before the list is built, so a huge range costs nothing
        raise ValueError(
            f"The range {text!r} spans more than {MAX_YEARS_SPAN} years; give the years the catalog lists"
        )
    return list(range(lo, hi + 1))


MAX_YEARS_SPAN = 60  # source_config's listing years run at most 60 years


def crawl_listing(
    registry: Registry, source_id: str, years: str | None, *, max_requests: int | None, lake: Path
) -> int:
    """A private-store listing source (html_table, shape listing), year by year, into its private stores. Exit 0
    when every year asked for is stored, or when the slice stopped only because its requests were spent."""
    from health_data_registry.private import PrivateRefused
    from health_data_registry.private_listing import crawl_into_private
    from health_data_registry.registry import UnknownDataset

    try:
        if max_requests is not None and max_requests < 1:
            raise ValueError("--max-requests is a whole number of requests, 1 or more")
        run = crawl_into_private(registry, lake, source_id, parse_years(years), max_requests=max_requests)
    except (ValueError, PrivateRefused, UnknownDataset) as e:
        print(f"crawl-listing stopped: {e}", file=sys.stderr)
        return 1
    for line in run.lines():
        print(line)
    return 0 if run.ok else 1


def run_eval(sealed: Path, run: Path | None) -> int:
    import json

    from health_data_registry.evaluation import SealError, load_questions, read_run, score, verify_seals

    if not sealed.is_dir() or not any(sealed.glob("*.yaml")):
        print(f"no sealed sets in {sealed} yet; a blind author has to write and seal them first")
        return 0
    try:
        files = verify_seals(sealed)
    except SealError as e:
        print(f"seal check failed: {e}", file=sys.stderr)
        return 1
    print(f"ok   {len(files)} sealed sets match SHA256SUMS")
    if run is None:
        return 0
    questions = [q for f in files for q in load_questions(sealed / f)[1]]
    result = score(questions, read_run(run))
    print(json.dumps(result, indent=2))
    return 0 if result["gate"]["passed"] else 1


ANALYSIS_COMMANDS = (
    "get-rate",
    "compare-rates",
    "get-trend",
    "age-adjust",
    "check-signal",
    "compare-publications",
)
ROW_COMMANDS = ("get-series", "get-aligned-with-gbd", "get-provenance", "query-sql")
_YEARS: list[tuple[str, dict[str, Any]]] = [
    ("--location", {"action": "append"}), ("--year-start", {"type": int}), ("--year-end", {"type": int})
]  # fmt: skip


def _add_analysis_commands(sub: Any) -> None:
    """The row-returning tools on the command line: the same functions the MCP tools call, the same output and
    the same pages (--page N, with --pin from the previous page's Next line)."""
    specs: dict[str, list[tuple[str, dict[str, Any]]]] = {
        "get-series": [*_YEARS, ("--measure", {}), ("--source-id", {}), ("--group-by", {}), ("--group", {})],
        "get-aligned-with-gbd": list(_YEARS),
        "get-provenance": [("--year", {"type": int})],
        "query-sql": [],
        "get-rate": [("--year", {"type": int, "required": True}), ("--year-end", {"type": int}),
                     ("--location", {"action": "append"}), ("--source-id", {}), ("--sex", {}),
                     ("--age-group", {}), ("--race-ethnicity", {})],
        "compare-rates": [("--location", {"required": True}), ("--year", {"type": int, "required": True}),
                          ("--other-location", {}), ("--other-year", {"type": int}), ("--week", {"type": int}),
                          ("--other-week", {"type": int}), ("--source-id", {}), ("--group-by", {}),
                          ("--group", {}), ("--other-group", {})],
        "get-trend": [("--location", {"required": True}), ("--year-start", {"type": int}),
                      ("--year-end", {"type": int}), ("--include-provisional", {"action": "store_true"}),
                      ("--fit-on", {"choices": ["rates", "counts"], "default": "rates"}), ("--source-id", {}),
                      ("--group-by", {}), ("--group", {})],
        "age-adjust": [("--location", {"required": True}), ("--year", {"type": int, "required": True}),
                       ("--source-id", {})],
        "check-signal": [("--location", {"required": True}), ("--year", {"type": int, "required": True}),
                         ("--week", {"type": int, "required": True}), ("--source-id", {})],
        "compare-publications": [("--year", {"type": int, "required": True}), ("--week", {"type": int}),
                                 ("--location", {"action": "append"}), ("--source-id", {}),
                                 ("--worksheet", {"action": "store_true"}),
                                 ("--drop-largest", {"type": int, "action": "append"})],
    }  # fmt: skip
    first = {"get-provenance": "source_id", "query-sql": "sql"}
    for name, opts in specs.items():
        sp = sub.add_parser(name, help=f"{name.replace('-', '_')} (same as the MCP tool, same pages)")
        sp.add_argument(first.get(name, "condition"))
        for flag, kw in opts:
            sp.add_argument(flag, **kw)
        sp.add_argument("--page", type=int, default=None, help="page of a long answer (1-based)")
        sp.add_argument("--pin", default=None, help="the pin from the previous page's Next line")
        sp.add_argument("--json", action="store_true", help="structured output instead of CSV")


def run_analysis(registry: Registry, a: argparse.Namespace) -> int:
    import json

    from health_data_registry import analysis, revisions, tools
    from health_data_registry.query import Engine

    eng = Engine(registry=registry, lake=lake_root())
    fmt: Literal["csv", "json"] = "json" if a.json else "csv"
    pg: dict[str, Any] = {"page": a.page, "pin": a.pin, "fmt": fmt}
    calls: dict[str, Callable[[], Any]] = {
        "get-rate": lambda: analysis.get_rate(
            registry, eng, condition=a.condition, year=a.year, year_end=a.year_end, locations=a.location or [],
            source_id=a.source_id, sex=a.sex, age_group=a.age_group, race_ethnicity=a.race_ethnicity,
            **pg,
        ),
        "compare-rates": lambda: analysis.compare_rates(
            registry, eng, condition=a.condition, location=a.location, year=a.year,
            other_location=a.other_location, other_year=a.other_year, week=a.week, other_week=a.other_week,
            source_id=a.source_id, group_by=a.group_by, group=a.group, other_group=a.other_group, **pg,
        ),
        "get-trend": lambda: analysis.get_trend(
            registry, eng, condition=a.condition, location=a.location, year_start=a.year_start,
            year_end=a.year_end, include_provisional=a.include_provisional, fit_on=a.fit_on, source_id=a.source_id,
            group_by=a.group_by, group=a.group, **pg,
        ),
        "age-adjust": lambda: analysis.age_adjust(
            registry, eng, condition=a.condition, location=a.location, year=a.year, source_id=a.source_id, **pg
        ),
        "check-signal": lambda: analysis.check_signal(
            registry, eng, condition=a.condition, location=a.location, year=a.year, week=a.week,
            source_id=a.source_id, **pg,
        ),
        "compare-publications": lambda: revisions.compare_publications(
            registry, eng, condition=a.condition, year=a.year, week=a.week, locations=a.location or [],
            source_id=a.source_id, worksheet=a.worksheet, drop_largest=a.drop_largest or [], **pg,
        ),
        "get-series": lambda: tools.get_series(
            registry, eng, condition=a.condition, locations=a.location or [], year_start=a.year_start,
            year_end=a.year_end, measure=a.measure, source_id=a.source_id, group_by=a.group_by, group=a.group,
            **pg,
        ),
        "get-aligned-with-gbd": lambda: tools.get_aligned_with_gbd(
            registry, eng, condition=a.condition, locations=a.location or [], year_start=a.year_start,
            year_end=a.year_end, **pg,
        ),
        "get-provenance": lambda: tools.get_provenance(registry, eng, source_id=a.source_id, year=a.year, **pg),
        "query-sql": lambda: tools.query_sql(eng, a.sql, **pg),
    }  # fmt: skip
    out = calls[a.cmd]()
    print(
        out if isinstance(out, str) else json.dumps(out, indent=2, default=str),
        end="" if isinstance(out, str) else "\n",
    )
    return 0


def _printed(out: str | dict[str, Any], first_column: str) -> int:
    """Print an answer. Exit code 1 for a refusal: a plain-words one in place of the CSV table, or JSON's."""
    import json

    from health_data_registry.tools import csv_header

    if isinstance(out, dict):
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 1 if "refused" in out else 0
    print(out.rstrip("\n"))
    return 0 if out.startswith(csv_header(first_column) + ",") else 1


def publication_outlook(a: argparse.Namespace) -> int:

    from health_data_registry.publication import get_publication_outlook

    out = get_publication_outlook(
        conference=a.conference,
        design=a.design,
        data_sources=a.data_sources,
        condition=a.condition,
        geography=a.geography,
        fmt="json" if a.json else "csv",
    )
    return _printed(out, "conference")


def choose_output_format(a: argparse.Namespace) -> int:

    from health_data_registry.format_choice import choose_output_format as choose

    out = choose(
        contribution=a.contribution,
        data_maturity=a.data_maturity,
        worked_examples=a.worked_examples,
        needs_methods_section={"yes": True, "no": False}.get(a.needs_methods_section),
        weeks_to_deadline=a.weeks_to_deadline,
        conference=a.conference,
        priorities=a.priorities,
        fmt="json" if a.json else "csv",
    )
    return _printed(out, "row")


def caps_report(a: argparse.Namespace) -> int:
    """The maintainer's report from the hosted server's log: per tool and source_id, how often a call read 5,000
    rows or more, how often its answer was over HDR_MAX_RESULT_CHARS and how often a read didn't finish. A source
    near the top needs its marts aggregated further (the maintainer's decision of 12 Dec 2026). Then, per source_id,
    how often it was asked for with no usable copy: the ones to load first."""
    from health_data_registry.hosted import caps_report as report
    from health_data_registry.hosted import not_loaded_report

    if a.log is None:
        if sys.stdin.isatty():
            print(
                "Give a saved copy of the hosted server's log: health-data-registry caps-report <log file>, or "
                "pipe the log in on standard input.",
                file=sys.stderr,
            )
            return 1
        lines = list(sys.stdin)
    else:
        try:
            with a.log.open(encoding="utf-8", errors="replace") as f:
                lines = list(f)
        except OSError as e:
            print(
                f"Couldn't read {a.log}: {e.strerror or e}. Check the path, or pipe the log in on standard input.",
                file=sys.stderr,
            )
            return 1
    hits, unloaded = report(lines), not_loaded_report(lines)
    if not hits and not unloaded:
        print(
            "This log has no 'answer shapes in the hour from' lines, so there is nothing to report. A server "
            "older than this command writes none; save the log of a newer server after at least one full hour.",
            file=sys.stderr,
        )
        return 1
    print("tool,source_id,calls,reads_of_5000_rows_or_more,very_large_answers,failed_reads")
    for h in hits:
        print(f"{h.tool},{h.source},{h.calls},{h.many_rows},{h.very_large},{h.failed}")
    if unloaded:
        print("\nsource_id,asked_with_no_usable_copy")
        for source, n in unloaded:
            print(f"{source},{n}")
    return 0


def contract_path(root: Path, contract_id: str) -> Path:
    """The contract file of a dataset, model or control-plane contract id, relative to the registry root."""
    found = sorted((root / "contracts").rglob(f"{contract_id}.odcs.yaml"))
    if not found:
        raise ValueError(
            f"no contract named {contract_id!r} under contracts/; check the id (e.g. cdc_nndss_weekly)"
        )
    if len(found) > 1:
        names = ", ".join(str(p.relative_to(root)) for p in found)
        raise ValueError(
            f"{len(found)} contracts are named {contract_id!r} under contracts/ ({names}); rename one"
        )
    return found[0].relative_to(root)


AGENT_VARIABLES = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")


def _pick_text(root: Path, path: Path, version: str, want: str | None, flag: str) -> tuple[str, bytes]:
    """The one committed text of `path` at `version` (sha256, bytes): `want` picks among several (the release
    manifest records the one a release was built with)."""
    from health_data_registry.contract_check import contract_texts

    texts = contract_texts(root, path.as_posix(), version)
    if want is not None:
        if want not in texts:
            raise ValueError(
                f"no committed text of {path} at version {version} has sha256 {want}; copy it from the release "
                "manifest's contract entry"
            )
        return want, texts[want]
    if not texts:
        raise ValueError(
            f"version {version} of {path} is not in this checkout's git history, so the change can't be "
            "classified. Commit the contract first, and run decide from a full checkout of the repository."
        )
    if len(texts) > 1:
        raise ValueError(
            f"version {version} of {path} named {len(texts)} different texts over its history "
            f"({', '.join(sorted(texts))}), so the version alone doesn't say which one a release was built with. "
            f"Give {flag} with the sha256 the release manifest records for the contract."
        )
    sha = next(iter(texts))
    return sha, texts[sha]


def readiness(registry: Registry, a: argparse.Namespace, *, lake: Path) -> int:
    """`readiness`: the go-live checks (golive.py, hard rule 17; a qualification since ADR 0024). `status` shows each dataset's readiness as a release
    judges it; `record` adds one scored run (eval/golive.py writes it) to the append-only ops log; `export` writes
    control_plane/readiness_runs from that log, for a pull request of its own."""
    import json

    from health_data_registry import decisions, golive

    if a.readiness_cmd == "status":
        rows = {ds.id: golive.at_release(ds, registry.root) for ds in registry}
        if a.json:
            print(
                json.dumps(
                    {k: {"status": v.status, "missing": list(v.missing)} for k, v in rows.items()}, indent=1
                )
            )
        else:
            for k, v in rows.items():
                print(f"{k}: {v.status}" + (f": {'; '.join(v.missing)}" if v.missing else ""))
        return 0
    ops = decisions.ops_dir(lake, a.ops)
    try:
        if a.readiness_cmd == "record":
            doc = json.loads(Path(a.record).read_text(encoding="utf-8"))
            run = golive.record(ops, doc, exported=registry_runs(registry))
            print(f"recorded go-live run {run.seq} for {run.dataset_id}: {run.correct}/{run.questions} correct, "
                  f"{run.answered}/{run.questions} answered")  # fmt: skip
            return 0
        export = a.export or golive.export_dir(registry.root)
        runs = golive.read_log(ops)
        if a.check:
            found = golive.read_export(export)
            if (found[0] if found else "") != golive.export_text(runs):
                print(f"the go-live run export at {export} differs from the ops log", file=sys.stderr)
                return 1
            print(f"the go-live run export matches the ops log ({len(runs)} runs)")
            return 0
        version = golive.contract_version(registry.root)
        manifest = golive.write_export(export, runs, version)
        print(f"wrote {manifest['events']} go-live runs to {export}; commit it in a pull request of its own")
        return 0
    except (golive.GoLiveError, OSError, ValueError) as e:
        print(f"readiness {a.readiness_cmd}: {e}", file=sys.stderr)
        return 1


def registry_runs(registry: Registry) -> tuple[Any, ...]:
    """The runs the export beside the registry already holds (a set used there can't be used again)."""
    from health_data_registry import golive

    return golive.load_export(registry.root).runs


def decide(root: Path, a: argparse.Namespace, *, lake: Path) -> int:
    """`decide`: the one way an owner decision is written (decisions.py), and only by the maintainer: agents never
    run it. Each attempt is audited, whatever its outcome; a decision that breaks a rule is refused in plain words
    and nothing is written."""
    from datetime import UTC, datetime

    from health_data_registry import decisions
    from health_data_registry.contract_changes import classify, load_config, most_severe

    ops = decisions.ops_dir(lake, a.ops)
    record: dict[str, Any] = {
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "command": a.decide_cmd,
        "args": {k: str(v) for k, v in vars(a).items() if k not in ("cmd", "decide_cmd", "ops", "export")},
    }

    def done(outcome: str, detail: str, code: int) -> int:
        decisions.audit(ops, {**record, "outcome": outcome, "detail": detail})
        print(detail, file=sys.stderr if code else sys.stdout)
        return code

    if any(os.environ.get(v) for v in AGENT_VARIABLES):
        return done(
            "refused",
            "decide: owner decisions are the maintainer's, and this looks like an agent's session (Claude Code), "
            "so nothing was written. The maintainer runs decide in their own terminal.",
            1,
        )
    try:
        export = a.export or decisions.export_dir(root)
        export_version = str(
            (load_yaml((root / decisions.EXPORT_CONTRACT).read_text(encoding="utf-8")) or {}).get(
                "version", ""
            )
        )
        found = decisions.read_export(export)
        exported = decisions.validate_export(found[0], found[1], None).events if found is not None else ()
        if a.decide_cmd == "export":
            events = decisions.read_log(ops)
            if a.check:
                text = found[0] if found else ""
                if text != decisions.export_text(events):
                    return done(
                        "refused", f"the export at {export} differs from the decision log at {ops}", 1
                    )
                return done(
                    "ok", f"the export at {export} matches the decision log ({len(events)} events)", 0
                )
            decisions.require_prefix(exported, events, export)
            decisions.write_export(export, events, export_version)
            return done("ok", f"wrote {len(events)} decisions to {export}", 0)
        decisions.require_prefix(exported, decisions.read_log(ops), export)
        config = load_config(root)
        classes = {c.name: c.compatible for c in config.classes}
        path = contract_path(root, a.contract)
        if _git_dirty(root, path):
            raise ValueError(
                f"{path} has changes that aren't committed; commit the contract first, so the decision names the "
                "exact text the repository holds"
            )
        current = str((load_yaml((root / path).read_text(encoding="utf-8")) or {}).get("version"))
        fields: dict[str, Any] = {"contract_id": a.contract, "reason": a.reason, "actor": a.by}
        if a.decide_cmd == "review":
            version = a.version or current
            sha, _ = _pick_text(root, path, version, a.sha256, "--sha256")
            fields |= {
                "kind": "contract_review",
                "contract_version": version,
                "contract_sha256": sha,
                "state": a.state,
            }
        else:
            to, old_version = a.to or current, getattr(a, "from")
            new_sha, new = _pick_text(root, path, to, a.to_sha256, "--to-sha256")
            old_sha, old = _pick_text(root, path, old_version, a.from_sha256, "--from-sha256")
            fields |= {
                "kind": "contract_compatibility",
                "contract_version": to,
                "contract_sha256": new_sha,
                "from_version": old_version,
                "from_contract_sha256": old_sha,
                "change_class": a.change_class,
                "state": "withdrawn" if a.withdraw else "compatible",
            }
            if not a.withdraw:
                change = classify(load_yaml(old) or {}, load_yaml(new) or {}, config)
                worst = most_severe(change, config)
                if worst is not None and not worst.compatible:
                    paths = ", ".join(p for p, c in change.paths.items() if c == worst.name)
                    return done(
                        "refused",
                        f"{a.contract} {old_version} -> {to} is a {worst.name} change ({paths}), which is never "
                        "compatible (contracts/_change_classes.yaml): a release built with the old version doesn't "
                        "reflect it, so it needs a rebuilt release, not a compatibility decision. Nothing was "
                        "written.",
                        1,
                    )
                actual = worst.name if worst is not None else "metadata"
                if actual != a.change_class:
                    return done(
                        "refused",
                        f"{a.contract} {old_version} -> {to} is a {actual} change by "
                        f"contracts/_change_classes.yaml, not {a.change_class}; nothing was written",
                        1,
                    )
        event, written = decisions.append(ops, classes=classes, **fields)
        decisions.write_export(export, decisions.read_log(ops), export_version)
    except (decisions.DecisionError, ValueError, OSError, RuntimeError) as e:
        return done("refused" if isinstance(e, ValueError) else "failed", f"decide: {e}", 1)
    if not written:
        return done(
            "unchanged", f"decision {event.seq} already records this ({event.subject}); nothing added", 0
        )
    log_file = ops / decisions.LOG_DIR / f"{event.seq:08d}.json"
    return done(
        "ok",
        f"recorded decision {event.seq} ({event.subject}: {event.state}) in {log_file}; export written to "
        f"{export}. Upload {log_file} to the private ops dataset <owner>/{decisions.OPS_DATASET} at "
        f"decisions/{event.seq:08d}.json, then commit the export in a pull request that changes nothing else.",
        0,
    )


def _git_dirty(root: Path, path: Path) -> bool:
    """The contract file differs from what git holds (or git can't say: then it counts as dirty)."""
    from health_data_registry.ratchet import GitError, _git

    try:
        return bool(_git(root, "status", "--porcelain", "--", path.as_posix()).strip())
    except GitError:
        return True


def _sitemap_or_dashboard_scan(a: Any, error: Callable[[str], None]) -> int | None:
    """Commands that read copies already kept, not the registry."""
    if a.cmd == "sitemaps":
        from health_data_registry import sitemaps

        return sitemaps.snapshot(a, error=error)
    if a.cmd == "dashboard-scan":
        from health_data_registry import dashboard_scan
        from health_data_registry.registry import default_root

        return dashboard_scan.command(
            default_root().resolve(),
            a.settings,
            a.sitemaps,
            a.out,
            a.previous,
            a.backlog,
        )
    if a.cmd in ("link-score", "link-check", "link-trial", "link-groups", "link-crawl", "link-merge"):
        return _link_command(a)
    return None


def _link_command(a: Any) -> int:
    """The link finder's commands (link_finder.py)."""
    from health_data_registry import link_finder
    from health_data_registry.registry import default_root

    root = default_root().resolve()
    if a.cmd in ("link-groups", "link-crawl", "link-merge"):
        from health_data_registry import crawl_jobs

        return crawl_jobs.command(root, a)
    if a.cmd == "link-check":
        return link_finder.check_command(root, a.settings, a.previous, a.negatives)
    if a.cmd == "link-trial":
        from health_data_registry import link_trial

        return link_trial.command(a.settings, a.previous, a.out, a.hosts, a.reserve)
    return link_finder.score_command(root, a.settings, a.previous, a.out)


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="health-data-registry", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    sv = sub.add_parser(
        "serve", help="run the MCP server on stdio, or with --http the hosted read-only server"
    )
    sv.add_argument(
        "--http", action="store_true", help="Streamable HTTP for the hosted connector (hub releases only)"
    )
    sv.add_argument(
        "--host", default="127.0.0.1", help="with --http: address to listen on (0.0.0.0 serves publicly)"
    )
    sv.add_argument("--port", type=int, default=7860, help="with --http: port (a Space's app_port)")
    r = sub.add_parser("refresh", help="fetch datasets from their publishers into the local lake")
    r.add_argument("datasets", nargs="*")
    r.add_argument("--all", action="store_true")
    r.add_argument(
        "--max-rows", type=int, default=None, help="development sample; marks the snapshot partial"
    )
    fe = sub.add_parser(
        "fetch", help="refresh one source from its publisher, trying a passing error again after a wait"
    )
    fe.add_argument("source")
    fe.add_argument(
        "--max-rows", type=int, default=None, help="development sample; marks the snapshot partial"
    )
    pa = sub.add_parser("parse", help="read a source's last saved responses again, with no network")
    pa.add_argument("source")
    ij = sub.add_parser("ingest-jobs", help="the catalog's sources of one kind of ingest, as a job matrix")
    from health_data_registry.ingest import KEEP, KINDS  # the one list of kinds

    ij.add_argument("kind", choices=[*KINDS, KEEP])
    ij.add_argument("--scheduled", action="store_true", help="leave out sources marked as blocked")
    ij.add_argument(
        "--unread", action="store_true", help="only private stores with a part no answer could use"
    )
    hs = sub.add_parser("host-state", help="copy the recorded refusals, for a job that reads publishers")
    hs.add_argument("--to", required=True)
    km = sub.add_parser(
        "keep-mart", help="build a lookup's private mart from its stores in the lake and keep it"
    )
    km.add_argument("dataset")
    ig = sub.add_parser("ingest", help="run one source's crawl, keeping it in private storage as it goes")
    ig.add_argument("dataset")
    ig.add_argument("--years", help="a year, a range, or all (default: the latest, or every listed year)")
    ig.add_argument("--scheduled", action="store_true", help="read a dashboard only when it is due")
    ig.add_argument(
        "--unread",
        action="store_true",
        help="read a store of records only when its stored copy isn't all read",
    )
    ig.add_argument(
        "--max-requests",
        type=int,
        help="one slice of a listing crawl: the most requests to send, retries after a busy or slow answer included (default: the config's)",
    )
    ig.add_argument("--no-store", action="store_true", help="read without restoring or keeping anything")
    fp = sub.add_parser(
        "fill-private",
        help="the maintainer's fill: read a private-store source's pages into its own private store (never public)",
    )
    fp.add_argument("dataset")
    fp.add_argument("--only", nargs="*", default=None, help="only these partitions (e.g. s-0 c-82)")
    fp.add_argument(
        "--if-due",
        action="store_true",
        help="for a source with dated reads (catalog history): read only when its declared days have passed",
    )
    bm = sub.add_parser(
        "build-private-marts",
        help="save the marts over a private source's stored reads (weekly totals, changes between reads) beside them",
    )
    bm.add_argument("dataset")
    dc = sub.add_parser(
        "discover",
        help="the weekly discovery job: list the portals the private settings name, mark what the catalog holds "
        "and screen what is new (an automated suggestion, never a fact)",
    )
    dc.add_argument("--out", type=Path, required=True, help="the folder the run is written to")
    dc.add_argument(
        "--settings",
        type=Path,
        default=None,
        help="a folder holding discovery.yaml (default: HDR_SETTINGS_DIR)",
    )
    dc.add_argument(
        "--previous", type=Path, default=None, help="the last run's folder, whose answers are kept"
    )
    ex = sub.add_parser(
        "export-public",
        help="publish redistributable sources to the open data hub (hf://datasets/<org>/<name>) or a directory",
    )
    ex.add_argument("--to", required=True, help="hf://datasets/<org>/<name>, or a local directory")
    ex.add_argument("--run-date", default=None, help="YYYY-MM-DD; defaults to today (UTC)")
    ex.add_argument(
        "--build",
        default=None,
        help="the build id whose build manifest goes in the release (default for the hub: builds/LATEST, the last "
        "build that passed the gate)",
    )
    ex.add_argument(
        "--left-out",
        type=json.loads,
        default=[],
        help="JSON list of sources never published that there is no pull of (the weekly refresh): listed, not held",
    )
    ex.add_argument(
        "--tag-file",
        type=Path,
        default=None,
        help="write the release tag to this file once the release is uploaded and tagged (or already published)",
    )
    cc = sub.add_parser(
        "check-contracts", help="check each publisher still serves the fields its contract reads"
    )
    cc.add_argument(
        "--hosting",
        choices=get_args(Hosting),
        default=None,
        help="only the sources whose catalog entry declares this hosting",
    )
    cc.add_argument(
        "--source", default=None, help="only this source id (the refresh checks each beside its fetch)"
    )
    sub.add_parser("validate", help="load and cross-check every catalog entry, contract and semantic model")
    ev = sub.add_parser(
        "eval", help="verify the sealed blind sets; with --run, score a client run against them"
    )
    ev.add_argument("--sealed", type=Path, default=Path("eval/sealed"))
    ev.add_argument("--run", type=Path, default=None, help="JSON lines of a client's answers")
    _add_analysis_commands(sub)
    hd = sub.add_parser(
        "harvest-doi",
        help="harvest one conference year's abstracts by DOI (Crossref, OpenAlex, Europe PMC) into its private store",
    )
    hd.add_argument("conference", help="the catalog's conference key: idweek, shea, apic, icid, ...")
    hd.add_argument("--year", type=int, default=None, help="conference year; default the latest catalogued")
    hd.add_argument("--max-records", type=int, default=None, help="stop after this many DOIs (a sample)")
    hd.add_argument("--no-enrich", action="store_true", help="Crossref only; skip OpenAlex and Europe PMC")
    cl = sub.add_parser(
        "crawl-listing",
        help="crawl a private-store listing source (e.g. croi_abstracts_index) into its private stores, year by "
        "year, at the site's own pace; resumable, in slices",
    )
    cl.add_argument("source_id")
    cl.add_argument(
        "--years", help="a year (2025) or a range (2022-2026); default: every year its catalog lists"
    )
    cl.add_argument(
        "--max-requests", type=int, default=None,
        help="send at most this many requests this run, retries after a busy or slow answer counted, then stop with everything kept (the next run carries on)",
    )  # fmt: skip
    po = sub.add_parser(
        "publication-outlook",
        help="how often presented abstracts became full papers, per conference and stage (base rate only)",
    )
    po.add_argument("--conference", default=None, help='e.g. "IDWeek" or "CROI"; leave out to list them all')
    po.add_argument("--design", default=None, help="study design (recorded, not used yet)")
    po.add_argument("--data-source", dest="data_sources", action="append", default=None, help="repeatable")
    po.add_argument("--condition", default=None)
    po.add_argument("--geography", default=None)
    po.add_argument("--json", action="store_true", help="JSON instead of CSV")
    co = sub.add_parser(
        "choose-output-format",
        help="which output fits a project now (abstract, letter, manuscript, viewpoint), with probabilities",
    )
    co.add_argument("--contribution", required=True, help="empirical, methods_standard, argument or case")
    co.add_argument(
        "--data-maturity", required=True, help="idea, preliminary_counts, frozen_dataset or adjudicated"
    )
    co.add_argument("--worked-examples", type=int, required=True, help="how many worked examples, 0 or more")
    co.add_argument("--needs-methods-section", required=True, choices=["yes", "no"])
    co.add_argument(
        "--weeks-to-deadline",
        type=int,
        default=None,
        help="weeks before the named conference's deadline; ignored without --conference",
    )
    co.add_argument("--conference", default=None, help='the target conference, e.g. "IDWeek"')
    co.add_argument(
        "--priority",
        dest="priorities",
        action="append",
        default=None,
        help="speed, citable_record, reach or effort; repeat, most important first (reach can't be scored yet)",
    )
    co.add_argument("--json", action="store_true", help="JSON instead of CSV")
    from health_data_registry import sitemaps

    sm = sub.add_parser("sitemaps", help="publisher sitemaps the crawlers start from")
    sm_sub = sm.add_subparsers(dest="sitemaps_cmd", required=True)
    snap = sm_sub.add_parser(
        "snapshot", help="take this week's copy of each seed sitemap and upload it to the private ops dataset"
    )
    sitemaps.add_arguments(snap)
    from health_data_registry import dashboard_scan

    ds_scan = sub.add_parser(
        "dashboard-scan",
        help="open this week's health pages named in the private settings and record Tableau, Power BI and ArcGIS dashboards "
        "in the private source index; finding a dashboard never loads it",
    )
    dashboard_scan.add_arguments(ds_scan)
    from health_data_registry import crawl_jobs, link_finder, link_trial

    groups = sub.add_parser("link-groups", help="the crawl jobs the link settings ask for")
    groups.add_argument("--settings", type=Path, required=True, help="folder with the fetched settings files")
    crawl_jobs.add_crawl_arguments(sub.add_parser("link-crawl", help="one job's share of the link crawl"))
    crawl_jobs.add_merge_arguments(sub.add_parser("link-merge", help="merge the crawl jobs' parts"))
    link_trial.add_arguments(
        sub.add_parser(
            "link-trial", help="fetch each of the best new links once and keep what it holds, privately"
        )
    )
    link_finder.add_score_arguments(
        sub.add_parser("link-score", help="score the recorded links: rules first, then the automated screen")
    )
    link_finder.add_check_arguments(
        sub.add_parser(
            "link-check", help="score links whose answer is known and say how often each band is right"
        )
    )
    g = sub.add_parser(
        "gate", help="serve a hub release only if its transform build is complete and every check ran"
    )
    g.add_argument("--target", type=Path, default=Path("transform/target"), help="dbt's target directory")
    g.add_argument("--ops", type=Path, default=None, help="where builds and the serving log live (lake/ops)")
    g.add_argument(
        "--confirm",
        metavar="TAG",
        default=None,
        help="after the upload: record the tag export-public created as served (only a build that passed)",
    )
    g.add_argument(
        "--run-date",
        default=None,
        help="YYYY-MM-DD: the run date the release must carry; recorded with a pass, checked on --confirm",
    )
    g.add_argument(
        "--commit",
        default=None,
        help="the code commit the build ran from (default: $GITHUB_SHA); must be the checkout's HEAD",
    )
    g.add_argument(
        "--pin",
        type=Path,
        default=None,
        help="the pin `pin-build` wrote before dbt ran (default: <target>/build-pin.json)",
    )
    g.add_argument(
        "--outputs",
        type=Path,
        default=None,
        help="the digest `digest-build` wrote after dbt ran (default: <target>/build-outputs.json)",
    )
    db = sub.add_parser(
        "digest-build",
        help="after dbt runs: write a content digest of every table the build wrote, for the release gate",
    )
    db.add_argument(
        "--db",
        type=Path,
        default=None,
        help="the build's DuckDB file (default: $HDR_TRANSFORM_DB as dbt reads it, relative to transform/, else "
        "transform/target/transform.duckdb)",
    )
    db.add_argument(
        "--target",
        type=Path,
        default=Path("transform/target"),
        help="dbt's target directory, whose run record names the build and the dbt run the digest describes",
    )
    db.add_argument(
        "--out",
        type=Path,
        default=Path("transform/target") / "build-outputs.json",
        help="where to write the digest",
    )
    pb = sub.add_parser(
        "pin-build",
        help="before dbt runs: pin each source's LATEST load, the contracts, the code and the engines for one build",
    )
    pb.add_argument(
        "--out", type=Path, default=Path("transform/target") / "build-pin.json", help="where to write the pin"
    )
    pb.add_argument(
        "--commit", default=None, help="the commit the build must run from (default: $GITHUB_SHA when set)"
    )
    pb.add_argument(
        "--id-only",
        action="store_true",
        help="print only the build id on standard output (for DBT_ENV_CUSTOM_ENV_HDR_BUILD_ID), the rest on stderr",
    )
    pb.add_argument(
        "--live-only-fixtures",
        action="store_true",
        help="CI's synthetic fixture lake only (make transform): also pin the live-only sources' synthetic loads, "
        "so their models are built and tested; any other load of them is refused",
    )
    pb.add_argument(
        "--private-tier",
        action="store_true",
        help="also pin each private-tier source's complete private partitions (lake/private/<id>/), for a build "
        "run with --vars '{private_tier: true}' (make transform, or the maintainer's own build); never released",
    )
    dc = sub.add_parser(
        "decide",
        help="the maintainer only: record an owner decision in the append-only control-plane log (audited), and "
        "export it",
    )
    dc_sub = dc.add_subparsers(dest="decide_cmd", required=True)
    for name, helptext in (
        ("compatibility", "a reader of contract version --to may read data built with the earlier --from"),
        ("review", "a maintainer reviewed (or withdrew the review of) one contract version (hard rule 3)"),
        ("export", "write the control-plane export from the decision log (or --check that it matches)"),
    ):
        d = dc_sub.add_parser(name, help=helptext)
        d.add_argument("--ops", type=Path, default=None, help="the ops folder holding decisions/ (lake/ops)")
        d.add_argument(
            "--export", type=Path, default=None, help="the export folder (control_plane/owner_decisions)"
        )
        if name == "export":
            d.add_argument("--check", action="store_true", help="fail if the export differs from the log")
            continue
        d.add_argument("contract", help="the contract id, e.g. cdc_nndss_weekly")
        d.add_argument("--by", required=True, help="who decides (recorded with the decision)")
        d.add_argument("--reason", required=True, help="why, in plain words (recorded with the decision)")
        if name == "review":
            d.add_argument("--version", default=None, help="the contract version reviewed (default: current)")
            d.add_argument(
                "--sha256", default=None, help="the reviewed text's sha256, when the version named several"
            )
            d.add_argument("--state", required=True, choices=("reviewed", "draft"))
        else:
            d.add_argument(
                "--from", required=True, help="the earlier contract version the release was built with"
            )
            d.add_argument(
                "--from-sha256",
                default=None,
                help="the sha256 of the contract text the release was built with (its manifest records it); "
                "needed when that version named several texts",
            )
            d.add_argument("--to", default=None, help="the version that reads it (default: the current one)")
            d.add_argument("--to-sha256", default=None, help="the newer text's sha256, when it named several")
            d.add_argument(
                "--class",
                dest="change_class",
                required=True,
                help="the change class between them: only metadata may be decided compatible (see "
                "contracts/_change_classes.yaml)",
            )
            d.add_argument(
                "--withdraw", action="store_true", help="withdraw an earlier compatibility decision"
            )
    au = sub.add_parser(
        "access-audit", help="the access audit's report from a reviewer's tables (docs/dev/access-audit.md)"
    )
    au.add_argument("folder", type=Path, help="the folder holding the audit's five CSV tables")
    au.add_argument("--lake", type=Path, help="also read the automated attempts in this lake's fetch log")
    au.add_argument(
        "--as-of",
        type=access_audit.cutoff,
        help="count only observations made by this time, or by the end of this date (UTC)",
    )
    cp = sub.add_parser(
        "context-pack", help="the go-live question writer's context: declarations, models and a lake profile"
    )
    cp.add_argument("dataset", help="the dataset id")
    cp.add_argument("--out", type=Path, default=None, help="write the pack here (default: standard output)")
    rd = sub.add_parser(
        "readiness", help="the go-live checks (hard rule 17): status, record a run, export the runs"
    )
    rd_sub = rd.add_subparsers(dest="readiness_cmd", required=True)
    rs = rd_sub.add_parser(
        "status",
        help="each dataset: passed (live) or pending, and what it still needs",
    )
    rs.add_argument(
        "--json", action="store_true", help="one JSON object, dataset id -> status and what is missing"
    )
    rr = rd_sub.add_parser(
        "record", help="add one scored go-live run (eval/golive.py's record.json) to the ops log"
    )
    rr.add_argument("record", help="the run's record.json")
    rr.add_argument("--ops", type=Path, default=None, help="the ops folder holding readiness/ (lake/ops)")
    re_ = rd_sub.add_parser(
        "export", help="write control_plane/readiness_runs from the ops log (or --check it)"
    )
    re_.add_argument("--ops", type=Path, default=None, help="the ops folder holding readiness/ (lake/ops)")
    re_.add_argument(
        "--export", type=Path, default=None, help="the export folder (control_plane/readiness_runs)"
    )
    re_.add_argument("--check", action="store_true", help="fail if the export differs from the log")
    cr = sub.add_parser(
        "caps-report",
        help="from the hosted server's log: per tool and source_id, the large reads, very large answers and failed reads",
    )
    cr.add_argument(
        "log",
        nargs="?",
        type=Path,
        default=None,
        help="a saved copy of the server's log (default: standard input)",
    )
    a = p.parse_args(argv)
    # Commands that load what they need themselves: caps-report reads only the log it is given,
    # publication-outlook and choose-output-format only the packaged base rates and rubric, and the build
    # commands (gate, pin-build, digest-build) their own inputs.
    own_inputs: dict[str, Callable[[Any], int]] = {
        "caps-report": caps_report,
        "publication-outlook": publication_outlook,
        "choose-output-format": choose_output_format,
        "gate": gate,
        "pin-build": pin_build,
        "digest-build": digest_build,
        "keep-mart": keep_mart,
    }
    if (command := own_inputs.get(a.cmd)) is not None:
        return command(a)

    if (
        a.cmd == "access-audit"
    ):  # offline: a reviewer's tables and the fetch log, never the registry or a fetch
        return access_audit.run(a.folder, a.lake, a.as_of)
    early = _sitemap_or_dashboard_scan(a, snap.error)
    if early is not None:
        return early
    if a.cmd == "decide" and a.decide_cmd == "export":  # rewrites a damaged export, so never loads it first
        from health_data_registry.registry import default_root

        return decide(default_root().resolve(), a, lake=lake_root())
    try:
        registry = load_registry()
    except RegistryError as e:
        print(f"registry error: {e}", file=sys.stderr)
        return 2
    if a.cmd == "serve" and a.http:
        from health_data_registry.hosted import StartRefused
        from health_data_registry.hosted import main as serve_http

        try:
            serve_http(host=a.host, port=a.port)
        except StartRefused as e:  # a plain refusal with its next step, never a traceback
            print(e, file=sys.stderr)
            return 2
        return 0
    if a.cmd == "serve":
        from health_data_registry.server import main as serve

        serve()
        return 0
    if a.cmd == "validate":
        return validate(registry, lake_root())
    if a.cmd == "decide":
        return decide(registry.root, a, lake=lake_root())
    if a.cmd == "readiness":
        return readiness(registry, a, lake=lake_root())
    if a.cmd == "context-pack":
        import hashlib

        from health_data_registry import context_pack

        if a.dataset not in registry.datasets:
            print(f"context-pack: {a.dataset!r} is not a catalogued dataset", file=sys.stderr)
            return 1
        text = context_pack.render(context_pack.build(registry, registry.get(a.dataset), lake_root()))
        if a.out:
            a.out.write_text(text, encoding="utf-8")
        else:
            print(text)
        print(f"context pack sha256 {hashlib.sha256(text.encode()).hexdigest()}", file=sys.stderr)
        return 0
    if a.cmd == "eval":
        return run_eval(a.sealed, a.run)
    if a.cmd in ANALYSIS_COMMANDS + ROW_COMMANDS:
        return run_analysis(registry.served(), a)
    if a.cmd == "check-contracts":
        return check_contracts(registry, a.hosting, a.source)
    if a.cmd == "harvest-doi":
        return harvest_doi(
            registry, a.conference, year=a.year, max_records=a.max_records, enrich=not a.no_enrich,
            lake=lake_root(),
        )  # fmt: skip
    if a.cmd == "crawl-listing":
        return crawl_listing(registry, a.source_id, a.years, max_requests=a.max_requests, lake=lake_root())
    if a.cmd == "export-public":
        return export_public(
            registry,
            a.to,
            lake=lake_root(),
            run_date=a.run_date,
            tag_file=a.tag_file,
            build=a.build,
            left_out=a.left_out,
        )
    if a.cmd == "discover":
        return discover(registry, a.out, a.previous, a.settings)
    if a.cmd in ("fill-private", "build-private-marts", "ingest", "ingest-jobs", "host-state"):
        return private_command(registry, a)
    if a.cmd in ONE_SOURCE:
        return ONE_SOURCE[a.cmd](registry, a, lake_root())
    ids = sorted(registry.datasets) if a.all else list(a.datasets)
    if not ids:
        p.error("name datasets to refresh, or --all")
    return refresh(registry, ids, max_rows=a.max_rows, lake=lake_root())


if __name__ == "__main__":
    raise SystemExit(main())
