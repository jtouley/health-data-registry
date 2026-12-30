"""The build manifest (ADR 0017 section 2): one versioned, immutable file naming everything a transform build read.

A build is one `dbt build` of the transform project. It has two steps, so dbt never resolves `LATEST` itself:

    pin       `pin-build` (before dbt runs): resolves each stored source's LATEST pointer once and writes the
              build's pinned part to transform/target/build-pin.json. The dbt_raw plugin reads only the loads the
              pin names (HDR_BUILD_PIN) and refuses a records file whose sha256 no longer matches.
    run       dbt, with HDR_BUILD_PIN naming the pin and DBT_ENV_CUSTOM_ENV_HDR_BUILD_ID its build id. The plugin
              refuses to run when that id is not the pin's, and dbt writes it into its run record (metadata.env),
              so the gate can tell a pinned run from one that read LATEST.
    record    `gate` (after dbt runs): re-derives the pin from its own checkout, lake and installed engines and
              holds the release unless it matches, judges dbt's run record, and on a pass writes
              builds/<build_id>/build.json with the pinned part and the quality gate's verdict and points
              builds/LATEST at it. A hold writes no build manifest (only the gate's run log, ops/builds.jsonl,
              records it) and removes builds/LATEST, so a release can't be published from an earlier pass.

The pinned part, which alone decides the build id ("build-" + the sha256 of its canonical JSON, keys sorted):

    manifest_version  the layout of this file (MANIFEST_VERSION)
    inputs            per stored source: the snapshot id LATEST named, its raw sha256s (in the snapshot manifest's
                      order), whether it is a partial sample, and the records file dbt read with its sha256 (null
                      when dbt read nothing: no load, a partial sample, or no kept records). With
                      `pin-build --live-only-fixtures` (`make transform`, on CI's synthetic fixture lake only), the
                      live-only sources' synthetic loads too, so their models can be built and tested; such a build
                      is run with dbt vars on its command line, which the gate always holds. With
                      `pin-build --private-tier`, each private-tier source's local private store too (snapshot_id
                      and records null, and under private_store the store version and each complete partition
                      file with its sha256 and row count), for a build that turns the private tier on; that build
                      is also run with dbt vars, and is never released
    control_plane     each control-plane export dbt reads, with the sha256 its manifest names (null when there is
                      none); the plugin refuses an export whose sha256 is not the pinned one
    contracts         id, version, path and sha256 of each source contract and each model contract
    semantic          version, path and sha256 of each stored source's semantic model
    transform         path -> sha256 of every file of the dbt project (generated staging included). dbt's
                      installed packages (dbt_packages/) are not hashed here: `make transform` and the weekly job
                      check them against transform/package-digests.yml (scripts/dbt_packages.py) before dbt runs,
                      and that file, with packages.yml and package-lock.yml, is hashed here
    code              the git commit, the sha256 of uv.lock, and for uncommitted changes the sha256 of the diff of
                      tracked files plus the untracked, not-ignored files (null for a clean checkout)
    engines           Python, dbt-core, dbt-duckdb and DuckDB versions, as installed where dbt ran; the gate
                      compares dbt-core, dbt-duckdb and DuckDB with its own (the publish job installs the same
                      uv.lock), so only the Python patch version is taken from the pin unchecked
    vars              the dbt vars in transform/dbt_project.yml (the gate holds a run given --vars on the command
                      line, since they would not be pinned)

The same inputs give the same id and the same bytes, whenever and wherever the build runs: there is no clock, host
or thread count in the file. Those, with dbt's run id, go to the gate's run log (ops/builds.jsonl). The verdict
lists each test by dbt's unique id, never by position, and carries no free-text error (dbt's messages can name
paths).

A build directory is written once: build.json is made read-only and linked into place, so it is never rewritten.
Only a pass is written, so a hold from a run that failed for a passing reason (dbt stopped early, a flaky test)
never blocks a later run of the same inputs. A second pass of the same build that reaches a different verdict is
refused, not recorded: the same inputs must give the same result.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import platform
import re
from collections.abc import Callable, Mapping, Sequence
from importlib import metadata
from pathlib import Path
from typing import Any

from health_data_registry.sql_quoting import quote_ident

MANIFEST_VERSION = 1
PIN_FILE = "build-pin.json"
MANIFEST_FILE = "build.json"
# The content digest of the tables the build wrote (output_digest), written beside the pin and dbt's run record by
# `digest-build` after dbt runs; the gate records it in build.json and checks it again at confirm (#538, #271).
OUTPUTS_FILE = "build-outputs.json"
OUTPUTS_VERSION = 1
BUILDS = "builds"
LATEST = "LATEST"
DBT_PROJECT = Path("transform/dbt_project.yml")
TRANSFORM = Path("transform")
# dbt's own output and per-user files in transform/: never an input (transform/.gitignore).
TRANSFORM_SKIP = frozenset({"target", "dbt_packages", "logs", ".user.yml"})
PINNED_KEYS = (
    "manifest_version",
    "inputs",
    "control_plane",
    "contracts",
    "semantic",
    "transform",
    "code",
    "engines",
    "vars",
)
BUILD_ID = re.compile(r"build-[0-9a-f]{64}")
SNAPSHOT_ID = re.compile(r"\d{8}T\d{6}Z-[0-9a-f]{12}")
SHA256 = re.compile(r"[0-9a-f]{64}")
COMMIT = re.compile(r"[0-9a-f]{40}")
VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+!_-]{0,63}")
ENGINES = ("dbt-core", "dbt-duckdb", "duckdb")
ENGINE_KEYS = ("python", *ENGINES)
# dbt writes every DBT_ENV_CUSTOM_ENV_<name> variable into its run record's metadata.env as <name>: the build id
# set there is the run's own evidence of the pin it read (dbt_raw checks it against the pin it reads).
BUILD_ID_ENV = "HDR_BUILD_ID"


class BuildManifestError(ValueError):
    """A pin or build manifest can't be made or read; the message says why in plain words."""


