"""Check one new source (or several) before its pull request: `make source ID=<id>` (`ID="a b c"`).

It runs what a person adding a config-only source needs to know, side by side where the steps don't depend on each
other, and prints one PASS or FAIL line with its seconds per step. It gates nothing and CI doesn't run it: CI runs
everything. It only calls what exists (make contracts, validate, the fixture draft, pytest, refresh, dbt, the tools,
the routing check), so it holds no query, rule or statistics logic of its own.

dbt builds the source's own models and tests on the synthetic fixtures. The live read, and the answers, use a
scratch lake under lake/source-check/ (git ignores it, and it is kept between runs), never your own lake. Answers are
asked twice, of the registry without the new sources and with them, with the open data hub and run-time fetching off.
The public sources that hold the same conditions are read into the scratch lake first, so there is something to compare
with. ASK="one question; another" adds questions whose ranking is compared too. ONLY=answers runs generate, validate and
the answers alone, for edits between full runs; the last run before a pull request is the full one.

`--part` is how the script runs its own Python steps in a process of their own.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from functools import cached_property, partial
from pathlib import Path
from typing import Any

from health_data_registry import analysis, context_pack, geo, tools
from health_data_registry import transform_gen as tg
from health_data_registry.query import Engine
from health_data_registry.registry import Dataset, Registry, Series, load_registry
from health_data_registry.store import latest_snapshot

ROOT = Path(__file__).resolve().parents[1]
LAKE = Path("lake") / "source-check"
FIXTURE_LAKE = Path("tests") / "fixtures" / "transform"
# The source's own cases of the per-source tests: each file is parametrized over the catalog's ids.
PER_SOURCE_TESTS = (
    "tests/test_every_source_read.py",
    "tests/test_raw_layer.py",
    "tests/test_rules_seen_failing.py",
    "tests/test_model_completeness.py",
    "tests/test_contract_context.py",
    "tests/test_mart_contract.py",
)
# Whole-catalog tests, chosen by trial: with three new sources added, the full suite's one failure outside them was
# the xlsx number-format test in test_transform_gen.py; test_core.py and test_publish.py read every catalogued and
# publishable source (docs/dev/README.md, "The PR gate", step 4). CI runs everything else.
CATALOG_TESTS: tuple[str, ...] = ("tests/test_core.py", "tests/test_publish.py")
CATALOG_CASES: tuple[str, ...] = (
    "tests/test_transform_gen.py::xlsx_adapters_number_format",
    "tests/test_vocab_routing.py::test_real_catalogs_list_every_named_series_condition",
    "tests/test_vocab_routing.py::test_every_real_catalogued_label_compiles_with_its_aggregation_rule",
    "tests/test_eval_numbers.py::test_separate_subareas_match_the_contracts_partial_places",
    "tests/test_covers_ages.py::test_childhood_mmr_reaches_the_childhood_survey",
)
# Settings of yours that would change what a step reads. Without a pin, dbt reads the load LATEST names, and its
# settings stay the same between runs, so it parses only what changed.
IGNORED_ENV = ("HDR_SOURCES_OFF", "HDR_CONTROL_PLANE", "HDR_BUILD_PIN", "DBT_ENV_CUSTOM_ENV_HDR_BUILD_ID")
PLACE_LEVELS = ("state", "county", "city")
TIMEOUT_S = 900
MAX_PAGES = 20
TAIL = 15
MAX_LABELS = 200  # place labels asked one by one, per source; the rest are counted, not asked
MAX_SERIES = 6  # series lines shown for one comparison or trend

Runner = Callable[[Sequence[str], Mapping[str, str], Path], tuple[int, str]]


@dataclass
class Step:
    name: str
    status: str  # PASS | FAIL | SKIP
    seconds: float
    lines: list[str] = field(default_factory=list)


def run_command(cmd: Sequence[str], env: Mapping[str, str], cwd: Path) -> tuple[int, str]:
    """A command's exit code and its output, errors included."""
    try:
        done = subprocess.run(
            list(cmd), cwd=cwd, env=dict(env), check=False, capture_output=True, text=True, timeout=TIMEOUT_S
        )
    except subprocess.TimeoutExpired:
        return 1, f"gave up after {TIMEOUT_S} seconds"
    except OSError as e:
        return 1, f"could not start: {e}"
    return done.returncode, done.stdout + done.stderr


def tail(text: str, lines: int = TAIL) -> list[str]:
    kept = [x for x in text.splitlines() if x.strip() and "UV_NATIVE_TLS" not in x]
    return kept[-lines:]


def files_of(dataset_id: str) -> tuple[str, str, str]:
    """The three files a person writes."""
    return (
        f"catalog/{dataset_id}.yaml",
        f"contracts/{dataset_id}.odcs.yaml",
        f"semantic/{dataset_id}.yaml",
    )


def missing_files(root: Path, dataset_id: str) -> list[str]:
    return [p for p in files_of(dataset_id) if not (root / p).is_file()]


# ------------------------------------------------------------------------------------------- the orchestrator


