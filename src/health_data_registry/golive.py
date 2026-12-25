"""The go-live checks (hard rule 17, the maintainer's rule of 2 Dec 2026, amended by ADR 0024 on 12 Dec 2026).

"For each dataset, before it goes live, the semantic model, dbt, tools and contracts must be in, reviewed, and an
MCP agent run with 3 separate newly created question sets must run and pass 80% and give answers." And, the same
day: "If it's not in CI for new datasets then it's never going to get done, this is why we have eval, why would I
review these". So the passing runs are the review: a contract is reviewed when its exact text passes this gate,
and `decide review` is available but not required. The runs happen in CI (.github/workflows/golive-eval.yml).

Since ADR 0024 (the maintainer's decision of 12 Dec 2026: "I'd prefer the tool, through our validation always give
an answer versus all these hard limits ... Our goal is to be a trusted partner with doctors.") the checks qualify an
answer and no longer block one: every `hosting: public` dataset is in the hub release and served by the hosted
server, and an answer from a dataset whose contract text hasn't passed carries one short note (CHECKS_PENDING),
nothing more (ADR 0022). Readiness is per dataset and per exact contract text (its sha256); every part must hold:

    models     the contract and semantic model (the registry loads both), and each dbt layer the config names
               (staging, intermediate, mart) built in the judged dbt build with every test on it passing
               (missing_models: dbt's own record when there is one, else the model files). Checked where
               transform/ is (the release, the run tooling); a run is recorded only after this and validate, the
               conformance tests (tests/conformance) and the no-hard-coding guard (scripts/hardcode_guard.py)
               passed for the dataset (REQUIRED_CHECKS), so a passing run carries that proof to readers without
               transform/.
    runs       `required_passing_sets` runs pass, each from a different sealed, newly written question set, each
               at least `min_correct_rate` correct and `min_answered_rate` answered (eval/README.md, "Go-live
               runs"). A set is used once, pass or fail; a new contract text needs new sets. When the config names
               accepted rubric, prompt and scorer versions, only a run judged under them counts (#406), and
               with `max_not_scored_share` a run that left more of its questions unscored doesn't (#407).

The thresholds and the model paths are control-plane config (control_plane/golive.yaml, hard rule 16); this module
holds only the rules that read them. The runs are an append-only log, kept as decisions.py keeps owner decisions:

    the log      one read-only JSON file per run under the lake's ops folder (<lake>/ops/readiness/<seq>.json),
                 written by `health-data-registry readiness record` from a run's record (eval/golive.py writes
                 it). Nothing is updated or deleted.
    the export   control_plane/readiness_runs/events.ndjson, with manifest.json naming its sha256 and its contract
                 (contracts/control_plane/readiness_runs.odcs.yaml). Written by `readiness export`, rebuilt only
                 from a log that holds every run it already has, and committed through a pull request that changes
                 nothing else. It ships in the package, so the hosted server reads it.

Who reads it: export-public publishes every `hosting: public` dataset and stamps each source's manifest with
whether it passed and, if not, what it still needs; the release gate records both lists with each build; every
answer from a dataset that hasn't passed carries CHECKS_PENDING (registry.standing_notes). An unreadable config or
export makes nothing ready: every answer then carries the note, and `validate` fails.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

from health_data_registry import decisions

if TYPE_CHECKING:
    from health_data_registry.registry import Dataset

CONFIG_PATH = Path("control_plane/golive.yaml")
EXPORT_ID = "readiness_runs"
# The go-live config's key in a build pin's control_plane section (build_manifest.control_plane_files).
CONFIG_KEY = "golive_config"
EXPORT_DIR = Path("control_plane") / EXPORT_ID
EXPORT_CONTRACT = Path("contracts/control_plane/readiness_runs.odcs.yaml")
EVENTS_FILE = decisions.EVENTS_FILE
MANIFEST_FILE = decisions.MANIFEST_FILE
LOG_DIR = "readiness"
# The checks a run's record must say passed for its dataset, in this order (eval/golive.py runs them).
REQUIRED_CHECKS: tuple[str, ...] = ("validate", "models", "conformance", "guard")
STAMP_KEY = "golive"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SEMVER = re.compile(r"^\d+\.\d+\.\d+$")
_ID = re.compile(r"^[a-z][a-z0-9_]*$")
_EVENT_FILE = re.compile(r"^(\d{8})\.json$")
REWRITE_EXPORT = "Write it again from the ops log with `health-data-registry readiness export`"
# What a clinician sees when the gate's own records can't be read (hard rule 12): one plain sentence. The technical
# reason goes to the log and to `validate` (Registry.golive_problems), never into an answer.
UNREADABLE = "this server's go-live records can't be read, so no dataset counts as checked until a maintainer repairs them"
# The one note an answer from a dataset that hasn't passed carries (ADR 0024): short, and nothing more (ADR 0022).
CHECKS_PENDING = (
    "This source hasn't yet passed the registry's automated test questions for how its figures are read; the "
    "figures themselves are the publisher's own."
)
RESTORE_LOG = "Restore the readiness/ folder of the lake's ops log from its backup"


class GoLiveError(ValueError):
    """The go-live config or run log can't be used; the message says why in plain words."""