class BuildManifestConflict(BuildManifestError):
    """builds/<build_id>/build.json already holds different bytes: the same inputs gave a different result."""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def canonical(doc: Any) -> bytes:
    """The bytes the build id hashes: JSON with sorted keys and no spaces."""
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def build_id_of(pinned: Mapping[str, Any]) -> str:
    """The same pinned inputs always give the same id."""
    return "build-" + hashlib.sha256(canonical(pinned)).hexdigest()


def render(doc: Mapping[str, Any]) -> bytes:
    """The file's bytes: sorted keys, one-space indent, a final newline. Same document, same bytes."""
    return (json.dumps(doc, sort_keys=True, indent=1, ensure_ascii=False) + "\n").encode("utf-8")


# ------------------------------------------------------------------------------------------------ the pinned part


def records_path(dataset_id: str, snapshot_id: str) -> str:
    """Where a load's records live, relative to the lake (store.keep_raw_records)."""
    return f"raw_records/{dataset_id}/{snapshot_id}.ndjson"


def control_plane_files(root: Path) -> dict[str, Any]:
    """Each control-plane export dbt reads, by the sha256 its manifest names (checked against the file), and the
    go-live checks' config (golive.CONFIG_PATH), by its file's sha256, since it decides how a release stamps each
    source (hard rule 17); null when there is none."""
    from health_data_registry import golive, openalex_match
    from health_data_registry.decisions import EXPORT_ID, export_dir, read_export

    found = read_export(export_dir(root))
    runs = golive.read_export(golive.export_dir(root))
    config = root / golive.CONFIG_PATH
    return {
        EXPORT_ID: str(found[1]["sha256"]) if found else None,
        golive.EXPORT_ID: str(runs[1]["sha256"]) if runs else None,
        golive.CONFIG_KEY: sha256_file(config) if config.is_file() else None,
        openalex_match.TABLE: sha256_file(match)
        if (match := root / openalex_match.CONFIG_PATH).is_file()
        else None,
    }


# The licence a synthetic fixture load's manifest names (tests/fixtures/transform). A live-only source's load is
# pinned only when it is one: its publisher's data is never stored (ADR 0009), so any other load of it is refused.
SYNTHETIC_LICENCE = "synthetic"
SYNTHETIC_HOST = "example.invalid"  # RFC 2606: a host no publisher can have


def is_synthetic_fixture(m: Any) -> bool:
    """A load that every fixture marker names synthetic: licence, contract and semantic versions, and every source
    URL on the reserved example.invalid host. Any one of these alone is a claim a real load's manifest could make
    (its licence id is free text in the catalog); a real fetch can't reach example.invalid."""
    from urllib.parse import urlsplit

    urls = list(m.source_urls or [])
    return (
        m.licence == SYNTHETIC_LICENCE
        and m.contract_version == SYNTHETIC_LICENCE
        and m.semantic_version == SYNTHETIC_LICENCE
        and bool(urls)
        and all(urlsplit(u).hostname == SYNTHETIC_HOST for u in urls)
    )


def private_inputs(registry: Any, lake: Path, only: Sequence[str] | None = None) -> dict[str, Any]:
    """Each private-tier source's local private store, resolved once: the complete partitions dbt will read, each
    with its sha256 and row count, and the store version they make. The entry has a raw source's keys with no load
    (snapshot_id null, records null), so nothing that reads a pin's snapshots takes it for a lake snapshot."""
    from health_data_registry import private
    from health_data_registry.transform_gen import private_tier

    out: dict[str, Any] = {}
    for ds in private_tier(registry):
        if only is not None and ds.id not in only:
            continue
        try:
            found = private.complete_partitions(lake, ds.id, kind=str(ds.entry.private_store))
            selection = private.selection_digest(ds.entry)  # which of those rows are served
        except (OSError, ValueError) as e:
            raise BuildManifestError(f"{ds.id}: its private store can't be pinned ({e})") from e
        version = found.version
        if selection is not None:
            version = "private-" + private.selected_version(version.removeprefix("private-"), selection)
        out[ds.id] = {
            "snapshot_id": None,
            "raw_sha256": [],
            "partial": bool(found.left_out),
            "records": None,
            "private_store": {
                "version": version if found.read else None,
                "partitions": found.read,
                "left_out": found.left_out,
                **({} if selection is None else {"selection": selection}),
            },
        }
    return out


