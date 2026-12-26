"""The OpenAlex lookups (ADR 0032): what is asked and stored, the daily limit, and where the key goes. Offline."""

from __future__ import annotations

import hashlib
import json
import shutil
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import crawl, fetch, private
from health_data_registry import openalex_harvest as harvest
from health_data_registry.adapters import openalex
from health_data_registry.registry import Registry, load_registry
from health_data_registry.source_config import OpenAlexConfig
from health_data_registry.store import RawFetch
from tests.openalex_helpers import answer, asked, rate_limit, work

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "tests" / "fixtures" / "transform" / "private"
REGISTRY = load_registry(REPO)
WORKS = REGISTRY.get("openalex_works")
LOOKUPS = REGISTRY.get("openalex_lookups")
NOW = datetime(2026, 12, 26, 12, tzinfo=UTC)


@pytest.fixture
def seed_lake(tmp_path: Path) -> Path:
    """A lake holding the made-up seed stores."""
    for seed in harvest.seed_stores(REGISTRY, WORKS):
        shutil.copytree(FIXTURES / seed, tmp_path / "private" / seed)
    return tmp_path


class Fake:
    """OpenAlex: every asked id has one work, unless ``works`` says what a request returns."""

    def __init__(
        self, works: Callable[[str, list[str]], bytes] | None = None, remaining: float = 1.0
    ) -> None:
        self.urls: list[str] = []
        self.remaining = remaining
        self.works = works or (
            lambda kind, values: answer([work(sum(map(ord, v)), **{kind: v}) for v in values])
        )

    def __call__(self, url: str) -> RawFetch:
        if url.endswith("/rate-limit"):
            content = rate_limit(self.remaining)
        else:
            self.urls.append(url)
            content = self.works(*asked(url))
        return RawFetch(url, content, hashlib.sha256(content).hexdigest(), NOW)


def _run(lake: Path, get: Fake, registry: Registry = REGISTRY, **kwargs: Any) -> harvest.Summary:
    return harvest.harvest(
        registry, lake, registry.get("openalex_works"), get=get, account=get, flush_every=2,
        now=kwargs.pop("now", NOW), **kwargs,
    )  # fmt: skip


def _rows(lake: Path, ds: Any) -> list[dict[str, Any]]:
    return [r for p in private.partitions(lake, ds) for r in private.stored_rows(lake, ds, p).values()]


def _spend(lake: Path, limit: float, at: datetime = NOW) -> harvest.Spend:
    return harvest.Spend(lake, limit, clock=lambda: at)


def test_every_seed_id_is_asked_once_and_its_answer_stored(seed_lake: Path) -> None:
    ids, _ = harvest.seeds(REGISTRY, seed_lake, WORKS)
    total = sum(map(len, ids.values()))
    assert ids["doi"] and ids["pmid"]
    got = _run(seed_lake, Fake(), spend=_spend(seed_lake, 0.5))
    assert got.due == got.asked == got.found == total and got.stopped is None
    looked = _rows(seed_lake, LOOKUPS)
    assert {r["asked_id"] for r in looked} == {f"{k}:{v}" for k, values in ids.items() for v in values}
    assert len(_rows(seed_lake, WORKS)) == total
    again = Fake()
    assert _run(seed_lake, again, spend=_spend(seed_lake, 0.5)).due == 0 and not again.urls


def test_an_id_with_no_work_is_recorded_as_looked_up(seed_lake: Path) -> None:
    _run(seed_lake, Fake(lambda _kind, _values: answer([])), spend=_spend(seed_lake, 0.5))
    looked = _rows(seed_lake, LOOKUPS)
    assert looked and {r["works_found"] for r in looked} == {"0"}
    assert not _rows(seed_lake, WORKS)


def test_an_answer_that_cannot_be_shared_out_is_asked_for_in_halves(seed_lake: Path) -> None:
    """A work found by another of its DOIs can't be told apart in a batch, so the batch is halved."""

    def works(kind: str, values: list[str]) -> bytes:
        return answer([work(sum(map(ord, v)), **{kind: f"10.9999/other.{v}" if kind == "doi" else v})
                       for v in values])  # fmt: skip

    got = _run(seed_lake, Fake(works), spend=_spend(seed_lake, 0.5))
    assert got.found == got.due
    assert all(r["works_found"] == "1" for r in _rows(seed_lake, LOOKUPS))


def test_the_daily_limit_stops_a_run_and_a_second_run_the_same_day(seed_lake: Path) -> None:
    first = Fake()
    got = _run(seed_lake, first, spend=_spend(seed_lake, 0.0001))
    assert len(first.urls) == 1 and got.stopped and "daily limit" in got.stopped
    assert got.asked < got.due and got.spent_usd == pytest.approx(0.0001)
    second = Fake()
    assert _run(seed_lake, second, spend=_spend(seed_lake, 0.0001, NOW + timedelta(hours=23))).stopped
    assert not second.urls
    third = Fake()
    assert _run(seed_lake, third, spend=_spend(seed_lake, 0.0001, NOW + timedelta(hours=25))).asked
    assert len(third.urls) == 1


