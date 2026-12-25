"""Hugging Face repo names follow one convention, built in one place (docs/dev/naming.md)."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from health_data_registry import naming


def test_every_name_follows_the_convention() -> None:
    assert naming.public_dataset() == "jtouley/health-data-registry"
    assert naming.space() == "jtouley/health-data-registry-mcp"
    assert (
        naming.private_dataset("croi_abstracts_index")
        == "jtouley/health-data-registry-private-croi-abstracts-index"
    )
    assert (
        naming.private_dataset("croi_abstracts_text", "org")
        == "org/health-data-registry-private-croi-abstracts-text"
    )
    assert naming.ops_dataset("croi-crawl") == "jtouley/health-data-registry-ops-croi-crawl"
    assert naming.ops_dataset("raw-archive", "org") == "org/health-data-registry-ops-raw-archive"
    assert naming.source_slug("nndss_weekly") == "nndss-weekly"


@pytest.mark.parametrize(
    "bad", ["", "Croi", "croi-index", "_croi", "croi__index", "croi_", "c", "croi index", "x" * 64]
)
def test_bad_source_ids_are_refused(bad: str) -> None:
    with pytest.raises(naming.BadName):
        naming.private_dataset(bad)


@pytest.mark.parametrize("bad", ["", "Croi-crawl", "croi_crawl", "croi--crawl", "-croi", "croi-", "1croi"])
def test_bad_job_names_are_refused(bad: str) -> None:
    with pytest.raises(naming.BadName):
        naming.ops_dataset(bad)


def test_owner_comes_from_the_argument_then_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(naming.OWNER_ENV, raising=False)
    assert naming.owner() is None
    assert naming.owner("  ") is None
    monkeypatch.setenv(naming.OWNER_ENV, " org ")
    assert naming.owner() == "org"
    assert naming.owner("other") == "other"
    assert naming.owner("") is None
    for bad in ("a/b", "-x", "x y", "x" * 97):
        with pytest.raises(naming.BadName):
            naming.owner(bad)
    with pytest.raises(naming.BadName, match="no Hugging Face owner"):
        naming.public_dataset("")


@pytest.mark.parametrize(
    ("argv", "out"),
    [
        (["public"], "jtouley/health-data-registry\n"),
        (["space"], "jtouley/health-data-registry-mcp\n"),
        (["private", "croi_abstracts_index"], "jtouley/health-data-registry-private-croi-abstracts-index\n"),
        (["--owner", "org", "ops", "croi-crawl"], "org/health-data-registry-ops-croi-crawl\n"),
    ],
)
def test_cli_prints_one_name(
    argv: list[str], out: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(naming.OWNER_ENV, raising=False)
    monkeypatch.delenv(naming.PUBLIC_OWNER_ENV, raising=False)
    assert naming.main(argv) == 0
    assert capsys.readouterr().out == out


def test_cli_reads_the_owner_variable_and_refuses_bad_names(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(naming.OWNER_ENV, "org")
    assert naming.main(["ops", "raw-archive"]) == 0
    assert capsys.readouterr().out == "org/health-data-registry-ops-raw-archive\n"
    assert naming.main(["ops", "Raw_Archive"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "not a job name" in captured.err


def test_cli_help_and_missing_kind(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as done:
        naming.main(["--help"])
    assert done.value.code == 0
    text = " ".join(capsys.readouterr().out.split())
    assert "usage: python -m health_data_registry.naming" in text
    assert "Print one Hugging Face repo id." in text
    assert (
        f"default: ${naming.PUBLIC_OWNER_ENV} for public and space, ${naming.OWNER_ENV} otherwise; "
        f"else {naming.DEFAULT_OWNER}"
    ) in text
    with pytest.raises(SystemExit) as done:
        naming.main([])
    assert done.value.code == 2
    assert "required: kind" in capsys.readouterr().err


def test_cli_owner_flag_reaches_every_kind(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(naming.OWNER_ENV, raising=False)
    assert naming.main(["--owner", "org", "private", "croi_abstracts_text"]) == 0
    assert naming.main(["--owner", "org", "public"]) == 0
    assert naming.main(["--owner", "org", "space"]) == 0
    assert capsys.readouterr().out.split() == [
        "org/health-data-registry-private-croi-abstracts-text",
        "org/health-data-registry",
        "org/health-data-registry-mcp",
    ]


def test_refusals_name_the_bad_part() -> None:
    with pytest.raises(naming.BadName, match=r"^'a/b' is not a Hugging Face user or organisation name$"):
        naming.owner("a/b")
    with pytest.raises(naming.BadName, match=r"^no Hugging Face owner given$"):
        naming.space("")
    with pytest.raises(naming.BadName, match=r"^'Croi' is not a catalog source id \(snake_case"):
        naming.source_slug("Croi")


def test_public_names_take_their_own_owner_variable(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """HDR_HF_OWNER names the public dataset and the Space; HDR_PRIVATE_HF_OWNER only private and ops ones."""
    monkeypatch.setenv(naming.PUBLIC_OWNER_ENV, "pub")
    monkeypatch.setenv(naming.OWNER_ENV, "priv")
    for kind in (["public"], ["space"], ["private", "croi_abstracts_text"], ["ops", "sitemaps"]):
        assert naming.main(kind) == 0
    assert capsys.readouterr().out.split() == [
        "pub/health-data-registry",
        "pub/health-data-registry-mcp",
        "priv/health-data-registry-private-croi-abstracts-text",
        "priv/health-data-registry-ops-sitemaps",
    ]
    monkeypatch.delenv(naming.PUBLIC_OWNER_ENV)
    assert naming.main(["public"]) == 0
    assert capsys.readouterr().out == "jtouley/health-data-registry\n"


class HubError(OSError):
    """huggingface_hub's HTTP error: an OSError carrying its response."""

    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.response = type("Response", (), {"status_code": status})()