def _check_raw(ds_id: str, m: Any, lake: Path) -> None:
    """Every raw file a snapshot cites is re-hashed, never trusted for its name (#538); a mismatched, linked or
    missing one refuses the pin. A synthetic fixture's pages were never fetched, so CI's fixture lake has no raw/ to
    check."""
    if is_synthetic_fixture(m):
        return
    from health_data_registry.store import raw_problems

    bad = raw_problems(lake, list(m.raw_sha256))
    if bad:
        raise BuildManifestError(
            f"{ds_id}: snapshot {m.snapshot_id} can't be built, because {'; '.join(bad)}"
        )


def resolve_inputs(
    registry: Any, lake: Path, *, live_only_fixtures: bool = False, private_tier: bool = False
) -> dict[str, Any]:
    """Each stored source's LATEST load, resolved once: what dbt will read, and the hash of every byte of it.

    With `live_only_fixtures`, each live-only source's synthetic fixture load too (CI's fixture lake), and a load of
    one that is not synthetic is refused: a lake never holds a restricted source's data. With `private_tier`, each
    private-tier source's complete private partitions too (private_inputs), for a build that turns the private tier
    on; the release gate re-derives the pin without them, so such a build is never released."""
    from health_data_registry.store import latest_snapshot
    from health_data_registry.transform_gen import live_only, stored

    live = live_only(registry) if live_only_fixtures else []
    live_ids = {d.id for d in live}
    out: dict[str, Any] = {}
    for ds in [*stored(registry), *live]:
        try:
            found = latest_snapshot(lake, ds.id)
        except (OSError, ValueError) as e:
            raise BuildManifestError(
                f"{ds.id}: the lake's LATEST pointer or its snapshot manifest can't be read ({e}); run "
                f"`health-data-registry refresh {ds.id}` and pin the build again"
            ) from e
        if found is None:
            out[ds.id] = {"snapshot_id": None, "raw_sha256": [], "partial": False, "records": None}
            continue
        m = found[1]
        if ds.id in live_ids and not is_synthetic_fixture(m):
            raise BuildManifestError(
                f"{ds.id} is read live and never stored (ADR 0009), but the lake holds a load of it "
                f"({m.snapshot_id}) that is not a synthetic fixture; delete that load, and pin only CI's fixture "
                "lake with --live-only-fixtures"
            )
        _check_raw(ds.id, m, lake)
        rel = records_path(ds.id, m.snapshot_id)
        records = None
        if not m.partial and (lake / rel).is_file():
            records = {"path": rel, "sha256": sha256_file(lake / rel)}
        out[ds.id] = {
            "snapshot_id": m.snapshot_id,
            "raw_sha256": list(m.raw_sha256),
            "partial": m.partial,
            "records": records,
        }
    if private_tier:
        out |= private_inputs(registry, lake)
    return out


def contract_files(registry: Any, *, private_tier: bool = False) -> dict[str, Any]:
    """Every contract the build reads: each stored source's (with `private_tier`, each private-tier source's too)
    and each model's, with version and file hash."""
    from health_data_registry.transform_gen import model_contracts, stored
    from health_data_registry.transform_gen import private_tier as private_sources

    root = registry.root
    sources = {
        ds.id: {
            "id": ds.contract.id,
            "version": ds.contract.version,
            "path": Path(ds.entry.contract).as_posix(),
            "sha256": sha256_file(root / ds.entry.contract),
        }
        for ds in [*stored(registry), *(private_sources(registry) if private_tier else [])]
    }
    models = {
        c.id: {"id": c.id, "version": c.version, "path": p.as_posix(), "sha256": sha256_file(root / p)}
        for p, c in model_contracts(root)
    }
    return {"sources": sources, "models": models}


def semantic_files(registry: Any, *, private_tier: bool = False) -> dict[str, Any]:
    from health_data_registry.transform_gen import private_tier as private_sources
    from health_data_registry.transform_gen import stored

    return {
        ds.id: {
            "version": ds.semantic.version,
            "path": Path(ds.entry.semantic_model).as_posix(),
            "sha256": sha256_file(registry.root / ds.entry.semantic_model),
        }
        for ds in [*stored(registry), *(private_sources(registry) if private_tier else [])]
    }


def transform_files(root: Path) -> dict[str, str]:
    """path -> sha256 of every file of the dbt project, leaving out dbt's own output."""
    base = root / TRANSFORM
    out: dict[str, str] = {}
    for p in sorted(base.rglob("*")):
        rel = p.relative_to(base)
        if p.is_file() and rel.parts[0] not in TRANSFORM_SKIP:
            out[(TRANSFORM / rel).as_posix()] = sha256_file(p)
    return out