class Check:
    """One run over `ids`. `run` starts each command, so a test can stand in for every subprocess and fetch."""

    def __init__(self, root: Path, ids: Sequence[str], run: Runner = run_command) -> None:
        self.root, self.ids, self.run = root, list(ids), run
        self.lake = root / LAKE
        self.steps: list[Step] = []
        self._say = threading.Lock()

    @cached_property
    def registry(self) -> Registry:
        """Loaded once, after the files are generated; no step changes what it reads."""
        return load_registry(self.root)

    def env(self, **more: str) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k not in IGNORED_ENV}
        env.update(HDR_HUB="off", DBT_SEND_ANONYMOUS_USAGE_STATS="false", **more)
        return env

    def command(
        self, cmd: Sequence[str], env: Mapping[str, str] | None = None, cwd: Path | None = None
    ) -> tuple[int, str]:
        return self.run(cmd, self.env(**(env or {})), cwd or self.root)

    def python(self, *args: str, **env: str) -> tuple[int, str]:
        return self.command([sys.executable, *args], env)

    def part(self, part: str, ids: Sequence[str]) -> tuple[int, str]:
        args = ["-m", "scripts.source_check", "--part", part, *ids]
        return self.python(*args, HDR_LAKE=str(self.lake))

    def cli(self, *args: str, lake: Path | None = None) -> tuple[int, str]:
        return self.python("-m", "health_data_registry.cli", *args, HDR_LAKE=str(lake or self.lake))

    def done(
        self, name: str, start: float, code: int, lines: Sequence[str] = (), fix: str = "", skip: str = ""
    ) -> Step:
        """Record a step and print it at once, so lines from steps run side by side never mix."""
        status = "SKIP" if skip else "PASS" if code == 0 else "FAIL"
        step = Step(name, status, time.monotonic() - start, [*lines, *([skip] if skip else [])])
        if status == "FAIL" and fix:
            step.lines.append(f"fix: {fix}")
        with self._say:
            self.steps.append(step)
            print(f"{step.status} {step.name} ({step.seconds:.1f}s)")
            for line in step.lines:
                print(f"     {line}")
            sys.stdout.flush()
        return step

    # steps ---------------------------------------------------------------------------------------------

    def check_files(self) -> None:
        for dataset_id in list(self.ids):
            if missing := missing_files(self.root, dataset_id):
                self.done(
                    f"files {dataset_id}",
                    time.monotonic(),
                    1,
                    [f"missing: {', '.join(missing)}"],
                    fix="write the missing file(s): " + ", ".join(files_of(dataset_id)),
                )
                self.ids.remove(dataset_id)

    def generate(self) -> None:
        start = time.monotonic()
        code, out = self.python("-m", "health_data_registry.transform_gen")
        wrote = sum(line.startswith("wrote ") for line in out.splitlines())
        lines = [f"{wrote} file(s) written (make contracts)"] if code == 0 else tail(out)
        self.done(
            "generate", start, code, lines, fix="the file named above, among catalog/, contracts/, semantic/"
        )

    def validate(self) -> None:
        start = time.monotonic()
        with tempfile.TemporaryDirectory() as empty:  # no snapshot of yours can pass or fail it
            code, out = self.cli("validate", lake=Path(empty))
        lines = [] if code == 0 else [x for x in tail(out, 40) if not x.startswith("ok ")]
        self.done("validate", start, code, lines, fix="the catalog, contract or semantic file named above")

    def versions(self) -> None:
        start = time.monotonic()
        code, out = self.command(["make", "--no-print-directory", "contract-versions"])
        self.done(
            "contract versions",
            start,
            code,
            [] if code == 0 else tail(out),
            fix="the contract's version (contracts/_change_classes.yaml says which bump); for a contract you didn't change, "
            "git fetch origin main (and --unshallow in a shallow clone)",
        )

    def fixture(self, dataset_id: str) -> None:
        start = time.monotonic()
        folder = self.root / "tests" / "fixtures" / "transform" / "raw_records" / dataset_id
        ds = self.registry.datasets.get(dataset_id)
        if ds is not None and ds not in tg.stored(self.registry):
            self.done(
                f"fixture {dataset_id}", start, 0, skip="read live or private only: no fixture to draft"
            )
            return
        if folder.is_dir():
            self.done(f"fixture {dataset_id}", start, 0, ["already there; left as it is"])
            return
        code, out = self.python("-m", "scripts.draft_fixture", dataset_id)
        rows = [r for f in sorted(folder.glob("*.ndjson")) for r in f.read_text("utf-8").splitlines()]
        notes = [x for x in tail(out, 40) if x.startswith("- ")]
        lines = [f"DRAFTED {folder.relative_to(self.root)}: read every row and correct it", *rows, *notes]
        self.done(
            f"fixture {dataset_id}",
            start,
            code or int(bool(notes)),
            lines if rows else tail(out),
            fix=f"contracts/{dataset_id}.odcs.yaml (`examples`) or the drafted fixture",
        )

    def tests(self) -> None:
        start = time.monotonic()
        cases = [c.split("::")[0] for c in CATALOG_CASES]
        own = [f for i in self.ids if (self.root / (f := f"tests/test_source_{i}.py")).is_file()]
        files = list(dict.fromkeys((*PER_SOURCE_TESTS, *CATALOG_TESTS, *cases, *own)))
        cmd = ["-m", "pytest", "-q", "-p", "no:cacheprovider", "-n", "4", "--dist", "worksteal", "-rf"]
        code, out = self.python(*cmd, *files, "-k", test_expression(self.ids))
        shown = [x for x in out.splitlines() if x.startswith(("FAILED", "ERROR"))][:TAIL]
        lines = [*shown, *tail(out, 1)] if code else tail(out, 1)
        self.done(
            "tests",
            start,
            code,
            lines,
            fix="the source's contract, fixture or semantic model, as the failure says",
        )

    def live(self, dataset_id: str) -> Step:
        """Refresh into the scratch lake, check the publisher's fields, then report on what was read."""
        start = time.monotonic()
        name = f"live read {dataset_id}"
        ds = self.registry.datasets.get(dataset_id)
        if ds is None:
            return self.done(name, start, 1, ["the catalog entry does not load"], fix=files_of(dataset_id)[0])
        if ds.entry.tier == "private":
            return self.done(
                name, start, 0, skip="kept in its private store only: never read into a lake here"
            )
        lines: list[str] = []
        code = 0
        stored = ds.entry.licence.redistribution
        if stored:
            code, out = self.cli("refresh", dataset_id)
            if code:
                lines = tail(out, 4)
                if latest_snapshot(self.lake, dataset_id) is None:
                    return self.done(
                        name, start, code, lines, fix=f"{files_of(dataset_id)[0]}, or your network"
                    )
                lines.append("the report below is of an earlier read kept in the scratch lake")
            else:
                self.catalog_mark(dataset_id).parent.mkdir(parents=True, exist_ok=True)
                self.catalog_mark(dataset_id).write_text(self.catalog_sha256(dataset_id), encoding="utf-8")
        else:
            lines = ["read live only (no copy may be kept): read into memory, nothing stored"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            report = pool.submit(self.part, "live", [dataset_id])
            if stored and not code:
                code, out = self.cli("check-contracts", "--source", dataset_id)
                lines += tail(out, 4) if code else []
            found, out = report.result()
        return self.done(
            name,
            start,
            code or found,
            [*lines, *tail(out, 200)],
            fix=f"contracts/{dataset_id}.odcs.yaml or catalog/{dataset_id}.yaml",
        )

    def catalog_mark(self, dataset_id: str) -> Path:
        """Where the scratch lake notes which text of the catalog entry its read was made with."""
        return self.lake / "catalog_sha256" / dataset_id

    def catalog_sha256(self, dataset_id: str) -> str:
        return hashlib.sha256((self.root / files_of(dataset_id)[0]).read_bytes()).hexdigest()

    def stale(self, dataset_id: str) -> bool:
        """No read of this source in the scratch lake, or one made with an earlier text of its catalog entry or
        contract."""
        ds = self.registry.datasets.get(dataset_id)
        if ds is None or ds.entry.tier == "private" or not ds.entry.licence.redistribution:
            return False
        if (found := latest_snapshot(self.lake, dataset_id)) is None:
            return True
        mark = self.catalog_mark(dataset_id)
        if not mark.is_file() or mark.read_text(encoding="utf-8") != self.catalog_sha256(dataset_id):
            return True
        manifest = json.loads((found[0] / "manifest.json").read_text(encoding="utf-8"))
        return bool(manifest.get("contract_sha256") != ds.contract_sha256)

    def others(self) -> None:
        """Read the public sources that hold the new sources' conditions and aren't in the scratch lake yet."""
        start = time.monotonic()
        served = self.registry.served()
        before = replace(served, datasets={k: v for k, v in served.datasets.items() if k not in self.ids})
        wanted = dict.fromkeys(
            other
            for dataset_id in self.ids
            if compared(self.registry.datasets.get(dataset_id))
            for other in not_compared(before, self.lake, self.registry.datasets[dataset_id])
            if before.datasets[other].entry.licence.redistribution
            and before.datasets[other].entry.tier != "private"
        )
        if not wanted:
            return
        with ThreadPoolExecutor(max_workers=3) as pool:
            read = dict(zip(wanted, pool.map(partial(self.cli, "refresh"), wanted), strict=True))
        failed = [i for i, (code, _out) in read.items() if code]
        lines = [f"read into {LAKE.as_posix()}: {', '.join(i for i in read if i not in failed) or 'none'}"]
        if failed:  # theirs, not the new source's: the answers say they were not compared
            lines.append(f"could not be read, so not compared: {', '.join(failed)}")
        self.done("sources to compare with", start, 0, lines)

    def dbt(self) -> None:
        """This source's own models and tests, and what they read, on the synthetic fixtures."""
        start = time.monotonic()
        selected = dbt_selection(self.registry, self.ids)
        if not selected:
            self.done("dbt", start, 0, skip="no stored source: nothing to build on the fixtures")
            return
        code, out = self._build(selected)
        lines = tail(out, 6) if code else []
        read, report = self.part("dbt-report", self.ids)
        self.done(
            "dbt",
            start,
            code or read,
            [f"selected, on the fixtures: {' '.join(selected)}", *lines, *tail(report, 40)],
            fix="the contract, mart contract or fixture of the model named above",
        )

    def _build(self, selected: Sequence[str]) -> tuple[int, str]:
        transform = self.root / "transform"
        target = transform / "target" / "source-check"
        target.mkdir(parents=True, exist_ok=True)
        (target / "run_results.json").unlink(missing_ok=True)
        dbt = str(Path(sys.executable).parent / "dbt")
        project = ["--profiles-dir", ".", "--project-dir", "."]
        installed, _ = self.python("scripts/dbt_packages.py", "--installed")
        if installed:
            code, out = self.command([dbt, "deps", *project], cwd=transform)
            if code:
                return code, out
        code, out = self.python("scripts/dbt_packages.py")
        if code:
            return code, out
        build = [dbt, "build", *project, "--target-path", str(target), "--log-path", str(target / "logs")]
        env = {"HDR_LAKE": str(self.root / FIXTURE_LAKE), "HDR_TRANSFORM_DB": str(target / "dq.duckdb")}
        return self.command(
            [*build, "--select", *selected, "--indirect-selection", "cautious"], env, transform
        )

    def answers(self) -> None:
        self.others()
        start = time.monotonic()
        code, out = self.part("answers", self.ids)
        self.done(
            "answers, before and after",
            start,
            code,
            tail(out, sys.maxsize),
            fix="the semantic model or catalog",
        )

    def routing(self) -> None:
        start = time.monotonic()
        code, out = self.part("routing", self.ids)
        self.done(
            "routing questions (DEV)",
            start,
            code,
            tail(out, 30),
            fix="the new source's title, summary, conditions or aliases in catalog/",
        )

    # the whole run -------------------------------------------------------------------------------------

    def answers_only(self) -> int:
        """For an edit between full runs: generate, validate and the answers, reading a source again only when its
        catalog entry or contract changed since the scratch lake's copy of it."""
        start = time.monotonic()
        if not self.ready():
            return self.summary(start)
        self.validate()
        for dataset_id in self.ids:
            if self.stale(dataset_id):
                self.live(dataset_id)
        self.answers()
        code = self.summary(start, left=False)
        print(f'Answers only. Before the pull request, run it all: make source ID="{" ".join(self.ids)}"')
        return code

    def ready(self) -> bool:
        """The hand-written files are there, the generated ones are written and the registry loads."""
        self.check_files()
        if not self.ids:
            return False
        self.generate()
        try:
            _ = self.registry
        except ValueError as e:  # a catalog, contract or semantic file the registry refuses
            self.done("registry", time.monotonic(), 1, str(e).splitlines()[:8], fix="the file named above")
            return False
        return True

    def all(self) -> int:
        start = time.monotonic()
        if not self.ready():
            return self.summary(start)
        with ThreadPoolExecutor(max_workers=4) as pool:
            chains = [
                pool.submit(self.validate),
                pool.submit(self.versions),
                pool.submit(self._fixtures_then_tests),
                pool.submit(self._read_then_answers),
                pool.submit(self.routing),
            ]
            for chain in chains:
                chain.result()
        return self.summary(start)

    def _fixtures_then_tests(self) -> None:
        for dataset_id in self.ids:
            self.fixture(dataset_id)
        with ThreadPoolExecutor(max_workers=2) as pool:
            for done in [pool.submit(self.tests), pool.submit(self.dbt)]:
                done.result()

    def _read_then_answers(self) -> None:
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(self.live, self.ids))
        self.answers()

    def summary(self, start: float, left: bool = True) -> int:
        failed = [s.name for s in self.steps if s.status == "FAIL"]
        print(f"\n{'FAIL' if failed else 'PASS'} {len(self.steps) - len(failed)}/{len(self.steps)} steps "
              f"in {time.monotonic() - start:.0f}s" + (f"; failed: {', '.join(failed)}" if failed else ""))  # fmt: skip
        if self.ids and left:
            for line in commit_list(self.changed(), self.ids, self.root):
                print(line)
            print(
                "Left: read the fixture rows, add a changelog.d/ note, commit, open the PR (CI runs the full suite)."
            )
        return 1 if failed else 0

    def changed(self) -> list[str]:
        code, out = self.command(["git", "status", "--porcelain", "--untracked-files=all"])
        return [] if code else [line[3:] for line in out.splitlines() if len(line) > 3]


