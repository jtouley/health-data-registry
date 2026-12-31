"""The picture of each Tableau tab a scheduled job reads, kept privately and scanned (ADR 0013's note of
26 Dec 2026, the maintainer's decision).

The data a dashboard sends does not carry what it says about them: footnotes, definitions, tab names, a printed
total. So the job that reads a dashboard also keeps a picture of the page, in the same visit, in the source's own
private store::

    lake/private/<source_id>/pages/<view>/<time>.png         the picture
    lake/private/<source_id>/pages/<view>/<time>.page.json   address, time, sha256, the text and what changed

A new pair is written only when the wording or a printed-total check differs from the newest stored one, so a clock
or a map tile adds nothing. The wording is the text the page carries, then what a fixed offline program (Tesseract,
where the job installed it) reads in the picture; no model and no outside service sees it.

Nothing here reaches a contract, a stored value or an answer (hard rule 9): new and changed lines are listed in the
private record for a person, the job's public log gets counts only, and a printed total that differs from the data
read is a data check that is reported and blocks nothing. A failure to keep or scan a picture never fails a read.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

from health_data_registry import private
from health_data_registry.adapters.tableau import ALIAS_SUFFIX, FLAG_SUFFIX, read_worksheets, view_url
from health_data_registry.browser_fetch import BROWSER_ENV, PagePicture
from health_data_registry.registry import Dataset, PrintedTotal

PAGES_DIR: Final = "pages"
RECORD_SUFFIX: Final = ".page.json"
# What of a store's pages is uploaded, and what a run restores first: the records, never the earlier pictures.
UPLOADED: Final = f"{PAGES_DIR}/*"
RESTORED: Final = f"{PAGES_DIR}/*{RECORD_SUFFIX}"
OCR_TIMEOUT_S: Final = 120.0

_log = logging.getLogger(__name__)
_CLOCK: Final = re.compile(r"\b\d{1,2}:\d{2}(:\d{2})?(\s*[AaPp]\.?[Mm]\.?)?")
# A caveat of ours that says the publisher leaves something unsaid: listed beside each kept page, for a reviewer.
_UNSAID: Final = re.compile(r"\b(not stated|(do|does)(n't| not) (say|state)|state[sd]? no)\b", re.IGNORECASE)
_NUMBER: Final = r"-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"

Ocr = Callable[[Path], str | None]


def tesseract(picture: Path) -> str | None:
    """The text Tesseract reads in a picture, or None where it isn't installed or fails."""
    program = shutil.which("tesseract")
    if program is None:
        return None
    try:
        done = subprocess.run(  # noqa: S603 - a fixed program on a file this module wrote
            [program, str(picture), "stdout", "-l", "eng"],
            capture_output=True,
            text=True,
            timeout=OCR_TIMEOUT_S,
            # No server secret (a store's token) is in its environment, as for the browser.
            env={k: os.environ[k] for k in BROWSER_ENV if k in os.environ},
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as e:
        _log.warning("text recognition failed (%s)", type(e).__name__)
        return None
    return done.stdout


def wording(*texts: str | None) -> list[str]:
    """The lines a person would compare: white space collapsed, times of day taken out, blanks dropped, sorted."""
    lines: set[str] = set()
    for text in texts:
        for line in (text or "").splitlines():
            if said := " ".join(_CLOCK.sub("", line).split()):
                lines.add(said)
    return sorted(lines)


def _number(value: Any) -> float | None:
    try:
        return float(str(value).replace(",", ""))
    except ValueError:
        return None


def data_total(rule: PrintedTotal, data: bytes) -> float | None:
    """The sum of the declared field over the declared worksheet's rows, or None where it can't be added up: no
    such worksheet or field, a suppressed figure or one that isn't a number."""
    sheet = read_worksheets(data).get(rule.worksheet)
    if sheet is None or not sheet.records:
        return None
    total = 0.0
    matched = False
    for row in sheet.records:
        said = {k: row.get(k + ALIAS_SUFFIX, row.get(k)) for k in rule.where}
        if any(str(said[k]) != want for k, want in rule.where.items()):
            continue
        if row.get(rule.field + FLAG_SUFFIX):
            return None
        value = _number(row.get(rule.field + ALIAS_SUFFIX, row.get(rule.field)))  # the column answers read
        if value is None:
            return None
        total, matched = total + value, True
    return total if matched else None


def printed_total(rule: PrintedTotal, *texts: str | None) -> float | None:
    """The number printed beside the declared label: in the page's own text first, then in the picture's."""
    label = r"\s+".join(re.escape(w) for w in rule.label.split())
    pattern = rf"({_NUMBER})\s*{label}" if rule.number == "before" else rf"{label}\s*:?\s*({_NUMBER})"
    for text in texts:
        if found := re.search(pattern, text or "", re.IGNORECASE):
            return _number(found.group(1))
    return None


def check_total(rule: PrintedTotal, data: bytes | None, *texts: str | None) -> str:
    """ "matches", "differs", "not on the page" or "not in the data"."""
    if (printed := printed_total(rule, *texts)) is None:
        return "not on the page"
    try:
        read = None if data is None else data_total(rule, data)
    except ValueError:  # the answer isn't laid out as read_worksheets expects; the load says so itself
        read = None
    if read is None:
        return "not in the data"
    return "matches" if abs(printed - read) < 1e-6 else "differs"


def _compared(
    before: Mapping[str, Any], text: str, read: str | None, checks: list[dict[str, str]]
) -> tuple[list[str], list[str], bool]:
    """The lines to compare now and in the newest kept record, and whether nothing changed.

    What is only drawn can be compared only when both were read. Otherwise the page's own text decides, so a run
    without text recognition keeps nothing new for a changed pixel.
    """
    both = read is not None and before.get("picture_text") is not None
    now = wording(text, read) if both else wording(text)
    was = list(before.get("wording") or []) if both else wording(before.get("page_text"))
    newly_read = read is not None and before.get("picture_text") is None
    same_checks = read is None or checks == before.get("totals")
    return now, was, bool(before) and now == was and same_checks and not newly_read


@dataclass
class PageKeeper:
    """One source's pictures for one run. The getter hands each one over as a tab loads (crawl.fetcher); nothing is
    scanned or written until ``keep``, which the job calls after the run's rows and tables are stored."""

    lake: Path
    ds: Dataset
    ocr: Ocr = tesseract
    taken: int = 0
    stored: int = 0
    unread: int = 0  # pictures no text recognition could read
    changed: dict[str, tuple[int, int]] = field(default_factory=dict)  # view -> lines new, lines gone
    totals: Counter[str] = field(default_factory=Counter)
    failed: int = 0
    pending: list[tuple[str, PagePicture, bytes | None]] = field(default_factory=list)

    @property
    def folder(self) -> Path:
        return private.area(self.lake, self.ds.id) / PAGES_DIR

    def __call__(self, url: str, picture: PagePicture, data: bytes | None) -> None:
        self.taken += 1
        self.pending.append((url, picture, data))

    def keep(self) -> None:
        """Scan and store what was handed over. A picture that can't be kept is counted, never raised."""
        waiting, self.pending = self.pending, []
        for url, picture, data in waiting:
            try:
                self._keep(url, picture, data)
            except Exception as e:  # noqa: BLE001 - a picture never fails the read it rides on
                self.failed += 1
                _log.warning("%s: a page picture wasn't kept (%s)", self.ds.id, type(e).__name__)

    def _keep(self, url: str, picture: PagePicture, data: bytes | None) -> None:
        view = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
        spec = self.ds.entry.source.tableau
        if spec is None:  # only a Tableau source's getter is given a keeper
            return
        folder = self.folder / re.sub(r"[^A-Za-z0-9._-]", "_", view)
        for made in (
            private.private_root(self.lake),
            private.area(self.lake, self.ds.id),
            self.folder,
            folder,
        ):
            made.mkdir(parents=True, exist_ok=True)
            made.chmod(0o700)
        held = sorted(folder.glob(f"*{RECORD_SUFFIX}"))
        before: Mapping[str, Any] = json.loads(held[-1].read_text(encoding="utf-8")) if held else {}
        digest = hashlib.sha256(picture.png).hexdigest()
        name = f"{datetime.fromisoformat(picture.taken_at):%Y%m%dt%H%M%S%fz}"
        image = folder / f"{name}.png"
        image.write_bytes(picture.png)
        image.chmod(0o600)
        same_picture = digest == before.get("sha256")
        read = before.get("picture_text") if same_picture else None
        if read is None:  # also an identical picture no earlier run could read
            read = self.ocr(image)
        self.unread += read is None
        rules = [r for r in spec.printed_totals if r.view == view]
        checks = [{"label": r.label, "result": check_total(r, data, picture.text, read)} for r in rules]
        self.totals.update(c["result"] for c in checks)
        lines = wording(picture.text, read)
        now, was, unchanged = _compared(before, picture.text, read, checks)
        if unchanged:
            image.unlink()
            return
        added, removed = sorted(set(now) - set(was)), sorted(set(was) - set(now))
        if before and (added or removed):
            self.changed[view] = (len(added), len(removed))
        record = {
            "dataset": self.ds.id,
            "view": view,
            "url": url,
            "taken_at": picture.taken_at,
            "sha256": digest,
            "page_text": picture.text,
            "picture_text": read,
            "wording": lines,
            "new_lines": added,
            "gone_lines": removed,
            "totals": checks,
            "we_say_unstated": [c for c in self.ds.entry.caveats if _UNSAID.search(c)],
        }
        path = folder / f"{name}{RECORD_SUFFIX}"
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        path.chmod(0o600)
        self.stored += 1

    def read_notes(self, get: Callable[[str], Any]) -> None:
        """Open the notes tab the catalog names, through the same paced getter; only its picture is kept. A
        refusal stands: it is counted and nothing more is asked."""
        spec = self.ds.entry.source.tableau
        if spec is None or spec.notes_view is None or not self.taken:  # no tab pictured: no extra visit
            return
        taken = self.taken
        try:
            get(view_url(self.ds.entry, spec.notes_view))
        except Exception as e:  # noqa: BLE001 - the notes tab never costs the data; a block still stands
            _log.warning("%s: the notes tab wasn't read (%s)", self.ds.id, type(e).__name__)
        if self.taken == taken:
            self.failed += 1

    def finish(self, get: Callable[[str], Any] | None) -> list[str]:
        """After the rows are stored: the notes tab (not when the run was refused or failed: ``get`` is None),
        then the scan; what the log says. Never raises."""
        if get is not None:
            self.read_notes(get)
        self.keep()
        return self.lines()

    def lines(self) -> list[str]:
        """What the public job log says: counts and tab names from the catalog, never a page's words or figures."""
        said = [f"{self.ds.id}: {self.taken} page pictures taken, {self.stored} kept (new or changed)"]
        said += [
            f"::warning::{self.ds.id}: the wording of the tab {view} changed ({new} lines new, {gone} gone); "
            "review it in the private store"
            for view, (new, gone) in sorted(self.changed.items())
        ]
        if self.totals:
            said.append(
                f"{self.ds.id}: printed totals against the data read: "
                + ", ".join(f"{n} {result}" for result, n in sorted(self.totals.items()))
            )
        if wrong := sum(n for result, n in self.totals.items() if result != "matches"):
            said.append(
                f"::warning::{self.ds.id}: {wrong} printed total(s) did not match the data read; review in the "
                "private store (a data check: nothing is held back)"
            )
        if self.unread:
            said.append(f"::warning::{self.ds.id}: {self.unread} pictures had no text recognition")
        if self.failed:
            said.append(f"::warning::{self.ds.id}: {self.failed} page pictures could not be taken or kept")
        return said