def dbt_vars(root: Path) -> dict[str, Any]:
    from health_data_registry.registry import load_yaml

    doc = load_yaml((root / DBT_PROJECT).read_text(encoding="utf-8")) or {}
    return dict(doc.get("vars") or {})


# Set by the release build: a failed data check is reported as a warning (transform/macros/qualify.sql). It changes
# what a build may pass, so it is pinned with the dbt vars and is part of the build id.
QUALIFY_ENV = "HDR_CHECKS_QUALIFY"


def checks_qualify() -> bool:
    """Whether this run downgrades failed data checks. Only "1" or "true" turns it on; anything else but unset is
    refused, so "0" or "false" never reads as on."""
    value = os.environ.get(QUALIFY_ENV, "")
    if value not in ("", "1", "true"):
        raise BuildManifestError(f"{QUALIFY_ENV} is {value!r}; set it to 1 or true, or leave it unset")
    return bool(value)


# The public sources never published that the weekly refresh has no pull of (scripts/last_good.py), as a JSON list.
# It changes what a build may pass (transform/macros/odcs_check.sql, release_gate), so it is pinned with the dbt
# vars, and the gate's own pin must name the same list. An environment variable, as the gate refuses --vars.
LEFT_OUT_ENV = "HDR_LEFT_OUT"


def left_out_ids(registry: Any, value: Any) -> list[str]:
    """`value` as a left-out list: refused unless it is a list of catalogued public source ids."""
    public = {ds.id for ds in registry if ds.entry.hosting == "public"}
    if not (isinstance(value, list) and all(isinstance(s, str) and s in public for s in value)):
        raise BuildManifestError(f"the left-out list must be a JSON list of public source ids, not {value!r}")
    return sorted(set(value))


def left_out(registry: Any, inputs: Mapping[str, Any]) -> list[str]:
    """HDR_LEFT_OUT, checked: none of the sources it names may have a load among `inputs`."""
    try:
        value = json.loads(os.environ.get(LEFT_OUT_ENV) or "[]")
    except ValueError as e:
        raise BuildManifestError(f"{LEFT_OUT_ENV} is not a JSON list") from e
    named = left_out_ids(registry, value)
    if held := [s for s in named if (inputs.get(s) or {}).get("snapshot_id")]:
        raise BuildManifestError(
            f"{LEFT_OUT_ENV} leaves out {', '.join(held)}, which the lake holds a load of"
        )
    return named


def code_state(root: Path, *, git: Callable[..., bytes], commit: str | None = None) -> dict[str, Any]:
    """The code a build ran: the git commit, uv.lock's hash, and a hash of any uncommitted change.

    `commit`, when given (--commit, or $GITHUB_SHA in CI), must be the checkout's HEAD. `git(root, *args)` returns
    git's output and raises on failure; the CLI passes the Trusted gate's (ratchet._git: fixed arguments, git's own
    environment variables left out, so a hook's GIT_DIR can't point it at another repository). It is passed in
    rather than imported so the dbt plugin, which imports this module, doesn't depend on the gate."""
    try:
        head = git(root, "rev-parse", "HEAD").decode().strip()
        diff = git(root, "diff", "HEAD", "--binary", "--no-ext-diff", "--no-textconv")
        untracked = sorted(
            p for p in git(root, "ls-files", "--others", "--exclude-standard", "-z").split(b"\0") if p
        )
    except (OSError, RuntimeError) as e:
        raise BuildManifestError(
            f"the code's commit can't be read: {root} is not a git checkout git can read ({type(e).__name__})"
        ) from e
    if commit and commit != head:
        raise BuildManifestError(
            f"the checkout is at commit {head}, not {commit}, the commit this build names"
        )
    uncommitted = None
    if diff or untracked:
        h = hashlib.sha256(diff)
        for rel in untracked:
            path = root / rel.decode()
            h.update(b"\0" + rel + b"\0" + (sha256_file(path).encode() if path.is_file() else b"-"))
        uncommitted = h.hexdigest()
    lock = root / "uv.lock"
    if not lock.is_file():
        raise BuildManifestError(f"{lock} is missing, so the dependencies the build ran with can't be pinned")
    return {"commit": head, "uv_lock_sha256": sha256_file(lock), "uncommitted_sha256": uncommitted}