def test_expression(ids: Sequence[str]) -> str:
    """pytest's -k: these sources' cases, each whole-catalog file (a module name selects all its tests) and each
    whole-catalog case named alone."""
    modules = [Path(f).stem for f in CATALOG_TESTS]
    return " or ".join([*ids, *modules, *(c.split("::")[1] for c in CATALOG_CASES)])


def commit_list(changed: Sequence[str], ids: Sequence[str], root: Path) -> list[str]:
    """What to commit, apart into written by hand, fixtures to read and generated."""
    by_hand = {p for i in ids for p in files_of(i)}
    groups: dict[str, list[str]] = {
        "written by you": [],
        "fixtures to read": [],
        "generated": [],
        "other": [],
    }
    for path in sorted(changed):
        if path in by_hand:
            groups["written by you"].append(path)
        elif path.startswith("tests/fixtures/"):
            groups["fixtures to read"].append(path)
        elif tg.is_generated(root / path) or path.endswith(".odps.yaml"):
            groups["generated"].append(path)
        else:
            groups["other"].append(path)
    return ["Files to commit:"] + [f"  {name}: {', '.join(paths)}" for name, paths in groups.items() if paths]


def dbt_selection(registry: Registry, ids: Sequence[str]) -> list[str]:
    """`+<mart>` for each mart of these stored sources; `+int_<id>` where a source has no generated mart."""
    stored = {ds.id for ds in tg.stored(registry)}
    models = tg.model_contracts(registry.root)
    selected: list[str] = []
    for dataset_id in ids:
        if dataset_id not in stored:
            continue
        marts = [c.id for _p, c in models if tg.mart_source(c) == dataset_id]
        selected += [f"+{m}" for m in marts or [f"int_{dataset_id}"]]
    return selected


