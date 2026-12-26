"""The workflows in helpers.py are the one source for the MCP prompts, docs/helpers.md and the template's skills."""

from __future__ import annotations

import ast
import asyncio
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

from health_data_registry import helpers
from health_data_registry.query import Engine
from health_data_registry.registry import Registry
from health_data_registry.server import build_server
from tests.workflows_helpers import asks_for_patient_details, frontmatter

ROOT = Path(__file__).resolve().parents[1]
SKILL_KEYS = {"name", "description", "argument-hint"}


def test_generated_files_match_the_workflows() -> None:
    files = helpers.generated_files()
    for rel, text in files.items():
        path = ROOT / rel
        assert path.is_file(), f"{rel} is missing: run make docs"
        assert path.read_text(encoding="utf-8") == text, f"{rel} drifted: run make docs"
    on_disk = {p.name for p in (ROOT / helpers.SKILLS_DIR).iterdir()}
    assert on_disk == {w.name for w in helpers.SKILLS}, "stale skill folders: run make docs"


def test_the_six_story_skills_and_the_kept_helpers() -> None:
    assert [w.name for w in helpers.SKILLS] == [
        "start-here", "research-story", "scope-an-area", "find-opportunities", "refine-hypothesis",
        "build-story", "write-up-a-case", "choose-format", "help-me-fix-it",
    ]  # fmt: skip
    assert {w.name for w in helpers.WORKFLOWS} - {w.name for w in helpers.SKILLS} == {
        "walk-me-through-install",
        "set-up-my-project",
    }
    assert helpers.get("set_up_my_project") is helpers.get("set-up-my-project")
    with pytest.raises(KeyError):
        helpers.get("spot_a_pattern")
    arts = {w.name: w.artifact for w in helpers.WORKFLOWS}
    assert arts["refine-hypothesis"] == "hypothesis_card"
    assert arts["find-opportunities"] == "opportunity_brief"
    assert arts["build-story"] == "pitch"


def test_every_named_tool_exists_or_is_coming(registry: Registry, lake: Path) -> None:
    s = build_server(registry, Engine(registry=registry, lake=lake))
    served = {t.name for t in asyncio.run(s.list_tools())}
    assert not helpers.COMING_TOOLS & served, "a coming tool has arrived: take it off COMING_TOOLS"
    for w in helpers.WORKFLOWS:
        for step in w.steps:
            for tool in step.tools:
                assert tool in served | helpers.COMING_TOOLS, (w.name, tool)
                assert tool in step.text, f"{w.name}: step names {tool} in tools but not in its words"
                if tool in helpers.COMING_TOOLS:
                    assert "coming" in step.text, f"{w.name}: say plainly that {tool} is coming"
        for word in re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", w.skill_body()):
            assert word in served | helpers.COMING_TOOLS, f"{w.name} mentions {word}, not a tool"
    assert helpers.get("find-opportunities").tools[0] == "find_research_opportunities"


@pytest.mark.parametrize("w", helpers.SKILLS, ids=lambda w: w.name)
def test_skill_frontmatter_is_valid(w: helpers.Workflow) -> None:
    data, body = frontmatter(helpers.skill_md(w))
    assert set(data) <= SKILL_KEYS and {"name", "description"} <= set(data)
    name, desc = data["name"], data["description"]
    assert isinstance(name, str) and isinstance(desc, str)
    assert name == w.name and re.fullmatch(r"[a-z0-9-]{1,64}", name)
    assert "anthropic" not in name and "claude" not in name
    assert 0 < len(desc) <= 1024 and "<" not in desc and ">" not in desc
    if w.argument_hint:
        assert data["argument-hint"] == w.argument_hint
    else:
        assert "argument-hint" not in data
    assert ("$ARGUMENTS" in body) == bool(w.args)
    assert body.count("\n") < 500


@pytest.mark.parametrize("w", helpers.WORKFLOWS, ids=lambda w: w.name)
def test_no_workflow_asks_for_patient_details(w: helpers.Workflow) -> None:
    for text in (w.render(), w.skill_body(), w.description):
        assert asks_for_patient_details(text) == [], w.name


def test_patient_check_catches_a_request() -> None:
    assert asks_for_patient_details("Now tell me about your patient. Then go on.")
    assert asks_for_patient_details("Paste the chart here.")
    assert not asks_for_patient_details("Never paste patient details.")