def engines() -> dict[str, str | None]:
    """The versions installed here; a package that isn't installed is null."""
    out: dict[str, str | None] = {"python": platform.python_version()}
    for name in ENGINES:
        try:
            out[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            out[name] = None
    return out


def pin(
    registry: Any,
    lake: Path,
    *,
    code: Mapping[str, Any],
    engine_versions: Mapping[str, Any] | None = None,
    live_only_fixtures: bool = False,
    private_tier: bool = False,
    only: Sequence[str] | None = None,
) -> dict[str, Any]:
    """The build's pinned part. `code` is code_state's record of the checkout; `engine_versions` replaces what this
    machine reports (tests; the gate passes its own, with the pin's Python version); `live_only_fixtures` and
    `private_tier` as for resolve_inputs.

    `only` pins the named private-tier sources' stores and no other input, for a build that selects just the models
    over them; the gate never passes such a build, since it re-derives the pin of everything."""
    import yaml

    root = registry.root
    try:
        if only is None:
            inputs = resolve_inputs(
                registry, lake, live_only_fixtures=live_only_fixtures, private_tier=private_tier
            )
            absent = left_out(registry, inputs)
        else:
            inputs, absent = private_inputs(registry, lake, only), []
            if missing := sorted(set(only) - set(inputs)):
                raise BuildManifestError(
                    f"{', '.join(missing)}: not a private-tier source, so it can't be pinned alone"
                )
        return {
            "manifest_version": MANIFEST_VERSION,
            "inputs": inputs,
            "control_plane": control_plane_files(root),
            "contracts": contract_files(registry, private_tier=private_tier),
            "semantic": semantic_files(registry, private_tier=private_tier),
            "transform": transform_files(root),
            "code": dict(code),
            "engines": dict(engine_versions) if engine_versions is not None else engines(),
            "vars": {
                **dbt_vars(root),
                **({QUALIFY_ENV: True} if checks_qualify() else {}),
                **({LEFT_OUT_ENV: absent} if absent else {}),
            },
        }
    except BuildManifestError:
        raise
    except (OSError, ValueError, yaml.YAMLError) as e:
        raise BuildManifestError(f"the build's inputs could not be read ({e})") from e


def _is(value: Any, pattern: re.Pattern[str], *, null: bool = False) -> bool:
    return (null and value is None) or (isinstance(value, str) and bool(pattern.fullmatch(value)))


def _check_pinned(doc: Any, where: str) -> dict[str, Any]:
    """The pin's layout, down to the parts the gate reads and the release states: every section is an object, the
    code is a commit and two sha256s, and the engines are exactly four short version strings (or null)."""
    if not isinstance(doc, dict) or set(doc) != set(PINNED_KEYS):
        raise BuildManifestError(f"{where} is not a build pin this version can read")
    if doc["manifest_version"] != MANIFEST_VERSION:
        raise BuildManifestError(
            f"{where} has build manifest version {doc['manifest_version']!r}; this version reads "
            f"{MANIFEST_VERSION}"
        )
    if not isinstance(doc["inputs"], dict):
        raise BuildManifestError(f"{where} has no inputs")
    for key in ("control_plane", "contracts", "semantic", "transform", "vars"):
        if not isinstance(doc[key], dict):
            raise BuildManifestError(f"{where}: its {key} is not a record of what the build read")
    code = doc["code"]
    if not (
        isinstance(code, dict)
        and set(code) == {"commit", "uv_lock_sha256", "uncommitted_sha256"}
        and _is(code["commit"], COMMIT)
        and _is(code["uv_lock_sha256"], SHA256)
        and _is(code["uncommitted_sha256"], SHA256, null=True)
    ):
        raise BuildManifestError(
            f"{where}: its code is not a commit with the sha256s of uv.lock and any change"
        )
    found = doc["engines"]
    if not (
        isinstance(found, dict)
        and set(found) == set(ENGINE_KEYS)
        and all(_is(v, VERSION, null=True) for v in found.values())
    ):
        raise BuildManifestError(
            f"{where}: its engines are not the {', '.join(ENGINE_KEYS)} versions a pin records"
        )
    for ds_id, entry in doc["inputs"].items():
        sid = entry.get("snapshot_id") if isinstance(entry, dict) else "?"
        if sid is not None and not (isinstance(sid, str) and SNAPSHOT_ID.fullmatch(sid)):
            raise BuildManifestError(f"{where}: {ds_id} names {sid!r}, which is not a snapshot id")
    return doc


def _write_doc(path: Path, doc: Mapping[str, Any]) -> None:
    """Write a JSON document whole (render's bytes), swapped in one step."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(render(doc))
    os.replace(tmp, path)


def _read_doc(path: Path, unreadable: str) -> Any:
    """A JSON document; one that can't be read is refused in plain words: `unreadable`, with {error} the reason."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise BuildManifestError(unreadable.replace("{error}", type(e).__name__)) from e


def write_pin(path: Path, pinned: Mapping[str, Any]) -> str:
    """Write the pin (before dbt runs); returns the build id."""
    _write_doc(path, pinned)
    return build_id_of(pinned)


def read_pin(path: Path) -> dict[str, Any]:
    doc = _read_doc(
        path, f"the build's pin {path} can't be read ({{error}}), so what the build read is unknown"
    )
    return _check_pinned(doc, str(path))


def differences(recorded: Mapping[str, Any], current: Mapping[str, Any]) -> list[str]:
    """Where a pin made elsewhere differs from the one made here, every section compared, engines included (the
    caller makes `current` with the recorded Python version, the one engine it can't install the same)."""
    out = []
    for key in PINNED_KEYS:
        a, b = recorded.get(key), current.get(key)
        if a == b:
            continue
        if isinstance(a, dict) and isinstance(b, dict):
            out += [f"{key}.{k}" for k in sorted(set(a) | set(b)) if a.get(k) != b.get(k)]
        else:
            out.append(key)
    return out


# ------------------------------------------------------------------------------------------------ the verdict

_PRECEDENCE = ("fail", "rule error", "not evaluated", "warn", "pass")


def verdict_of(build: Any) -> dict[str, Any]:
    """The quality gate's verdict on a release_gate.Build: every test by dbt's unique id (two tests may share a
    name), each model that failed or was skipped, and why the build is held. Counts and names only, no free text
    from dbt, so it repeats exactly. An expected test with no result has no unique id and is keyed by its name."""
    results: dict[str, dict[str, Any]] = {}

    def put(item: Mapping[str, Any], outcome: str, failures: Any = None) -> None:
        name = str(item["test"])
        key = str(item.get("node") or name)
        old = results.get(key)
        if old is None or _PRECEDENCE.index(outcome) < _PRECEDENCE.index(old["outcome"]):
            count = failures if isinstance(failures, int) and not isinstance(failures, bool) else None
            results[key] = {"name": name, "outcome": outcome, "failures": count}

    for p in build.passed:
        put(p, "pass", 0)
    for w in build.warnings:
        put(w, "warn", w.get("failures"))
    for f in build.data_failures:
        put(f, "fail", f.get("failures"))
    for r in build.rule_errors:
        put(r, "rule error")
    for n in build.not_evaluated:
        put(n, "not evaluated")
    return {
        "status": "pass" if build.servable else "hold",
        "reason": build.reason() or None,
        "models_built": build.models_built,
        "model_errors": sorted({str(m["model"]) for m in build.model_errors}),
        "skipped": sorted({str(s["node"]) for s in build.skipped}),
        "incomplete": sorted(set(build.incomplete)),
        "input_problems": sorted(set(build.input_problems)),
        "tests": dict(sorted(results.items())),
    }


def manifest_of(
    pinned: Mapping[str, Any], build: Any, outputs: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """The build manifest; with `outputs` (output_digest's record), the digest of the tables the build wrote, so a
    rebuild of the same inputs that wrote other data is refused as a conflict (write_manifest)."""
    doc = {"build_id": build_id_of(pinned), "pinned": dict(pinned), "verdict": verdict_of(build)}
    if outputs is not None:
        doc["outputs"] = recorded_outputs(outputs)
    return doc


# ------------------------------------------------------------------------------------------------ the outputs


# The alias each row is read under (written out in _table_digest's query); a table with a column of this name is
# refused, since DuckDB would read the column instead of the row.
_ROW = "__hdr_digest_row__"


def _table_digest(con: Any, schema: str, table: str) -> dict[str, Any]:
    """One table's row count, the sha256 of its rows' sorted md5s (each row as JSON, so NULL and the text 'NULL'
    differ), and the sha256 of its column names and types (so INTEGER and BIGINT, or two empty tables with other
    columns, differ)."""
    columns = con.execute(
        "SELECT column_name, data_type FROM duckdb_columns() WHERE database_name = current_database() "
        "AND schema_name = $1 AND table_name = $2 ORDER BY column_index",
        [schema, table],
    ).fetchall()
    if any(name == _ROW for name, _ in columns):
        raise BuildManifestError(
            f"the build's table {schema}.{table} has a column named {_ROW}, which the digest reads rows by"
        )
    row = con.execute(
        "SELECT count(*), sha256(coalesce(string_agg(h, ',' ORDER BY h), '')) "
        "FROM (SELECT md5(CAST(to_json(__hdr_digest_row__) AS VARCHAR)) AS h "
        "FROM query_table($1) AS __hdr_digest_row__)",
        [f"{quote_ident(schema)}.{quote_ident(table)}"],
    ).fetchone()
    if row is None:  # an aggregate always returns one row
        raise BuildManifestError(f"the build's table {schema}.{table} returned no digest")
    shape = hashlib.sha256(canonical([[str(n), str(t)] for n, t in columns])).hexdigest()
    return {"rows": int(row[0]), "sha256": str(row[1]), "columns_sha256": shape}


def output_digest(db: Path, *, build_id: str, invocation_id: str) -> dict[str, Any]:
    """A content digest of every table the build wrote to its DuckDB file (_table_digest), and one sha256 over them
    all, equal for equal data whatever order dbt wrote the rows in. It names the build and the dbt run it describes
    (from the run record beside it), which the gate checks against the pin and that run record. Views are left
    out: each is a query over the tables, pinned with the transform code."""
    import duckdb

    if not db.is_file():
        raise BuildManifestError(
            f"the build's database {db} is missing, so what the build wrote can't be digested"
        )
    try:
        con = duckdb.connect(str(db), read_only=True)
    except duckdb.Error as e:
        raise BuildManifestError(f"the build's database {db} can't be opened ({type(e).__name__})") from e
    try:
        names = con.execute(
            "SELECT schema_name, table_name FROM duckdb_tables() WHERE database_name = current_database() "
            "AND NOT internal AND NOT temporary ORDER BY schema_name, table_name"
        ).fetchall()
        tables = {f"{schema}.{table}": _table_digest(con, schema, table) for schema, table in names}
    except duckdb.Error as e:
        raise BuildManifestError(f"the build's database {db} can't be read ({type(e).__name__})") from e
    finally:
        con.close()
    if not tables:
        raise BuildManifestError(
            f"the build's database {db} holds no tables, so it is not what a build wrote"
        )
    return {
        "outputs_version": OUTPUTS_VERSION,
        "build_id": build_id,
        "invocation_id": invocation_id,
        "tables": tables,
        "sha256": hashlib.sha256(canonical(tables)).hexdigest(),
    }


def run_identity(target: Path) -> dict[str, str]:
    """The build id and dbt invocation id of the run record in `target` (run_results.json), which a digest names:
    dbt writes the pin's build id into metadata.env (BUILD_ID_ENV)."""
    doc = _read_doc(
        target / "run_results.json",
        f"dbt's run record in {target} can't be read ({{error}}), so the digest can't name the run it describes",
    )
    meta = doc.get("metadata") if isinstance(doc, dict) else None
    meta = meta if isinstance(meta, dict) else {}
    build_id = (meta.get("env") or {}).get(BUILD_ID_ENV) if isinstance(meta.get("env"), dict) else None
    invocation = meta.get("invocation_id")
    if not (_is(build_id, BUILD_ID) and isinstance(invocation, str) and invocation):
        raise BuildManifestError(
            f"dbt's run record in {target} names no build id or dbt run, so dbt did not run with the pin; pin the "
            "build, run dbt build with its build id, then digest"
        )
    return {"build_id": str(build_id), "invocation_id": invocation}


def recorded_outputs(outputs: Mapping[str, Any]) -> dict[str, Any]:
    """What build.json keeps of a digest: all but dbt's invocation id, so a rebuild of the same inputs that wrote
    the same tables writes the same bytes (the gate checks the invocation id against the run record first)."""
    return {k: v for k, v in outputs.items() if k != "invocation_id"}


_TABLE_KEYS = {"rows", "sha256", "columns_sha256"}


def _check_table(name: Any, entry: Any) -> bool:
    return (
        isinstance(name, str)
        and isinstance(entry, dict)
        and set(entry) == _TABLE_KEYS
        and isinstance(entry["rows"], int)
        and not isinstance(entry["rows"], bool)
        and _is(entry["sha256"], SHA256)
        and _is(entry["columns_sha256"], SHA256)
    )


def _check_outputs(doc: Any, where: str, *, recorded: bool = False) -> dict[str, Any]:
    """A digest's layout: `recorded` is build.json's copy, without the invocation id."""
    keys = {"outputs_version", "build_id", "tables", "sha256"} | (set() if recorded else {"invocation_id"})
    if not (
        isinstance(doc, dict)
        and set(doc) == keys
        and doc["outputs_version"] == OUTPUTS_VERSION
        and _is(doc["build_id"], BUILD_ID)
        and (recorded or (isinstance(doc["invocation_id"], str) and bool(doc["invocation_id"])))
        and isinstance(doc["tables"], dict)
        and bool(doc["tables"])
        and all(_check_table(k, v) for k, v in doc["tables"].items())
        and doc["sha256"] == hashlib.sha256(canonical(doc["tables"])).hexdigest()
    ):
        raise BuildManifestError(f"{where} is not a digest of the build's tables this version can read")
    return doc


def write_outputs(path: Path, outputs: Mapping[str, Any]) -> str:
    """Write the digest (after dbt runs); returns its overall sha256."""
    _write_doc(path, outputs)
    return str(outputs["sha256"])


def read_outputs(path: Path) -> dict[str, Any]:
    doc = _read_doc(
        path,
        f"the digest of the build's tables, {path}, can't be read ({{error}}), so what the build wrote is "
        "unknown; run `health-data-registry digest-build` after dbt build",
    )
    return _check_outputs(doc, str(path))


# ------------------------------------------------------------------------------------------------ on disk


def build_dir(lake: Path, build_id: str) -> Path:
    if not BUILD_ID.fullmatch(build_id):
        raise BuildManifestError(f"{build_id!r} is not a build id")
    return lake / BUILDS / build_id


def _fsync_dir(path: Path) -> None:
    with contextlib.suppress(OSError):  # not every file system lets a directory be opened for fsync
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def write_manifest(lake: Path, manifest: Mapping[str, Any]) -> Path:
    """Write builds/<build_id>/build.json once. The same bytes again are a no-op (the file is untouched); different
    bytes are refused with BuildManifestConflict and nothing is written. The file is read-only before its name
    exists (os.link fails if the name is taken, unlike os.replace), so it is never seen half-written."""
    build_id = str(manifest["build_id"])
    if build_id != build_id_of(manifest["pinned"]):
        raise BuildManifestError(f"{build_id} is not the hash of its pinned inputs")
    data = render(manifest)
    folder = build_dir(lake, build_id)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / MANIFEST_FILE

    def settled() -> Path:
        if target.read_bytes() == data:
            return target
        raise BuildManifestConflict(
            f"build {build_id} already has a build manifest at {target} that differs from this run's, so the same "
            "inputs gave a different result. Nothing was written and the release is held. Compare the two runs in "
            "the gate's run log (ops/builds.jsonl); to publish these inputs, find why they differ, then fetch the "
            "sources again (a new snapshot is a new build). The kept manifest is never deleted or rewritten."
        )

    if target.exists():
        return settled()
    tmp = folder / f".{MANIFEST_FILE}.{os.getpid()}.tmp"
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        tmp.chmod(0o444)
        try:
            os.link(tmp, target)
        except FileExistsError:  # another run wrote it between the check and the link
            return settled()
    finally:
        tmp.unlink(missing_ok=True)
    _fsync_dir(folder)
    return target


def point_latest(lake: Path, build_id: str) -> None:
    """builds/LATEST names the last build that passed; swapped in one step, never read inside a build."""
    folder = lake / BUILDS
    build_dir(lake, build_id)  # validates the id
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f".{LATEST}.{os.getpid()}.tmp"
    tmp.write_text(build_id + "\n", encoding="utf-8")
    os.replace(tmp, folder / LATEST)


def clear_latest(lake: Path) -> None:
    """A hold removes builds/LATEST, so nothing is published from a build that passed before it."""
    (lake / BUILDS / LATEST).unlink(missing_ok=True)


def read_manifest(path: Path) -> dict[str, Any]:
    """A build manifest, checked: its layout, and that its build id is the hash of its pinned part."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise BuildManifestError(f"the build manifest {path} can't be read ({type(e).__name__})") from e
    # A manifest written before #538 has no outputs; every build the gate passes since records them.
    if not isinstance(doc, dict) or set(doc) - {"outputs"} != {"build_id", "pinned", "verdict"}:
        raise BuildManifestError(f"{path} is not a build manifest this version can read")
    _check_pinned(doc["pinned"], str(path))
    if "outputs" in doc:
        _check_outputs(doc["outputs"], f"{path}'s outputs", recorded=True)
    if doc["build_id"] != build_id_of(doc["pinned"]):
        raise BuildManifestError(
            f"{path}: its build id is not the hash of what it says the build read, so it was changed after it was "
            "written"
        )
    if not isinstance(doc["verdict"], dict) or doc["verdict"].get("status") not in ("pass", "hold"):
        raise BuildManifestError(f"{path} has no quality gate verdict")
    return doc


def latest_build(lake: Path) -> tuple[Path, dict[str, Any]] | None:
    """The build builds/LATEST names, read and checked; None when no build has passed in this lake."""
    pointer = lake / BUILDS / LATEST
    if not pointer.is_file():
        return None
    build_id = pointer.read_text(encoding="utf-8").strip()
    path = build_dir(lake, build_id) / MANIFEST_FILE
    return path, read_manifest(path)


def snapshot_problems(manifest: Mapping[str, Any], snapshots: Mapping[str, Any]) -> list[str]:
    """Each source whose staged snapshot is not the one the build read (`snapshots`: id -> store.Manifest)."""
    inputs = manifest["pinned"]["inputs"]
    build_id = manifest["build_id"]
    out = []
    for ds_id, snap in sorted(snapshots.items()):
        read = inputs.get(ds_id)
        if read is None:
            out.append(f"{ds_id}: build {build_id} did not read this source")
        elif read.get("snapshot_id") != snap.snapshot_id or list(read.get("raw_sha256") or []) != list(
            snap.raw_sha256
        ):
            out.append(
                f"{ds_id}: build {build_id} read snapshot {read.get('snapshot_id')}, but the lake's LATEST is "
                f"{snap.snapshot_id}"
            )
        elif read.get("records") is None:
            out.append(f"{ds_id}: build {build_id} read no records for snapshot {snap.snapshot_id}")
    return out


def summary(pinned: Mapping[str, Any]) -> Sequence[str]:
    """One line per input, for the CLI."""
    lines = []
    for ds_id, entry in sorted(pinned["inputs"].items()):
        store = entry.get("private_store")
        if isinstance(store, dict):
            read = len(store.get("partitions") or [])
            lines.append(
                f"  {ds_id}: private store {store.get('version') or 'empty'} ({read} complete partitions)"
            )
            continue
        lines.append(
            f"  {ds_id}: {entry['snapshot_id'] or 'no load'}" + ("" if entry["records"] else " (empty)")
        )
    return lines