# ------------------------------------------------------------------------------------- parts run on their own


def live_report(registry: Registry, lake: Path, dataset_id: str) -> int:
    """What the read of one source holds, from its snapshot (or, read live only, from memory)."""
    ds = registry.get(dataset_id)
    one = replace(registry, datasets={dataset_id: ds})
    live = not ds.entry.licence.redistribution
    engine = Engine(registry=one, lake=lake, hub=None, fetch_at_run_time=live)
    manifest = engine.manifest(dataset_id)
    profile = engine.row_profile(dataset_id) or {}
    partial = " (partial)" if manifest.partial else ""
    print(f"rows: {manifest.row_count}{partial}, read {manifest.retrieved_at[:19]}")
    for name, span in (profile.get("periods") or {}).items():
        print(f"period ({name}): {span['first']} to {span['last']}, {span['count']} distinct")
    if (found := latest_snapshot(lake, dataset_id)) is not None:
        print("fill: " + fill_rates(context_pack.profile(found[0] / "data.duckdb")))
    for column, reason, rows in manifest.silver.get("problems") or []:
        print(f"unusable: {column}: {rows} row(s), {reason}")
    failed = print_rules(manifest.quality)
    unlisted = tools.unlisted_condition_labels(one, engine).get(dataset_id)
    if unlisted:
        print(f"labels not in the catalog: {unlisted}")
    return int(failed or bool(unlisted))


def fill_rates(profile: Mapping[str, Any]) -> str:
    """Each column's share of rows with a value, from context_pack's profile."""
    rows = profile.get("rows") or 0
    return ", ".join(
        f"{name} {100 * (rows - col['empty']) / rows:.0f}%"
        for name, col in (profile.get("columns") or {}).items()
        if rows and not name.startswith("_")
    )