def test_rules_end_every_skill() -> None:
    for w in helpers.SKILLS:
        assert w.rules and helpers.skill_md(w).rstrip().endswith(helpers.RULES), w.name
    assert helpers.RULES in helpers.markdown()


def test_render_fills_or_marks_the_argument() -> None:
    w = helpers.get("refine-hypothesis")
    assert "My idea: [idea]." in w.render()
    assert "My idea: x." in w.render(idea="x")
    assert w.tools == ("get_series", "get_aligned_with_gbd", "find_prior_work", "list_caveats")
    assert (
        helpers.get("help-me-fix-it")
        .render(what_i_see="a red box")
        .startswith("Something isn't working. What I see: a red box")
    )
    plain = helpers.get("set-up-my-project").render()
    assert helpers.RULES not in plain and "\n\n" not in plain.split("Help me set up")[1][:20]


@pytest.mark.parametrize(
    ("kw", "msg"),
    [
        ({"name": "Bad_Name"}, "lowercase"),
        ({"name": "a--b"}, "lowercase"),
        ({"args": ("a", "b")}, "one free-text"),
        ({"rules": False}, "RULES"),
    ],
)
def test_workflow_rejects_bad_records(kw: dict[str, object], msg: str) -> None:
    base: dict[str, object] = {
        "name": "ok",
        "title": "t",
        "description": "d",
        "argument_hint": "",
        "intro": "i",
        "steps": (),
    }
    with pytest.raises(ValueError, match=msg):
        helpers.Workflow(**{**base, **kw})  # type: ignore[arg-type]


def test_refine_hypothesis_keeps_a_portable_search_log() -> None:
    # Issue #907: the client keeps the log (the server logs no query); every search is a row, a failed or
    # unconnected one included, so a gap can't pass for "nothing found".
    body = helpers.get("refine-hypothesis").skill_body()
    for words in ("search log", "one row per search", "the date", "the exact search words and filters",
                  "conferences and years it searched", "how many results", "tool isn't connected", "DOI or PMID",
                  "conference, year and abstract number", "only once", "may be the same study", "isn't another study",
                  "patient information", "passwords", "abstract text"):  # fmt: skip
        assert words in body, words
    assert "search log" in helpers.ARTIFACT_TEXT["hypothesis_card"]


def test_refine_hypothesis_lays_out_studies_and_disagreements() -> None:
    # Issue #907: a matrix of the closest studies and a table of why two sources may disagree, with #902's three
    # labels; facility and reporting-area counts stay apart, and a broader GBD cause is background only.
    body = helpers.get("refine-hypothesis").skill_body()
    for words in ("come closest to my question", "population", "case definition", "reporting period", "units",
                  "how cases were found", "observed or modelled", "the same underlying data",
                  '"background only"', '"not yet known whether these measure the same thing"',
                  '"possibly comparable"', "hospitals or other facilities",
                  "whole reporting area", "broader GBD cause or pathogen group", "never as its equal",
                  "never add one to the other", "Don't call either one wrong", "a possibility", "primary source"):  # fmt: skip
        assert words in body, words
    # The card keeps both tables; the label rules say which wins ("background only" first, then "not yet known").
    card = helpers.ARTIFACT_TEXT["hypothesis_card"]
    assert "closest-studies table" in card and "disagreement table" in card
    assert (
        body.index('"background only"')
        < body.index('"not yet known whether these measure the same thing"')
        < body.index('"possibly comparable"')
    )
    # The labels a doctor reads are plain phrases, never code words.
    for code in ("context only", "unresolved:", "comparable candidate"):
        assert code not in body.casefold(), code
    assert "word for word" in body
    assert "Candida" not in body


