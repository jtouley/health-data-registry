"""eval/sealed_run.py: the checks around the sealed TEST set in CI, on synthetic labels only.

The round trip encrypts a tiny made-up label set with a throwaway age key generated here; it needs the age and
age-keygen commands and is skipped without them. Every other test uses a stand-in age script."""

from __future__ import annotations

import hashlib
import json
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from eval import report, scorer, sealed_run
from eval.scorer import TEST_SHA256
from eval.sealed_run import (
    SealedRunError,
    Source,
    decrypt,
    expected_plaintext_sha,
    fetch_hf,
    label_set,
    parse_source,
    prior_uses,
    read_registration,
    score_run,
)

MARKER = "SYNTHETIC-QUESTION-TEXT"  # must never reach any output
LABELS = [
    {"id": "syn-a", "question": MARKER, "expected_class": "OUT_OF_SCOPE", "expected_datasets": []},
    {"id": "syn-b", "question": MARKER, "expected_class": "HANDOFF_GBD", "expected_nearest": "Toyland"},
    {"id": "syn-c", "question": MARKER, "expected_class": "HANDOFF_CONNECTOR", "expected_nearest": "pubmed"},
]
FAKE_KEY = "AGE-SECRET-KEY-1SYNTHETIC"


def labels_bytes() -> bytes:
    return "".join(json.dumps(r) + "\n" for r in LABELS).encode()


def write_jsonl(path: Path, rows: list[dict[str, Any]]) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


@pytest.fixture
def fake_age(tmp_path: Path) -> Path:
    """An age stand-in: checks its arguments and the identity on stdin, then 'decrypts' by copying the file."""
    script = tmp_path / "fake-age"
    script.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "args = sys.argv[1:]\n"
        "assert args[:3] == ['--decrypt', '--identity', '-'] and len(args) == 4, args\n"
        f"if sys.stdin.read().strip() != {FAKE_KEY!r}:\n"
        "    sys.stderr.write('no identity matched\\n'); sys.exit(1)\n"
        "sys.stdout.buffer.write(open(args[3], 'rb').read())\n"
    )
    script.chmod(0o755)
    return script


# ------------------------------------------------------------------------------------------ the source


@pytest.mark.parametrize(
    ("spec", "want"),
    [
        ("release:eval-test-v1/test.jsonl.age", Source("release", "test.jsonl.age", "eval-test-v1")),
        (" test/v1/test.jsonl.age ", Source("hf", "test/v1/test.jsonl.age")),
        ("test.age", Source("hf", "test.age")),
    ],
)
def test_parse_source_reads_both_forms(spec: str, want: Source) -> None:
    assert parse_source(spec) == want


@pytest.mark.parametrize(
    "spec",
    [
        "",
        "release:",
        "release:tag",
        "release:tag/",
        "release:/asset",
        "release:tag/a/b",
        "release:../x/y",
        "../test.age",
        "test/../../x",
        "/abs/test.age",
        "test//x",
        "test/.hidden",
        "test*.age",
        "te st.age",
        "test.age;rm",
        "a/" + "x" * 201,
    ],
)
def test_parse_source_refuses_anything_but_plain_names(spec: str) -> None:
    with pytest.raises(SealedRunError):
        parse_source(spec)


# ------------------------------------------------------------------------------------------ the expected labels

CIPHER = "ab" * 32


def registration(tmp_path: Path, **entries: str) -> Path:
    path = tmp_path / "sealed_test.toml"
    path.write_text("".join(f"{k} = {json.dumps(v)}\n" for k, v in entries.items()), encoding="utf-8")
    return path


FULL = {"ciphertext": "test/t.age", "ciphertext_sha256": CIPHER, "labels_sha256": TEST_SHA256}


@pytest.mark.parametrize("missing", list(FULL))
def test_a_set_missing_any_of_the_three_is_not_registered(tmp_path: Path, missing: str) -> None:
    rest = {k: v for k, v in FULL.items() if k != missing}
    assert read_registration(registration(tmp_path, **rest)) is None
    assert read_registration(registration(tmp_path, **rest, **{missing: ""})) is None