def print_rules(report: Mapping[str, Any]) -> bool:
    """Each quality rule with its severity; True when an error rule didn't pass or a rule couldn't run."""
    failed = False
    for result in report.get("results") or []:
        passed = result.get("status") == "pass"
        print(f"rule {result.get('test')}: {result.get('status')} (severity {result.get('severity')})"
              + ("" if passed else f", found {result.get('observed')}"))  # fmt: skip
        failed = failed or (not passed and result.get("severity") != "warn")
    for error in report.get("rule_errors") or []:
        print(f"rule {error.get('test')} could not run: {error.get('error')}")
        failed = True
    return failed


def dbt_report(registry: Registry) -> int:
    """The models and tests that didn't pass."""
    results = registry.root / "transform" / "target" / "source-check" / "run_results.json"
    if not results.is_file():
        print("dbt wrote no run results")
        return 1
    ran = json.loads(results.read_text(encoding="utf-8"))["results"]
    print(f"{len(ran)} models and tests ran")
    for r in ran:
        if r["status"] not in ("success", "pass"):
            print(f"{r['status']}: {r['unique_id']}: {str(r.get('message') or '')[:300]}")
    return 0


def compared(ds: Dataset | None) -> bool:
    """Whether a new source's figures are compared with other sources': not a private or read-live-only one's."""
    return ds is not None and ds.entry.tier != "private" and bool(ds.entry.licence.redistribution)


def place_key(ds: Dataset, label: str) -> str | None:
    """The key of a place an answer names: the one the contract's places map declares, else geo's. None for a
    smaller place geo knows only by the state it is written in ("Alcona County, Michigan" is not Michigan)."""
    declared = {p.label: p.key for p in ds.contract.conformed_places if p.label and p.key}
    if key := declared.get(label):
        return key
    found = geo.key_for(label)
    inside_a_state = geo.place(label) is None and found is not None and geo.level_of(found) == "state"
    return None if inside_a_state else found


def held_places(keys: Sequence[tuple[str, str]]) -> dict[str, str]:
    """One label to ask by for each level of place held, from (label, key): Michigan's where there is one."""
    held: dict[str, str] = {}
    for label, key in sorted(keys, key=lambda x: (not x[1].startswith("US-26"), x[0])):
        level = geo.level_of(key)
        if level in ("nation", *PLACE_LEVELS):
            held.setdefault(level, label)
    return held


def place_questions(conditions: Sequence[str], held: Mapping[str, str]) -> list[tuple[str, list[str]]]:
    """(condition, places) for each condition, after the question with no place: the United States, then one place of
    each level held."""
    places = ["United States", *(held[level] for level in PLACE_LEVELS if level in held)]
    return [(condition, [place]) for condition in dict.fromkeys(conditions) for place in places]


def asked_conditions(series: Sequence[Series]) -> list[str]:
    """Each series' condition, and, where the series answers only a question that uses one of its asked_with words,
    the condition with the first of them too."""
    plain = [s.condition for s in series]
    worded = [
        f"{s.condition} {s.asked_with[0]}"
        for s in series
        if s.asked_with and not any(w.lower() in s.condition.lower().split() for w in s.asked_with)
    ]
    return list(dict.fromkeys(plain + worded))


def declared_questions(ds: Dataset) -> list[str]:
    """The questions the contract declares in context.verifiedStatements."""
    holders = [ds.contract.raw, *(ds.contract.raw.get("schema") or [])]
    found = [s for h in holders for s in (h.get("context") or {}).get("verifiedStatements") or []]
    return [str(s["question"]) for s in found if s.get("question")]


def summarise(out: Any, new: Sequence[str]) -> dict[str, Any]:
    """A get_series answer as rows of (source, place, period, value), its sources in order, and one note."""
    if not isinstance(out, Mapping):
        return {"rows": [], "sources": [], "note": str(out)[:300], "refused": None, "cut": False}
    at = {c: i for i, c in enumerate(out.get("columns") or [])}
    rows = [
        [r[at["source_id"]], r[at["location"]], r[at["year"]], r[at["value"]]] for r in out.get("rows") or []
    ]
    notes = [str(n) for n in out.get("notes") or []]
    own = [n for n in notes if n.startswith(tuple(f"{i}:" for i in new))]
    note = next(iter(own or notes), str(out.get("message") or ""))
    refused = out.get("refused")
    return {
        "rows": rows,
        "sources": list(dict.fromkeys(r[0] for r in rows)),
        "note": note[:300],
        "refused": refused[0] if isinstance(refused, list) else refused,
        "cut": bool(out.get("cut")),
    }


def show_answer(answer: Mapping[str, Any]) -> list[str]:
    """Each source's row count and latest row, then the note."""
    lines = []
    for source in answer["sources"]:
        rows = [r for r in answer["rows"] if r[0] == source]
        _s, place, period, value = max(rows, key=lambda r: str(r[2]))
        lines.append(f"  {source}: {len(rows)} row(s); latest {place}, {period}: {value}")
    if not answer["sources"]:
        lines.append(f"  no rows ({answer['refused'] or 'nothing matched'})")
    if answer["note"]:
        lines.append(f"  note: {answer['note']}")
    return lines


def held_but_not_returned(
    places: Sequence[str], held: Mapping[str, str], answer: Mapping[str, Any], source: str
) -> list[str]:
    """A line when the source's rows hold the place asked, under the publisher's label, and the answer has none of
    this source's rows for it."""
    if not places or source in answer["sources"] or answer["refused"] == "unknown_condition":
        return []
    label = (
        held.get("nation")
        if places[0] == "United States"
        else places[0]
        if places[0] in held.values()
        else None
    )
    if label is None:
        return []
    return [f"CHECK: the data holds {places[0]!r} (as {label!r}) but get_series returns none of it"]


