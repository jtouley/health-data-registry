"""The command line (outside review (g)): every subcommand's exit code and plain-words output."""

from __future__ import annotations

import dataclasses
import importlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from health_data_registry import cli
from health_data_registry.registry import load_registry
from tests.conftest import RECORDS, raw_fetch, write_registry
from tests.publish_helpers import make_lake, write_hub_registry


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = write_hub_registry(tmp_path / "reg")
    monkeypatch.setenv("HDR_REGISTRY", str(root))
    monkeypatch.setenv("HDR_LAKE", str(tmp_path / "lake"))
    monkeypatch.setenv("HDR_HUB", "off")
    monkeypatch.setattr(cli, "_fetcher", lambda reg, log=None: lambda url: raw_fetch(url, RECORDS))
    return root


def test_a_broken_registry_exits_2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    root = write_registry(tmp_path / "reg", contract="kind: Nope\n")
    monkeypatch.setenv("HDR_REGISTRY", str(root))
    assert cli.main(["validate"]) == 2
    assert capsys.readouterr().err.startswith("registry error: ")


def test_refresh_fetch_and_failures(env: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    assert cli.main(["fetch", "toy_cases", "--max-rows", "5"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("ok   toy_cases: 5 rows, snapshot ")
    assert cli.main(["refresh", "--all"]) == 0
    assert "skip toy_listed: toy_listed is read live from" in capsys.readouterr().out

    def broken(reg: Any, log: Any = None) -> Any:
        def get(url: str) -> Any:
            raise RuntimeError("the publisher answered with status 503 instead of the data")

        return get

    monkeypatch.setattr(cli, "_fetcher", broken)
    assert cli.main(["refresh", "toy_cases"]) == 1
    assert "FAIL toy_cases: the publisher answered with status 503" in capsys.readouterr().err
    assert cli.main(["refresh", "no_such_source"]) == 1
    with pytest.raises(SystemExit):
        cli.main(["refresh"])  # names nothing


def test_export_public_to_a_directory(env: Path, tmp_path: Path, capsys: Any) -> None:
    make_lake(tmp_path / "lake", load_registry(env), tmp_path)
    out = tmp_path / "release"
    assert cli.main(["export-public", "--to", str(out), "--run-date", "2026-11-24"]) == 0
    assert (out / "manifest.json").is_file() and capsys.readouterr().out
    mine = tmp_path / "mine"
    mine.mkdir()
    (mine / "notes.txt").write_text("keep")
    assert cli.main(["export-public", "--to", str(mine)]) == 1
    assert "export stopped: " in capsys.readouterr().err and (mine / "notes.txt").read_text() == "keep"
    assert cli.main(["export-public", "--to", str(out), "--run-date", "24-11-2026"]) == 1


def test_check_contracts_reports_ok_drift_and_failure(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    from health_data_registry import adapters

    reg = load_registry(env)
    fields = {c.source_field for c in reg.get("toy_cases").contract.columns}
    monkeypatch.setattr(adapters, "publisher_fields", lambda entry, get: fields)
    assert cli.main(["check-contracts"]) == 0
    assert "ok   toy_cases: all " in capsys.readouterr().out
    monkeypatch.setattr(adapters, "publisher_fields", lambda entry, get: fields - {"states"})
    assert cli.main(["check-contracts"]) == 1
    assert "DRIFT toy_cases: publisher no longer serves states" in capsys.readouterr().err

    def fails(entry: Any, get: Any) -> set[str]:
        raise RuntimeError("metadata unavailable")

    monkeypatch.setattr(adapters, "publisher_fields", fails)
    assert cli.main(["check-contracts"]) == 1
    assert "FAIL toy_cases: could not read publisher metadata" in capsys.readouterr().err


def test_check_contracts_names_a_year_column_the_pivot_does_not_list(
    monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """The next load would refuse the file, so the weekly check says so first (#162)."""
    from health_data_registry import adapters

    reg = load_registry()
    ds = reg.get("census_county_pop")
    pivot = ds.entry.source.extensions[0].args
    fields = {*pivot["keep"], *(f"POPESTIMATE{y}" for y in pivot["expected_keys"])}
    monkeypatch.setattr(adapters, "publisher_fields", lambda entry, get: fields)
    assert cli.check_contracts(reg, source=ds.id) == 0
    monkeypatch.setattr(adapters, "publisher_fields", lambda entry, get: fields | {"POPESTIMATE2026"})
    assert cli.check_contracts(reg, source=ds.id) == 1
    assert "POPESTIMATE2026" in capsys.readouterr().err


def test_check_contracts_checks_only_the_hosting_asked_for(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    # The refresh publishes only `hosting: public` sources, so it checks exactly those: a live-only source it
    # never fetches (one needing the browser extra, say) can't fail its publish.
    from health_data_registry import adapters

    reg = load_registry(env)
    public = sorted(ds.id for ds in reg if ds.entry.hosting == "public")
    others = sorted(ds.id for ds in reg if ds.entry.hosting != "public")
    assert public and others
    asked: list[str] = []

    def fields(entry: Any, get: Any) -> set[str]:
        asked.append(entry.id)
        if entry.hosting != "public":
            raise RuntimeError("This source needs a browser to read")
        return {c.source_field for c in reg.get(entry.id).contract.columns}

    monkeypatch.setattr(adapters, "publisher_fields", fields)
    assert cli.main(["check-contracts", "--hosting", "public"]) == 0
    assert sorted(asked) == public
    asked.clear()
    assert cli.main(["check-contracts"]) == 1  # every source, the live-only ones included
    assert sorted(asked) == sorted(public + others)
    capsys.readouterr()
    with pytest.raises(SystemExit):
        cli.main(["check-contracts", "--hosting", "everything"])
    assert "invalid choice" in capsys.readouterr().err


def test_check_contracts_fails_when_the_hosting_matches_no_source(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    from health_data_registry import adapters

    monkeypatch.setattr(adapters, "publisher_fields", lambda entry, get: set())
    reg = load_registry(env)
    private = {k: ds for k, ds in reg.datasets.items() if ds.entry.hosting == "private"}
    assert private  # otherwise this would test only an empty registry, not a filter that left nothing
    only_private = dataclasses.replace(reg, datasets=private)
    assert cli.check_contracts(only_private, "public") == 1
    assert "no source with hosting: public, so there is nothing to check" in capsys.readouterr().err


def test_check_contracts_fails_when_every_selected_source_is_skipped(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    # Skipped sources (an adapter that checks its own layout on read) aren't a check: a selection made only of
    # them reads no publisher, so it fails rather than pass having checked nothing.
    from health_data_registry import adapters

    reg = load_registry(env)
    public = sorted(ds.id for ds in reg if ds.entry.hosting == "public")
    assert public
    asked: list[str] = []
    import types

    skip_all = types.SimpleNamespace(checks_layout_on_read=True)
    monkeypatch.setattr(adapters, "capabilities", lambda entry: skip_all)
    monkeypatch.setattr(adapters, "publisher_fields", lambda entry, get: asked.append(entry.id) or set())
    assert cli.check_contracts(reg, "public") == 1
    assert asked == []
    err = capsys.readouterr().err
    assert "every source with hosting: public was skipped, so no publisher was checked" in err
    assert cli.check_contracts(reg) == 1
    assert "every source in the catalog was skipped" in capsys.readouterr().err


def test_check_contracts_reads_only_the_named_source(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    import types

    from health_data_registry import adapters

    reg = load_registry(env)
    first, *others = sorted(ds.id for ds in reg)
    assert others
    asked: list[str] = []
    monkeypatch.setattr(adapters, "publisher_fields", lambda entry, get: asked.append(entry.id) or set())
    assert cli.main(["check-contracts", "--source", first]) == 1 and asked == [first]  # it serves no field
    assert cli.main(["check-contracts", "--source", "nothing_here"]) == 1
    assert "no source named nothing_here" in capsys.readouterr().err
    # A source whose adapter checks its layout on every read was checked by the fetch beside this command.
    skip = types.SimpleNamespace(checks_layout_on_read=True)
    monkeypatch.setattr(adapters, "capabilities", lambda entry: skip)
    assert cli.main(["check-contracts", "--source", first]) == 0


def test_check_contracts_skips_a_listing_its_own_crawl_reads(
    monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    # CROI's contract fields are made from saved item pages, so asking the publisher for them reported drift every
    # week. The catalog's own entries, so the rule follows the real `listing` block.
    import dataclasses

    from health_data_registry import adapters

    monkeypatch.delenv("HDR_REGISTRY", raising=False)
    reg = load_registry()
    listings = {k: reg.datasets[k] for k in ("croi_abstracts_index", "croi_abstracts_text")}
    asked: list[str] = []
    monkeypatch.setattr(adapters, "publisher_fields", lambda entry, get: asked.append(entry.id) or set())
    for source in listings:
        assert cli.check_contracts(reg, source=source) == 0
    out = capsys.readouterr().out
    assert "skip croi_abstracts_index: a listing of item pages, not read here" in out and "DRIFT" not in out
    # Skipped is still not checked: a run of nothing else fails.
    assert cli.check_contracts(dataclasses.replace(reg, datasets=listings)) == 1
    assert "no publisher was checked" in capsys.readouterr().err
    assert asked == []


def test_check_contracts_hosting_choices_are_the_catalog_values() -> None:
    # argparse needs plain values; if `Hosting` stopped being a bare Literal, `--hosting public` would be refused.
    from typing import get_args

    from health_data_registry.registry import CatalogEntry, Hosting

    assert get_args(Hosting) == ("public", "private")
    assert CatalogEntry.model_fields["hosting"].annotation is Hosting


def test_eval_without_and_with_broken_seals(env: Path, tmp_path: Path, capsys: Any) -> None:
    empty = tmp_path / "sealed"
    empty.mkdir()
    assert cli.main(["eval", "--sealed", str(empty)]) == 0
    assert "no sealed sets" in capsys.readouterr().out
    (empty / "set.yaml").write_text("questions: []\n")
    assert cli.main(["eval", "--sealed", str(empty)]) == 1
    assert capsys.readouterr().err.startswith("seal check failed: ")


def test_serve_starts_the_server(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from health_data_registry import server

    called: list[bool] = []
    monkeypatch.setattr(server, "main", lambda: called.append(True))
    assert cli.main(["serve"]) == 0
    assert called == [True]


@dataclasses.dataclass
class Named:
    """A registry that only names what `main` passes on."""

    datasets: dict[str, str | None] = dataclasses.field(default_factory=lambda: {"b": None, "a": None})
    root: Path = Path("/registry")

    def served(self) -> str:
        return "what is served"

    def get(self, source_id: str) -> Any:
        return self.datasets[source_id]


@pytest.fixture
def named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Named, Path]:
    registry = Named()
    monkeypatch.setenv("HDR_LAKE", str(tmp_path))
    monkeypatch.setattr(cli, "load_registry", lambda: registry)
    return registry, tmp_path.resolve()


def stub(monkeypatch: pytest.MonkeyPatch, target: str, code: int = 7) -> list[tuple[Any, ...]]:
    """Replace `target` (module.function) with one that notes its arguments and answers `code`."""
    calls: list[tuple[Any, ...]] = []

    def note(*args: Any, **kwargs: Any) -> int:
        calls.append((args, kwargs))
        return code

    module, _, name = target.rpartition(".")
    monkeypatch.setattr(importlib.import_module(f"health_data_registry.{module}"), name, note)
    return calls


# The command typed, the function it runs, and what that function is given. REGISTRY and LAKE stand for the run's.
REGISTRY, LAKE = "<registry>", "<lake>"
DISPATCH: list[tuple[str, str, tuple[Any, ...], dict[str, Any]]] = [
    ("validate", "cli.validate", (REGISTRY, LAKE), {}),
    ("eval", "cli.run_eval", (Path("eval/sealed"), None), {}),
    ("eval --sealed s --run r", "cli.run_eval", (Path("s"), Path("r")), {}),
    ("check-contracts", "cli.check_contracts", (REGISTRY, None, None), {}),
    ("check-contracts --hosting public --source s", "cli.check_contracts", (REGISTRY, "public", "s"), {}),
    (
        "harvest-doi c",
        "cli.harvest_doi",
        (REGISTRY, "c"),
        {"year": None, "max_records": None, "enrich": True, "lake": LAKE},
    ),
    (
        "harvest-doi c --year 2024 --max-records 3 --no-enrich",
        "cli.harvest_doi",
        (REGISTRY, "c"),
        {"year": 2024, "max_records": 3, "enrich": False, "lake": LAKE},
    ),
    (
        "crawl-listing s --years 2019 --max-requests 2",
        "cli.crawl_listing",
        (REGISTRY, "s", "2019"),
        {"max_requests": 2, "lake": LAKE},
    ),
    (
        "export-public --to d",
        "cli.export_public",
        (REGISTRY, "d"),
        {"lake": LAKE, "run_date": None, "tag_file": None, "build": None, "left_out": []},
    ),
    (
        'export-public --to d --run-date r --tag-file t --build b --left-out ["s"]',
        "cli.export_public",
        (REGISTRY, "d"),
        {"lake": LAKE, "run_date": "r", "tag_file": Path("t"), "build": "b", "left_out": ["s"]},
    ),
    ("discover --out o", "cli.discover", (REGISTRY, Path("o"), None, None), {}),
    ("discover --out o --previous p --settings s", "cli.discover", (REGISTRY, Path("o"), Path("p"), Path("s")), {}),
    ("parse s", "cli.parse", (REGISTRY, "s"), {"lake": LAKE}),
    ("fill-private d", "cli.fill_private", (REGISTRY, "d"), {"only": None, "lake": LAKE, "if_due": False}),
    (
        "fill-private d --only p q --if-due",
        "cli.fill_private",
        (REGISTRY, "d"),
        {"only": ["p", "q"], "lake": LAKE, "if_due": True},
    ),
    ("build-private-marts d", "cli.build_private_marts", (REGISTRY, "d"), {"lake": LAKE}),
    (
        "ingest d",
        "ingest.command",
        (REGISTRY, LAKE, "d"),
        {"years": None, "scheduled": False, "store": True, "max_requests": None, "unread": False},
    ),
    (
        "ingest d --years 2019 --scheduled --no-store --max-requests 3",
        "ingest.command",
        (REGISTRY, LAKE, "d"),
        {"years": "2019", "scheduled": True, "store": False, "max_requests": 3, "unread": False},
    ),
    ("refresh x y", "cli.refresh", (REGISTRY, ["x", "y"]), {"max_rows": None, "lake": LAKE}),
    ("refresh --all --max-rows 2", "cli.refresh", (REGISTRY, ["a", "b"]), {"max_rows": 2, "lake": LAKE}),
]  # fmt: skip


@pytest.mark.parametrize(("typed", "target", "args", "kwargs"), DISPATCH, ids=[d[0] for d in DISPATCH])
def test_each_command_runs_its_own_job_with_what_was_typed_and_gives_its_exit_code(
    named: tuple[Named, Path],
    monkeypatch: pytest.MonkeyPatch,
    typed: str,
    target: str,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> None:
    registry, lake = named
    calls = stub(monkeypatch, target)
    stands_for = {REGISTRY: registry, LAKE: lake}

    def real(value: Any) -> Any:
        return stands_for.get(value, value) if isinstance(value, str) else value

    assert cli.main(typed.split()) == 7
    assert calls == [(tuple(real(a) for a in args), {k: real(v) for k, v in kwargs.items()})]


def test_fetch_reads_one_source_with_its_retry_waits(
    named: tuple[Named, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    registry, lake = named
    calls = stub(monkeypatch, "cli.refresh")
    monkeypatch.setattr(cli, "_retry_waits", lambda root, source: [root, source])
    assert cli.main(["fetch", "s", "--max-rows", "5"]) == 7
    assert calls == [((registry, ["s"]), {"max_rows": 5, "lake": lake, "waits": [registry.root, "s"]})]


@pytest.mark.parametrize(
    ("typed", "target", "expected"),
    [
        ("caps-report", "cli.caps_report", {"log": None}),
        ("caps-report l", "cli.caps_report", {"log": Path("l")}),
        (
            "publication-outlook --conference c --design d --data-source a --data-source b --json",
            "cli.publication_outlook",
            {"conference": "c", "design": "d", "data_sources": ["a", "b"], "json": True},
        ),
        (
            "choose-output-format --contribution c --data-maturity m --worked-examples 2 "
            "--needs-methods-section no --weeks-to-deadline 3 --priority p --priority q",
            "cli.choose_output_format",
            {"worked_examples": 2, "weeks_to_deadline": 3, "priorities": ["p", "q"], "json": False},
        ),
        ("gate", "cli.gate", {"target": Path("transform/target"), "confirm": None, "pin": None}),
        (
            "gate --target t --ops o --confirm v --run-date r --commit c --pin p --outputs u",
            "cli.gate",
            {"target": Path("t"), "ops": Path("o"), "confirm": "v", "run_date": "r", "commit": "c",
             "pin": Path("p"), "outputs": Path("u")},
        ),
        (
            "digest-build",
            "cli.digest_build",
            {"db": None, "target": Path("transform/target"),
             "out": Path("transform/target/build-outputs.json")},
        ),
        (
            "pin-build",
            "cli.pin_build",
            {"out": Path("transform/target/build-pin.json"), "commit": None, "id_only": False,
             "live_only_fixtures": False, "private_tier": False},
        ),
        (
            "digest-build --db d --target t --out o",
            "cli.digest_build",
            {"db": Path("d"), "target": Path("t"), "out": Path("o")},
        ),
        ("pin-build --out o --commit c", "cli.pin_build", {"out": Path("o"), "commit": "c"}),
        (
            "pin-build --id-only --live-only-fixtures --private-tier",
            "cli.pin_build",
            {"id_only": True, "live_only_fixtures": True, "private_tier": True},
        ),
    ],
)  # fmt: skip
def test_the_commands_with_their_own_inputs_never_load_the_registry(
    monkeypatch: pytest.MonkeyPatch, typed: str, target: str, expected: dict[str, Any]
) -> None:
    monkeypatch.setattr(cli, "load_registry", lambda: pytest.fail("loaded the registry"))
    calls = stub(monkeypatch, target)
    assert cli.main(typed.split()) == 7
    (((given,), _),) = calls
    assert {name: getattr(given, name) for name in expected} == expected


@pytest.mark.parametrize(
    ("typed", "target", "expected"),
    [
        (
            "decide review c --by me --reason why --state draft --version 1 --sha256 h --ops o --export e",
            "cli.decide",
            {"contract": "c", "by": "me", "reason": "why", "state": "draft", "version": "1", "sha256": "h",
             "ops": Path("o"), "export": Path("e")},
        ),
        (
            "decide compatibility c --by me --reason why --from 1 --from-sha256 f --to 2 --to-sha256 t "
            "--class k --withdraw",
            "cli.decide",
            {"from": "1", "from_sha256": "f", "to": "2", "to_sha256": "t", "change_class": "k",
             "withdraw": True},
        ),
        ("decide review c --by me --reason why --state reviewed", "cli.decide", {"state": "reviewed"}),
        ("readiness status --json", "cli.readiness", {"readiness_cmd": "status", "json": True}),
        ("readiness record r --ops o", "cli.readiness", {"record": "r", "ops": Path("o")}),
        (
            "readiness export --ops o --export e --check",
            "cli.readiness",
            {"ops": Path("o"), "export": Path("e"), "check": True},
        ),
    ],
)  # fmt: skip
def test_control_plane_commands_are_given_what_was_typed(
    named: tuple[Named, Path],
    monkeypatch: pytest.MonkeyPatch,
    typed: str,
    target: str,
    expected: dict[str, Any],
) -> None:
    registry, lake = named
    calls = stub(monkeypatch, target)
    assert cli.main(typed.split()) == 7
    (((held, given), kwargs),) = calls
    assert held == (registry.root if target == "cli.decide" else registry) and kwargs == {"lake": lake}
    assert {name: getattr(given, name) for name in expected} == expected


def test_a_damaged_decision_export_is_rewritten_without_loading_it(
    named: tuple[Named, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from health_data_registry.registry import default_root

    monkeypatch.setattr(cli, "load_registry", lambda: pytest.fail("loaded the registry"))
    calls = stub(monkeypatch, "cli.decide")
    assert cli.main(["decide", "export", "--check"]) == 7
    (((root, given), kwargs),) = calls
    assert (root, given.check, kwargs) == (default_root().resolve(), True, {"lake": named[1]})


def test_the_offline_commands_are_given_what_was_typed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "load_registry", lambda: pytest.fail("loaded the registry"))
    audit = stub(monkeypatch, "access_audit.run")
    assert cli.main(["access-audit", "f", "--lake", "l", "--as-of", "2026-03-01"]) == 7
    ((folder, lake, as_of), _) = audit[0]
    assert (folder, lake, as_of.date().isoformat()) == (Path("f"), Path("l"), "2026-03-01")
    scan = stub(monkeypatch, "dashboard_scan.command", code=3)
    assert (
        cli.main(["dashboard-scan", "--settings", "s", "--sitemaps", "m", "--out", "o", "--previous", "p"])
        == 3
    )
    assert scan[0][0][1:] == (Path("s"), Path("m"), Path("o"), Path("p"), False)


@pytest.mark.parametrize(("typed", "bound"), [("", ("127.0.0.1", 7860)), ("--host h --port 9", ("h", 9))])
def test_serve_http_listens_where_it_is_told(
    named: tuple[Named, Path], monkeypatch: pytest.MonkeyPatch, typed: str, bound: tuple[str, int]
) -> None:
    from health_data_registry import hosted

    calls = stub(monkeypatch, "hosted.main")
    assert cli.main(["serve", "--http", *typed.split()]) == 0
    assert calls == [((), {"host": bound[0], "port": bound[1]})]

    def refuses(**_: Any) -> None:
        raise hosted.StartRefused("set it up first")

    monkeypatch.setattr(hosted, "main", refuses)
    assert cli.main(["serve", "--http"]) == 2


def test_the_job_list_is_printed_for_the_workflow_to_read(
    named: tuple[Named, Path], monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    from health_data_registry import ingest

    asked: list[tuple[Any, ...]] = []

    def jobs(registry: Any, kind: str, *, scheduled: bool) -> list[str]:
        asked.append((registry, kind, scheduled))
        return ["one", "two"]

    monkeypatch.setattr(ingest, "jobs", jobs)
    for typed, scheduled in (("fill", False), ("listing --scheduled", True)):
        assert cli.main(["ingest-jobs", *typed.split()]) == 0
        name, _, value = capsys.readouterr().out.strip().partition("=")
        assert (name, json.loads(value)) == ("sources", ["one", "two"])
        assert asked[-1] == (named[0], typed.split()[0], scheduled)


def test_refresh_that_names_nothing_is_a_usage_error(
    named: tuple[Named, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "refresh", lambda *_a, **_k: pytest.fail("refreshed"))
    with pytest.raises(SystemExit) as stopped:
        cli.main(["refresh"])
    assert stopped.value.code == 2


@pytest.mark.parametrize(("failure", "code"), [(None, 0), (ValueError("no saved responses"), 1)])
def test_parse_reads_the_saved_responses_of_one_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception | None, code: int
) -> None:
    from health_data_registry import crawl

    read: list[tuple[Any, Path]] = []

    def parse_landed(ds: Any, lake: Path) -> Any:
        read.append((ds, lake))
        if failure:
            raise failure
        return SimpleNamespace(row_count=1, snapshot_id="s")

    monkeypatch.setattr(crawl, "parse_landed", parse_landed)
    registry: Any = SimpleNamespace(get={"toy": "the toy source"}.__getitem__)
    assert cli.parse(registry, "toy", lake=tmp_path) == code
    assert read == [("the toy source", tmp_path)]


def test_a_row_command_runs_over_what_is_served(
    named: tuple[Named, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = stub(monkeypatch, "cli.run_analysis")
    assert cli.main(["query-sql", "select 1"]) == 7
    (((served, given), _),) = calls
    assert (served, given.cmd, given.sql) == ("what is served", "query-sql", "select 1")


def test_a_context_pack_is_built_for_the_dataset_named_and_written_where_asked(
    named: tuple[Named, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    from health_data_registry import context_pack

    registry, lake = named
    registry.datasets = {"a": "dataset a"}
    built: list[tuple[Any, ...]] = []
    monkeypatch.setattr(context_pack, "build", lambda *args: built.append(args) or "pack")
    monkeypatch.setattr(context_pack, "render", lambda pack: f"the {pack}, rendered")
    out = tmp_path / "pack.md"
    assert cli.main(["context-pack", "a", "--out", str(out)]) == 0
    assert (out.read_text(encoding="utf-8"), built) == ("the pack, rendered", [(registry, "dataset a", lake)])
    assert cli.main(["context-pack", "a"]) == 0
    assert "the pack, rendered" in capsys.readouterr().out
    assert cli.main(["context-pack", "no_such"]) == 1 and len(built) == 2


@pytest.mark.parametrize(
    "typed",
    [
        "",
        "ingest-jobs other",
        "choose-output-format --contribution c --data-maturity m --worked-examples 1",
        "choose-output-format --contribution c --data-maturity m --worked-examples 1 --needs-methods-section ok",
        "decide",
        "decide review c --by me --reason why",
        "decide review c --by me --reason why --state maybe",
        "decide compatibility c --by me --reason why --from 1",
        "readiness",
        "sitemaps",
    ],
)
def test_a_command_missing_what_it_needs_runs_nothing(
    named: tuple[Named, Path], monkeypatch: pytest.MonkeyPatch, typed: str
) -> None:
    for target in ("decide", "readiness", "choose_output_format", "private_command", "refresh"):
        monkeypatch.setattr(cli, target, lambda *_a, **_k: pytest.fail("ran"))
    with pytest.raises(SystemExit) as stopped:
        cli.main(typed.split())
    assert stopped.value.code == 2


@pytest.mark.parametrize("kind", ["harvest", "listing", "fill", "dashboard"])
def test_every_kind_of_ingest_can_be_listed(
    named: tuple[Named, Path], monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    calls = stub(monkeypatch, "cli.private_command")
    assert cli.main(["ingest-jobs", kind]) == 7 and calls[0][0][1].kind == kind