def test_a_full_registration_names_test_v1_or_a_listed_reaudit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    got = read_registration(registration(tmp_path, **FULL))
    assert got is not None and label_set(got) == "v1"
    assert expected_plaintext_sha(CIPHER, got) == TEST_SHA256
    monkeypatch.setattr(scorer, "REAUDITED_TEST", {CIPHER: "ef" * 32})
    again = read_registration(registration(tmp_path, **{**FULL, "labels_sha256": "ef" * 32}))
    assert again is not None and label_set(again) == CIPHER
    assert expected_plaintext_sha(CIPHER, again) == "ef" * 32


@pytest.mark.parametrize(
    "bad",
    [
        {"labels_sha256": "ef" * 32},  # not reviewed
        {"labels_sha256": "abc"},
        {"ciphertext_sha256": "g" * 64},
        {"ciphertext": "../x"},
    ],
)
def test_a_wrong_registration_is_refused_not_taken_as_missing(tmp_path: Path, bad: dict[str, str]) -> None:
    with pytest.raises(SealedRunError):
        read_registration(registration(tmp_path, **{**FULL, **bad}))


def test_an_unreadable_or_mistyped_registration_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "sealed_test.toml"
    for text in ('ciphertext = "x', 'ciphertext = 3\nciphertext_sha256 = "a"\nlabels_sha256 = "b"\n'):
        path.write_text(text, encoding="utf-8")
        with pytest.raises(SealedRunError):
            read_registration(path)


def test_only_the_registered_ciphertext_is_decrypted(tmp_path: Path) -> None:
    got = read_registration(registration(tmp_path, **FULL))
    with pytest.raises(SealedRunError):
        expected_plaintext_sha("cd" * 32, got)
    with pytest.raises(SealedRunError):
        expected_plaintext_sha(CIPHER, None)


def test_test_v1_was_run_once_before_the_log() -> None:
    assert prior_uses(TEST_SHA256) == 1
    assert prior_uses("ef" * 32) == 0


# ------------------------------------------------------------------------------------------ decrypt


def test_decrypt_writes_matching_plaintext_readable_by_owner_only(tmp_path: Path, fake_age: Path) -> None:
    cipher = tmp_path / "test.age"
    cipher.write_bytes(labels_bytes())
    out = tmp_path / "test.jsonl"
    decrypt(
        cipher,
        out,
        f"  {FAKE_KEY}\n",
        expect_sha=hashlib.sha256(labels_bytes()).hexdigest(),
        age=str(fake_age),
    )
    assert out.read_bytes() == labels_bytes()
    assert stat.S_IMODE(out.stat().st_mode) == 0o600


def test_decrypt_refuses_to_replace_a_file(tmp_path: Path, fake_age: Path) -> None:
    cipher = tmp_path / "test.age"
    cipher.write_bytes(labels_bytes())
    out = tmp_path / "test.jsonl"
    out.write_text("x")
    with pytest.raises(FileExistsError):
        decrypt(
            cipher, out, FAKE_KEY, expect_sha=hashlib.sha256(labels_bytes()).hexdigest(), age=str(fake_age)
        )


def test_decrypt_writes_nothing_when_the_hash_differs(tmp_path: Path, fake_age: Path) -> None:
    cipher = tmp_path / "test.age"
    cipher.write_bytes(labels_bytes())
    out = tmp_path / "test.jsonl"
    with pytest.raises(SealedRunError, match="the run is void") as exc:
        decrypt(cipher, out, FAKE_KEY, expect_sha="0" * 64, age=str(fake_age))
    assert not out.exists()
    assert MARKER not in str(exc.value)