# ---------------------------------------------------------------------------------------------- config


class QuestionSets(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    required_passing_sets: int = Field(ge=1)
    min_questions: int = Field(ge=1)
    min_answer_share: float = Field(gt=0, le=1)
    min_correct_rate: float = Field(gt=0, le=1)
    min_answered_rate: float = Field(gt=0, le=1)
    # The largest share of a run's questions the judge may leave unscored (key_error) for the run to count (#407).
    # Absent (the default): no cap beyond min_questions.
    max_not_scored_share: float | None = Field(default=None, ge=0, le=1)


_HF_RELEASE = re.compile(
    r"^hf://datasets/[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*@release-\d{4}-\d{2}-\d{2}(\.\d+)?$"
)


class Grandfathered(BaseModel):
    """One dataset that stays live, unchanged, until it passes the gate: exactly what the earlier release served."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    contract_version: str = Field(pattern=r"^\d+\.\d+\.\d+$")
    contract_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")  # the contract text that release was built with
    snapshot_id: str = Field(min_length=1)
    data_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class GrandfatheredSet(BaseModel):
    """The datasets a maintainer kept, carried forward, until they pass the go-live checks (the decision, its date, the release)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    decided: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    decision: str = Field(min_length=1)
    release: str
    built_from_commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    datasets: dict[str, Grandfathered]

    @field_validator("release")
    @classmethod
    def _release(cls, v: str) -> str:
        if not _HF_RELEASE.fullmatch(v):
            raise ValueError(
                f"release must be a tagged hub release, hf://datasets/<org>/<name>@release-<date>; got {v!r}"
            )
        return v


class Scoring(BaseModel):
    """eval/score.py's weights and the number tolerance the judge applies (eval/rubric.md)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    correct: float = Field(gt=0, le=1)
    partly_correct: float = Field(ge=0, le=1)
    number_tolerance: float = Field(ge=0, lt=1)

    @model_validator(mode="after")
    def _partly_below_correct(self) -> Scoring:
        # A partly correct answer earning full credit would turn the bar into "at least partly right".
        if self.partly_correct >= self.correct:
            raise ValueError("scoring.partly_correct must be less than scoring.correct")
        return self


class Cooldown(BaseModel):
    """ci.cooldown (optional; eval/golive_ci.plan, #459): a dataset whose last `failed_runs` runs at its current
    contract text all failed is not planned again for `days` days after the latest, or until its contract changes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    failed_runs: int = Field(ge=1)
    days: int = Field(ge=1)


# A model id goes into a URL path as it is (golive-eval.yml), so: no "/", "?", "#" or leading dot.
MODEL_ID = r"^[A-Za-z0-9][A-Za-z0-9._:-]*$"


class Ci(BaseModel):
    """The CI pipeline (.github/workflows/golive-eval.yml): its models, and its cost and concurrency caps, are
    config, not code. The writer, answerer and judge named here are the only ones whose runs count (Run.passes),
    so the gate's reviewer changes only in a reviewed config pull request, never in a repository setting."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    writer_model: str = Field(min_length=1, pattern=MODEL_ID)
    answerer_model: str = Field(min_length=1, pattern=MODEL_ID)
    judge_model: str = Field(min_length=1, pattern=MODEL_ID)
    max_datasets_per_run: int = Field(ge=1)
    max_parallel: int = Field(ge=1)
    max_issues_per_run: int = Field(ge=0)
    writer_max_tokens: int = Field(ge=1000)
    judge_max_tokens: int = Field(ge=1000)
    query_timeout_s: float = Field(gt=0, le=120)
    query_rows: int = Field(ge=1, le=1000)
    query_memory_mb: int = Field(ge=64)
    query_threads: int = Field(ge=1)
    focuses: list[str] = Field(min_length=1)
    # Dataset ids to plan first, in this order, before the rest in registry order (eval/golive_ci.plan). An id that is
    # not catalogued, already live or not eligible is reported in the plan's skipped list, never an error, so the
    # list can name a dataset before it lands.
    priority: list[str] = Field(default_factory=list)
    # Absent (the default): no cool-down, every unready dataset is planned as before (#459). Its value is set in a
    # config pull request of its own (hard rule 16).
    cooldown: Cooldown | None = None

    @field_validator("priority")
    @classmethod
    def _priority_ids(cls, v: list[str]) -> list[str]:
        from health_data_registry.registry import _ID  # registry imports this module

        if bad := [i for i in v if not _ID.fullmatch(i)]:
            raise ValueError(f"ci.priority holds ids that are not dataset ids: {bad}")
        if len(set(v)) != len(v):
            raise ValueError(
                f"ci.priority names a dataset more than once: {sorted({i for i in v if v.count(i) > 1})}"
            )
        return v


_Sha256 = Annotated[str, StringConstraints(pattern=_SHA256.pattern)]


class AcceptedVersions(BaseModel):
    """accepted_versions (optional, #406): the rubric, prompt set and scorer a run must have been judged under to
    count, as the values a run records (eval/golive_run.py: rubric_sha256, prompts_sha256; eval/score.py:
    SCORER_VERSION). Each is a list, so a new version can be accepted beside the old one before the old is dropped."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    rubric_sha256: list[_Sha256] = Field(min_length=1)
    prompts_sha256: list[_Sha256] = Field(min_length=1)
    scorer_version: list[Annotated[str, StringConstraints(min_length=1)]] = Field(min_length=1)


class Config(BaseModel):
    """control_plane/golive.yaml: strict, so a mistyped key never leaves a threshold at a default."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: int
    question_sets: QuestionSets
    models: dict[str, str] = Field(min_length=1)
    scoring: Scoring
    grandfathered: GrandfatheredSet | None = None
    ci: Ci | None = None
    # Absent (the default): `golive_run seal` takes any age recipient. Set, it refuses every other (#407): whoever
    # seals a set must not be able to seal it to a key they hold. An X25519 public key.
    seal_recipient: str | None = Field(default=None, pattern=r"^age1[02-9ac-hj-np-z]{58}$")
    # Absent (the default): a run counts whatever rubric, prompts and scorer judged it (#406).
    accepted_versions: AcceptedVersions | None = None

    @field_validator("models")
    @classmethod
    def _paths(cls, v: dict[str, str]) -> dict[str, str]:
        for layer, pattern in v.items():
            p = Path(pattern)
            if (
                "{id}" not in pattern
                or p.is_absolute()
                or ".." in p.parts
                or not pattern.startswith("transform/")
            ):
                raise ValueError(
                    f"models.{layer} must be a path under transform/ that names the dataset as {{id}}, got {pattern!r}"
                )
        return v

    @model_validator(mode="after")
    def _a_focus_per_set(self) -> Config:
        # The pipeline writes one set per focus: fewer focuses than required sets could never make a dataset live.
        if self.ci is not None and len(self.ci.focuses) < self.question_sets.required_passing_sets:
            raise ValueError(
                f"ci.focuses has {len(self.ci.focuses)} focuses; it needs at least question_sets."
                f"required_passing_sets ({self.question_sets.required_passing_sets}), one per set"
            )
        return self

    def model_paths(self, dataset_id: str) -> dict[str, Path]:
        return {layer: Path(p.replace("{id}", dataset_id)) for layer, p in self.models.items()}


def load_config(root: Path) -> Config:
    from health_data_registry.registry import load_yaml  # registry imports this module

    path = root / CONFIG_PATH
    try:
        doc = load_yaml(path.read_text(encoding="utf-8"))
        return Config.model_validate(doc)
    except (OSError, yaml.YAMLError, ValidationError) as e:
        raise GoLiveError(
            f"the go-live config ({CONFIG_PATH}) can't be read, so no dataset counts as passed: {e}".split(
                "\n"
            )[0]
        ) from e


# ---------------------------------------------------------------------------------------------- runs


@dataclass(frozen=True)
class Run:
    """One go-live run, exactly as the log and the export hold it (the export's contract names each field)."""

    seq: int
    dataset_id: str
    contract_version: str
    contract_sha256: str
    set_sha256: str
    questions: int
    not_scored: int  # questions the judge marked key_error: out of the denominator (eval/rubric.md)
    answer_questions: int
    correct: float  # eval/score.py's credit, from the judge's criteria (eval/rubric.md)
    answered: int
    score: float
    answered_rate: float
    writer_model: str
    answerer_model: str
    evaluator_model: str
    prompts_sha256: str
    rubric_sha256: str
    server_commit: str
    checks: str
    scorer_version: str
    precheck_disagreements: int
    fix_items: int
    fix_items_sha256: str
    input_tokens: int
    cache_read_input_tokens: int
    cache_creation_input_tokens: int
    run_at: str

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    def passes(self, cfg: Config) -> bool:
        """This run counts toward going live under `cfg` (check_run has already refused an inconsistent one)."""
        return self._passes_but_for_unscored(cfg) and self._few_enough_unscored(cfg)

    def fails_only_on_unscored(self, cfg: Config) -> bool:
        """The run would count but for question_sets.max_not_scored_share (#407)."""
        return self._passes_but_for_unscored(cfg) and not self._few_enough_unscored(cfg)

    def _few_enough_unscored(self, cfg: Config) -> bool:
        cap = cfg.question_sets.max_not_scored_share
        return cap is None or self.not_scored / self.questions <= cap

    def _passes_but_for_unscored(self, cfg: Config) -> bool:
        q = cfg.question_sets
        scored = self.questions - self.not_scored
        return (
            scored >= q.min_questions
            and self.answer_questions >= q.min_answer_share * self.questions
            and self.correct >= q.min_correct_rate * scored
            and self.answered >= q.min_answered_rate * scored
            and self.checks == ",".join(REQUIRED_CHECKS)
            and self.models_are_configured(cfg)
            and self.versions_are_accepted(cfg)
        )

    def versions_are_accepted(self, cfg: Config) -> bool:
        """With an accepted_versions block, a run counts only when its rubric, prompts and scorer are all named."""
        a = cfg.accepted_versions
        return a is None or (
            self.rubric_sha256 in a.rubric_sha256
            and self.prompts_sha256 in a.prompts_sha256
            and self.scorer_version in a.scorer_version
        )

    def models_are_configured(self, cfg: Config) -> bool:
        """With a ci block, a run counts only when its writer, answerer and judge are the ones it names."""
        c = cfg.ci
        return c is None or (
            (self.writer_model, self.answerer_model, self.evaluator_model)
            == (c.writer_model, c.answerer_model, c.judge_model)
        )


FIELDS = tuple(f.name for f in fields(Run))
_INTS = frozenset({"seq", "questions", "not_scored", "answer_questions", "answered", "precheck_disagreements",
                   "fix_items", "input_tokens",
                   "cache_read_input_tokens", "cache_creation_input_tokens"})  # fmt: skip
_FLOATS = frozenset({"correct", "score", "answered_rate"})


def rate(n: float, d: int) -> float:
    return round(n / d, 4) if d else 0.0


def check_run(r: Run) -> list[str]:
    """Why a run may not be in the log ([] when it may)."""
    where = f"go-live run {r.seq} ({r.dataset_id})"
    out: list[str] = []
    if not _ID.fullmatch(r.dataset_id):
        out.append(f"{where}: the dataset id must be a lower-case identifier")
    if not _SEMVER.fullmatch(r.contract_version):
        out.append(f"{where}: contract version {r.contract_version!r} is not MAJOR.MINOR.PATCH")
    for name in ("contract_sha256", "set_sha256", "prompts_sha256", "rubric_sha256", "fix_items_sha256"):
        if not _SHA256.fullmatch(getattr(r, name)):
            out.append(f"{where}: {name} is not a sha256")
    if not re.fullmatch(r"[0-9a-f]{40}", r.server_commit):
        out.append(f"{where}: server_commit is not a full git commit")
    for name in ("writer_model", "answerer_model", "evaluator_model"):
        if not getattr(r, name).strip():
            out.append(f"{where}: it doesn't name the {name.split('_')[0]}'s model")
    if not r.scorer_version.strip():
        out.append(f"{where}: it doesn't name the scorer version")
    for name in (
        "precheck_disagreements",
        "fix_items",
        "input_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
    ):
        if getattr(r, name) < 0:
            out.append(f"{where}: {name} can't be negative")
    if r.questions < 1:
        out.append(f"{where}: a run asks at least one question")
    for name in ("not_scored", "answer_questions"):
        v = getattr(r, name)
        if not 0 <= v <= r.questions:
            out.append(f"{where}: {name} ({v}) is not between 0 and the {r.questions} questions")
    scored = r.questions - r.not_scored
    for name in ("correct", "answered"):  # only scored questions earn credit or count as answered
        v = getattr(r, name)
        if not 0 <= v <= scored:
            out.append(f"{where}: {name} ({v}) is not between 0 and the {scored} scored questions")
    if r.score != rate(r.correct, scored) or r.answered_rate != rate(r.answered, scored):
        out.append(f"{where}: its score or answered rate doesn't match its counts")
    if r.checks.split(",") != list(REQUIRED_CHECKS):
        out.append(
            f"{where}: a run is recorded only after every check passed ({', '.join(REQUIRED_CHECKS)}); it lists "
            f"{r.checks!r}"
        )
    try:
        when = datetime.fromisoformat(r.run_at)
        if when.utcoffset() != timedelta(0):
            raise ValueError
    except (ValueError, TypeError):
        out.append(f"{where}: its time {r.run_at!r} is not an ISO 8601 time in UTC")
    return out


def check_log(runs: Sequence[Run]) -> list[str]:
    """Every run's own rules, the numbering, and one use per question set."""
    out = [p for r in runs for p in check_run(r)]
    seen: dict[str, int] = {}
    for i, r in enumerate(runs, start=1):
        if r.seq != i:
            out.append(f"go-live run {i} is numbered {r.seq}; runs are numbered 1, 2, 3, ...")
        if r.set_sha256 in seen:
            out.append(
                f"go-live run {r.seq} reuses the question set of run {seen[r.set_sha256]}; a set is used once"
            )
        seen.setdefault(r.set_sha256, r.seq)
    return out


def _run_from(doc: Any, where: str) -> Run:
    if not isinstance(doc, Mapping) or set(doc) != set(FIELDS):
        raise GoLiveError(f"{where}: a run has exactly the fields {', '.join(FIELDS)}")
    for k in FIELDS:
        v = doc[k]
        if k in _INTS:
            ok = isinstance(v, int) and not isinstance(v, bool)
        elif k in _FLOATS:
            ok = isinstance(v, int | float) and not isinstance(v, bool)
        else:
            ok = isinstance(v, str)
        if not ok:
            raise GoLiveError(f"{where}: {k} has the wrong type")
    values: dict[str, Any] = {k: (float(doc[k]) if k in _FLOATS else doc[k]) for k in FIELDS}
    return Run(**values)


def parse_runs(text: str) -> tuple[Run, ...]:
    out = []
    for n, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            doc = json.loads(line)
        except ValueError as e:
            raise GoLiveError(f"go-live run export, line {n}: not JSON. {REWRITE_EXPORT}") from e
        out.append(_run_from(doc, f"go-live run export, line {n}"))
    return tuple(out)


@dataclass(frozen=True)
class RunLog:
    """Every go-live run, in order."""

    runs: tuple[Run, ...] = ()

    def passing_sets(self, dataset_id: str, contract_sha256: str, cfg: Config) -> tuple[str, ...]:
        """The distinct question sets whose run passed for this exact contract text, in the order run."""
        found: dict[str, None] = {}
        for r in self.runs:
            if r.dataset_id == dataset_id and r.contract_sha256 == contract_sha256 and r.passes(cfg):
                found.setdefault(r.set_sha256, None)
        return tuple(found)

    def used(self, set_sha256: str) -> Run | None:
        return next((r for r in self.runs if r.set_sha256 == set_sha256), None)


def export_dir(root: Path) -> Path:
    """$HDR_CONTROL_PLANE/readiness_runs when set, else control_plane/readiness_runs beside the registry."""
    env = decisions.control_plane_env()
    return (env / EXPORT_ID) if env is not None else (root / EXPORT_DIR).resolve()


def read_export(directory: Path) -> tuple[str, dict[str, Any]] | None:
    """The export's text after its sha256 check, and its manifest; None when there is no export at all."""
    manifest_path, events_path = directory / MANIFEST_FILE, directory / EVENTS_FILE
    if not manifest_path.exists() and not events_path.exists():
        return None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        text = events_path.read_bytes().decode("utf-8")
    except (OSError, ValueError) as e:
        raise GoLiveError(
            f"the go-live run export can't be read, so no run in it was used. {REWRITE_EXPORT}"
        ) from e
    if not isinstance(manifest, dict) or manifest.get("export") != EXPORT_ID:
        raise GoLiveError(f"the go-live run export's {MANIFEST_FILE} is damaged; no run in it was used")
    if manifest.get("sha256") != decisions.sha256_text(text):
        raise GoLiveError(
            "the go-live run export does not match the fingerprint (sha256) in its manifest, so no run in it was "
            f"used. {REWRITE_EXPORT}."
        )
    return text, manifest


def validate_export(text: str, manifest: Mapping[str, Any]) -> RunLog:
    runs = parse_runs(text)
    if manifest.get("events") != len(runs):
        raise GoLiveError(
            f"the go-live run export's manifest counts {manifest.get('events')!r} runs, but it holds {len(runs)}. "
            f"{REWRITE_EXPORT}."
        )
    if bad := check_log(runs):
        raise GoLiveError("the go-live run export breaks a rule, so none of it was used: " + "; ".join(bad))
    return RunLog(runs)


def load_export(root: Path) -> RunLog:
    """The runs every reader uses. No export beside the registry is an empty log (nothing has passed); a damaged one,
    or a missing one under $HDR_CONTROL_PLANE, is refused (GoLiveError)."""
    where = export_dir(root)
    found = read_export(where)
    if found is None:
        if decisions.control_plane_env() is not None:
            raise GoLiveError(
                f"HDR_CONTROL_PLANE names {where.parent}, but it holds no go-live run export "
                f"({EXPORT_ID}/{MANIFEST_FILE}); check the path"
            )
        return RunLog()
    return validate_export(*found)


# ---------------------------------------------------------------------------------------------- readiness


@dataclass(frozen=True)
class GoLive:
    """Whether one dataset passed the go-live checks, and if not, everything it is missing, in plain words (for
    maintainers: `readiness status`, the release log). Every `hosting: public` dataset is served either way (ADR
    0023). `grandfathered` is set for a dataset a maintainer kept, unchanged, until it passes
    (control_plane/golive.yaml): a release carries it forward as the earlier release holds it."""

    ready: bool
    missing: tuple[str, ...] = ()
    passing_sets: tuple[str, ...] = ()
    grandfathered: Grandfathered | None = None
    grandfathered_from: str | None = None  # the release it stays live from

    @property
    def status(self) -> str:
        if self.ready:
            return "live"
        return "grandfathered" if self.grandfathered is not None else "pending"

    def summary(self) -> str:
        """The short answer a physician sees (list_sources): passed or not passed yet, never the details."""
        if self.ready:
            return "passed"
        if self.grandfathered is not None:
            return f"not passed yet (served from {copy_words(self.grandfathered_from)})"
        return "not passed yet"


NOT_ASSESSED = GoLive(False, ("its go-live readiness was not assessed",))


@dataclass(frozen=True)
class State:
    """What the registry read for the gate: the config and the run log, or why they couldn't be read."""

    config: Config | None = None
    runs: RunLog = field(default_factory=RunLog)
    problems: tuple[str, ...] = ()


def load_state(root: Path) -> State:
    problems: list[str] = []
    cfg: Config | None = None
    runs = RunLog()
    try:
        cfg = load_config(root)
    except GoLiveError as e:
        problems.append(str(e))
    try:
        runs = load_export(root)
    except GoLiveError as e:
        problems.append(str(e))
    return State(cfg, runs, tuple(problems))


def assess(ds: Dataset, state: State) -> GoLive:
    """The part of readiness every reader can check (the runs): the registry calls this for each dataset, so the
    server, the hub and the hosted server all see the same answer. The passing runs are the review (the
    maintainer's decision of 2 Dec 2026): no human review decision is required. The model files are checked
    where transform/ is (missing_models): at release, and before every run is recorded."""
    missing: list[str] = [UNREADABLE] if state.problems else []
    sets: tuple[str, ...] = ()
    if state.config is not None:
        q = state.config.question_sets
        sets = state.runs.passing_sets(ds.id, ds.contract_sha256, state.config)
        if len(sets) < q.required_passing_sets:
            missing.append(
                f"{len(sets)} of {q.required_passing_sets} runs of new physicians' questions have passed for how this "
                f"source's figures are read now (each run a new set of questions, at least {q.min_correct_rate:.0%} "
                f"correct and {q.min_answered_rate:.0%} answered"
                + (
                    ""
                    if q.max_not_scored_share is None
                    else f", at most {q.max_not_scored_share:.0%} of questions left unscored"
                )
                + ")"
            )
    # A grandfathered entry stays attached after the dataset passes, until a pull request of its own removes it:
    # a release made before it passed still carries the kept copy (grandfathered_match), and a release that can't
    # publish it from the lake (a model missing, at_release) carries it forward instead of dropping it.
    gf = state.config.grandfathered if state.config is not None else None
    entry = gf.datasets.get(ds.id) if gf is not None else None
    origin = gf.release if entry is not None and gf is not None else None
    return GoLive(not missing, tuple(missing), sets, entry, origin)


# Where dbt writes its record of a build (run_results.json and manifest.json), under the checkout (#409).
DBT_TARGET = Path("transform") / "target"


def _is_build_record(target: Path) -> bool:
    """Whether `target` holds the record of a `dbt build`: a compile, docs or test run writes the same files, and
    says nothing about which models built. A record that can't be read is one (judge_models judges nothing built)."""
    if not ((target / "run_results.json").is_file() and (target / "manifest.json").is_file()):
        return False
    try:
        args = json.loads((target / "run_results.json").read_text(encoding="utf-8")).get("args") or {}
    except (OSError, ValueError, AttributeError):
        return True
    return str(args.get("which", "build")) == "build"


def missing_models(ds: Dataset, root: Path, cfg: Config, target: Path | None = None) -> list[str]:
    """The dbt layers the config requires that this dataset lacks, in plain words.

    With a dbt build's record (`target`, default transform/target under `root`), each layer's model (named by its
    path's file name, so a model moved into a subfolder still counts) must have built with status success, and every
    test attached to it must have passed or warned (#409): a model that failed, was skipped or left out of the run,
    or whose test failed or was excluded, is missing. With no record, only the model files are checked, as a run in
    a checkout that hasn't built transform/ can't judge more."""
    paths = cfg.model_paths(ds.id)
    out = [
        f"no {layer} model ({path.as_posix()})"
        for layer, path in paths.items()
        if not (root / path).is_file()
    ]
    record = (root / DBT_TARGET) if target is None else target
    if not _is_build_record(record):
        return out
    judged = judge_models(record)
    for layer, path in paths.items():
        if (root / path).is_file() and (why := judged.get(path.stem, "was not in the judged dbt build")):
            out.append(f"the {layer} model {path.stem} {why}")
    return out


def _model_status(got: str | None) -> str:
    """One model's dbt status in plain words: "" when it built."""
    if got == "success":
        return ""
    return "was not in the judged dbt build" if got is None else f"did not build ({got})"


def _blame(out: dict[str, str], nodes: Mapping[str, Any], test: Mapping[str, Any], got: str | None) -> None:
    """A test that didn't pass, or didn't run, marks each model it tests that had built (the first reason kept)."""
    why = f"has a test that {'was not run' if got is None else f'did not pass ({got})'}: {test.get('name')}"
    for model in (test.get("depends_on") or {}).get("nodes") or []:
        name = str((nodes.get(model) or {}).get("name") or "")
        if out.get(name) == "":
            out[name] = why


def judge_models(target: Path) -> dict[str, str]:
    """Each model in one dbt build's record (target/run_results.json and manifest.json), by name: "" when it built
    and every test attached to it passed or warned, else why not, in plain words."""
    try:
        results = json.loads((target / "run_results.json").read_text(encoding="utf-8"))
        manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}  # an unreadable record judges nothing as built: every layer reads as missing
    status = {str(r.get("unique_id")): str(r.get("status")) for r in results.get("results") or []}
    nodes: dict[str, Any] = manifest.get("nodes") or {}
    out = {
        str(node.get("name")): _model_status(status.get(uid))
        for uid, node in nodes.items()
        if node.get("resource_type") == "model"
    }
    for uid, node in nodes.items():
        got = status.get(uid)
        if node.get("resource_type") == "test" and got not in ("pass", "warn"):
            _blame(out, nodes, node, got)
    return out


def at_release(ds: Dataset, root: Path) -> GoLive:
    """Readiness as a release judges it: what every reader checks (ds.golive), plus the model files."""
    g = ds.golive
    try:
        cfg = load_config(root)
    except GoLiveError:
        missing = [*g.missing, *([] if UNREADABLE in g.missing else [UNREADABLE])]
        return GoLive(False, tuple(missing), g.passing_sets)
    missing = [*g.missing, *missing_models(ds, root, cfg)]
    return GoLive(not missing, tuple(missing), g.passing_sets, g.grandfathered, g.grandfathered_from)


def stamp(ds: Dataset, ready: GoLive) -> dict[str, Any]:
    """What a release manifest records for one source: whether it went live, and what made it ready or why not. A
    grandfathered source names the earlier release it was carried from and the contract text that release was
    built with."""
    out: dict[str, Any] = {
        "ready": ready.ready,
        "status": ready.status,
        "contract_sha256": ds.contract_sha256,
        "question_sets": list(ready.passing_sets),
        "missing": list(ready.missing),
    }
    if ready.status == "grandfathered" and ready.grandfathered is not None:
        out["contract_sha256"] = ready.grandfathered.contract_sha256
        out["carried_from"] = ready.grandfathered_from
    return out


def grandfathered_match(ds: Dataset, source_manifest: Mapping[str, Any], files: Mapping[str, Any]) -> bool:
    """This release's source is exactly what the maintainer kept: the same contract version, snapshot and data
    file, and the same contract text when the release names one (releases before 26 Nov 2026 name none). Only then
    is it read without the contract-version check (the earlier release is served as it was).
    It holds after the dataset passes too, while the config still lists it, so a release made before it passed
    keeps serving until the next one publishes it from the lake."""
    gf = ds.golive.grandfathered
    if gf is None:
        return False
    contract = source_manifest.get("contract") or {}
    snapshot = source_manifest.get("snapshot") or {}
    from health_data_registry.publish import data_path  # publish imports this module

    data = files.get(data_path(ds.id)) or {}
    text = contract.get("sha256")
    return (
        contract.get("version") == gf.contract_version
        and (text is None or text == gf.contract_sha256)
        and snapshot.get("snapshot_id") == gf.snapshot_id
        and data.get("sha256") == gf.data_sha256
    )


# ---------------------------------------------------------------------------------------------- writing


def read_log(ops: Path) -> tuple[Run, ...]:
    """The log as written: <ops>/readiness/<seq>.json, numbered from 1 with no gap."""
    folder = ops / LOG_DIR
    if not folder.is_dir():
        return ()
    found: list[Run] = []
    names = sorted(p.name for p in folder.iterdir() if not p.name.startswith("."))
    for i, name in enumerate(names, start=1):
        m = _EVENT_FILE.fullmatch(name)
        if not m or int(m[1]) != i:
            raise GoLiveError(
                f"the go-live run log at {folder} holds {name} where run {i} should be. {RESTORE_LOG}."
            )
        try:
            doc = json.loads((folder / name).read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise GoLiveError(f"go-live run log file {name} can't be read. {RESTORE_LOG}.") from e
        found.append(_run_from(doc, f"go-live run log file {name}"))
    if bad := check_log(found):
        raise GoLiveError("the go-live run log breaks a rule: " + "; ".join(bad))
    return tuple(found)


def record(ops: Path, doc: Mapping[str, Any], *, exported: Iterable[Run] = ()) -> Run:
    """Add one run (a record eval/golive.py wrote, without its seq) to the log; returns it. Refused, writing
    nothing, when it breaks a rule or its question set was used before (in this log or the export)."""
    if not isinstance(doc, Mapping) or set(doc) != set(FIELDS) - {"seq"}:
        raise GoLiveError(f"a run record has exactly the fields {', '.join(f for f in FIELDS if f != 'seq')}")
    runs = read_log(ops)
    before = tuple(exported)
    # The log must already hold every exported run, in order (the check write_export makes), or this run would be
    # numbered against a log that is behind and use up its question set with no way into the export.
    if len(runs) < len(before) or any(a != b for a, b in zip(before, runs, strict=False)):
        raise GoLiveError(
            f"this machine's go-live run log holds {len(runs)} runs that don't match the {len(before)} runs already "
            f"exported, so nothing was recorded and the question set is still unused. {RESTORE_LOG} first."
        )
    run = _run_from({**doc, "seq": len(runs) + 1}, "the run record")
    if bad := check_run(run):
        raise GoLiveError("; ".join(bad))
    for earlier in runs:
        if earlier.set_sha256 == run.set_sha256:
            raise GoLiveError(
                f"question set {run.set_sha256[:12]}... was already used (run {earlier.seq}); a set is used once. "
                "Write and seal a new set."
            )
    try:
        decisions._put_once(ops / LOG_DIR / f"{run.seq:08d}.json", run.to_json() + "\n")
    except FileExistsError as e:
        raise GoLiveError(
            f"another run was recorded as run {run.seq} at the same moment; run the command again"
        ) from e
    return run


def export_text(runs: Iterable[Run]) -> str:
    return "".join(r.to_json() + "\n" for r in runs)


def write_export(directory: Path, runs: Sequence[Run], contract_version: str) -> dict[str, Any]:
    """Write the complete export (runs, then the manifest that names their sha256), from a log that holds every
    run the export already has."""
    found = read_export(directory)
    before = parse_runs(found[0]) if found else ()
    if len(runs) < len(before) or any(a != b for a, b in zip(before, runs, strict=False)):
        raise GoLiveError(
            f"the export at {directory} holds {len(before)} runs that this machine's log doesn't match; nothing was "
            f"written. {RESTORE_LOG} first."
        )
    if bad := check_log(runs):
        raise GoLiveError("; ".join(bad))
    text = export_text(runs)
    manifest = {
        "export": EXPORT_ID,
        "contract": str(EXPORT_CONTRACT),
        "contract_version": contract_version,
        "events": len(runs),
        "last_seq": runs[-1].seq if runs else 0,
        "sha256": decisions.sha256_text(text),
    }
    decisions._replace(directory / EVENTS_FILE, text)
    decisions._replace(directory / MANIFEST_FILE, json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return manifest


def now_utc() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def contract_version(root: Path) -> str:
    """The export contract's version, written into each export manifest."""
    from health_data_registry.registry import load_yaml  # registry imports this module

    doc = load_yaml((root / EXPORT_CONTRACT).read_text(encoding="utf-8")) or {}
    return str(doc.get("version", ""))


# The sealed sets' registrations (sha256 only, never a question): beside the run export, so the CI bot's pull request
# that adds runs and the sets they used changes this one folder and nothing else.
SETS_FILE = EXPORT_DIR / "sets.jsonl"


def sets_problems(root: Path) -> list[str]:
    """Every recorded run's question set must be registered (control_plane/readiness_runs/sets.jsonl, written when the set was
    sealed) for the same dataset and contract text, with as many questions as the run asked. Only a checkout has
    eval/; without it there is nothing to compare."""
    try:
        runs = load_export(root).runs
    except GoLiveError as e:
        return [str(e)]
    path = root / SETS_FILE
    if not path.is_file():
        return (
            [f"{SETS_FILE} is missing, so the {len(runs)} recorded runs can't be checked"]
            if runs and (root / "eval").is_dir()
            else []
        )
    sets: dict[str, Mapping[str, Any]] = {}
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            doc = json.loads(line)
        except ValueError:
            return [f"{SETS_FILE}, line {n}: not JSON"]
        if not isinstance(doc, Mapping) or not _SHA256.fullmatch(str(doc.get("set_sha256", ""))):
            return [f"{SETS_FILE}, line {n}: a set entry names its set_sha256"]
        if doc["set_sha256"] in sets:
            return [f"{SETS_FILE}, line {n}: set {str(doc['set_sha256'])[:12]}... is registered twice"]
        sets[str(doc["set_sha256"])] = doc
    out = []
    for r in runs:
        s = sets.get(r.set_sha256)
        if s is None:
            out.append(
                f"go-live run {r.seq} used question set {r.set_sha256[:12]}..., which {SETS_FILE} doesn't register"
            )
        elif (s.get("dataset_id"), s.get("contract_sha256"), s.get("questions")) != (
            r.dataset_id,
            r.contract_sha256,
            r.questions,
        ):
            out.append(
                f"go-live run {r.seq} doesn't match its question set's registration (dataset, contract text or "
                "number of questions)"
            )
    return out


def copy_words(ref: str | None) -> str:
    """A kept release named for a physician by its date ("the copy published on 25 Nov 2026"), never by its tag or
    URL (hard rule 17); a ref with no valid date is "an earlier published copy"."""
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", (ref or "").rpartition("@")[2])
    try:
        day = date(int(m[1]), int(m[2]), int(m[3])) if m else None
    except ValueError:
        day = None
    return f"the copy published on {day.day} {day:%b %Y}" if day else "an earlier published copy"


def kept_note(ds: Dataset) -> str:
    """The note every answer from a grandfathered source carries, in a physician's words: the copy's date, never a
    release tag or a contract version (hard rule 17; both stay in the provenance line, which is never quoted)."""
    copy = copy_words(ds.golive.grandfathered_from)
    if ds.golive.ready:
        return (
            f"This source has passed the go-live checks; these numbers are still served from {copy}, read the way "
            "they were read then, so a figure quoted from them may change at the next update."
        )
    # CHECKS_PENDING says the rest beside it (registry.standing_notes).
    return (
        f"These numbers are served from {copy}, read the way they were read then, so a figure quoted from them may "
        "change at the next update."
    )
