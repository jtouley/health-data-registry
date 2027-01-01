"""The follow-on mart, built by dbt after the lookup job's walks and kept privately (ADR 0032).

The job pins its own two stores, runs ``dbt build`` over the mart its catalog entry names and that mart's parents, and
saves the table in the shape the saved live tables have (kept_live): one folder per copy, never rewritten, its rows,
and a manifest with their sha256, the contract, the models and the inputs. It is private: no public release holds it
and the release gate never sees it (the gate re-derives its pin without the private tier).

A step of its own, after the stores are sent home: a build or test that fails costs no data, and the last good copy
stays the one in use. The job's log gets model and test names and counts only.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import duckdb

from health_data_registry import build_manifest, openalex_harvest, openalex_sample, private
from health_data_registry.registry import Dataset, Registry

PIN: Final = "openalex-pin.json"
DATABASE: Final = "openalex.duckdb"
# All that dbt and its packages are given of this job's environment: what they need to run and to fetch packages,
# never a key or a token.
_DBT_ENV: Final = (
    "PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "VIRTUAL_ENV", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE",
    "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "HDR_REGISTRY", "HDR_CONTROL_PLANE",
)  # fmt: skip
Run = Callable[..., "subprocess.CompletedProcess[str]"]


class MartRefused(RuntimeError):
    """The mart wasn't built or saved; the message holds names and counts only."""


def _packages(root: Path, transform: Path, run: Run, env: Mapping[str, str]) -> None:
    """The reviewed dbt packages, installed when missing and checked file by file (scripts/dbt_packages.py)."""
    check = [sys.executable, str(root / "scripts" / "dbt_packages.py")]
    if run([*check, "--installed"], cwd=root, env=env, capture_output=True, text=True).returncode:
        _must(run, ["dbt", "deps", "--profiles-dir", ".", "--project-dir", "."], transform, env, "dbt deps")
    _must(run, check, root, env, "the check of the dbt packages")


def _must(run: Run, command: Sequence[str], cwd: Path, env: Mapping[str, str], what: str) -> None:
    if run(list(command), cwd=cwd, env=env, capture_output=True, text=True).returncode:
        raise MartRefused(f"{what} failed")


def _failed(target: Path) -> str:
    """The models and tests that didn't pass, by name; never a message, which can quote a value."""
    try:
        results = json.loads((target / "run_results.json").read_text(encoding="utf-8"))["results"]
    except (OSError, ValueError, KeyError):
        return "it didn't say which"
    bad = [str(r["unique_id"]) for r in results if r.get("status") in ("error", "fail", "runtime error")]
    return ", ".join(sorted(bad)) or "it didn't say which"


def _read(database: Path, mart: str) -> tuple[list[list[str]], list[dict[str, Any]]]:
    con = duckdb.connect(str(database), read_only=True)
    try:
        schemas = con.execute(
            "SELECT table_schema FROM information_schema.tables WHERE table_name = ?", [mart]
        ).fetchall()
        if len(schemas) != 1:
            raise MartRefused(f"the build left no one table named {mart}")
        table = f'"{schemas[0][0]}"."{mart}"'
        columns = [[str(r[0]), str(r[1])] for r in con.execute(f"DESCRIBE {table}").fetchall()]
        found = con.table(f"{schemas[0][0]}.{mart}").order("ALL")
        return columns, [dict(zip(found.columns, row, strict=True)) for row in found.fetchall()]
    finally:
        con.close()