@pytest.mark.parametrize(
    ("key", "message"), [("", "identity is empty"), ("AGE-SECRET-KEY-1WRONG", "could not decrypt")]
)
def test_decrypt_refuses_a_missing_or_wrong_key(
    tmp_path: Path, fake_age: Path, key: str, message: str
) -> None:
    cipher = tmp_path / "test.age"
    cipher.write_bytes(labels_bytes())
    with pytest.raises(SealedRunError, match=message) as exc:
        decrypt(cipher, tmp_path / "out.jsonl", key, expect_sha="0" * 64, age=str(fake_age))
    assert "no identity matched" not in str(exc.value)  # age's own message is not passed on
    assert not (tmp_path / "out.jsonl").exists()


def test_decrypt_says_when_age_is_missing(tmp_path: Path) -> None:
    with pytest.raises(SealedRunError, match="not installed"):
        decrypt(tmp_path / "c", tmp_path / "o", FAKE_KEY, expect_sha="0" * 64, age=str(tmp_path / "no-age"))


# ------------------------------------------------------------------------------------------ score


@pytest.fixture(autouse=True)
def reviewed_synthetic_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    """The synthetic label set stands in for a reviewed re-audited one, so `load_expected` accepts its hash."""
    monkeypatch.setattr(scorer, "REAUDITED_TEST", {"0f" * 32: hashlib.sha256(labels_bytes()).hexdigest()})


# eval/drive.py opens both files with the same header, on line 1 (#170).
HEAD = {scorer.DRIVE_HEADER_KEY: {"run_id": "r" * 32, "model": "synthetic-model", "protocol": "A"}}