def test_a_cost_the_answer_states_is_counted_when_it_is_more_than_expected(seed_lake: Path) -> None:
    dear = Fake(lambda _kind, _values: answer([], cost=0.6))
    got = _run(seed_lake, dear, spend=_spend(seed_lake, 0.5))
    assert len(dear.urls) == 1 and got.spent_usd == pytest.approx(0.6) and got.stopped


def test_nothing_is_asked_once_the_account_is_near_the_end_of_its_free_day(seed_lake: Path) -> None:
    low = Fake(remaining=0.25)
    got = _run(seed_lake, low, spend=_spend(seed_lake, 0.5))
    assert not low.urls and got.stopped and "free day" in got.stopped


def test_a_spend_record_that_cannot_be_read_stops_everything(seed_lake: Path) -> None:
    folder = seed_lake / "hosts" / openalex.HOST / "spent"
    folder.mkdir(parents=True)
    (folder / "other.json").write_text("not json")
    get = Fake()
    with pytest.raises(harvest.HarvestRefused):
        _run(seed_lake, get)
    assert not get.urls


def test_the_rate_limit_answer_is_never_saved(seed_lake: Path) -> None:
    _run(seed_lake, Fake(), spend=_spend(seed_lake, 0.5))
    assert not any(b"syn...key" in p.read_bytes() for p in seed_lake.rglob("*") if p.is_file())


def test_records_are_due_again_after_the_recheck_days_oldest_first() -> None:
    ids = {"pmid": ["1", "2", "3", "4"]}
    held = {
        ("pmid:1",): {"retrieved_at": "2026-12-25T00:00:00+00:00"},
        ("pmid:2",): {"retrieved_at": "2026-06-01T00:00:00+00:00"},
        ("pmid:3",): {"retrieved_at": "2026-01-01T00:00:00+00:00"},
    }
    got = harvest.pending(ids, held, recheck_days=90, now=NOW)
    assert got == [("pmid", "4"), ("pmid", "3"), ("pmid", "2")]


def test_ids_that_cannot_go_in_a_filter_are_left_out() -> None:
    assert openalex.askable("doi", "https://doi.org/10.9999/ABC") == "10.9999/abc"
    assert openalex.askable("doi", "10.9999/a|b") is None
    assert openalex.askable("doi", "10.9999/a,b") is None
    assert openalex.askable("doi", None) is None
    assert openalex.askable("pmid", "12345") == "12345"
    assert openalex.askable("pmid", "PMC1") is None


def test_batches_keep_to_the_count_and_to_the_longest_address() -> None:
    assert [len(b) for b in openalex.batches([str(i) for i in range(120)], 50)] == [50, 50, 20]
    long = [f"10.9999/{'x' * 200}.{i}" for i in range(40)]
    out = openalex.batches(long, 100)
    assert [v for b in out for v in b] == long
    for batch in out:
        url = openalex.works_url("https://api.openalex.org", "doi", batch, WORKS.entry.source.config().select)
        assert len(url) < fetch.MAX_URL_LENGTH


def test_a_stored_work_keeps_the_authors_names_and_no_affiliation_or_abstract() -> None:
    sent = {**work(1, doi="10.9999/a"), "abstract_inverted_index": {"word": [0]}}
    row = openalex.record(sent, WORKS.entry.source.config().select)
    assert "abstract_inverted_index" not in row
    assert "Nowhere Hospital" not in json.dumps(row)
    assert json.loads(str(row["authorships"]))[0]["author"]["display_name"] == "Sam Synthetic"
    assert row["is_retracted"] == "false" and row["cited_by_count"] == "0"


def test_no_catalog_entry_may_ask_for_the_abstract() -> None:
    with pytest.raises(ValueError, match="abstract"):
        OpenAlexConfig(seeds=[], lookups="x_y", select=["id", "abstract_inverted_index"])


@pytest.mark.parametrize("key", ["synthetic-key", ""])
def test_the_key_goes_in_the_authorization_header_to_openalex_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str
) -> None:
    sent: list[tuple[str, dict[str, str]]] = []

    def fake(url: str, **kwargs: Any) -> fetch.FetchResult:
        sent.append((url, dict(kwargs.get("headers") or {})))
        content = b"{}"
        return fetch.FetchResult(url, url, 200, content, None, hashlib.sha256(content).hexdigest(), NOW)

    monkeypatch.setattr(fetch, "fetch", fake)
    monkeypatch.setenv("OPENALEX_API_KEY", key)
    get = crawl.fetcher(REGISTRY, robots=False, hosts=WORKS.entry.source.hosts)
    got = get("https://api.openalex.org/works?filter=pmid:1")
    url, headers = sent[-1]
    assert headers.get("Authorization") == (f"Bearer {key}" if key else None)
    assert "synthetic-key" not in url + got.url
    # Another source's requests never carry it.
    crawl.fetcher(REGISTRY, robots=False)("https://api.census.gov/data.json")
    assert "Authorization" not in sent[-1][1]
