"""Links off a page, and their scores (link_finder.py). Synthetic pages only."""

from __future__ import annotations

import json
import shlex
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from health_data_registry import cli, crawl_jobs, discovery, fetch, link_trial
from health_data_registry import dashboard_scan as ds
from health_data_registry import link_finder as lf
from health_data_registry.site_crawl import Inventory
from tests.scan_settings_helpers import write_settings

ROOT = Path(__file__).resolve().parents[1]
HOST = "https://www.example.gov"
FIXTURES = ROOT / "tests" / "fixtures" / "settings"

PAGE = b"""<html><head><title>Toy diseases</title></head><body>
<h2>Weekly data</h2>
<a href="/health/files/toy.csv?utm_source=x&amp;rev=abc&amp;sid=9;">Toy fever counts</a>
<a href="/health/linked?utm_medium=y">More about toy fever</a>
<a href="/health/linked">Again</a>
<a href="/budget/plan">Budget</a>
<a href="/health/calendar?month=2">Calendar</a>
<a href="mailto:someone@example.gov">Mail</a>
<a href="#top">Top</a>
<h3>Maps</h3>
<a href="https://maps.example.gov/apps/dashboards/toy#/abc">Map</a>
<iframe src="https://tableau.example.gov/views/Toy/Main" title="Toy dashboard"></iframe>
<div data-url="/health/more"></div><a href="tel:5551234">Call</a><a href="http://www.example.gov/old.pdf">Old</a>
<script>window.page = {"file": "https:\\/\\/www.example.gov\\/health\\/hidden.xlsx"};</script>
</body></html>"""


@pytest.fixture
def scan_config(tmp_path: Path) -> ds.Config:
    return ds.load_config(write_settings(tmp_path))


def test_addresses_lose_session_and_tracking_parameters_and_keep_the_rest() -> None:
    got = lf.clean_address("/a/f.pdf;jsessionid=12?rev=3&utm_source=n&fbclid=z&apikey=k&hash=4#p", HOST)
    assert got == f"{HOST}/a/f.pdf?rev=3&hash=4"
    assert lf.clean_address("mailto:a@example.gov", HOST) is None
    assert lf.clean_address("http://www.example.gov/x") is None


def test_every_link_is_kept_from_attributes_and_scripts_too(scan_config: ds.Config) -> None:
    got = {x.url: x for x in lf.links_on(PAGE, f"{HOST}/health/one", scan_config, "2026-12-26")}
    csv_link = got[f"{HOST}/health/files/toy.csv?rev=abc&sid=9%3B"]
    assert (csv_link.text, csv_link.heading, csv_link.kind, csv_link.page_title) == (
        "Toy fever counts",
        "Weekly data",
        "csv",
        "Toy diseases",
    )
    assert got[f"{HOST}/health/linked"].text == "More about toy fever"
    assert got["https://tableau.example.gov/views/Toy/Main"].text == "Toy dashboard"
    assert got["https://tableau.example.gov/views/Toy/Main"].kind == "dashboard"
    assert got["https://maps.example.gov/apps/dashboards/toy"].heading == "Maps"
    mail = [x for x in got.values() if x.kind in ("mail", "phone")]
    assert sorted(x.kind for x in mail) == ["mail", "phone"]  # counted
    assert not any("someone" in x.url or "5551234" in x.url or x.text for x in mail)  # never kept
    assert got["http://www.example.gov/old.pdf"].kind == "pdf"
    assert {f"{HOST}/health/more", f"{HOST}/health/hidden.xlsx"} <= set(got)
    assert len(got) == 11


# ---------------------------------------------------------------------------------------------------- the score


def _settings() -> lf.Settings:
    got = lf.load_settings(FIXTURES)
    assert got is not None
    return got


def _link(url: str, text: str = "Toy fever counts", page: str = f"{HOST}/health/one") -> lf.Link:
    return lf.Link(page, "Toy", "Data", text, url, "page")


def _screen(asked: list[dict[str, Any]], **over: Any) -> discovery.Poster:
    """A fake screen: a link whose text says "counts" scores high."""

    def post(url: str, body: bytes, headers: Mapping[str, str]) -> bytes:
        doc = json.loads(body)
        asked.append(doc)
        blocks = doc["input"].split("\n\n")
        answers: dict[str, Any] = {}
        for n, block in enumerate(blocks, 1):
            answers[f"link{n}_holds_data"] = {"noul": 0.9 if "counts" in block else 0.1}
            answers[f"link{n}_places"] = {"choice": "state", "confidence": 0.8}
            answers[f"link{n}_michigan_health"] = {"noul": 0.2}
        answers |= over
        return json.dumps({"answers": answers, "usage": {"total_tokens": 7}}).encode()

    return post