class FakeHub:
    """A Hub client: `exists` False is a missing repo (repo_info raises a 404); `can_create` False is a token
    without the right to create repos (403); `read_error` makes repo_info raise that instead."""

    def __init__(
        self,
        private: bool | None,
        *,
        exists: bool = True,
        can_create: bool = True,
        read_error: BaseException | None = None,
    ) -> None:
        self.private = private
        self.exists = exists
        self.can_create = can_create
        self.read_error = read_error
        self.created: list[tuple[str, str, bool, bool]] = []

    def create_repo(self, repo_id: str, *, repo_type: str, private: bool, exist_ok: bool) -> None:
        if not self.can_create:
            raise HubError(403)
        self.created.append((repo_id, repo_type, private, exist_ok))
        self.exists = True

    def repo_info(self, repo_id: str, *, repo_type: str) -> object:
        if self.read_error is not None:
            raise self.read_error
        if not self.exists:
            raise HubError(404)
        return type("Info", (), {"private": self.private})()


def test_assert_private_creates_private_and_refuses_public(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(naming.OWNER_ENV, raising=False)
    hub = FakeHub(private=True, exists=False)
    repo = "jtouley/health-data-registry-ops-sitemaps"
    assert naming.assert_private(hub, repo) == repo
    assert hub.created == [(repo, "dataset", True, True)]
    existing = FakeHub(
        private=True, can_create=False
    )  # an existing repo is only read: no create right needed
    assert naming.assert_private(existing, repo) == repo
    assert existing.created == []
    for state in (False, None):
        with pytest.raises(naming.NotPrivate, match="is public"):
            naming.assert_private(
                FakeHub(private=state), "jtouley/health-data-registry-private-croi-abstracts-text"
            )


@pytest.mark.parametrize(
    "repo",
    [
        "jtouley/health-data-registry",  # the public dataset
        "jtouley/health-data-registry-mcp",
        "someone-else/health-data-registry-ops-raw-archive",  # owner not HDR_PRIVATE_HF_OWNER
        "jtouley/health-data-registry-ops-",
        "jtouley/health-data-registry-ops-Raw",
        "jtouley/other-ops-raw-archive",
    ],
)
def test_assert_private_refuses_any_other_owner_or_name(repo: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(naming.OWNER_ENV, raising=False)
    hub = FakeHub(private=True)
    with pytest.raises(naming.NotPrivate, match="not a private or ops dataset of jtouley"):
        naming.assert_private(hub, repo)
    assert hub.created == []


def test_assert_private_owner_is_the_private_owner_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(naming.OWNER_ENV, "org")
    with pytest.raises(naming.NotPrivate, match="of org"):
        naming.assert_private(FakeHub(private=True), "jtouley/health-data-registry-ops-sitemaps")
    assert naming.assert_private(FakeHub(private=True), "org/health-data-registry-ops-sitemaps")


def test_assert_private_cli(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(naming.OWNER_ENV, raising=False)
    repo = "jtouley/health-data-registry-ops-raw-archive"
    assert naming.main(["assert-private", repo], api=FakeHub(private=True)) == 0
    assert capsys.readouterr().out == f"{repo} is private\n"
    assert naming.main(["assert-private", repo], api=FakeHub(private=False)) == 1
    assert "is public" in capsys.readouterr().err
    missing = FakeHub(private=True, exists=False, can_create=False)
    assert naming.main(["assert-private", repo], api=missing) == 1
    err = capsys.readouterr().err
    assert (
        f"::error::{repo} doesn't exist on Hugging Face, and it couldn't be created (HubError, HTTP 403)"
        in err
    )
    assert "HF_CRAWL_TOKEN" in err and "nothing was uploaded" in err
    # Any other failure to read it is never reported as a missing repo, and nothing is created.
    for error, said in (
        (HubError(401), "HTTP 401): the token is missing, expired or has no read access"),
        (HubError(503), "HTTP 503): Hugging Face is busy or failing"),
        (ConnectionRefusedError("refused"), "(ConnectionRefusedError): Hugging Face couldn't be reached"),
        (RuntimeError("connect failed"), "(RuntimeError): Hugging Face couldn't be reached"),
    ):
        hub = FakeHub(private=True, read_error=error)
        assert naming.main(["assert-private", repo], api=hub) == 1
        err = capsys.readouterr().err
        assert f"{repo} couldn't be checked on Hugging Face" in err and said in err
        assert "doesn't exist" not in err and hub.created == []
    monkeypatch.setenv(naming.OWNER_ENV, "bad/owner")
    assert naming.main(["assert-private", repo], api=FakeHub(private=True)) == 1
    assert "not a Hugging Face user" in capsys.readouterr().err


class FakeBucketHub(FakeHub):
    """The two bucket calls assert_private_bucket makes. `private` is what an existing bucket reports and `made`
    what a newly created one does; `exists` False is a missing bucket (a 404)."""

    def __init__(
        self,
        private: bool | None = True,
        *,
        exists: bool = True,
        made: bool = True,
        read_error: BaseException | None = None,
        create_error: BaseException | None = None,
    ) -> None:
        super().__init__(private, exists=exists, read_error=read_error)
        self.made, self.create_error = made, create_error
        self.asked: list[str] = []

    def bucket_info(self, bucket_id: str) -> object:
        self.asked.append(bucket_id)
        return self.repo_info(bucket_id, repo_type="bucket")

    def create_bucket(self, bucket_id: str, *, private: bool, exist_ok: bool) -> None:
        if self.create_error is not None:
            raise self.create_error
        self.created.append((bucket_id, "bucket", private, exist_ok))
        self.exists, self.private = True, self.made


@pytest.mark.parametrize("name", ["private-croi-text", "ops-handoff"])
def test_a_private_bucket_of_the_owner_is_the_one_asked_about(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(naming.OWNER_ENV, "org")
    bucket = f"org/health-data-registry-{name}"
    hub = FakeBucketHub()
    assert naming.assert_private_bucket(hub, bucket) == bucket
    assert hub.asked == [bucket] and hub.created == []


@pytest.mark.parametrize(
    "bucket",
    [
        "jtouley/health-data-registry",
        "someone-else/health-data-registry-ops-handoff",
        "jtouley/health-data-registry-ops-",
        "jtouley/health-data-registry-private-Croi",
        "jtouley/health-data-registry-ops-handoff/extra",
        "jtouley/other-ops-handoff",
    ],
)
def test_any_other_bucket_is_refused_without_asking_the_hub(
    bucket: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(naming.OWNER_ENV, raising=False)
    hub = FakeBucketHub()
    with pytest.raises(naming.NotPrivate):
        naming.assert_private_bucket(hub, bucket)
    assert hub.asked == [] and hub.created == []


def test_a_missing_bucket_is_created_private_and_read_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(naming.OWNER_ENV, raising=False)
    bucket = "jtouley/health-data-registry-ops-handoff"
    hub = FakeBucketHub(exists=False)
    assert naming.assert_private_bucket(hub, bucket) == bucket
    assert hub.created == [(bucket, "bucket", True, True)] and hub.asked == [bucket, bucket]


@pytest.mark.parametrize(
    "hub",
    [
        lambda: FakeBucketHub(private=False),
        lambda: FakeBucketHub(private=None),  # visibility unknown
        lambda: FakeBucketHub(exists=False, made=False),
        lambda: FakeBucketHub(exists=False, create_error=HubError(403)),
        lambda: FakeBucketHub(read_error=HubError(401)),
        lambda: FakeBucketHub(read_error=HubError(503)),
        lambda: FakeBucketHub(read_error=ConnectionRefusedError("refused")),
    ],
    ids=["public", "unknown", "made-public", "cannot-create", "no-access", "hub-down", "unreachable"],
)
def test_a_bucket_not_reported_private_is_refused(
    hub: Callable[[], FakeBucketHub], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(naming.OWNER_ENV, raising=False)
    api = hub()
    with pytest.raises(naming.NotPrivate):
        naming.assert_private_bucket(api, "jtouley/health-data-registry-ops-handoff")
    if api.read_error is not None:
        assert api.created == []  # only a bucket the Hub says is missing is ever created