def answer_changes(before: Mapping[str, Any], after: Mapping[str, Any], new: Sequence[str]) -> list[str]:
    """What the new sources changed beside their own rows."""
    changes = []
    if before.get("cut") or after.get("cut"):  # the first source is on page 1; the rows need every page
        changes.append(
            f"NOT COMPARED: the answer is longer than {MAX_PAGES} pages; its rows are compared by place"
        )
    elif (old := before["rows"]) != [r for r in after["rows"] if r[0] not in new]:
        changes.append(f"CHANGED: another source's rows differ (was {len(old)} row(s))")
    was, now = before["sources"][:1], after["sources"][:1]
    if was and was != now:
        changes.append(f"CHANGED: now reaches {now[0] if now else 'nothing'} first (was {was[0]})")
    return changes


def ranking_lines(question: str, before: Sequence[str], after: Sequence[str], tool: str) -> str:
    first = f"{after[0] if after else 'nothing'}"
    moved = before[:1] != after[:1]
    was = f" CHANGED (was {before[0] if before else 'nothing'})" if moved else ""
    return f"  {tool}({question!r}): first {first}{was}"


def answers(registry: Registry, lake: Path, ids: Sequence[str]) -> int:
    """The new sources' questions, asked of the registry without them and with them. Fails when a source answers
    none of its own."""
    after = registry.served()
    before = replace(after, datasets={k: v for k, v in after.datasets.items() if k not in ids})
    pair = [(r, Engine(registry=r, lake=lake, hub=None, fetch_at_run_time=False)) for r in (before, after)]
    silent = []
    for dataset_id in ids:
        ds = registry.get(dataset_id)
        conditions = asked_conditions(ds.semantic.series)
        _rank(pair, ds, conditions, extra_questions(os.environ.get("ASK", "")))
        if not conditions:
            print(f"{dataset_id}: its semantic model declares no series, so get_series has nothing to ask")
        elif ds.entry.tier == "private":
            print(f"{dataset_id}: kept in its private store only, so no figures were asked for here")
        elif not _ask_series(_sides(pair, lake, ds), ds, conditions, ids):
            silent.append(dataset_id)
    for dataset_id in silent:
        print(f"NO FIGURES: get_series returned no row of {dataset_id} for any of its own conditions")
    return int(bool(silent))


def extra_questions(ask: str) -> list[str]:
    """ASK's questions, one between each pair of semicolons."""
    return [q.strip() for q in ask.split(";") if q.strip()]


def _rank(
    pair: Sequence[tuple[Registry, Engine]], ds: Dataset, conditions: Sequence[str], extra: Sequence[str] = ()
) -> None:
    """Which source both search tools name first for this source's questions, without it and with it."""
    from eval.routing_rank import SEARCH, SUGGEST, ranked_ids

    print(f"{ds.id}: ranking")
    for question in dict.fromkeys(
        [*declared_questions(ds), *(conditions or ds.condition_labels or [ds.entry.title]), *extra]
    ):
        for tool, call in ((SUGGEST, suggest), (SEARCH, search)):
            was, now = (ranked_ids(call(r, e, question), tool, r.datasets) for r, e in pair)
            print(ranking_lines(question, was, now, tool))


def _sides(
    pair: Sequence[tuple[Registry, Engine]], lake: Path, ds: Dataset
) -> Sequence[tuple[Registry, Engine]]:
    """What to ask for figures: the registry without and with the new sources, or a live-only source by itself.
    Says which existing sources could not be compared."""
    (before, _), (after, _) = pair
    if not ds.entry.licence.redistribution:
        print(f"{ds.id}: read live and asked alone, so its figures are not compared with other sources'")
        return [read_live_alone(after, lake, ds)]
    if unread := not_compared(before, lake, ds):
        print(
            f"NOT COMPARED: these hold the same conditions but have no data in {LAKE}: {', '.join(unread)}. "
            "A private or live-only source can't be read here; for one that failed to read, "
            f"HDR_LAKE=$PWD/{LAKE} uv run health-data-registry refresh <id> says why"
        )
    return pair


def read_live_alone(registry: Registry, lake: Path, ds: Dataset) -> tuple[Registry, Engine]:
    """A source whose terms forbid a copy, by itself, so asking about it fetches nothing else."""
    one = replace(registry, datasets={ds.id: ds})
    return one, Engine(registry=one, lake=lake, hub=None, fetch_at_run_time=True)


def not_compared(before: Registry, lake: Path, ds: Dataset) -> list[str]:
    """The existing sources that hold one of this source's conditions and have no data in the scratch lake."""

    def held(d: Dataset) -> set[str]:
        return {c.lower() for c in (*d.condition_labels, *(s.condition for s in d.semantic.series))}

    return sorted(d.id for d in before if held(d) & held(ds) and latest_snapshot(lake, d.id) is None)


def suggest(registry: Registry, engine: Engine, question: str) -> Any:
    return tools.suggest_datasets(registry, question, engine=engine, fmt="json")


def search(registry: Registry, engine: Engine, question: str) -> Any:
    return tools.search_datasets(registry, topic=question, engine=engine, fmt="json")


def every_page(
    registry: Registry, engine: Engine, condition: str, places: Sequence[str], source: str | None = None
) -> Any:
    """get_series' answer with the rows of every page (up to MAX_PAGES; `cut` says when there were more), so the
    latest row and a change are never a page's. `source` asks one source alone."""
    ask = partial(
        tools.get_series,
        registry,
        engine,
        condition=condition,
        locations=places,
        source_id=source,
        fmt="json",
    )
    out: Any = ask()
    if isinstance(out, dict) and (pages := out.get("page")):
        for number in range(2, min(pages["pages"], MAX_PAGES) + 1):
            more: Any = ask(page=number, pin=pages["pin"])
            out["rows"] += more["rows"]
        out["cut"] = pages["pages"] > MAX_PAGES
    return out