def _index(folder: Path, links: list[lf.Link]) -> None:
    (folder / lf.INVENTORY).unlink(missing_ok=True)
    config = ds.load_config(write_settings(folder))
    inventory = Inventory(_settings(), config, out=folder, previous=None, sitemaps=None, today="2026-12-26")
    for link in links:
        inventory.add(link)
    inventory.close()


def test_rules_decide_before_the_screen_and_answers_are_kept(tmp_path: Path) -> None:
    pages = [f"{HOST}/health/{n}" for n in range(4)]
    links = [_link(f"{HOST}/nav", "Home", page) for page in pages]
    links += [
        _link(f"{HOST}/a.csv"),
        _link(f"{HOST}/b", "Meetings"),
        _link("https://social.example.com/x", "Follow us"),
        _link(f"{HOST}/held", "Held"),
        _link(f"{HOST}/c", "More counts"),
        _link(f"{HOST}/d", "Forms"),
    ]
    _index(tmp_path, links)
    registry = [
        SimpleNamespace(
            entry=SimpleNamespace(
                title="Held source",
                codebook_url=f"{HOST}/held",
                source=SimpleNamespace(api_url=f"{HOST}/held/api", landing_url=f"{HOST}/held/page"),
            )
        )
    ]
    asked: list[dict[str, Any]] = []
    counts = lf.score(tmp_path, tmp_path, _settings(), "k", registry, post=_screen(asked), today="2026-12-26")
    rows = {r["url"]: r for r in discovery.read_csv(tmp_path / lf.SCORED_CSV)}
    assert rows[f"{HOST}/nav"]["rule"] == "site navigation"
    assert rows[f"{HOST}/held"]["rule"] == "already in the catalog"
    assert rows["https://social.example.com/x"]["rule"] == "mail or social link"
    assert rows[f"{HOST}/a.csv"]["holds_data"] == "0.9"
    assert rows[f"{HOST}/b"]["holds_data"] == "0.1"
    assert (counts["screened"], counts["by rule"], counts["tokens"]) == (4, 3, 14)
    assert rows[f"{HOST}/nav"]["pages"] == "4"
    assert len(asked) == 2  # three links a request
    assert "Toy fever counts" in asked[0]["input"] and "link1_holds_data" in asked[0]["questions"]

    again: list[dict[str, Any]] = []
    counts = lf.score(tmp_path, tmp_path, _settings(), "k", registry, post=_screen(again))
    assert not again and counts["kept"] == 4


def test_one_bad_answer_costs_only_its_link_and_a_refused_key_stops(tmp_path: Path) -> None:
    links = [_link(f"{HOST}/a"), _link(f"{HOST}/b")]
    got = lf.ask(links, _settings().screen, "k", post=_screen([], link1_holds_data={"noul": 7}))
    assert list(got.answers) == [f"{HOST}/b"]
    assert "no usable answer" in got.notes[f"{HOST}/a"]

    def refused(url: str, body: bytes, headers: Mapping[str, str]) -> bytes:
        raise fetch.FetchRefused("http_error", "no", status=403)

    _index(tmp_path, links)
    counts = lf.score(tmp_path, tmp_path, _settings(), "k", [], post=refused)
    assert counts["key refused"] == 1 and counts["waiting"] == 2


def test_requests_fit_one_post() -> None:
    long = [_link(f"{HOST}/{n}", "x" * 300) for n in range(60)]
    screen = _settings().screen.model_copy(update={"links_per_request": 50})
    got = list(lf.batches(long, screen))
    assert sum(len(batch) for batch, _ in got) == 60
    assert all(0 < len(body) <= fetch.MAX_POST_BODY for _, body in got)


def test_how_often_each_band_is_right() -> None:
    known = lf.known_links([], ROOT / "eval" / "plain_links.yaml", None)
    assert known and not any(truth for _, truth in known)
    pairs = [(_link(f"{HOST}/{n}"), truth) for n, truth in enumerate([True, False, True])]
    asked = lf.Asked(
        answers={x.url: {"holds_data": v} for (x, _), v in zip(pairs, [1.0, 0.05, 0.85], strict=True)}
    )
    assert lf.bands(pairs, asked)[-1][1:] == (2, 2)
    assert lf.bands(pairs, asked)[0][1:] == (1, 0)