def test_pull_request_fuzzing_starts_for_every_module_a_harness_can_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """cflite_pr.yml starts only for the modules fuzz/fuzz_*.py import and everything those import, however
    indirectly. A list that misses one would let a change to fuzzed code merge unfuzzed; one that keeps a module no
    harness reaches only wastes a run. So the list must equal the import graph's closure, exactly.

    The graph sees static imports and module names written as literals. It can't follow a name built at run time,
    so a reached module that calls importlib.import_module with anything but a literal fails this test until it is
    named in DYNAMIC below, with why its targets are or aren't listed. A reached module outside src/ (other than
    the two package markers the graph picks up from strings) fails it too, rather than being dropped."""
    import importlib.util
    import re as _re
    import sys

    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location("mutate_changed", ROOT / "scripts" / "mutate_changed.py")
    assert spec and spec.loader
    mc = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "mutate_changed", mc)
    spec.loader.exec_module(mc)

    files, deps = mc.import_graph(ROOT)
    harnesses = sorted(n for n in files if n.startswith("fuzz.fuzz_"))
    assert harnesses, "no harness found in fuzz/"
    todo = [d for h in harnesses for d in deps[h]]
    seen = set(todo)
    while todo:
        for d in deps.get(todo.pop(), ()):
            if d not in seen:
                seen.add(d)
                todo.append(d)
    paths_reached = {files[n].as_posix() for n in seen}
    # golive.py and transform_gen.py name the eval/ and tests/ packages in strings; nothing in a harness runs them.
    markers = {"eval/__init__.py", "tests/__init__.py"}
    outside = sorted(p for p in paths_reached - markers if not p.startswith(("src/", "fuzz/")))
    assert not outside, f"a harness reaches code outside src/: list it in cflite_pr.yml and here: {outside}"
    reached = {p for p in paths_reached if p.startswith("src/")}

    # Each reached module that imports by a name built at run time, and why the list is still complete.
    dynamic = {
        # _lazy() loads an adapter type by name for adapters.TYPES. No harness dispatches through TYPES (and the
        # fuzz build can't bundle those modules either), so the lazily loaded adapters are rightly not listed.
        "src/health_data_registry/adapters/_types.py",
        # import_module(BROWSER_MODULE): a constant naming browser_fetch, which the graph reads and the list has.
        "src/health_data_registry/sitemaps.py",
    }
    call = _re.compile(r"import_module\((?![\"'])")
    found = {p for p in reached if call.search((ROOT / p).read_text(encoding="utf-8"))}
    assert found == dynamic, (
        f"fuzzed modules that import by a run-time name changed: new {sorted(found - dynamic)}, "
        f"gone {sorted(dynamic - found)}. List what they can load in cflite_pr.yml, then update this test."
    )

    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "cflite_pr.yml").read_text(encoding="utf-8"))
    paths = workflow[True]["pull_request"]["paths"]  # PyYAML reads the key `on` as True
    listed = {p for p in paths if p.startswith("src/")}
    assert all("*" not in p for p in listed), "list each fuzzed module by its file, not with a pattern"
    assert listed == reached, (
        f"cflite_pr.yml's paths and the harnesses' imports disagree. Add: {sorted(reached - listed)}. "
        f"Remove: {sorted(listed - reached)}"
    )
    # The harnesses, the builder and the workflow itself still start a run.
    assert {"fuzz/**", ".clusterfuzzlite/**", ".dockerignore", ".github/workflows/cflite_pr.yml"} <= set(
        paths
    )


def _on_load(body: list[ast.stmt]) -> Iterator[ast.stmt]:
    """The statements that run when a module loads: not a function's or a class's body, nor a TYPE_CHECKING block."""
    for node in body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            continue
        if isinstance(node, ast.If) and "TYPE_CHECKING" in ast.unparse(node.test):
            continue
        yield node
        for block in ("body", "orelse", "finalbody", "handlers"):
            yield from _on_load(getattr(node, block, []))


def _names(node: ast.stmt) -> list[str]:
    if isinstance(node, ast.Import):
        return [a.name for a in node.names]
    if isinstance(node, ast.ImportFrom) and node.module:
        return [node.module, *(f"{node.module}.{a.name}" for a in node.names)]
    return []


def _src_imports(path: Path) -> Iterator[Path]:
    """The src/ files a module imports as it loads."""
    for node in _on_load(ast.parse(path.read_text(encoding="utf-8")).body):
        for name in _names(node):
            base = (ROOT / "src").joinpath(*name.split("."))
            yield from (p for p in (base.with_suffix(".py"), base / "__init__.py") if p.is_file())