def _ask(
    pair: Sequence[tuple[Registry, Engine]],
    ds: Dataset,
    condition: str,
    places: Sequence[str],
    ids: Sequence[str],
) -> dict[str, Any]:
    """One get_series question, without the new sources and with them (or, for a source asked alone, once), printed."""
    *earlier, now = (summarise(every_page(r, e, condition, places), ids) for r, e in pair)
    print(f"{ds.id}: get_series({condition!r}, {', '.join(places) or 'no place'})")
    changes = [c for was in earlier for c in answer_changes(was, now, ids)]
    print("\n".join([*show_answer(now), *(f"  {c}" for c in changes)]))
    return now


def own_rows(
    side: tuple[Registry, Engine], ds: Dataset, condition: str, ids: Sequence[str]
) -> dict[str, Any]:
    """This source's rows for one condition with no place, asked of it alone."""
    answer = summarise(every_page(*side, condition, [], ds.id), ids)
    if answer["cut"]:
        print(
            f"  CHECK: longer than {MAX_PAGES} pages: a place label on a later page is not asked: ask for those yourself"
        )
    return {**answer, "rows": [r for r in answer["rows"] if r[0] == ds.id]}


def _ask_series(
    pair: Sequence[tuple[Registry, Engine]], ds: Dataset, conditions: Sequence[str], ids: Sequence[str]
) -> bool:
    """Each condition with no place first: the places its rows name are the ones asked about next, one of each level
    beside the other sources, then every label of this source's own. True when any answer held a row of it."""
    named: set[str] = set()
    by_condition: dict[str, list[list[Any]]] = {}
    answered = False
    for condition in conditions:
        now = _ask(pair, ds, condition, [], ids)
        # Asked of this source alone: with others, its rows may be on a page past the last one read.
        answer = own_rows(pair[-1], ds, condition, ids)
        by_condition[condition] = answer["rows"]
        named.update(str(r[1]) for r in answer["rows"])
        answered = answered or ds.id in (answer if now["cut"] else now)["sources"]
    held = held_places([(label, key) for label in named if (key := place_key(ds, label))])
    for condition, places in place_questions(conditions, held):
        if places:
            now = _ask(pair, ds, condition, places, ids)
            answered = answered or ds.id in now["sources"]
            for line in held_but_not_returned(places, held, now, ds.id):
                print(f"  {line}")
    missing = [level for level in PLACE_LEVELS if level not in held]
    unkeyed = sorted(label for label in named if place_key(ds, label) is None)
    if unkeyed:
        print(
            f"{ds.id}: {len(unkeyed)} place label(s) not matched to a place here, so ask yourself, e.g. {unkeyed[0]!r}"
        )
    if conditions and missing:
        print(f"{ds.id}: no matched place at: {', '.join(missing)}")
    _ask_every_label(pair[-1], ds, by_condition)
    for condition, rows in by_condition.items():
        _analyse(pair[-1], ds, condition, rows)
    return answered


def other_places(rows: Sequence[Sequence[Any]], label: str, ds: Dataset) -> list[str]:
    """The places in an answer about `label` that are not it: another label with another key."""
    key = place_key(ds, label)
    return sorted(
        {str(r[1]) for r in rows if str(r[1]) != label and (key is None or place_key(ds, str(r[1])) != key)}
    )


def _ask_every_label(
    side: tuple[Registry, Engine], ds: Dataset, by_condition: Mapping[str, Sequence[Sequence[Any]]]
) -> None:
    """Every place label the source's rows carry, asked of it alone: each must get its own rows and no other's."""
    asks: dict[str, str] = {}  # label: the first condition whose rows name it
    for condition, rows in by_condition.items():
        for r in rows:
            asks.setdefault(str(r[1]), condition)
    wrong = 0
    for label in sorted(asks)[:MAX_LABELS]:
        answer = summarise(every_page(*side, asks[label], [label], ds.id), [ds.id])
        others = other_places(answer["rows"], label, ds)
        if not answer["rows"]:
            wrong += 1
            print(f"  CHECK: {label!r} returns no row ({answer['refused'] or 'nothing matched'})")
        elif others:
            wrong += 1
            print(f"  CHECK: {label!r} also returns {', '.join(map(repr, others[:5]))}")
    asked = min(len(asks), MAX_LABELS)
    left = f"; {len(asks) - asked} more not asked" if len(asks) > asked else ""
    print(f"{ds.id}: {asked} place label(s) asked one by one, {wrong} to check{left}")


def years_with_figures(rows: Sequence[Sequence[Any]]) -> dict[str, list[int]]:
    """Each place's years with a figure, in order, from (source, place, year, value) rows."""
    years: dict[str, set[int]] = {}
    for _source, place, year, value in rows:
        if value not in (None, "") and str(year)[:4].isdigit():
            years.setdefault(str(place), set()).add(int(str(year)[:4]))
    return {place: sorted(found) for place, found in years.items()}


def asking_order(ds: Dataset, label: str, years: Sequence[int]) -> tuple[bool, int, int, str]:
    """A series of two years or more first; then the nation, Michigan, states and the rest; then the longest."""
    key = place_key(ds, label) or ""
    level = geo.level_of(key) if key else None
    rank = 0 if level == "nation" else 1 if key == "US-26" else 2 if level == "state" else 3
    return (len(years) < 2, rank, -len(years), label)


def analysis_asks(rows: Sequence[Sequence[Any]], ds: Dataset) -> tuple[str, str | None, list[int]] | None:
    """A place to compare and trend, a second one (another place, with a figure in the first's latest year), and
    the first's years with a figure."""
    if not (years := years_with_figures(rows)):
        return None
    first, *rest = sorted(years, key=lambda label: asking_order(ds, label, years[label]))
    key = place_key(ds, first)
    other = next(
        (p for p in rest if years[first][-1] in years[p] and (key is None or place_key(ds, p) != key)), None
    )
    return first, other, years[first]