def test_the_workflows_commands_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    jobs = yaml.safe_load((ROOT / ".github" / "workflows" / "dashboard-scan.yml").read_text("utf-8"))["jobs"]
    seen: list[str] = []
    monkeypatch.setattr(lf, "score_command", lambda *a: seen.append("score") or 0)
    monkeypatch.setattr(link_trial, "command", lambda *a: seen.append("trial") or 0)
    monkeypatch.setattr(crawl_jobs, "command", lambda root, a: seen.append(a.cmd) or 0)
    for job, command in (
        ("scan", "link-groups"),
        ("crawl-shared", "link-crawl"),
        ("crawl", "link-crawl"),
        ("merge", "link-merge"),
        ("score", "link-score"),
        ("trial", "link-trial"),
    ):
        text = "\n".join(s.get("run", "") for s in jobs[job]["steps"])
        lines = [x for x in text.splitlines() if f"health-data-registry {command}" in x]
        for line in lines[-1:]:
            argv = line.split("health-data-registry ", 1)[1].split(" >> ")[0].split(" ${{ needs")[0]
            assert cli.main(shlex.split(argv.replace("${{ matrix.group }}", "1"))) == 0
    assert seen == ["link-groups", "link-crawl", "link-crawl", "link-merge", "score", "trial"]
    # Only the step that asks the screen holds its key, and the steps that read publishers hold no token.
    keyed = [s["name"] for s in jobs["score"]["steps"] if "DISCOVERY_SCREEN_KEY" in str(s.get("env"))]
    assert keyed == ["Score"]
    # A day with nothing due never takes the shared queue, and every job that reads a publisher keeps its refusals.
    assert "concurrency" not in jobs["due"] and jobs["scan"]["needs"] == "due"
    for job in ("scan", "crawl", "crawl-shared", "trial"):
        saves = ("naming ops host-state", "scripts/save_crawl_part.sh")
        kept = [s for s in jobs[job]["steps"] if any(mark in s.get("run", "") for mark in saves)]
        assert kept and {s["if"] for s in kept} == {"always()"}, job
    for job in ("trial", "crawl", "crawl-shared"):
        reading = [
            s for s in jobs[job]["steps"] if s.get("name", "").startswith(("Trial pull", "Crawl (", "Choose"))
        ]
        assert reading and not any("env" in s for s in reading), job
    # A job that dies loses at most a third of its turn, and the trial saves its choice before it fetches.
    assert sum(s.get("name", "").startswith("Save (") for s in jobs["crawl"]["steps"]) == 3
    names = [s.get("name") for s in jobs["trial"]["steps"]]
    assert names.index("Choose the links") < names.index("Save the choice") < names.index("Trial pull")
    # The shared group takes turns with the other publisher reads, never two at once; each other group alone.
    assert jobs["crawl-shared"]["strategy"]["max-parallel"] == 1
    assert jobs["crawl"]["concurrency"]["group"] == "link-crawl-${{ matrix.group }}"


def test_a_data_file_on_another_host_is_marked_for_a_person(tmp_path: Path) -> None:
    link = lf.Link(
        f"{HOST}/health/one", "Toy", "Data", "Toy report", "https://files.example.com/a.pdf", "pdf"
    )
    _index(tmp_path, [link, _link(f"{HOST}/b")])
    lf.score(tmp_path, tmp_path, _settings(), None, [])
    rows = {r["url"]: r["for_a_person"] for r in discovery.read_csv(tmp_path / lf.SCORED_CSV)}
    assert rows == {"https://files.example.com/a.pdf": "a file on another host", f"{HOST}/b": ""}


def test_the_run_says_how_the_reports_found_by_hand_fare(tmp_path: Path) -> None:
    there, missed = f"{HOST}/files/toy-2026.pdf", f"{HOST}/files/never-linked.pdf"
    _index(tmp_path, [_link(there)])
    settings = _settings().model_copy(update={"known_links": [there, missed]})
    counts = lf.score(tmp_path, tmp_path, settings, "key", [], post=_screen([]), today="2026-12-26")
    said = (counts["known reports"], counts["known found"], counts["known at or above the cutoff"])
    assert said == (2, 1, 1)
    rows = {r["url"]: r["found"] for r in discovery.read_csv(tmp_path / lf.KNOWN_CSV)}
    assert rows == {there: "yes", missed: "no"}
    other = settings.model_copy(update={"known_links": [there.replace("://www.", "://")]})
    assert lf.score(tmp_path, tmp_path, other, "key", [], post=_screen([]))["known found"] == 1