def test_what_a_harness_imports_on_load_compiles_on_the_fuzz_images_python() -> None:
    """PyInstaller on the fuzz image's Python 3.11 leaves out a module it can't compile, and the harness then fails
    at startup. So a module a harness imports when it loads (not inside a function) keeps to 3.11's grammar."""
    todo = [m for harness in sorted((ROOT / "fuzz").glob("fuzz_*.py")) for m in _src_imports(harness)]
    seen: set[Path] = set()
    while todo:
        path = todo.pop()
        if path not in seen:
            seen.add(path)
            ast.parse(path.read_text(encoding="utf-8"), str(path), feature_version=(3, 11))
            todo.extend(_src_imports(path))
    assert ROOT / "src" / "health_data_registry" / "sitemaps.py" in seen


def test_a_failed_weekly_fuzzing_run_files_an_issue() -> None:
    """cflite_batch.yml: a failed run on main opens or comments on one issue (#1047), and only that job may write
    issues; the fuzzing itself keeps its read-only token."""
    workflow = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "cflite_batch.yml").read_text(encoding="utf-8")
    )
    assert workflow["permissions"] == {"contents": "read"}
    jobs = workflow["jobs"]
    assert "issues" not in jobs["fuzz"]["permissions"]
    report = jobs["report"]
    assert report["needs"] == "fuzz"
    assert report["if"] == "${{ failure() && github.ref == 'refs/heads/main' }}"
    assert report["permissions"] == {"actions": "read", "contents": "read", "issues": "write"}
    checkout, step = report["steps"]
    assert checkout["with"]["sparse-checkout"] == "scripts/alert_issue.sh"
    assert step["env"]["TITLE"] == "Weekly fuzzing failed"
    assert "scripts/alert_issue.sh " in step["run"]


def test_branch_hygiene_installs_only_pyyaml_from_the_lock() -> None:
    """branch-hygiene.yml's jobs hold contents: write, so each installs the locked hygiene group alone, never the
    whole project (#134)."""
    import tomllib

    workflow = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "branch-hygiene.yml").read_text(encoding="utf-8")
    )
    installs = [
        step["run"]
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        if "uv sync" in str(step.get("run", ""))
    ]
    assert installs and all(
        run == "uv sync --locked --only-group hygiene --no-install-project" for run in installs
    ), installs
    groups = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["dependency-groups"]
    assert groups["hygiene"] == ["pyyaml>=6"]


def test_dependabot_cools_down_where_it_can_and_keeps_the_space_on_its_python() -> None:
    """A 7-day cooldown on every ecosystem whose registry gives a publication date (#304); the Space's Python moves
    only with requires-python and the lock, never by a Dependabot minor or major bump (#355)."""
    config = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    by_dir = {(u["package-ecosystem"], u["directory"]): u for u in config["updates"]}
    for key in (("github-actions", "/"), ("uv", "/"), ("docker", "/space")):
        assert by_dir[key]["cooldown"] == {"default-days": 7}, key
    assert "cooldown" not in by_dir[("docker", "/.clusterfuzzlite")]  # gcr.io gives no publication date
    assert {
        "dependency-name": "python",
        "update-types": ["version-update:semver-major", "version-update:semver-minor"],
    } in by_dir[("docker", "/space")]["ignore"]
    dockerfile = (ROOT / ".clusterfuzzlite" / "Dockerfile").read_text(encoding="utf-8")
    assert "base-builder-python:ubuntu-24-04@sha256:" in dockerfile  # the channel it tracks, and the digest


# The repository's triage labels (CONTRIBUTING.md, "Issues"), as they exist on GitHub. A label a workflow names that
# does not exist makes `gh issue create` fail, so a new one is created on GitHub first, then added here.
TRIAGE_TYPES = {f"type: {t}" for t in ("bug", "ci", "data", "docs", "security", "enhancement", "question")}
AREAS = ("accessibility", "analysis", "ci", "contracts", "control-plane", "data", "dbt", "eval", "hosted")
TRIAGE_AREAS = {
    f"area: {a}" for a in (*AREAS, "places", "refresh", "routing", "security", "tools", "transform")
}
TRIAGE_PRIORITIES = {f"priority: p{n}" for n in range(4)}
# Opened by a workflow but kept out of triage on purpose: an append-only record, not a work item.
UNTRIAGED_ISSUES = {("sealed-test.yml", "Sealed TEST use log")}


def _issue_labels(env: dict[str, str], run: str) -> list[set[str]]:
    """Each label set a step can open an issue with: its LABELS env, a LABELS="..." it assigns, or labels[]= fields."""
    sets = [set(env["LABELS"].split(","))] if "LABELS" in env else []
    sets += [set(m.split(",")) for m in re.findall(r'^\s*LABELS="([^"$]+)"$', run, re.M)]
    fields = set(re.findall(r'-f "labels\[\]=([^"$]+)"', run))
    return sets + ([fields] if fields else [])