def build(
    registry: Registry,
    lake: Path,
    ds: Dataset,
    *,
    code: Mapping[str, Any],
    run: Run = subprocess.run,
    now: datetime | None = None,
    target: Path | None = None,
) -> list[str]:
    """Build the source's mart from its stores in ``lake`` and keep it, unless the newest copy already holds these
    rows. Returns what to say: counts only."""
    mart = getattr(openalex_harvest.config(ds), "mart", None)
    if not mart:
        return [f"{ds.id}: its catalog entry names no mart"]
    root = registry.root
    transform = root / "transform"
    stores = openalex_harvest.stores(registry, ds)
    lake = lake.resolve()
    target = (target or transform / "target").resolve()
    target.mkdir(parents=True, exist_ok=True)
    env = {name: os.environ[name] for name in _DBT_ENV if name in os.environ}
    env["DBT_SEND_ANONYMOUS_USAGE_STATS"] = "false"
    _packages(root, transform, run, env)
    pinned = build_manifest.pin(
        registry, lake, code=code, private_tier=True, only=[store.id for store in stores]
    )
    build_id = build_manifest.write_pin(target / PIN, pinned)
    env |= {
        "HDR_LAKE": str(lake),
        "HDR_BUILD_PIN": str(target / PIN),
        "DBT_ENV_CUSTOM_ENV_HDR_BUILD_ID": build_id,
        "HDR_TRANSFORM_DB": str(target / DATABASE),
    }
    (target / DATABASE).unlink(missing_ok=True)
    command = [
        "dbt", "build", "--profiles-dir", ".", "--project-dir", ".", "--select", f"+{mart}",
        "--target-path", str(target), "--indirect-selection", "cautious",  # no test of a model this build doesn't make
    ]  # fmt: skip
    done = run(
        [*command, "--vars", "{private_tier: true}"], cwd=transform, env=env, capture_output=True, text=True
    )
    if done.returncode:
        raise MartRefused(f"dbt build of {mart} failed ({_failed(target)}); the last saved copy stays in use")
    columns, rows = _read(target / DATABASE, mart)
    if not rows:
        raise MartRefused(f"{mart} has no row, so it isn't saved over the last copy")
    now = now or datetime.now(UTC)
    said = _save(lake, ds, mart, columns, rows, pinned=pinned, build_id=build_id, now=now)
    try:
        said += openalex_sample.draw(registry, lake, ds, target / DATABASE, pinned=pinned, now=now)
    except (
        Exception
    ) as e:  # any failure: the lookup and the mart are done, and the pairs only measure the rule
        said.append(f"::warning::{ds.id}: the pairs to judge couldn't be drawn ({type(e).__name__})")
    return said


def _save(
    lake: Path,
    ds: Dataset,
    mart: str,
    columns: list[list[str]],
    rows: list[dict[str, Any]],
    *,
    pinned: Mapping[str, Any],
    build_id: str,
    now: datetime,
) -> list[str]:
    body = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True, default=str) + "\n" for r in rows)
    models = hashlib.sha256(json.dumps(pinned["transform"], sort_keys=True).encode()).hexdigest()
    digest = hashlib.sha256("\x00".join((ds.contract.version, models, body)).encode()).hexdigest()
    held = sorted(private.kept_area(lake, ds.id).glob("[!.]*/copy" + private.MANIFEST_SUFFIX))
    if held and json.loads(held[-1].read_text(encoding="utf-8")).get("content_sha256") == digest:
        return [f"{ds.id}: {mart} has {len(rows)} rows, unchanged since the last copy"]
    manifest = {
        "dataset": ds.id,
        "content_sha256": digest,
        "retrieved_at": max(str(r.get("retrieved_at") or "") for r in rows),
        "built_at": now.isoformat(timespec="seconds"),
        "build_id": build_id,
        "contract_version": ds.contract.version,
        "contract_sha256": ds.contract_sha256,
        "models_sha256": models,
        "licence": ds.entry.licence.id,
        "inputs": pinned["inputs"],
        "mart": mart,
        "tables": {
            mart: {"columns": columns, "rows": len(rows), "sha256": hashlib.sha256(body.encode()).hexdigest()}
        },
    }
    files = {
        f"{mart}.jsonl": body,
        f"copy{private.MANIFEST_SUFFIX}": json.dumps(manifest, indent=2, sort_keys=True) + "\n",
    }
    name = f"{now:%Y%m%dt%H%M%Sz}-{digest[:12]}"
    private.write_kept(lake, ds.id, name, files)
    return [f"{ds.id}: saved {mart} with {len(rows)} rows"]


def keep(registry: Registry, lake: Path, ds: Dataset, api: Any, *, code: Mapping[str, Any]) -> list[str]:
    """``build``, with the saved copies' manifests brought from the private dataset first and the copies sent after."""
    from health_data_registry import kept_live

    kept_live.restore(api, lake, ds)
    said = build(registry, lake, ds, code=code)
    (registry.root / "transform" / "target" / DATABASE).unlink(missing_ok=True)
    kept_live.upload(api, lake, ds)
    openalex_sample.send(api, lake, ds)
    return said