def test_addresses_are_read_against_the_pages_base_and_picture_lists_are_split(
    scan_config: ds.Config,
) -> None:
    page = (
        b'<html><head><base href="/health/"></head><body><a href="report">Report</a>'
        b'<img data-srcset="a.png 1x, b.png 2x"><script>"https://www.example.gov/_api/v1/access-tokens"</script>'
    )
    urls = {x.url for x in lf.links_on(page, f"{HOST}/health/one/two", scan_config, "2026-12-26")}
    assert {f"{HOST}/health/report", f"{HOST}/health/a.png", f"{HOST}/health/b.png"} <= urls
    assert not any("_api" in u for u in urls)
    assert lf.clicked(page, f"{HOST}/health/one/two") == {f"{HOST}/health/report"}


@pytest.mark.parametrize(
    "path",
    ["/wp-content/plugins/x/", "/xmlrpc.php", "/wp-json/wp/v2", "/news/feed/", "/?feed=rss2", "/a.rss",
     "/LinkImages/logo", "/PdfImages/1", "/ImageRepository/Document?documentID=1", "/_api/v1/access-tokens"],
)  # fmt: skip
def test_a_machine_or_picture_address_is_never_opened(path: str) -> None:
    assert not lf.openable(HOST + path)
    assert lf.openable(f"{HOST}/health/feeding-and-disease")


@pytest.mark.parametrize("path", ["/%5Fapi/t", "/%5fapi/t", "/%5F%61pi/t"])
def test_an_escaped_interface_address_is_read_as_its_server_reads_it(
    path: str, scan_config: ds.Config
) -> None:
    assert not lf.openable(HOST + path)
    page = f'<html><a href="{path}">x</a>'.encode()
    assert not lf.links_on(page, f"{HOST}/health/one", scan_config)
    assert lf.openable(
        f"{HOST}/%255Fapi/t"
    )  # escaped twice: its server reads "%5Fapi", which isn't the interface


def test_a_known_file_is_found_under_a_cache_stamp_or_an_alias(tmp_path: Path) -> None:
    there = f"{HOST}/files/toy.pdf?t=1700000000"
    other = f"{HOST}/files/toy.pdf?documentID=2"
    _index(tmp_path, [_link(there), _link(other)])
    settings = _settings()
    site = settings.sites[0].model_copy(update={"aliases": ["old.example.gov"]})
    known = ["https://old.example.gov/files/toy.pdf", f"{HOST}/files/toy.pdf?documentID=3"]
    changed = settings.model_copy(update={"sites": [site], "known_links": known})
    assert lf.score(tmp_path, tmp_path, changed, "key", [], post=_screen([]))["known found"] == 1


# ------------------------------------------------------------------------------------------------ vendor folders


def _with_folder(folder: str | None, **over: Any) -> dict[str, Any]:
    doc: dict[str, Any] = yaml.safe_load((FIXTURES / "link_finder.yaml").read_text(encoding="utf-8"))
    doc["sites"][0]["vendor_folder"] = folder
    return doc | {"vendor_domains": ["example.com", "example.gov"]} | over


@pytest.mark.parametrize(
    "folder",
    [
        "cms.example.com/",  # the whole host
        "cms.example.com/county",  # no closing slash
        "https://cms.example.com/county/",
        "cms.example.com:8443/county/",
        "cms.example.com/a/../county/",
        "cms.example.com/a%2fb/",
        "user@cms.example.com/county/",
        "8.8.8.8/county/",
        "0x7f.0x1/county/",
        "localhost/county/",
        "files.example.gov/county/",  # a government host is named in aliases
    ],
)
def test_a_vendor_folder_is_a_host_and_a_folder_on_it(folder: str) -> None:
    with pytest.raises(ValueError, match="vendor folder"):
        lf.Settings.model_validate(_with_folder(folder))


@pytest.mark.parametrize("domains", [[], ["vendor.example.org"], ["com"], ["8.8.8.8"]])
def test_a_folder_must_be_on_one_of_the_settings_vendor_domains(domains: list[str]) -> None:
    with pytest.raises(ValueError, match="vendor_domains"):
        lf.Settings.model_validate(_with_folder("cms.example.com/county/", vendor_domains=domains))
    with pytest.raises(ValueError, match="vendor_domains"):  # a look-alike is not under the domain
        lf.Settings.model_validate(_with_folder("badexample.com/county/", vendor_domains=["example.com"]))