def _is_triaged(labels: set[str]) -> bool:
    known = TRIAGE_TYPES | TRIAGE_AREAS | TRIAGE_PRIORITIES | {"needs-triage"}
    full = bool(labels & TRIAGE_TYPES) and bool(labels & TRIAGE_AREAS) and bool(labels & TRIAGE_PRIORITIES)
    return labels <= known and (full or "needs-triage" in labels)


def test_every_issue_a_workflow_opens_carries_its_triage_labels() -> None:
    """GitHub starts no issue-triage.yml run for an issue opened with GITHUB_TOKEN (#343), so every issue a workflow
    opens names a type, an area and a priority (or needs-triage) itself, from labels that exist."""
    opened = 0
    for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job_id, job in workflow["jobs"].items():
            for step in job.get("steps", []):
                run, env = step.get("run", ""), step.get("env", {})
                creates = run.count("gh issue create")
                alerts = len(re.findall(r"^\s*scripts/alert_issue\.sh ", run, re.M))  # it labels with $LABELS
                posts = re.findall(r'gh api "repos/\$GITHUB_REPOSITORY/issues" -f title="\$(\w+)"', run)
                if not creates and not alerts and not posts:
                    continue
                titles = {m for m in re.findall(r'title="([^"$]+)"', run)} | {env.get("TITLE", "")}
                if any((path.name, t) in UNTRIAGED_ISSUES for t in titles):
                    continue
                where = (path.name, job_id, step.get("name"))
                assert run.count('--label "$LABELS"') == creates, where
                label_sets = _issue_labels(env, run)
                assert label_sets, where
                assert all(_is_triaged(s) for s in label_sets), (where, label_sets)
                opened += creates + alerts + len(posts)
    assert opened >= 8  # the sweep found the workflows' issue steps


def test_refresh_raw_job_requires_verify() -> None:
    """refresh.yml's raw job touches HF tokens and must not run on an unverified commit."""
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "refresh.yml").read_text(encoding="utf-8"))
    raw = workflow["jobs"]["raw"]
    needs = raw.get("needs", [])
    assert "verify" in ([needs] if isinstance(needs, str) else needs)
    assert "needs.verify.result == 'success'" in str(raw.get("if", ""))


_HF_SECRET = re.compile(r"secrets(\.|\[['\"])HF_(CRAWL_|HANDOFF_READ_)?TOKEN\b")
# Jobs that still read the token outside an environment (#62). Remove each as it moves: the list only shrinks.
_NOT_MOVED = {
    ("crawl-croi.yml", "crawl"),
    ("crawl-doi.yml", "harvest"),
    ("crawl-report.yml", "read"),
    ("document-watch.yml", "watch"),
    ("fill-dashboards.yml", "fill"),
    ("fill-private.yml", "fill"),
    ("keep-live.yml", "keep"),
    ("sitemaps.yml", "snapshot"),
    # refresh.yml's fetch job calls this file, where its steps now are: one job, moved with refresh.yml's others.
    ("fetch-sources.yml", "fetch"),
    *(("refresh.yml", job) for job in ("fetch", "last-good", "raw", "notes", "transform", "clear")),
}


def _strings(node: object) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict | list):
        for child in node.values() if isinstance(node, dict) else node:
            yield from _strings(child)


def test_every_job_reading_the_hf_token_names_an_environment() -> None:
    """A repository secret can be read from any branch, so a job that reads the Hugging Face token names an
    environment, unless it is listed as not moved yet. A listed job that has moved fails too."""
    bare = set()
    for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert not any(_HF_SECRET.search(s) for s in _strings(workflow.get("env", {}))), path.name
        for job_id, job in workflow["jobs"].items():
            if not any(_HF_SECRET.search(s) for s in _strings(job)):
                continue
            if environment := job.get("environment"):
                # A misspelled name would make GitHub create a new environment with no rules.
                assert environment in ("crawl", "space", "hub-publish"), (path.name, job_id)
            else:
                bare.add((path.name, job_id))
    assert bare == _NOT_MOVED, (sorted(bare - _NOT_MOVED), sorted(_NOT_MOVED - bare))
