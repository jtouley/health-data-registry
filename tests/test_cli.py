"""The command line (outside review (g)): every subcommand's exit code and plain-words output."""

from __future__ import annotations

from pathlib import Path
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
    import dataclasses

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
    assert cli.main(["serve"]) == 0 and called == [True]