def test_one_vendor_host_has_one_reader() -> None:
    doc = _with_folder("cms.example.com/county/")
    doc["sites"].append(
        {"host": "town.example.gov", "start": ["https://town.example.gov/"], "cap": 1, "group": "other",
         "vendor_folder": "cms.example.com/town/"}
    )  # fmt: skip
    with pytest.raises(ValueError, match="one reader per host"):
        lf.Settings.model_validate(doc)


def test_a_vendor_folder_holds_only_what_is_under_it_and_shares_its_hosts_pace() -> None:
    folder = lf.Folder.parse("cms.example.com/sites/county/")
    assert folder.holds("https://cms.example.com/sites/county/a%20b.pdf")
    for url in (
        "http://cms.example.com/sites/county/a.pdf",
        "https://cms.example.com/sites/countyother/a.pdf",
        "https://cms.example.com/sites/county/%2e%2e/other/a.pdf",
        "https://cms.example.com/sites/county/%252e%252e/other/a.pdf",
        "https://cms.example.com/sites/county/..;/other/a.pdf",
        "https://cms.example.com/sites/county/%2e%2e%3b/other/a.pdf",
        "https://cms.example.com/sites/county/a%2fb.pdf",
        "https://cms.example.com/sites/county/a%252Fb.pdf",
        "https://cms.example.com/sites/county/a%5cb.pdf",
        "https://cms.example.com.evil.example/sites/county/a.pdf",
        "https://other.example.com/sites/county/a.pdf",
    ):
        assert not folder.holds(url), url
    assert not ds.is_government_host("cms.example.com")
    waited: list[float] = []
    pace = crawl_jobs.SitePace(
        10,
        folders=lf.VendorFolders.of(
            lf.Settings.model_validate(_with_folder("cms.example.com/sites/county/"))
        ),
        sleep=waited.append,
        clock=lambda: 0.0,
    )
    pace.wait(f"{HOST}/a")
    pace.wait("https://cms.example.com/sites/county/a.pdf")
    pace.wait("https://example.gov/b")
    assert waited == [10, 10]


def test_a_file_in_a_sites_vendor_folder_is_not_left_for_a_person(tmp_path: Path) -> None:
    held = "https://cms.example.com/sites/county/a.pdf"
    other = "https://cms.example.com/sites/other/a.pdf"
    _index(
        tmp_path, [lf.Link(f"{HOST}/health/one", "Toy", "Data", "counts", u, "pdf") for u in (held, other)]
    )
    settings = lf.Settings.model_validate(_with_folder("cms.example.com/sites/county/"))
    lf.score(tmp_path, tmp_path, settings, None, [])
    rows = {r["url"]: r for r in discovery.read_csv(tmp_path / lf.SCORED_CSV)}
    assert (rows[held]["for_a_person"], rows[other]["for_a_person"]) == ("", "a file on another host")


def test_an_account_out_of_credit_stops_at_once_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    previous, out = tmp_path / "previous", tmp_path / "out"
    previous.mkdir()
    _index(previous, [_link(f"{HOST}/{n}") for n in range(12)])  # four requests' worth
    inventory = (previous / lf.INVENTORY).read_bytes()
    posts: list[str] = []

    def broke(url: str, **kw: Any) -> Any:
        posts.append(url)
        raise fetch.FetchRefused("http_error", "payment required", status=402)

    monkeypatch.setattr(fetch, "fetch", broke)
    monkeypatch.setattr(lf, "load_registry", lambda root: [])
    monkeypatch.setenv(discovery.KEY_ENV, "k")
    assert lf.score_command(ROOT, FIXTURES, previous, out) == 1
    said = capsys.readouterr()
    assert len(posts) == 1 and "waiting: 12" in said.out
    assert "out of credit" in said.err and "check the screen's key" not in said.err
    # Only the scores are written: the merged inventory stays as it was, for the next run to go on from.
    assert (previous / lf.INVENTORY).read_bytes() == inventory and not (out / lf.INVENTORY).exists()
    rows = discovery.read_csv(out / lf.SCORED_CSV)
    assert all("out of credit" in r["screen_note"] for r in rows) and len(rows) == 12


def test_a_www_vendor_host_and_its_bare_name_share_one_pace() -> None:
    settings = lf.Settings.model_validate(_with_folder("www.example.com/sites/county/"))
    waited: list[float] = []
    pace = crawl_jobs.SitePace(
        10, folders=lf.VendorFolders.of(settings), sleep=waited.append, clock=lambda: 0.0
    )
    for url in (f"{HOST}/a", "https://www.example.com/sites/county/a", "https://example.com/b"):
        pace.wait(url)
    assert waited == [10, 10]