def outcome(answer: Any) -> list[str]:
    """A compare_rates or get_trend answer in short: why it refused, else one line per series (a comparison's
    difference rows, a trend's rows)."""
    if not isinstance(answer, Mapping):
        return [str(answer)[:300]]
    said = [str(n) for n in answer.get("notes") or []] or [str(answer.get("message") or "")]
    if refused := answer.get("refused"):
        why = refused[0] if isinstance(refused, list) else refused
        return [f"refused ({why}): {str(answer.get('message') or said[0])[:300]}"]
    rows = [dict(zip(answer.get("columns") or [], r, strict=False)) for r in answer.get("rows") or []]
    if not rows:
        return [f"no rows: {said[0][:300]}"]
    kept = [r for r in rows if str(r.get("what", "")).startswith("difference")] or rows
    shown = {"condition": 170, "period": 30, "estimate": 30, "change_is": 70, "flags": 60}
    lines = [
        "; ".join(f"{k}: {str(r[k])[:n]}" for k, n in shown.items() if r.get(k) not in (None, ""))
        for r in kept
    ]
    return [f"{len(rows)} row(s)", *lines[:MAX_SERIES]]


def _analyse(
    side: tuple[Registry, Engine], ds: Dataset, condition: str, rows: Sequence[Sequence[Any]]
) -> None:
    """compare_rates (two places, two years) and get_trend on this source's series, refusals included."""
    if (found := analysis_asks(rows, ds)) is None:
        print(f"{ds.id}: {condition!r} has no figure to compare or trend")
        return
    place, other, years = found
    ask = partial(analysis.compare_rates, *side, condition=condition, location=place, year=years[-1],
                  source_id=ds.id, fmt="json")  # fmt: skip
    print(f"{ds.id}: comparing {condition!r}, {place}, {years[-1]}")
    asked: list[tuple[str, Any]] = []
    if other:
        asked.append((f"compare_rates with {other}", ask(other_location=other)))
    if len(years) > 1:
        asked.append((f"compare_rates with {years[-2]}", ask(other_year=years[-2])))
    trend = analysis.get_trend(*side, condition=condition, location=place, source_id=ds.id, fmt="json")
    for name, answer in [*asked, ("get_trend", trend)]:
        first, *more = outcome(answer)
        print("\n".join([f"  {name}: {first}", *(f"    {line}" for line in more)]))


def rank_side(root: Path, questions: Sequence[tuple[str, str]], without: Sequence[str]) -> bytes:
    """One side's rankings, as eval/routing_rank.py writes them."""
    from eval.routing_rank import rank

    registry = load_registry(root)
    side = replace(registry, datasets={k: v for k, v in registry.datasets.items() if k not in without})
    return json.dumps(rank(questions, ranking_calls(side), sorted(side.datasets))).encode()


def ranking_calls(registry: Registry) -> dict[str, Callable[[str], Any]]:
    """Both tools as eval/routing_rank.py asks them: the whole question, no data."""
    return {
        "search_datasets": lambda q: tools.search_datasets(registry, topic=q, limit=20, fmt="json"),
        "suggest_datasets": lambda q: tools.suggest_datasets(registry, q, fmt="json"),
    }


def routing(registry: Registry, ids: Sequence[str]) -> int:
    """The DEV routing questions CI asks, without the new sources and with them. Never the sealed set."""
    from eval import routing as check

    labels = check.load_labels(check.DEV_LABELS, "dev")
    questions = [(x.id, x.question) for x in labels]
    # Both sides at once, each in a process of its own: the ranking is the slow part, and pure Python.
    with ProcessPoolExecutor(max_workers=2) as pool:
        sides = pool.map(rank_side, [registry.root] * 2, [questions] * 2, [ids, []])
        runs = [check.parse_run(data) for data in sides]
    result = check.compare(labels, runs[0], runs[1])
    text = {x.id: x.question for x in labels}
    for r in result.results:
        if r.verdict == "worse":
            print(
                f"WORSE {r.tool}: {text[r.id]!r}: expected source was rank {r.base_rank}, now {r.head_rank}"
            )
    ahead = sorted({f"{t}: {text[q]!r}" for q, row in runs[1].rankings.items() for t, ranked in row.items()
                    if ranked[:1] and ranked[0] in ids})  # fmt: skip
    for line in ahead:
        print(f"a new source ranks first for {line}")
    print(f"{result.scored} questions: {result.worse} worse, {result.head_errors} errors")
    return 0 if result.passed else 1


def run_part(part: str, ids: Sequence[str], root: Path, lake: Path) -> int:
    registry = load_registry(root)
    if part == "live":
        return live_report(registry, lake, ids[0])
    if part == "dbt-report":
        return dbt_report(registry)
    if part == "answers":
        return answers(registry, lake, ids)
    return routing(registry, ids)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="source_check", description=(__doc__ or "").splitlines()[0])
    ap.add_argument("ids", nargs="+", help="dataset ids, as in catalog/<id>.yaml")
    ap.add_argument(
        "--only",
        choices=("answers",),
        default=os.environ.get("ONLY") or None,
        help="run only generate, validate and the answers (after an edit)",
    )
    ap.add_argument("--part", choices=("live", "dbt-report", "answers", "routing"), help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    if a.only not in (None, "answers"):  # argparse doesn't check a default against choices
        ap.error(f"ONLY={a.only!r}: the one value is ONLY=answers")
    if a.part:
        return run_part(a.part, a.ids, ROOT, ROOT / LAKE)
    check = Check(ROOT, a.ids)
    return check.answers_only() if a.only else check.all()


if __name__ == "__main__":
    sys.exit(main())