def headed(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [HEAD, *rows]


def scored_inputs(tmp_path: Path) -> tuple[Path, Path, Path, str]:
    labels = tmp_path / "labels.jsonl"
    labels.write_bytes(labels_bytes())
    transcript = write_jsonl(tmp_path / "transcript.jsonl", headed([]))
    answers = write_jsonl(
        tmp_path / "answers.jsonl",
        headed(
            [
                {"id": "syn-a", "answer": "No catalogued source covers that."},
                {"id": "syn-b", "answer": "Ask the IHME GBD connector for Toyland."},
            ]
        ),
    )
    return labels, transcript, answers, hashlib.sha256(labels_bytes()).hexdigest()


def test_score_run_scores_every_label_and_keeps_rows_private(tmp_path: Path) -> None:
    labels, transcript, answers, digest = scored_inputs(tmp_path)
    results = tmp_path / "results.jsonl"
    assert score_run(labels, transcript, answers, results, expect_sha=digest) == 3
    rows = [json.loads(x) for x in results.read_text().splitlines()]
    assert [(r["id"], r["split"], r["pass"]) for r in rows] == [
        ("syn-a", "TEST", True),
        ("syn-b", "TEST", True),
        ("syn-c", "TEST", False),  # no answer: scored as an empty answer
    ]
    assert stat.S_IMODE(results.stat().st_mode) == 0o600
    assert MARKER not in results.read_text()


def test_score_run_skips_the_drivers_header_records(tmp_path: Path) -> None:
    # Arrange: driver output as eval/drive.py writes it, each file opening with its header record
    labels, transcript, answers, digest = scored_inputs(tmp_path)
    header = HEAD
    write_jsonl(
        transcript,
        [header, {"id": "syn-c", "tool": "list_sources", "args": {}, "result": "synthetic result"}],
    )
    write_jsonl(
        answers,
        [
            header,
            {"id": "syn-a", "answer": "No catalogued source covers that."},
            {"id": "syn-b", "answer": "Ask the IHME GBD connector for Toyland."},
        ],
    )
    results = tmp_path / "results.jsonl"

    # Act
    scored = score_run(labels, transcript, answers, results, expect_sha=digest)

    # Assert: the header is neither a question nor a stray id, and every label is scored once
    assert scored == 3
    rows = [json.loads(x) for x in results.read_text().splitlines()]
    assert [(r["id"], r["pass"]) for r in rows] == [("syn-a", True), ("syn-b", True), ("syn-c", False)]


def test_score_run_refuses_ids_that_are_not_labels(tmp_path: Path) -> None:
    labels, transcript, answers, digest = scored_inputs(tmp_path)
    write_jsonl(answers, headed([{"id": "stray-1", "answer": "x"}]))
    with pytest.raises(SealedRunError, match="1 question id"):
        score_run(labels, transcript, answers, tmp_path / "r.jsonl", expect_sha=digest)
    write_jsonl(transcript, headed([{"id": "stray-2", "tool": "list_sources", "args": {}, "result": ""}]))
    write_jsonl(answers, headed([]))
    with pytest.raises(SealedRunError, match="1 question id"):
        score_run(labels, transcript, answers, tmp_path / "r.jsonl", expect_sha=digest)


def test_score_run_refuses_a_question_answered_twice(tmp_path: Path) -> None:
    labels, transcript, answers, digest = scored_inputs(tmp_path)
    write_jsonl(answers, headed([{"id": "syn-a", "answer": "x"}, {"id": "syn-a", "answer": "y"}]))
    with pytest.raises(SealedRunError, match="more than once"):
        score_run(labels, transcript, answers, tmp_path / "r.jsonl", expect_sha=digest)


@pytest.mark.parametrize(
    ("transcript_rows", "answer_rows", "says"),
    [
        ([], [HEAD], "transcript file must start with the driver's header"),
        ([HEAD], [], "answers file must start with the driver's header"),
        ([HEAD, HEAD], [HEAD], "found on lines 1, 2"),  # two runs joined
        ([HEAD], [{scorer.DRIVE_HEADER_KEY: {"model": "m"}}], "no run_id"),
        ([{scorer.DRIVE_HEADER_KEY: {"run_id": "x" * 32}}], [HEAD], "two different runs"),
    ],
)
def test_score_run_needs_one_header_each_from_the_same_run(
    tmp_path: Path, transcript_rows: list[dict[str, Any]], answer_rows: list[dict[str, Any]], says: str
) -> None:
    """#170: each file holds the driver's header once, on line 1, and both carry the same run_id."""
    labels, transcript, answers, digest = scored_inputs(tmp_path)
    write_jsonl(transcript, transcript_rows)
    write_jsonl(answers, answer_rows)
    with pytest.raises(SealedRunError, match=says):
        score_run(labels, transcript, answers, tmp_path / "r.jsonl", expect_sha=digest)


def test_score_run_refuses_lines_that_are_not_objects(tmp_path: Path) -> None:
    labels, transcript, answers, digest = scored_inputs(tmp_path)
    answers.write_text("[1, 2]\n")
    with pytest.raises(SealedRunError, match="one JSON object per line"):
        score_run(labels, transcript, answers, tmp_path / "r.jsonl", expect_sha=digest)


# ------------------------------------------------------------------------------------------ fetch-hf


def test_fetch_hf_downloads_from_the_eval_ops_dataset(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    def download(**kw: Any) -> str:
        seen.update(kw)
        return str(tmp_path / kw["filename"])

    got = fetch_hf("v1/test.age", tmp_path, "hf_x", owner="someone", download=download)
    assert got == tmp_path / "v1/test.age"
    assert seen == {
        "repo_id": "someone/health-data-registry-ops-eval",
        "filename": "v1/test.age",
        "repo_type": "dataset",
        "token": "hf_x",
        "local_dir": str(tmp_path),
    }


def test_fetch_hf_needs_a_token_and_a_plain_path(tmp_path: Path) -> None:
    def download(**kw: Any) -> str:
        raise AssertionError("must not download")

    with pytest.raises(SealedRunError, match="no EVAL_HF_TOKEN"):
        fetch_hf("test.age", tmp_path, " ", owner="o", download=download)
    with pytest.raises(SealedRunError, match="not a release asset"):
        fetch_hf("release:t/a", tmp_path, "hf_x", owner="o", download=download)
    with pytest.raises(SealedRunError, match="plain names"):
        fetch_hf("../x", tmp_path, "hf_x", owner="o", download=download)


def test_fetch_hf_reports_a_failed_download_plainly(tmp_path: Path) -> None:
    def download(**kw: Any) -> str:
        raise OSError("401 for https://example.invalid with token hf_x")

    with pytest.raises(
        SealedRunError, match=r"Could not download test.age from o/health-data-registry-ops-eval \(OSError\)"
    ) as exc:
        fetch_hf("test.age", tmp_path, "hf_x", owner="o", download=download)
    assert "hf_x" not in str(exc.value)


# ------------------------------------------------------------------------------------------ questions


def test_questions_gives_the_driver_ids_and_question_text_only(tmp_path: Path) -> None:
    labels = tmp_path / "labels.jsonl"
    labels.write_bytes(labels_bytes())
    out = tmp_path / "questions.jsonl"
    digest = hashlib.sha256(labels_bytes()).hexdigest()
    assert (
        sealed_run.main(["questions", "--labels", str(labels), "--out", str(out), "--expect-sha", digest])
        == 0
    )
    rows = [json.loads(x) for x in out.read_text().splitlines()]
    assert rows == [{"id": i, "question": MARKER} for i in ("syn-a", "syn-b", "syn-c")]
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    for label in ("expected_class", "OUT_OF_SCOPE", "Toyland", "pubmed"):
        assert label not in out.read_text()


def test_questions_refuses_a_record_with_no_question(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bare = (json.dumps({"id": "syn-q", "expected_class": "OUT_OF_SCOPE"}) + "\n").encode()
    labels = tmp_path / "labels.jsonl"
    labels.write_bytes(bare)
    digest = hashlib.sha256(bare).hexdigest()
    monkeypatch.setattr(scorer, "REAUDITED_TEST", {"0f" * 32: digest})
    with pytest.raises(SealedRunError, match="no question text"):
        sealed_run.write_questions(labels, tmp_path / "q.jsonl", expect_sha=digest)
    assert not (tmp_path / "q.jsonl").exists()


# ------------------------------------------------------------------------------------------ the command line


def test_main_prints_key_value_lines(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert sealed_run.main(["source", "release:t1/a.age"]) == 0
    assert capsys.readouterr().out == "kind=release\ntag=t1\nname=a.age\n"
    registered = str(registration(tmp_path, **FULL))
    assert sealed_run.main(["expect", "--ciphertext-sha", CIPHER, "--registration", registered]) == 0
    assert capsys.readouterr().out == f"plaintext_sha256={TEST_SHA256}\n"
    assert sealed_run.main(["prior-uses", TEST_SHA256]) == 0
    assert capsys.readouterr().out == "prior_uses=1\n"


def test_main_reports_its_own_errors_as_annotations(capsys: pytest.CaptureFixture[str]) -> None:
    assert sealed_run.main(["source", "../x"]) == 1
    assert capsys.readouterr().out.startswith("::error::The ciphertext source must be")


def test_main_withholds_any_other_error_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A label line that fails validation: pydantic's message would quote it, question text included.
    bad = (json.dumps({"id": "syn-x", "question": MARKER, "expected_class": "NOT_A_CLASS"}) + "\n").encode()
    monkeypatch.setattr(scorer, "REAUDITED_TEST", {"0f" * 32: hashlib.sha256(bad).hexdigest()})
    labels = tmp_path / "labels.jsonl"
    labels.write_bytes(bad)
    empty = write_jsonl(tmp_path / "empty.jsonl", [])
    argv = ["score", "--labels", str(labels), "--transcript", str(empty), "--answers", str(empty)]
    argv += ["--results", str(tmp_path / "r.jsonl"), "--expect-sha", hashlib.sha256(bad).hexdigest()]
    assert sealed_run.main(argv) == 1
    captured = capsys.readouterr()
    assert (
        captured.out
        == "::error::score failed (ValidationError). Details are withheld: they could quote TEST.\n"
    )
    assert MARKER not in captured.out + captured.err


def test_main_decrypts_with_the_key_from_the_environment(
    tmp_path: Path, fake_age: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cipher = tmp_path / "test.age"
    cipher.write_bytes(labels_bytes())
    monkeypatch.setenv("EVAL_TEST_KEY", FAKE_KEY)
    argv = [
        "decrypt",
        "--ciphertext",
        str(cipher),
        "--out",
        str(tmp_path / "p.jsonl"),
        "--age",
        str(fake_age),
    ]
    assert sealed_run.main([*argv, "--expect-sha", hashlib.sha256(labels_bytes()).hexdigest()]) == 0
    assert capsys.readouterr().out == "decrypted=true\n"


def test_main_fetch_hf_reads_the_token_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("EVAL_HF_TOKEN", raising=False)
    assert sealed_run.main(["fetch-hf", "--path", "test.age", "--out-dir", str(tmp_path)]) == 1
    assert "no EVAL_HF_TOKEN" in capsys.readouterr().out


# ------------------------------------------------------------------------------------------ the round trip

AGE, AGE_KEYGEN = shutil.which("age"), shutil.which("age-keygen")


@pytest.mark.skipif(not (AGE and AGE_KEYGEN), reason="needs the age and age-keygen commands")
def test_round_trip_with_a_throwaway_key_prints_aggregates_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert AGE and AGE_KEYGEN
    # A throwaway key and a synthetic label set, encrypted the way the maintainer encrypts TEST.
    keyfile = tmp_path / "key.txt"
    subprocess.run([AGE_KEYGEN, "-o", str(keyfile)], check=True, capture_output=True)  # noqa: S603 - fixed arguments, test-only
    identity = next(x for x in keyfile.read_text().splitlines() if x.startswith("AGE-SECRET-KEY-1"))
    recipient = subprocess.run(  # noqa: S603
        [AGE_KEYGEN, "-y", str(keyfile)], check=True, capture_output=True, text=True
    ).stdout
    keyfile.unlink()
    cipher = tmp_path / "test.age"
    subprocess.run(  # noqa: S603
        [AGE, "--encrypt", "--recipient", recipient.strip(), "--output", str(cipher)],
        input=labels_bytes(),
        check=True,
    )
    assert MARKER.encode() not in cipher.read_bytes()
    digest = hashlib.sha256(labels_bytes()).hexdigest()
    monkeypatch.setattr(scorer, "REAUDITED_TEST", {sealed_run.sha256_file(cipher): digest})
    monkeypatch.setenv("EVAL_TEST_KEY", identity)
    cipher_sha = sealed_run.sha256_file(cipher)
    plain = tmp_path / "test.jsonl"
    labels, transcript, answers, _ = scored_inputs(tmp_path)
    labels.unlink()  # only the decrypted copy is scored

    registered = registration(
        tmp_path, ciphertext="test/t.age", ciphertext_sha256=cipher_sha, labels_sha256=digest
    )
    assert sealed_run.main(["expect", "--ciphertext-sha", cipher_sha, "--registration", str(registered)]) == 0
    assert (
        sealed_run.main(["decrypt", "--ciphertext", str(cipher), "--out", str(plain), "--expect-sha", digest])
        == 0
    )
    results = tmp_path / "results.jsonl"
    argv = ["score", "--labels", str(plain), "--transcript", str(transcript), "--answers", str(answers)]
    assert sealed_run.main([*argv, "--results", str(results), "--expect-sha", digest]) == 0
    assert report.main(["--split", "test", "--results", str(results), "--tag", "c0ffee"]) == 0
    out = capsys.readouterr().out
    assert f"plaintext_sha256={digest}" in out and "decrypted=true" in out and "scored=3" in out
    assert "| **Overall** | 3 | 2 |" in out
    for text in (MARKER, "syn-a", "syn-b", "syn-c", "Toyland", "pubmed"):
        assert text not in out  # no question, id or label value in what the workflow prints

    # A wrong key decrypts nothing.
    monkeypatch.setenv("EVAL_TEST_KEY", "AGE-SECRET-KEY-1" + "Q" * 58)
    assert (
        sealed_run.main(
            ["decrypt", "--ciphertext", str(cipher), "--out", str(tmp_path / "x"), "--expect-sha", digest]
        )
        == 1
    )
    assert "could not decrypt" in capsys.readouterr().out
    assert not (tmp_path / "x").exists()


# ------------------------------------------------------------------------------------------ the key and the defaults

KEYGEN_FILE = f"# created: 2026-12-01T10:00:00Z\n# public key: age1synthetic\n{FAKE_KEY}\n"


@pytest.mark.parametrize(
    "secret", [FAKE_KEY, f"  {FAKE_KEY}\n", KEYGEN_FILE, KEYGEN_FILE.replace("\n", "\r\n")]
)
def test_identity_line_takes_the_one_key_line(secret: str) -> None:
    assert sealed_run.identity_line(secret) == FAKE_KEY


@pytest.mark.parametrize(
    ("secret", "message"),
    [
        ("", "is empty"),
        ("# only a comment\n", "is empty"),
        (f"{FAKE_KEY}\n{FAKE_KEY}", "2 key lines and 0 other lines"),
        (f"{FAKE_KEY}\nsomething else", "1 key lines and 1 other lines"),
        ("age1notanidentity", "0 key lines and 1 other lines"),
        # Split on "\n" only, as the workflows' bash checks do: a CR-only file is one comment line.
        (f"# created: x\r{FAKE_KEY}\r", "is empty"),
        # ASCII whitespace only is stripped, as bash's [[:space:]] is: a no-break space is other text.
        (f"\u00a0{FAKE_KEY}", "0 key lines and 1 other lines"),
    ],
)
def test_identity_line_refuses_anything_else_without_quoting_it(secret: str, message: str) -> None:
    with pytest.raises(SealedRunError, match=message) as exc:
        sealed_run.identity_line(secret)
    assert "SYNTHETIC" not in str(exc.value) and "something" not in str(exc.value)


def test_the_decrypt_command_hands_age_only_the_key_line_of_a_keygen_file(
    tmp_path: Path, fake_age: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cipher = tmp_path / "test.age"
    cipher.write_bytes(labels_bytes())
    out = tmp_path / "test.jsonl"
    monkeypatch.setenv("EVAL_TEST_KEY", KEYGEN_FILE)
    digest = hashlib.sha256(labels_bytes()).hexdigest()
    argv = ["decrypt", "--ciphertext", str(cipher), "--out", str(out), "--expect-sha", digest]
    assert sealed_run.main([*argv, "--age", str(fake_age)]) == 0  # fake_age refuses anything but the key line
    assert out.read_bytes() == labels_bytes()
    monkeypatch.setenv("EVAL_TEST_KEY", f"{FAKE_KEY}\n{FAKE_KEY}\n")
    out.unlink()
    assert sealed_run.main([*argv, "--age", str(fake_age)]) == 1
    assert "2 key lines" in capsys.readouterr().out and not out.exists()


def test_decrypt_itself_hands_age_the_identity_as_given(tmp_path: Path) -> None:
    """golive_run unseal passes the maintainer's identity file, which may hold several identities: age gets it all."""
    seen = tmp_path / "stdin"
    age = tmp_path / "record-age"
    age.write_text(
        f"#!{sys.executable}\nimport sys\nopen({str(seen)!r}, 'w').write(sys.stdin.read())\n"
        "sys.stdout.buffer.write(open(sys.argv[4], 'rb').read())\n"
    )
    age.chmod(0o755)
    cipher = tmp_path / "test.age"
    cipher.write_bytes(labels_bytes())
    identities = f"{KEYGEN_FILE}AGE-PLUGIN-YUBIKEY-1SYNTHETIC\n"
    decrypt(
        cipher,
        tmp_path / "test.jsonl",
        identities,
        expect_sha=hashlib.sha256(labels_bytes()).hexdigest(),
        age=str(age),
    )
    assert seen.read_text() == identities.strip() + "\n"
