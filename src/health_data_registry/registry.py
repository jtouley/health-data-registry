"""Load and cross-check the reviewed registry: catalog entries, ODCS contracts and semantic models.

Everything that decides what a number means lives in these three YAML files per dataset. The loader is
strict on purpose: an unknown key, a semantic model that names a column the contract lacks, or a rate
that a metric would sum is a load error, not a warning, so a bad file can't reach a clinician.
"""

from __future__ import annotations

import datetime as dt
import functools
import hashlib
import logging
import math
import os
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import IO, TYPE_CHECKING, Annotated, Any, Final, Literal, cast, get_args
from urllib.parse import unquote, urlsplit

import yaml
from pydantic import Field, PrivateAttr, ValidationError, ValidationInfo, field_validator, model_validator

from health_data_registry import geo, golive
from health_data_registry.decisions import DecisionError, DecisionLog, load_export
from health_data_registry.golive import NOT_ASSESSED, GoLive

if TYPE_CHECKING:
    from health_data_registry.conditions import ConditionDim
    from health_data_registry.gbd_scope import ScopeDim
from health_data_registry.source_config import (
    ALSO_FOR,
    BLOCK_REQUIRED,
    CONFIG_MODELS,
    LATER,
    LEGACY_FIELDS,
    PORTAL_TYPES,
    REQUIRED_LEGACY,
    DashboardExportConfig,
    EutilsConfig,
    ExtensionUse,
    Fetching,
    HtmlTableConfig,
    HttpsFileConfig,
    LinkedFiles,
    ODataConfig,
    OpenAlexConfig,
    PdfTableConfig,
    SocrataConfig,
    Strict,
    TypeName,
    safe_pattern,
    scope_pattern,
)

_ID = re.compile(r"^[a-z][a-z0-9_]{1,62}$")
_SQL_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")
# A publisher field name goes into generated SQL and dbt Jinja: braces, quotes, backslashes and control
# characters are refused rather than escaped in every place it lands.
# Apostrophe is allowed: DuckDB identifiers are double-quoted, and a publisher field such as "Person's Residence"
# is a name, not SQL. A double quote, brace, backtick or backslash still cannot be carried safely.
_UNSAFE_FIELD = re.compile(r"[{}\\\"`\x00-\x1f\x7f]")
_UNSAFE_STATEMENT = re.compile(r"[{}\x00-\x1f\x7f]")
# A dateFormat: strptime's year, month, day and time fields only, with plain separators between them.
_DATE_FORMAT = re.compile(r"(%[YmdHMS]|[-/.: T])+")

DUCKDB_TYPES = frozenset({"VARCHAR", "BIGINT", "INTEGER", "DOUBLE", "DATE", "BOOLEAN", "TIMESTAMP"})
# The ODCS logicalType each physical type may carry: the two must say the same thing about a column.
LOGICAL_TYPES = {
    "VARCHAR": frozenset({"string"}),
    "BIGINT": frozenset({"integer"}),
    "INTEGER": frozenset({"integer"}),
    "DOUBLE": frozenset({"number"}),
    "DATE": frozenset({"date"}),
    "TIMESTAMP": frozenset({"date", "timestamp"}),
    "BOOLEAN": frozenset({"boolean"}),
}


# A deployment's off switch: the ids of the sources it doesn't serve (Registry.switched).
SOURCES_OFF_ENV: Final = "HDR_SOURCES_OFF"


class RegistryError(ValueError):
    """A registry file is malformed or inconsistent with another file."""


class UnknownDataset(KeyError):
    """No catalogued dataset has this id. The message is safe to show a clinician as is."""

    def __str__(self) -> str:
        return str(self.args[0]) if self.args else "unknown dataset"


# Every catalog model is strict (unknown keys refused, frozen): one base, shared with the adapter config blocks.
_Strict = Strict


# --------------------------------------------------------------------------------------------- catalog


class Years(_Strict):
    start: int
    end: int | None = None


# Creative Commons Attribution (any version) and CC0 text may be shared publicly (owner decision, 24 Nov 2026),
# but only with full attribution on every record and every result: who wrote it, what it is called, where it was
# published, the DOI link and the licence. ATTRIBUTION_FIELDS names those five, in that order.
ATTRIBUTION_LICENCES = frozenset({"cc-by", "cc0"})
ATTRIBUTION_FIELDS: tuple[str, ...] = ("authors", "title", "journal", "doi_url", "licence")
# Licence ids a maintainer has reviewed as allowing a public mirror (ADR 0009). Any other id with
# redistribution: true is refused, so one boolean can never put restricted data on the public hub.
REDISTRIBUTABLE_LICENCES = frozenset({"public-domain-us-federal"}) | ATTRIBUTION_LICENCES


class AttributionMissing(ValueError):
    """A CC BY or CC0 record lacks a field its attribution needs, so it may not be shared publicly."""


class Attribution(_Strict):
    """Which column holds each attribution field, for a source whose licence requires attribution."""

    authors: str
    title: str
    journal: str
    doi_url: str
    licence: str


def require_attribution(record: Mapping[str, Any], columns: Attribution) -> None:
    """Refuse (AttributionMissing) a record that lacks any attribution field; a blank value is missing."""
    missing = [f for f in ATTRIBUTION_FIELDS if not str(record.get(getattr(columns, f)) or "").strip()]
    if missing:
        raise AttributionMissing(
            "this record can't be shared publicly: its licence requires attribution and it has no "
            + ", ".join(m.replace("_", " ") for m in missing)
        )


class Licence(_Strict):
    id: str
    redistribution: bool
    terms_url: str
    # The licence in plain words for a clinician ("no reuse terms stated by the publisher"); answers show it, and
    # the id where none is given.
    name: str | None = None

    @property
    def plain_name(self) -> str:
        return self.name or self.id

    # Required when redistribution is true under an attribution licence (cc-by, cc0): the columns that carry
    # each attribution field on every record.
    attribution: Attribution | None = None

    @model_validator(mode="after")
    def _reviewed(self) -> Licence:
        if self.redistribution and self.id not in REDISTRIBUTABLE_LICENCES:
            raise ValueError(
                f"licence {self.id} is not on the reviewed list of licences that allow a public copy "
                f"({', '.join(sorted(REDISTRIBUTABLE_LICENCES))}); set redistribution: false"
            )
        if self.redistribution and self.id in ATTRIBUTION_LICENCES and self.attribution is None:
            raise ValueError(
                f"licence {self.id} allows a public copy only with attribution on every record: name the "
                f"columns for {', '.join(ATTRIBUTION_FIELDS)} under licence.attribution"
            )
        return self


_DOI = re.compile(r"^10\.\d{4,9}/\S+$")
_ISSN = re.compile(r"^\d{4}-\d{3}[\dX]$")


class Supplement(_Strict):
    """One conference year's abstracts in a journal, as Crossref lists them (doi portal only; doi_abstracts.py).

    Every field is an exact structural fact read from Crossref's own metadata for the journal (volume, issue,
    page prefix, DOI prefix, publication month), each a filter a record must pass to belong to the year.
    Which conference year a supplement holds is a maintainer's declaration, cited in ``evidence``.
    """

    year: int  # the conference year, not the publication year
    issn: str
    volume: str
    issue: str | None = None  # Crossref's issue value, e.g. Supplement_1 or S1; None when Crossref gives none
    page_prefix: str | None = None  # e.g. "S": supplement pages, when the issue is shared with regular papers
    doi_prefix: str | None = None  # e.g. 10.1093/ofid/ofaf695.
    # A regular expression the whole lower-case DOI must match, when one prefix can't say it: e.g. a year whose
    # abstracts sit under several article DOIs, beside the section DOIs ("Oral abstracts") that aren't abstracts.
    doi_pattern: str | None = None
    exclude_dois: list[str] = Field(
        default_factory=list
    )  # items of the same supplement that are not abstracts
    from_pub_date: str  # Crossref from-pub-date filter, YYYY-MM-DD
    until_pub_date: str
    evidence: str  # where the supplement-to-conference mapping comes from
    # abstract: one DOI per abstract. congress: one DOI for the whole abstract book (one record per year).
    granularity: Literal["abstract", "congress"] = "abstract"
    # by_licence: the row's tier is read from the article licence (doi_abstracts.abstract_tier). link_only: its tier
    # is link_only whatever an API says (e.g. a subscriber-only supplement). Neither decides whether text is kept.
    text_policy: Literal["by_licence", "link_only"] = "by_licence"
    # False until a real sample harvest has shown the route (ISSN, filters, licences) answers as catalogued; an
    # unverified year harvests one record at most (a route check), never a full year. Which conference year a
    # supplement holds stays the maintainer's to confirm (an open question in the contract) either way.
    verified: bool = False
    # A regular expression for text the APIs give in place of an abstract (e.g. only the congress name and dates).
    # A text it matches whole is stored as sent but tags nothing, so the congress's name and city don't tag the study.
    placeholder_pattern: str | None = None

    @field_validator("issn")
    @classmethod
    def _issn(cls, v: str) -> str:
        if not _ISSN.fullmatch(v):
            raise ValueError("issn must look like 1234-567X")
        return v

    @field_validator("from_pub_date", "until_pub_date")
    @classmethod
    def _date(cls, v: str) -> str:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
            raise ValueError("publication dates are YYYY-MM-DD")
        return v

    @field_validator("doi_pattern", "placeholder_pattern")
    @classmethod
    def _pattern(cls, v: str | None, info: ValidationInfo) -> str | None:
        if v is not None:
            try:
                re.compile(v)
            except re.error as e:
                raise ValueError(f"{info.field_name} is not a regular expression: {e}") from e
            if info.field_name == "doi_pattern" and v != v.lower():
                raise ValueError("doi_pattern matches lower-case DOIs, so write it in lower case")
        return v

    @field_validator("exclude_dois")
    @classmethod
    def _dois(cls, v: list[str]) -> list[str]:
        bad = [d for d in v if not _DOI.fullmatch(d) or d != d.lower()]
        if bad:
            raise ValueError(f"not lower-case DOIs: {', '.join(bad)}")
        return v


class TableauView(_Strict):
    """One dashboard view (the URL name after /views/<workbook>/) and the worksheets read from it.

    Each worksheet maps to the sha256 of its column list (adapters/tableau.layout_hash), recorded when the
    contract was written: a dashboard whose columns change no longer matches, and the load stops.
    """

    view: str
    worksheets: dict[str, str]
    # A count the chart carries as a number while the dashboard shows it suppressed on the same mark (its tooltip
    # reads "<16"): count field -> the field whose marker suppresses it. Where that marker is shown, the count is
    # read as suppressed (empty, with the marker in "<count> flag"), never as the number behind the chart.
    suppressed_by: dict[str, str] = {}
    # The words a marker field of this view writes for a hidden figure ("<16"), as the dashboard spells them.
    # Required with suppressed_by. A marker field showing other text stops the read (adapters/tableau.py).
    suppression_words: tuple[str, ...] = ()
    # The period every figure on the view covers, in the words of the dashboard's own period selector ("All Time"),
    # where no worksheet carries a date. Metadata the adapter writes on each row as "period", like the view's name.
    period: str | None = Field(default=None, min_length=1)
    # Dashboard filters set in the view's address, for a filter whose default isn't the figures wanted (a year, a
    # season, a visit type, chosen with checkboxes or one at a time): the filter's own field name -> the values
    # read. The view is read once for each value (each combination, for several filters), and every row keeps the
    # value it was read with under the filter's name.
    filters: Annotated[dict[str, list[str]], LATER] = {}
    # Each read is checked against the dashboard's own filter list: the filter applies to every worksheet read and
    # has that one value selected. This adds a check of the data itself: a data field -> the filter whose value it
    # holds, on every record of the view that carries the field, and on at least one.
    shows: Annotated[dict[str, str], LATER] = {}
    # Which of a worksheet's marks are read: worksheet -> field -> the value it holds, or null for any value. A
    # map draws each place once per layer, and a table may print its totals beside its rows.
    only_marks: Annotated[dict[str, dict[str, str | None]], LATER] = {}
    # A filter the publisher doesn't revise the past values of (a season): the view is read once for each value in
    # the dashboard's own filter list other than the one the page opens on, until a stored read holds it. A value
    # that has just stopped being the one opened on is read once more. A live read never opens such a view.
    each_past: Annotated[str | None, LATER] = None
    # Filters whose selected value the adapter writes on each row of the worksheets they apply to, from the
    # dashboard's own filter list, for a filter left at its default (the season the page opens on).
    reports: Annotated[tuple[str, ...], LATER] = ()
    # A pattern with one group, matched whole against the dashboard's own text boxes and chart titles (a title such
    # as "TB Trends 2019-2025"): what the group holds is written on each row as "period". Exactly one value must match.
    period_text: Annotated[str | None, LATER] = None

    @model_validator(mode="after")
    def _selection(self) -> TableauView:
        # Each combination of values is one page load on the publisher's host.
        if len(self.filters) > 3 or math.prod(len(v) for v in self.filters.values()) > 24:
            raise ValueError("filters take at most 3 filters and 24 combinations of their values")
        if reserved := sorted({"view", "worksheet", "period"} & set(self.filters)):
            raise ValueError(
                f"filters can't be named {reserved[0]}: the adapter writes that field on every row"
            )
        for name, values in self.filters.items():
            if (
                not name.strip()
                or not values
                or any(not v.strip() for v in values)
                or max(map(len, [name, *values])) > 100
            ):
                raise ValueError("filters map a filter's name to the values read, never blank")
            if len(set(values)) != len(values):
                raise ValueError(f"filters lists a value of {name} twice")
        if any(not k.strip() or v not in self.filters for k, v in self.shows.items()):
            raise ValueError("shows maps a data field to the name of one of the view's filters")
        unknown = sorted(set(self.only_marks) - set(self.worksheets))
        if unknown:
            raise ValueError(f"only_marks names a worksheet this view doesn't read: {unknown[0]}")
        if any(not fields for fields in self.only_marks.values()):
            raise ValueError("only_marks names at least one field for a worksheet")
        return self

    @model_validator(mode="after")
    def _written(self) -> TableauView:
        """What else the adapter writes on a row, and which views are read once."""
        if reserved := sorted({"view", "worksheet", "period"} & set(self.reports)):
            raise ValueError(f"reports can't name {reserved[0]}: the adapter writes that field on every row")
        if both := sorted(set(self.filters) & set(self.reports)):
            raise ValueError(f"reports names {both[0]}, which filters already writes")
        if any(not n.strip() or len(n) > 100 for n in self.reports) or len(set(self.reports)) != len(
            self.reports
        ):
            raise ValueError("reports lists filter names, each once")
        past = self.each_past
        if past is not None and (
            not past.strip() or past in {"view", "worksheet", "period", *self.filters, *self.reports}
        ):
            raise ValueError("each_past names one filter that neither filters nor reports writes")
        if self.period_text is not None:
            if self.period is not None:
                raise ValueError("a view declares period or period_text, not both")
            safe_pattern(self.period_text, groups=1)
        return self

    @field_validator("suppressed_by")
    @classmethod
    def _suppressed_by(cls, v: dict[str, str]) -> dict[str, str]:
        if any(not k.strip() or not m.strip() or k == m for k, m in v.items()):
            raise ValueError("suppressed_by maps a count field to another field that carries its marker")
        return v

    @field_validator("suppression_words")
    @classmethod
    def _words(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        if any(not w or w != w.strip() for w in v):
            raise ValueError("suppression_words are the dashboard's own words, never blank or padded")
        return v

    @model_validator(mode="after")
    def _marker_words(self) -> TableauView:
        if self.suppressed_by and not self.suppression_words:
            raise ValueError(
                "a view with suppressed_by declares the suppression_words its marker fields write"
            )
        return self

    @field_validator("view")
    @classmethod
    def _view(cls, v: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", v):
            raise ValueError("view must be the view's URL name (letters, digits, - and _)")
        return v

    @field_validator("worksheets")
    @classmethod
    def _hashes(cls, v: dict[str, str]) -> dict[str, str]:
        if not v or not all(re.fullmatch(r"[0-9a-f]{64}", h) for h in v.values()):
            raise ValueError("worksheets must map each worksheet name to its 64-character layout sha256")
        return v


class PrintedTotal(_Strict):
    """A total a tab prints, to compare with the same total in the data read from it (page_pictures.py). A
    difference is a data check for a person to review; it blocks nothing and enters no answer."""

    view: str
    worksheet: str
    # The worksheet's field to add up, by its caption, over the rows whose fields show these values.
    field: str
    where: dict[str, str] = {}
    # The words printed beside the number, and on which side of them it stands.
    label: str = Field(min_length=1)
    number: Literal["before", "after"] = "after"


class Tableau(_Strict):
    views: list[TableauView]
    # The tab that carries the dashboard's notes and definitions, where it has one: no data is read from it, only
    # the picture the scheduled job keeps.
    notes_view: str | None = Field(default=None, min_length=1)
    printed_totals: list[PrintedTotal] = []
    # The addresses a source's stored reads already fetched, so a past value of an each_past filter is read once.
    # Set by the job that reads (history.holding), never by a catalog entry.
    _held: frozenset[str] = PrivateAttr(default=frozenset())

    @property
    def held(self) -> frozenset[str]:
        return self._held

    def holding(self, urls: Iterable[str]) -> Tableau:
        """This block, told which addresses the stored reads already fetched."""
        out = self.model_copy()
        out._held = frozenset(urls)
        return out

    @model_validator(mode="after")
    def _tabs(self) -> Tableau:
        if unknown := sorted({t.view for t in self.printed_totals} - {v.view for v in self.views}):
            raise ValueError(f"printed_totals names views that aren't read: {', '.join(unknown)}")
        reported: set[tuple[str, str]] = set()
        for v in self.views:
            if v.each_past is not None and (v.view, v.each_past) not in reported:
                raise ValueError(
                    f"each_past: {v.each_past} needs an earlier view of the tab {v.view} that reports it, which says "
                    "the value the page opens on"
                )
            reported |= {(v.view, name) for name in v.reports}
        return self


# The reviewed list of what counts as a government host under the maintainer's access policy (robots.txt on such a
# host does not stop the crawler; see crawl.Robots). One place in code: a catalog entry's `government_host: true`
# is refused for any other host, so a typo or a copied entry can't switch robots.txt off for a commercial host.
# Add a suffix or a domain only through review.
GOVERNMENT_HOST_SUFFIXES: tuple[str, ...] = (
    ".gov",  # US federal, state, county and city governments (.gov is restricted to US government bodies)
    ".mil",
    ".mi.us",  # Michigan state and local governments under the .us locality space
    ".state.us",
)
# Government bodies whose own domain is not under one of the suffixes above: Michigan's county and district health
# departments and counties (#1293), each named. michigan.gov and detroitmi.gov are listed for the record (they are
# .gov already). Being listed doesn't turn robots.txt off: only a reviewed catalog entry's government_host does.
# The list works this way, chosen in #1295: a host here counts as a government host everywhere
# (is_government_host). A source on one still needs a catalogued host and a reviewed contract.
GOVERNMENT_DOMAINS: tuple[str, ...] = (
    "michigan.gov",
    "detroitmi.gov",
    "waynecounty.com",  # Wayne County, Michigan
    "oakgov.com",  # Oakland County, Michigan
    "macombgov.org",  # Macomb County, Michigan
    "washtenaw.org",  # Washtenaw County Health Department
    "allegancounty.org",  # Allegan County Health Department
    "barryeatonhealth.org",  # Barry-Eaton District Health Department
    "baycounty-mi.gov",  # Bay County Health Department (older address)
    "bldhd.org",  # Benzie-Leelanau District Health Department
    "bchdmi.org",  # Berrien County Health Department
    "bhsj.org",  # Branch-Hillsdale-St. Joseph Community Health Agency
    "cmdhd.org",  # Central Michigan District Health Department
    "chippewahd.com",  # Chippewa County Health Department
    "phdm.org",  # Public Health, Delta and Menominee Counties
    "didhd.org",  # Dickinson-Iron District Health Department
    "dhd10.org",  # District Health Department #10
    "dhd2.org",  # District Health Department #2
    "dhd4.org",  # District Health Department #4
    "hchd.us",  # Huron County Health Department
    "ioniacounty.org",  # Ionia County Health Department
    "lenaweehealthdepartment.org",  # Lenawee County Health Department
    "lchd.org",  # Livingston County Health Department
    "lmasdhd.org",  # LMAS District Health Department
    "mqthealth.org",  # Marquette County Health Department
    "mmdhd.org",  # Mid-Michigan District Health Department
    "muskegonhealth.net",  # Public Health Muskegon County
    "nwhealth.org",  # Health Department of Northwest Michigan
    "miottawa.org",  # Ottawa County Department of Public Health
    "saginawpublichealth.org",  # Saginaw County Health Department
    "sanilachealth.com",  # Sanilac County Health Department
    "health.shiawassee.net",  # Shiawassee County Health Department
    "shiawasseechd.net",  # The same department: health.shiawassee.net redirects here (seen 26 Dec 2026)
    "stclaircounty.org",  # St. Clair County Health Department
    "tchd.us",  # Tuscola County Health Department
    "vbcassdhd.org",  # Van Buren/Cass District Health Department
    "wuphd.org",  # Western Upper Peninsula Health Department
    "wupdhd.org",  # The same department's other domain, on its own 2018 assessment (web search, 26 Dec 2026)
    "health.ingham.org",  # Ingham County Health Department
    # Michigan cities of about 50,000 people or more (#1293). Evidence for each, from web search results only on
    # 26 Dec 2026 (no page was opened): pages on the domain carry the city's own City Hall address or departments,
    # and a directory or encyclopedia entry gives the domain as the city's official site. No county or state page
    # linking any of them was found.
    "cityofwarren.org",  # Warren: One City Square on its own pages
    "a2gov.org",  # Ann Arbor: its own news releases; listed by usgs.gov as the city partner
    "cityofwestland.com",  # Westland: council agendas and assessment pages
    "fhgov.com",  # Farmington Hills: resident information pages
    "cityofflint.com",  # Flint: City Hall, 1101 S. Saginaw St., and department pages
    "cityofsouthfield.com",  # Southfield: 26000 Evergreen Road
    "rochesterhills.org",  # Rochester Hills: 1000 Rochester Hills Dr. and the mayor's office
    "kalamazoocity.org",  # Kalamazoo: 241 W South Street
    "cityofnovi.org",  # Novi: 45175 Ten Mile Road
    "cityoftaylor.com",  # Taylor: 23555 Goddard Road
    "kentwood.us",  # Kentwood: its mayor's office pages
    "mijackson.org",  # Jackson County: www.co.jackson.mi.us redirects here, to its "Official Website" (seen 30 Dec 2026)
)


def is_government_host(host: str) -> bool:
    """True when ``host`` is on the reviewed list of government suffixes and domains (see above)."""
    h = host.lower().rstrip(".")
    return h.endswith(GOVERNMENT_HOST_SUFFIXES) or any(
        h == d or h.endswith("." + d) for d in GOVERNMENT_DOMAINS
    )


class Source(_Strict):
    """Where and how a source is read: its adapter type, that type's config block, and the shared settings.

    ``type`` names one adapter type (source_config.TYPE_NAMES); ``portal`` is its older name, read for one release
    (``who_gho`` means ``odata``). An entry gives one of the two, never both. A type's own settings go in a block
    named after it (``https_file: {...}``), checked by that type's strict config model; a block or a legacy field
    of another type is refused, so each setting has one place.
    """

    portal: Literal["socrata", "who_gho", "https_csv", "tableau", "doi"] | None = None
    type: TypeName | None = None
    host: str
    dataset: str
    landing_url: str
    api_url: str
    encoding: str = "utf-8"  # https_csv only: the file's text encoding, from the publisher's documentation
    tableau: Tableau | None = None  # tableau only: the views and worksheets read
    # A government host (only a host on the reviewed list GOVERNMENT_HOST_SUFFIXES / GOVERNMENT_DOMAINS): by the
    # maintainer's access policy a robots.txt disallow there does not stop the crawler, nor (owner decision,
    # 25 Nov 2026) does a 401, 403 or 429 on its robots.txt: the crawl goes on with the honest user agent and at
    # least 10 s between requests, and the override is recorded. Default false: robots.txt is honoured in full,
    # and a 401/403/429 on it blocks the host for the run. A 401/403/429 on a data page blocks every host.
    government_host: bool = False
    # The host answers only a real browser (browser_fetch.py): Tableau Server views, michigan.gov behind Akamai.
    browser: bool = False
    # doi only: the conference years, and the other bibliographic APIs read for the same DOIs (OpenAlex, Europe
    # PMC). Every host fetched is named here, so the fetcher's allowlist stays the catalog's.
    supplements: list[Supplement] = Field(default_factory=list)
    enrich_hosts: list[str] = Field(default_factory=list)
    # doi only: the conference's short key (``harvest-doi <conference>``) and its name on every row.
    conference: str | None = None
    conference_name: str | None = None
    # The type blocks (ADR 0016): at most one, the one named by the source's type.
    socrata: SocrataConfig | None = None
    odata: ODataConfig | None = None
    https_file: HttpsFileConfig | None = None
    html_table: HtmlTableConfig | None = None
    pdf_table: PdfTableConfig | None = None
    dashboard_export: DashboardExportConfig | None = None
    eutils: EutilsConfig | None = None
    openalex: OpenAlexConfig | None = None
    # Named extensions this source opts in to (adapters.extensions.EXTENSIONS), in the order they run.
    extensions: list[ExtensionUse] = Field(default_factory=list)
    # A slower pace for this source than the access policy's own (e.g. a site whose terms ask for 120 s). It can
    # only slow the crawl: the core waits the longest of this, 10 s on paced hosts, robots.txt's Crawl-delay or
    # Request-rate, and an API's published rate.
    min_interval_s: float | None = Field(default=None, gt=0, le=3_600, allow_inf_nan=False)
    # The longest wait for the next bytes of an answer, for this source only (ADR 0023 section 4): for a publisher
    # whose declared request answers only after a long query (CDC AtlasPlus, 80 to 90 s). It can only lengthen the
    # wait: from fetch.READ_TIMEOUT_S up to, not including, crawl.FETCH_TIMEOUT_S, which bounds every attempt. Only
    # on a source that declares a request (never read live) and is not read by the browser.
    read_timeout_s: float | None = Field(default=None, allow_inf_nan=False)
    # Paths on this source's own host it may fetch beyond its catalogued URLs (index links, listing items), each
    # matched whole against the normalised path. Empty: only the catalogued URLs and paths under them.
    scope_paths: list[str] = Field(default_factory=list)
    # How a private-store job reads this publisher: batches, gaps and the wait after a refusal (source_config.Fetching).
    fetching: Fetching = Field(default_factory=Fetching)

    @field_validator("host")
    @classmethod
    def _lower_host(cls, v: str) -> str:
        if not re.fullmatch(r"[a-z0-9.-]+", v):
            raise ValueError("host must be a bare lower-case DNS name")
        return v

    @property
    def kind(self) -> str:
        """The adapter type this source is read by (``type``, or the type its older ``portal`` name means)."""
        if self.type is not None:
            return self.type
        return PORTAL_TYPES[str(self.portal)]

    @property
    def hosts(self) -> frozenset[str]:
        """The hosts this one source is fetched from: its publisher host and, for a doi source, its enrich hosts."""
        return frozenset((self.host, *self.enrich_hosts))

    @property
    def resolves_link(self) -> bool:
        """The file's link comes from publisher metadata (a resolve extension), so every hop to it is checked
        against ``scope_paths`` alone by the type, and the getter follows no redirect for this source itself."""
        return any(u.hook == "resolve" for u in self.extensions)

    @field_validator("enrich_hosts")
    @classmethod
    def _lower_hosts(cls, v: list[str]) -> list[str]:
        for h in v:
            if not re.fullmatch(r"[a-z0-9.-]+", h):
                raise ValueError("enrich_hosts must be bare lower-case DNS names")
        return v

    @field_validator("api_url", "landing_url")
    @classmethod
    def _https(cls, v: str) -> str:
        if not v.startswith("https://"):
            raise ValueError("publisher URLs must be https")
        return v

    @field_validator("scope_paths")
    @classmethod
    def _scope(cls, v: list[str]) -> list[str]:
        return [scope_pattern(p) for p in v]

    @field_validator("conference")
    @classmethod
    def _conference(cls, v: str | None) -> str | None:
        if v is not None and not re.fullmatch(r"[a-z][a-z0-9_]{1,30}", v):
            raise ValueError("a doi source names its conference key (lower case, e.g. idweek)")
        return v

    @field_validator("supplements")
    @classmethod
    def _years_once(cls, v: list[Supplement]) -> list[Supplement]:
        years = [s.year for s in v]
        if len(set(years)) != len(years):
            raise ValueError("a doi source lists each conference year once")
        return v

    def config(self) -> Strict:
        """This source's type config: its block, or the type's defaults when it gives none."""
        block = getattr(self, self.kind) if self.kind in TYPE_BLOCKS else None
        return block if isinstance(block, Strict) else CONFIG_MODELS[self.kind]()

    def _read_timeout_checked(self) -> None:
        from health_data_registry.crawl import FETCH_TIMEOUT_S
        from health_data_registry.fetch import READ_TIMEOUT_S

        t = self.read_timeout_s
        if t is None:
            if self.kind == "dashboard_export":
                # Without it every AtlasPlus answer (70 to 90 seconds) would time out at the default and be re-sent,
                # each re-send another slow query on CDC's server (ADR 0023 sections 4 and 6).
                raise ValueError(
                    "a dashboard_export source sets read_timeout_s: how long its publisher takes to answer (ADR 0023)"
                )
            return
        if not READ_TIMEOUT_S <= t < FETCH_TIMEOUT_S:
            raise ValueError(
                f"read_timeout_s can only lengthen the wait for an answer: from {READ_TIMEOUT_S:g} seconds up to, not "
                f"including, {FETCH_TIMEOUT_S:g} (the most any one attempt may take), not {t:g}"
            )
        if getattr(self.config(), "request", None) is None:
            raise ValueError(
                "read_timeout_s is for a source that declares a request (ADR 0023); this one declares none"
            )
        if self.browser:
            raise ValueError("read_timeout_s applies to the plain fetcher, not a browser: true source")

    def _dashboard_urls_checked(self) -> None:
        from health_data_registry.access import ScopeRefused, normalise

        cfg = self.dashboard_export
        if cfg is None:
            return
        try:
            api = urlsplit(normalise(self.api_url))
        except ScopeRefused:
            api = None  # an api_url the fetcher refuses anyway; nothing for these URLs to collide with
        for name, url in (
            ("codebook_url", cfg.atlasplus.codebook_url),
            ("notes_url", cfg.atlasplus.notes_url),
        ):
            try:
                norm = normalise(url)
            except ScopeRefused as e:
                raise ValueError(f"the atlasplus {name} is not a plain https link: {e}") from None
            parts = urlsplit(norm)
            if parts.hostname not in self.hosts:
                raise ValueError(
                    f"the atlasplus {name} must be on the source's own host ({self.host}), not {url}"
                )
            if norm != url or parts.query:
                raise ValueError(
                    f"the atlasplus {name} is written in full, with no query: {norm.split('?')[0]}, not {url}"
                )
            if api is not None and (parts.hostname, parts.path) == (api.hostname, api.path):
                raise ValueError(
                    f"the atlasplus {name} can't be the api_url endpoint, which answers only the declared request"
                )

    @property
    def own_read_paths(self) -> list[str]:
        """The exact paths this source's type reads beside its catalogued URLs: an AtlasPlus codebook and notes."""
        cfg = self.dashboard_export
        if cfg is None:
            return []
        return [unquote(urlsplit(u).path) for u in (cfg.atlasplus.codebook_url, cfg.atlasplus.notes_url)]

    @model_validator(mode="after")
    def _kept_links_on_own_hosts(self) -> Source:
        from health_data_registry.adapters.extensions.page_attributes import linked_hosts

        for use in self.extensions:
            if use.name == "page_attributes" and (other := sorted(linked_hosts(use.args) - self.hosts)):
                raise ValueError(
                    f"page_attributes keeps links only on the source's own hosts ({', '.join(sorted(self.hosts))}): "
                    f"href_prefix names {', '.join(other)}; correct it, or catalogue that host for this source"
                )
        return self

    @model_validator(mode="after")
    def _type_settings(self) -> Source:
        if (self.portal is None) == (self.type is None):
            raise ValueError(
                "a source names its adapter type once: type (or, for one more release, portal), not both or neither"
            )
        kind = self.kind
        for name in TYPE_BLOCKS:
            if name != kind and getattr(self, name) is not None:
                raise ValueError(f"the {name} block applies only to type {name}; this source is type {kind}")
        if kind in BLOCK_REQUIRED and getattr(self, kind) is None:
            raise ValueError(f"a {kind} source gives its settings in a {kind} block")
        for name, owner in LEGACY_FIELDS.items():
            default = Source.model_fields[name].get_default(call_default_factory=True)
            if owner != kind and kind not in ALSO_FOR.get(name, ()) and getattr(self, name) != default:
                raise ValueError(f"{name} applies only to type {owner}; this source is type {kind}")
        missing = [name for name in REQUIRED_LEGACY.get(kind, ()) if not getattr(self, name)]
        if missing:
            raise ValueError(f"a {kind} source gives {', '.join(missing)}")
        # ADR 0021: a declared POST goes to the source's own api_url by the plain fetcher, never the browser.
        if getattr(self.config(), "request", None) is not None:
            if self.browser:
                raise ValueError("a declared request is never sent through the browser; drop browser: true")
            if not self.api_url:
                raise ValueError(
                    "a declared request goes to the source's api_url, which this source doesn't give"
                )
        self._read_timeout_checked()
        self._dashboard_urls_checked()
        if self.government_host and not is_government_host(self.host):
            raise ValueError(
                f"government_host is accepted only for hosts on the reviewed list of government suffixes and "
                f"domains (registry.GOVERNMENT_HOST_SUFFIXES, GOVERNMENT_DOMAINS); {self.host} is not on it"
            )
        from health_data_registry.adapters.extensions import check_uses

        check_uses(kind, self.extensions)
        if self.resolves_link and not self.scope_paths:
            # A resolved link (and every redirect from it) must match one of scope_paths whole; the paths under
            # api_url and landing_url don't count for it (https_file). Without them every resolved link would be
            # refused at fetch time, so say so at load instead.
            raise ValueError(
                "a source that resolves its file's link (a resolve extension) declares the paths that link may "
                "take (scope_paths)"
            )
        if self.resolves_link and getattr(self.config(), "request", None) is not None:
            # Two ways of choosing the file: the link a resolve extension reads from metadata, or the answers to a
            # declared request (ADR 0021). A source takes one.
            raise ValueError(
                "a source finds its file one way: a resolve extension or a declared request (request), not both"
            )
        if self.resolves_link and getattr(self.config(), "format", None) == "json":
            # A JSON source reads its own api_url, or one URL per year (query_years); a resolver would be ignored.
            raise ValueError(
                "a resolve extension names one csv or xlsx file; a json source reads its own api_url"
            )
        return self


# The type blocks on Source: one per adapter type with settings of its own.
TYPE_BLOCKS: tuple[str, ...] = (
    "socrata",
    "odata",
    "https_file",
    "html_table",
    "pdf_table",
    "dashboard_export",
    "eutils",
    "openalex",
)


# How the GBD cause or pathogen a crosswalk names relates to the observed condition: the contract's gbdScope.
GbdScope = Literal["same", "broader", "narrower"]
GBD_SCOPES: tuple[str, ...] = get_args(GbdScope)


class GbdCause(_Strict):
    condition: str
    cause: str
    pathogen: str | None = None


class Gbd(_Strict):
    location_column: str | None = None
    causes: list[GbdCause] = Field(default_factory=list)
    # Why a condition here has no GBD cause, in plain words with where that was checked (e.g. "GBD 2023 has no Lyme
    # disease cause: the IHME GBD connector's lookup_term found none on 25 Nov 2026"). get_aligned_with_gbd says it
    # beside the observed rows; None when no one has checked yet.
    no_cause: str | None = None


Shape = Literal[
    "surveillance_series",
    "frequency_table",
    "rate_table",
    "estimate_table",
    "record_level",
    "registry",
    "wide_indicators",
]


# Where a source's rows may live (ADR 0009, licences decide mirroring); CatalogEntry.tier. Whether the open data
# release carries a public-tier source's files is a separate, reviewed choice (CatalogEntry.hosting).
#   public   redistribution allowed: snapshotted in the lake (published only when `hosting: public`)
#   live     redistribution forbidden: read from the publisher; raw data never stored, the project's own
#            tables saved privately (kept_live.py)
#   private  redistribution forbidden, `private_store` set: kept only in that source's own private store
#            (lake/private/<id>/ locally, one private Hugging Face dataset per source for the hosted server)
Tier = Literal["public", "live", "private"]
# What a private store holds (CatalogEntry.private_store), declared and never inferred from other fields (#768):
#   records  the publisher's records as sent (private.write_records), read through the source's compiled models in
#            memory on each read, as a live read is (models_in_memory)
#   rows     rows by contract column (private.write_rows) that the tools read themselves: the conference abstract
#            indexes, whose models run only in a private-tier dbt build
PrivateStore = Literal["records", "rows"]


# The hub's infectious-disease areas: one Hugging Face collection per area, and a tag on each dataset card.
IdArea = Literal[
    "hiv",
    "stis",
    "hepatitis",
    "tb",
    "hais_amr",
    "respiratory",
    "vaccine_preventable",
    "enteric",
    "vector_borne",
    # Diseases on WHO's list of neglected tropical diseases with no closer area above (leprosy, rabies).
    "neglected_tropical",
]


# dim_condition's name_kind for the older alias form (an alias, its source and who reviewed it, no quote or note).
CATALOG_ALIAS_KIND = "catalog_alias"

AliasReview = Literal["publisher_codebook", "pending_maintainer_review", "maintainer_reviewed"]


class ConditionAlias(_Strict):
    """Another name for one of the publisher's condition labels (hard rule 1).

    An alias comes only from the publisher's own codebook (review publisher_codebook, with its URL in source) or
    from a declaration a maintainer reviews (pending_maintainer_review until they do). Never from eval or trial
    wording. dim_condition reads each as a name of kind catalog_alias. The catalog holds an alias only for a
    source with several conditions; on a one-condition source it is one of its contract's `synonyms`.
    """

    alias: str
    label: str
    source: str
    review: AliasReview


class Conditions(_Strict):
    """The publisher's own condition labels for one dataset: the vocabulary get_series accepts.

    `dimension` is the semantic-model dimension that holds the label (None when the whole dataset is one
    condition). `labels` are copied exactly as the publisher writes them, and `source` says where the list comes
    from (the codebook or the contract's documented list). `validate` compares each label a snapshot holds as
    answers show it (Dataset.unlisted_labels) and fails on one not listed here; the release build only warns.
    """

    dimension: str | None = None
    source: str = ""
    labels: list[str] = Field(default_factory=list)
    aliases: list[ConditionAlias] = Field(default_factory=list)
    # Labels whose counts are not cases in people (animals, screening swabs), each with the reason in plain words,
    # read from the label itself: get_rate, compare_rates and get_trend(fit_on="rates") label a rate per 100,000
    # people from them as not a rate of disease in people (ADR 0018).
    not_a_human_case_count: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _consistent(self) -> Conditions:
        if len(set(self.labels)) != len(self.labels):
            raise ValueError("conditions.labels lists a label twice")
        if any(not str(x).strip() for x in self.labels):
            raise ValueError("conditions.labels has an empty label")
        if self.labels and not self.source.strip():
            raise ValueError("conditions.source must say where the labels come from (codebook or contract)")
        if self.dimension is not None and not self.labels:
            raise ValueError("conditions.dimension is set but no labels are listed")
        for a in self.aliases:
            if a.label not in self.labels:
                raise ValueError(
                    f"alias {a.alias!r} points to {a.label!r}, which is not in conditions.labels"
                )
            if not a.source.strip():
                raise ValueError(f"alias {a.alias!r} needs a source (codebook URL or reviewed declaration)")
        for label, why in self.not_a_human_case_count.items():
            if label not in self.labels:
                raise ValueError(f"not_a_human_case_count names {label!r}, which is not in conditions.labels")
            if not why.strip():
                raise ValueError(f"not_a_human_case_count for {label!r} needs a reason in plain words")
        return self


class ApaCitation(_Strict):
    """What an APA 7th edition data set citation needs that the entry doesn't already declare: the author as an
    organisation's full name (agency is often an abbreviation), the publisher (left out when it is the author),
    the year the data set was published (None: it updates, so "n.d." and a retrieval date), and the data set's
    own URL where landing_url is a dashboard or page about it."""

    author: str
    publisher: str | None = None
    year: int | None = None
    url: str | None = None


class DbtModels(_Strict):
    """Why a catalogued source has no staging, intermediate or mart model yet, or never will (docs/dev/README.md,
    Adding a dataset). Every source has all three unless its catalog entry declares this, with its reason;
    tests/test_model_completeness.py reads it. "pending": the models are on their way, in the issue or pull
    request tracked_in names; "exempt": a maintainer's decision that the source never gets them."""

    status: Literal["pending", "exempt"]
    reason: str
    tracked_in: str | None = None

    @model_validator(mode="after")
    def _explained(self) -> DbtModels:
        if not self.reason.strip():
            raise ValueError("dbt_models.reason says why the source has no dbt models")
        if self.status == "pending" and not re.fullmatch(r"#\d+", self.tracked_in or ""):
            raise ValueError(
                "a pending dbt_models entry names its issue or pull request in tracked_in ('#123')"
            )
        return self


class Discontinued(_Strict):
    """A publisher's own statement that it stopped updating a table: the date, its words, and the https page that
    says so (hard rule 1). Every answer from the source carries it (tools.provenance_notes), so a figure from a
    table that ended is never read as current."""

    date: dt.date
    statement: str
    source: str

    @model_validator(mode="after")
    def _quoted(self) -> Discontinued:
        if not self.statement.strip():
            raise ValueError("discontinued.statement quotes the publisher's own words")
        url = urlsplit(self.source)
        if url.scheme != "https" or not url.hostname:
            raise ValueError("discontinued.source is the https page that says the table stopped")
        return self


class CopyOf(_Strict):
    """A source read from another body's copy of the publisher's data set, because the publisher's own file can't be
    reached (ADR 0002's dated exception, given by the maintainer for one source at a time). Every answer from the
    source says so (tools.copy_note). It marks the entry for replacement: when the publisher's file is back, the source
    points at it and this block goes."""

    holder: str  # who keeps the copy, as an answer names it
    title: str  # the publisher's own name for the data set
    url: str  # the publisher's own page for it
    approved: dt.date  # when the maintainer allowed it
    decision: str  # the maintainer's own words
    why: str  # why the publisher's own file can't be read, in plain words

    @model_validator(mode="after")
    def _complete(self) -> CopyOf:
        if not all(v.strip() for v in (self.holder, self.title, self.decision, self.why)):
            raise ValueError("copy_of names the holder, the title, the maintainer's decision and why")
        url = urlsplit(self.url)
        if url.scheme != "https" or not url.hostname:
            raise ValueError("copy_of.url is the https page of the publisher's own data set")
        return self

    def statement(self, agency: str) -> str:
        """Whose figures these are, whose copy was read and why, as answers and the hub's cards say it."""
        return (
            f"they are {agency}'s, from its data set \"{self.title}\" ({self.url}), read from {self.holder}'s copy "
            f"because {self.why}. A copy can differ from {agency}'s own file, which will replace it once it can be "
            "read."
        )


# Where a source's data files may be published (CatalogEntry.hosting). One named type, so the CLI's
# `check-contracts --hosting` choices come from it and stay a plain list of values whatever the field becomes.
Hosting = Literal["public", "private"]


class ApiColumns(_Strict):
    """The columns that record the answer an enriching API gave a row (hard rule 8)."""

    source_url: str
    raw_sha256: str
    retrieved_at: str


# What every answer from a source served by infection tag says (CatalogEntry.infection_tags): added to its caveats
# when the field is set, so no surface can serve the selection without saying it is one.
INFECTION_ONLY_CAVEAT = (
    "This meeting covers more than infectious disease, so only abstracts whose title or text matches the registry's "
    "fixed words for an infection are shown. The words can miss some infection abstracts and can include some that "
    "are mainly about something else, so an abstract not found here may still have been presented."
)


class ResearchColumns(_Strict):
    """Which column of a research-index source (conference abstracts) holds each role the harvester and the
    publish checks read, declared in its catalog entry rather than written in code (hard rule 16, #1066). Every
    column named here must be one of the contract's columns (cross-checked at load)."""

    text: str  # the abstract's text, private unless its licence allows a public copy (publish.private_text)
    text_tier: str | None = None  # public, private or link_only, kept with the text
    text_licence: str | None = None  # the article licence the tier was read from, kept with the text
    # What a row of this research-index source is: find_prior_work says it beside each result, and never passes a
    # meeting abstract off as a published paper.
    record_type: Literal["meeting_abstract", "published_paper"] = "meeting_abstract"
    # Columns searched for a condition, data set or place besides the title and text (a paper's subject headings).
    search: list[str] = Field(default_factory=list)
    # Where ``text`` is made on each read, the stored columns it is made from (JSON values of the publisher's own
    # parts), so the release leak check can read what the store holds.
    text_stored: list[str] = Field(default_factory=list)
    ids: list[str] = Field(
        default_factory=list
    )  # PubMed ids an enriching API gave, kept when it can't be read
    attribution: Attribution | None = (
        None  # the attribution fields a public (CC BY or CC0) abstract must carry
    )
    provenance: dict[str, ApiColumns] = Field(default_factory=dict)  # by enriching API
    # The columns every research-index row shares with the other conferences' rows, so all land in one index.
    index: list[str] = Field(default_factory=list)

    def named(self) -> list[str]:
        """Every column named here."""
        out = [
            self.text,
            self.text_tier,
            self.text_licence,
            *self.ids,
            *self.index,
            *self.search,
            *self.text_stored,
        ]
        if self.attribution is not None:
            out += [getattr(self.attribution, f) for f in ATTRIBUTION_FIELDS]
        out += [
            c for api in self.provenance.values() for c in (api.source_url, api.raw_sha256, api.retrieved_at)
        ]
        return [c for c in out if c is not None]


class History(_Strict):
    """How a dashboard the publisher overwrites accumulates in its private store (history.py)."""

    # How often the source is read (days between reads): the fill workflow runs daily and reads a source when due.
    read_every_days: int = Field(ge=1)
    # The publisher fields that identify one figure across reads (e.g. the week and the diagnosis).
    key: list[str] = Field(min_length=1)
    # Which stored rows answers read: for each key the newest read that had it (a week that drops off stays), only
    # the newest read (a table replaced whole), or every read (a running total: each read is an observation).
    keep: Literal["latest_of_each", "latest_read", "every_read"]
    # Why the source isn't read on a schedule for now, in plain words; unset when it is. The scheduled fill leaves it
    # out (a run by hand still tries it), and no answer reads it live: with no stored read it says the figures aren't
    # available here.
    blocked: str | None = Field(default=None, min_length=1)
    # Publisher fields only the stored reads hold: the publisher replaced the page that sent them. The contract
    # still reads them from those reads, and the drift check doesn't ask the publisher for them.
    retired_fields: list[str] = Field(default_factory=list)
    # Fields the registry began to write after some reads were stored (a dashboard filter's value): those reads
    # hold none, and are still read, with the field empty.
    added_fields: list[str] = Field(default_factory=list)
    # What an added field held on reads stored before it was written, where how those reads were made fixes it (the
    # filter value the dashboard opened on). A field not named here is empty on them.
    earlier_values: dict[str, str] = Field(default_factory=dict)
    # With latest_of_each: the fields that name one published table (a split of one year). The newest read that has
    # a table replaces it whole, so a category the publisher took out of it is not served beside the new figures.
    replaced_whole_by: list[str] = Field(default_factory=list)
    # Fields that say where a row is printed (its row number), not what it says: a change in them alone between two
    # reads is not a revision.
    positions: list[str] = Field(default_factory=list)


class CatalogEntry(_Strict):
    id: str
    title: str
    # What the source holds, in one line: its port's description in the open data hub's data product
    # (product.hub_ports). Unset, the title stands.
    summary: str | None = None
    agency: str
    publisher: str
    level: Literal["federal", "state", "county", "city", "international"]
    country: str | None = None
    research_areas: list[str]
    id_areas: list[IdArea] = Field(default_factory=list)
    years: Years
    geography: list[str]
    # Set only when the publisher says the source's "Region N" places are the HHS regions (never Census divisions or
    # a network's own regions): a question about a state with no figure is told which region holds it.
    region_scheme: Literal["hhs"] | None = None
    # States or territories the publisher's own region list for this source leaves out: no region is named for them.
    region_left_out: list[str] = Field(default_factory=list)
    shape: Shape
    grain: str
    refresh: Literal["daily", "weekly", "monthly", "quarterly", "annual", "irregular"]
    licence: Licence
    citation: str
    # The APA 7th edition data set citation's parts (tools.apa_citation); validate fails without it.
    apa: ApaCitation | None = None
    source: Source
    codebook_url: str
    caveats: list[str] = Field(default_factory=list)
    # Caveats about one condition only, keyed by the condition its series answers (a declared series' condition, or a
    # catalogued label a generic series binds; _cross_check): an answer about that condition carries them beside its
    # figures, one about another condition of the source doesn't (caveats_for).
    condition_caveats: dict[str, list[str]] = Field(default_factory=dict)
    gbd: Gbd = Field(default_factory=Gbd)
    conditions: Conditions = Field(default_factory=Conditions)
    contract: str
    semantic_model: str
    status: Literal["draft", "reviewed"]
    # Whether the open data release may carry this source's data files. Private unless a maintainer's reviewed
    # catalog change says public; only `hosting: public` is planned by the weekly refresh or published.
    hosting: Hosting = "private"
    # Where the rows live when the licence forbids redistribution: unset, they are read live from the publisher
    # per question (live.py); set, they are kept only in the source's own private store (private.py), never in
    # the public lake or a release, and it says what that store holds (PrivateStore: records or rows). Needs
    # `hosting: private` and a licence that forbids redistribution.
    private_store: PrivateStore | None = None
    # A private store of records for a dashboard the publisher overwrites: every changed read is kept, dated
    # (History, history.py), and the source is read on the declared schedule.
    history: History | None = None
    # A research-index source's column roles (ResearchColumns): what the harvester and the publish checks read.
    research_columns: ResearchColumns | None = None
    # For a meeting that covers more than infectious disease (hard rule 11): the condition tags of
    # control_plane/research_tags.yaml that count as an infection. When set, only abstracts that carry one are served;
    # the private store keeps them all. The selection is made on each read, by the rules of that day, over each
    # abstract's title and text (private.served_rows), and INFECTION_ONLY_CAVEAT joins the caveats.
    infection_tags: list[str] | None = Field(default=None, min_length=1, exclude_if=lambda v: v is None)
    # Set only when the source lacks a staging, intermediate or mart model (DbtModels); unset means it has all three.
    dbt_models: DbtModels | None = None
    # Where a private-store source's models run. Unset, they run in memory over its rows on each read
    # (models_in_memory). `private_tier`: they run only in a dbt build that turns the private tier on
    # (transform_gen.PRIVATE_VAR), over its own private store, and never on a read: for a store whose rows the tools
    # read themselves (the conference abstract indexes).
    models: Literal["private_tier"] | None = None
    # Set when the publisher has stopped updating the table (Discontinued); every answer then says so.
    discontinued: Discontinued | None = None
    # Set only when the figures are read from another body's copy (CopyOf); every answer then says so.
    copy_of: CopyOf | None = None

    @property
    def tier(self) -> Tier:
        """Where the rows may live (Tier)."""
        if self.private_store:
            return "private"
        return "public" if self.licence.redistribution else "live"

    @property
    def served_by_infection_tag(self) -> bool:
        """Only this source's abstracts with an infection tag are served (infection_tags), so what it serves is not
        everything the meeting presented."""
        return self.infection_tags is not None

    @property
    def models_in_memory(self) -> bool:
        """Its compiled dbt models (staging, intermediate, mart) run in memory over its rows on each read (live.py):
        a source read live, and a private store of records (`private_store: records`). Its rows are the publisher's
        records as sent, and dbt runs the same models only on CI's synthetic fixtures. Declared, never inferred: a
        `dbt_models` or `models` entry added or removed can't move a store from one kind to the other (#768)."""
        return self.tier == "live" or self.private_store == "records"

    @property
    def private_tier_models(self) -> bool:
        """Its models are built only in a private-tier dbt build, over its own private store (`models:
        private_tier`), and never run on a read."""
        return self.models == "private_tier"

    @field_validator("infection_tags", mode="before")
    @classmethod
    def _infection_tags_left_blank(cls, v: Any) -> Any:
        # A key with nothing after it must not read as "serve everything". Not run when the key is absent.
        if v is None:
            raise ValueError(
                "infection_tags is blank: list the condition tags that count as an infection, or take the key out "
                "for a meeting that is only about infection"
            )
        return v

    @field_validator("private_store", mode="before")
    @classmethod
    def _private_store_says_what_it_holds(cls, v: Any) -> Any:
        if isinstance(v, bool):
            raise ValueError(
                "private_store says what the store holds: records (the publisher's records, read through the "
                "source's models in memory) or rows (rows by contract column that the tools read themselves)"
            )
        return v

    @model_validator(mode="after")
    def _private_tier_models_need_a_private_store(self) -> CatalogEntry:
        if self.models is not None and (self.private_store != "rows" or self.dbt_models is not None):
            raise ValueError(
                "models: private_tier is for a private store of rows (private_store: rows) that has all three dbt "
                "models (no dbt_models)"
            )
        return self

    @model_validator(mode="after")
    def _a_store_of_rows_says_where_its_models_are(self) -> CatalogEntry:
        # A store of rows runs no models on a read; without `models: private_tier` or a dbt_models entry it would get
        # none at all, and nothing would say so.
        if self.private_store == "rows" and self.models is None and self.dbt_models is None:
            raise ValueError(
                "private_store: rows runs no models on a read, so it says where they are: models: private_tier, or a "
                "dbt_models entry saying why it has none yet"
            )
        return self

    @model_validator(mode="after")
    def _a_store_of_records_has_its_models(self) -> CatalogEntry:
        if self.private_store == "records" and (self.dbt_models is not None or self.models is not None):
            raise ValueError(
                "private_store: records is read through the source's compiled models in memory on each read, so it "
                "has all three dbt models (no dbt_models) and no models: entry; a store whose models aren't ready "
                "is private_store: rows"
            )
        return self

    @model_validator(mode="after")
    def _history_is_a_store_of_records(self) -> CatalogEntry:
        if self.history is not None and self.private_store != "records":
            raise ValueError(
                "history keeps dated reads in a private store of the publisher's records (private_store: records)"
            )
        return self

    @model_validator(mode="after")
    def _declared_request_is_refreshed(self) -> CatalogEntry:
        # ADR 0021: a declared POST is sent by a refresh, never on a clinician's question (a live read).
        if self.tier == "live" and getattr(self.source.config(), "request", None) is not None:
            raise ValueError(
                "a declared request is sent only by a refresh; a source read live (its licence forbids "
                "redistribution) can't declare one"
            )
        return self

    @model_validator(mode="after")
    def _live_only_has_its_models(self) -> CatalogEntry:
        # A live-only source is read only through its compiled models (live.models_for), and `make contracts`
        # generates them from its mart model contract, so it can't land without models, pending or exempt.
        if self.dbt_models is not None and self.tier == "live":
            raise ValueError(
                "a source read live and never stored is read through its models, so it can't declare dbt_models "
                f"{self.dbt_models.status}: add its mart model contract (contracts/models/fct_<id>.odcs.yaml) "
                "and run make contracts"
            )
        return self

    @model_validator(mode="after")
    def _a_copy_is_not_the_publishers_own_host(self) -> CatalogEntry:
        if self.copy_of is not None and urlsplit(self.copy_of.url).hostname == self.source.host:
            raise ValueError(
                "copy_of is for a source read from someone else's copy, but source.host is the publisher's own host: "
                "delete the copy_of block"
            )
        return self

    @model_validator(mode="after")
    def _discontinued_on_its_own_host(self) -> CatalogEntry:
        # The page quoted in every answer from the source is on the publisher's own catalogued host, so a wrong
        # copy-paste can't put another site's page under the publisher's words.
        d = self.discontinued
        if d is not None:
            own = {
                self.source.host,
                urlsplit(self.source.landing_url).hostname,
                urlsplit(self.codebook_url).hostname,
            }
            if urlsplit(d.source).hostname not in own:
                raise ValueError(
                    f"discontinued.source is on {urlsplit(d.source).hostname}, not the source's own host "
                    f"({', '.join(sorted(h for h in own if h))})"
                )
        return self

    @model_validator(mode="after")
    def _infection_tags_select_stored_abstracts(self) -> CatalogEntry:
        if self.infection_tags is None:
            return self
        if self.source.conference is None or self.private_store != "rows" or self.research_columns is None:
            raise ValueError(
                "infection_tags selects stored conference abstracts, so it needs portal: doi, private_store: rows "
                "and research_columns naming the abstract text"
            )
        if INFECTION_ONLY_CAVEAT not in self.caveats:
            self.caveats.append(INFECTION_ONLY_CAVEAT)  # the model is frozen; pydantic made this list its own
        return self

    @model_validator(mode="after")
    def _private_store_is_restricted(self) -> CatalogEntry:
        if self.private_store and (self.licence.redistribution or self.hosting == "public"):
            raise ValueError(
                "private_store is for sources whose licence forbids redistribution (and hosting: private)"
            )
        return self

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not _ID.fullmatch(v):
            raise ValueError("id must be snake_case, 2-63 chars")
        return v

    @model_validator(mode="after")
    def _public_needs_redistribution(self) -> CatalogEntry:
        if self.hosting == "public" and not self.licence.redistribution:
            raise ValueError(
                f"hosting: public needs a licence that allows redistribution; {self.licence.id} does not"
            )
        return self

    def caveats_for(self, conditions: Iterable[str] | None = None) -> list[str]:
        """The caveats an answer about these conditions carries: every general one, and those conditions' own, as
        written. Each once, in catalog order (hard rule 2: nothing is dropped, only kept to the condition it is
        about). A full list that isn't about one condition uses labelled_caveats instead, so each condition's
        caveat names its condition (#764); None here gives every condition's, unlabelled, for checks only."""
        return [*dict.fromkeys(self.caveats), *self.condition_caveats_of(conditions, said=self.caveats)]

    def condition_caveats_of(
        self, conditions: Iterable[str] | None = None, *, said: Sequence[str] = ()
    ) -> list[str]:
        """Only the condition caveats of these conditions (every condition's, when None), each once, leaving out
        only those the answer already says (`said`: the general caveats it carries, if any). What an answer that
        carries no general caveats, or only some, adds for the conditions it is about (analysis.py, published.py);
        a caveat filed both as general and under a condition is never lost (#792)."""
        wanted = None if conditions is None else set(conditions)
        scoped = [
            c for label, cs in self.condition_caveats.items() if wanted is None or label in wanted for c in cs
        ]
        return [c for c in dict.fromkeys(scoped) if c not in said]

    def labelled_caveats(self) -> list[str]:
        """Every caveat, for a full list that isn't about one condition (list_caveats, describe_dataset, query_sql,
        the dataset cards): the general ones, then each condition's own after "For '<condition>': " (#764), so a
        caveat about one condition never reads as if it were about the whole source."""
        return labelled_caveats(self.caveats, self.condition_caveats)

    @property
    def hosted(self) -> bool:
        """True only for `hosting: public` (which also needs a licence that allows redistribution)."""
        return self.hosting == "public"


def labelled_caveats(general: Sequence[str], by_condition: Mapping[str, Sequence[str]]) -> list[str]:
    """The general caveats, then each condition caveat once, after "For '<condition>': " naming every condition it
    is filed under (one text under two keys, by YAML alias, is said once with both). A condition caveat that is also
    a general one is said once, as the general one. Also used on a catalog entry's raw YAML (distribution.py)."""
    labels: dict[str, list[str]] = {}
    for label, cs in by_condition.items():
        name = f"'{label}'"
        for c in cs:
            # A repeat under one condition names it once.
            if c not in general and name not in (named := labels.setdefault(c, [])):
                named.append(name)
    scoped = []
    for c, ls in labels.items():
        names = ls[0] if len(ls) == 1 else f"{', '.join(ls[:-1])} and {ls[-1]}"
        scoped.append(f"For {names}: {c}")
    return [*dict.fromkeys(general), *scoped]


# --------------------------------------------------------------------------------------------- contract

Role = Literal["dimension", "measure", "attribute"]


# How two condition labels a publisher used in different years relate (customProperties.labelCrosswalk):
# same_series when the publisher's own text says the later label continues the earlier one, so a reader may join
# their years; related_not_same when it names them as related but different (a new case definition, a wider
# condition), so both are shown apart and never joined.
LABEL_RELATIONS = ("same_series", "related_not_same")


@dataclass(frozen=True)
class LabelLink:
    """One declared link between a condition label and the label(s) the publisher used for it in later years."""

    earlier: str
    later: tuple[str, ...]
    relation: str
    evidence: str
    quote: str
    note: str

    @property
    def same_series(self) -> bool:
        return self.relation == LABEL_RELATIONS[0]


def _label_links(value: Any, where: str) -> tuple[LabelLink, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise RegistryError(
            f"{where} must be a list of links (earlier, later, relation, evidence, quote, note)"
        )
    out: list[LabelLink] = []
    for item in value:
        keys = {"earlier", "later", "relation", "evidence", "quote", "note"}
        if not isinstance(item, Mapping) or set(item) != keys:
            raise RegistryError(f"{where}: each link has exactly {', '.join(sorted(keys))}")
        later = item["later"]
        if not isinstance(later, list) or not later or not all(str(x).strip() for x in later):
            raise RegistryError(f"{where}: 'later' lists the label(s) that followed {item['earlier']!r}")
        if item["relation"] not in LABEL_RELATIONS:
            raise RegistryError(f"{where}: relation is one of {', '.join(LABEL_RELATIONS)}")
        ev = str(item["evidence"])
        if not ev.startswith("https://") or any(c.isspace() for c in ev):
            raise RegistryError(f"{where}: evidence is the https page of the publisher's own table or notes")
        if not str(item["quote"]).strip() or not str(item["note"]).strip():
            raise RegistryError(
                f"{where}: each link quotes its evidence and says what it means in plain words"
            )
        out.append(
            LabelLink(
                earlier=str(item["earlier"]), later=tuple(str(x) for x in later), relation=str(item["relation"]),
                evidence=ev, quote=str(item["quote"]), note=str(item["note"]),
            )
        )  # fmt: skip
    return tuple(out)


@dataclass(frozen=True)
class Excerpt:
    """A text column's declared excerpt limit (customProperties.excerpt). No tool cuts text to it since the
    maintainer's decision of 23 Dec 2026 (ADR 0027); it is still parsed, so a contract that declares it loads."""

    max_chars: int
    max_share: float


@dataclass(frozen=True)
class PrintedUnder:
    """customProperties.printedUnder (Column.printed_under). out_of_order: the printed tables whose row order isn't
    heading order, each as (column, value) pairs over columns of within."""

    heading: str
    order_by: str
    within: tuple[str, ...]
    out_of_order: tuple[tuple[tuple[str, int | str], ...], ...] = ()


@dataclass(frozen=True)
class Column:
    name: str
    physical_type: str
    logical_type: str
    description: str
    required: bool
    role: Role
    source_field: str
    unit: str | None = None
    missing_codes: tuple[str, ...] = ()
    flag_for: str | None = None
    # customProperties.displayFor: the numeric column whose figure this text column prints as the publisher shows it
    # (WHO: '<0.01 [<0.01 - <0.1]' for 0.01). Where that text says the figure is a limit, the answer says so.
    display_for: str | None = None
    # customProperties.printedBeside: the figure this number is printed beside, where the publisher doesn't say what
    # it is (MDHHS's "618.2 ± 10.7"): shown with the figure in those words, never as an interval.
    printed_beside: str | None = None
    # customProperties.noteFor: the figure this text column says something about (a trend note printed beside a row, why
    # a year is not like the others): shown with each published figure, as it reads.
    note_for: str | None = None
    # customProperties.noteUnless: the column whose value makes this note say nothing new, so it is left off that
    # row (WHO's covered period "2022" on a 2022 row; "2021-2022" is said).
    note_unless: str | None = None
    # A flag column's codes and what the publisher's codebook says each means, e.g. ("-", "no reported cases"): from
    # the column's enum where the publisher documents the whole list, else from customProperties.flagCodes (_flag_codes).
    flag_codes: tuple[tuple[str, str], ...] = ()
    # Place labels that cover only part of the place they are named after: (label, note); "*" means every label.
    partial_places: tuple[tuple[str, str], ...] = ()
    # Labels the publisher renamed between years: (later label, the earlier label it continues).
    renamed_labels: tuple[tuple[str, str], ...] = ()
    # The flag code the publisher's codebook defines as "no reported cases" (NNDSS: '-'). An empty count with it
    # has no number and keeps that meaning: never counted as 0, added up or turned into a rate (issue #173).
    no_cases_code: str | None = None
    # Condition labels whose counts are not new cases of disease in the population (NNDSS: C. auris screening,
    # which counts colonisation found by screening), each with the reason in plain words: (label, why). Declared
    # on the condition column; a rate per 100,000 from them is worked out when asked and labelled with
    # notIncidenceLabel's words (or "not incidence" when it gives none) and this reason (ADR 0018).
    not_incidence: tuple[tuple[str, str], ...] = ()
    # For a notIncidence label, the words its rates are labelled with (NNDSS: 'Candida auris, screening' ->
    # 'screening detections, not incidence', ADR 0018): (label, words).
    not_incidence_label: tuple[tuple[str, str], ...] = ()
    # For a notIncidence label, the label of the same source whose counts are the incidence figure to put beside
    # it (NNDSS: 'Candida auris, screening' -> 'Candida auris, clinical'): (label, counterpart label).
    incidence_counterpart: tuple[tuple[str, str], ...] = ()
    # Condition labels whose counts are deaths, not cases (NNDSS: 'Influenza-associated pediatric mortality'), each
    # with the reason from the publisher's case definition: (label, why). Declared on the condition column; their
    # series are served under the deaths measure (#471), every other label's stay cases.
    counts_deaths: tuple[tuple[str, str], ...] = ()
    # For a countsDeaths label, the ages its deaths are of where the publisher's case definition limits them (NNDSS:
    # pediatric mortality is reported for children under 18): (label, AgeBand). The rate tools divide by the
    # population of those ages where one is loaded, never silently by everyone.
    counts_deaths_ages: tuple[tuple[str, AgeBand], ...] = ()
    # customProperties.mayBeEmpty: true when the contract says this field can be absent or empty in a whole
    # load (e.g. a field the publisher leaves empty in every row). Every other declared field must appear, and
    # it gets no fill-rate check (quality.fill_rate_rules).
    may_be_empty: bool = False
    # customProperties.thousandsSeparator: the character the publisher groups digits with in a numeric text field
    # ("1,234"), an exact structural fact of the publisher's text. Staging drops it only from a value written as
    # whole groups of three digits, so "1,5" is never read as 15.
    thousands_separator: str | None = None
    # customProperties.percentSign: this numeric column's percentages are printed with their sign ("12.5%"), which
    # staging takes off a plain number; what each figure counts is said by the row's measure, never by the sign.
    percent_sign: bool = False
    # customProperties.askedAs: other names people give a place in this column, each with the label it is printed
    # under or read as ("Detroit LHD"): matched to it when asked for, never shown, and no label is changed.
    asked_as: tuple[tuple[str, str], ...] = ()
    # customProperties.inlineCodes: true on a VARCHAR flag column that reads the same publisher field as the
    # numeric column it flags, because the publisher writes a code in place of the number (HepTracker's 'S').
    # Staging then keeps any text that isn't a plain number in the flag and reads it as empty in the number,
    # instead of stopping the load. Declared, never inferred from two columns sharing a field.
    inline_codes: bool = False
    # customProperties.codeList: the closed set of values a column of the project's own records takes, each with
    # what it means (code, meaning), e.g. a control-plane export's decision kinds. Not for publisher data, whose
    # codes come from its codebook (enum or flagCodes). dbt checks the values against it (accepted_values).
    code_list: tuple[tuple[str, str], ...] = ()
    # customProperties.labelCrosswalk on the condition column: how labels the publisher used in different years
    # relate (LabelLink), each with the publisher's own evidence.
    label_links: tuple[LabelLink, ...] = ()
    # The property's enum: every value the contract says this column takes, as published (e.g. Detroit's two
    # legend labels). Place matching uses it to skip a source that can't hold the place asked, without reading it.
    enum: tuple[str, ...] = ()
    # customProperties.measureMeaning on a measure column: (what the figure is, what it is not), in plain words
    # from the publisher's own definition. get_series shows both with every answer that reads the column, so a
    # figure named like a disease (a wastewater level, a vaccination coverage) never reads as its cases.
    meaning: tuple[str, str] | None = None
    # customProperties.periodMarks on a text time column: the mark the publisher writes after a period and what
    # its footnote says the mark means (STI Surveillance: '2024*', "* 2024 data are provisional as of August 14,
    # 2025."), quoted from the publisher. The period keeps the mark as published; every answer row whose period
    # carries it says what it means (staging.period_mark_sql), and the analyses read the period without it.
    period_marks: tuple[tuple[str, str], ...] = ()
    # customProperties.periodSpans on a text time column: a period value that is a whole span ("All Time"), not one
    # year, each with what it covers, in plain words. A question for some years is still answered with its figure,
    # which says it is not limited to them (query.period_span_sql): never dropped, never read as those years'.
    period_spans: tuple[tuple[str, str], ...] = ()
    # customProperties.valueBands on a whole-number dimension column: the publisher's or a published standard's named
    # groups of its values, each label with its lowest and highest value (highest None: and over), e.g. single years
    # of age grouped into the 2000 US standard population's eleven age groups. A metric grouped or filtered by the
    # column reads the group's label (query.value_band_sql); the stored values are never changed.
    value_bands: tuple[tuple[str, int, int | None], ...] = ()
    # customProperties.dateFormat on a DATE or TIMESTAMP column: how the publisher writes the date, as a strptime
    # format (CMS: '%m/%d/%Y'), an exact structural fact of the publisher's text. Staging reads the date with it;
    # the raw layer keeps the text as sent (hard rule 15). Without it, staging reads ISO dates only.
    date_format: str | None = None
    # customProperties.printedUnder on a place column: the publisher prints each row under a heading row of the
    # same table (NNDSS: each state under its census division, each territory under 'US TERRITORIES'), an exact
    # structural fact of the table's printed order. (heading column, order column, columns one printed table is
    # within): the heading a row is printed under is the nearest row at or before it, in that order and within
    # that table, whose heading column is filled. Generated into int_<id> as <column>_printed_under. In a table
    # listed outOfOrder, a row that is no heading takes the one heading its label has in the other tables.
    printed_under: PrintedUnder | None = None
    # customProperties.excerpt: {maxChars, maxShare}, declared on a text column and no longer applied (Excerpt).
    excerpt: Excerpt | None = None

    def period_mark(self, value: object) -> tuple[str, str] | None:
        """The declared mark a period value ends with and what it means, or None."""
        text = str(value).strip()
        return next(((m, why) for m, why in self.period_marks if text.endswith(m) and text != m), None)

    def period_value(self, value: object) -> str:
        """A period as published without its declared mark ('2024*' reads as '2024'); else as published."""
        text = str(value).strip()
        mark = self.period_mark(text)
        return text[: -len(mark[0])] if mark else text

    # customProperties.periodThrough on a year dimension column: the DATE column holding the last day each row's
    # figure covers (NCHS's 'Last date of data period'). A year whose figure stops before 31 December (the year in
    # progress) says so on every answer row (query.period_through_sql); the figure itself is never changed. Every
    # metric that reads the dimension has to read yearly rows only (pin the source's period-kind dimension, e.g.
    # period_group = 'By Year'): a monthly row would otherwise read as a part year. Not yet checked (#628).
    period_through: str | None = None

    def partial_note(self, label: str) -> str | None:
        """The contract's note when this place label covers only part of the place it is named after."""
        notes = {label_key(k): v for k, v in self.partial_places}
        return notes.get(label_key(label), notes.get("*"))

    # The places the contract's conformedDimensions map this column's labels to (match: label), by dim_place name:
    # ("Detroit Case Rate", "Detroit"). Such a label is asked for, matched and shown as its place.
    place_names: tuple[tuple[str, str], ...] = ()

    def place_name(self, label: str) -> str | None:
        """The place the contract says this label stands for, or None when it maps none.

        A bare code the contract renames (renamedLabels) is read by its new name, never as a state's own code: CDC's
        "10" is HHS Region 10, not Delaware's FIPS code, and its "NE" is the Northeast, not Nebraska."""
        key = label_key(label)
        mapped = {label_key(a): b for a, b in self.place_names}.get(key)
        if mapped is not None or not _BARE_CODE.fullmatch(key):
            return mapped
        return {label_key(a): b for a, b in self.renamed_labels}.get(key)

    def canonical_label(self, label: str) -> str:
        """The label key a renamed label continues (compared ignoring case, edge spaces and dots)."""
        k = label_key(self.place_name(label) or label)
        return {label_key(a): label_key(b) for a, b in self.renamed_labels}.get(k, k)

    def display_label(self, label: str) -> str:
        """The label to show: both names of a renamed area show as the contract's earlier label, so every year
        of that area reads the same; any other label shows as published."""
        names = {label_key(x): b for a, b in self.renamed_labels for x in (a, b)}
        return self.place_name(label) or names.get(label_key(label), str(label))

    def spellings(self, label: str) -> list[str]:
        """`label`, then every other spelling renamedLabels declares for it: those shown as it is (display_label)."""
        shown = self.display_label(label)
        declared = [x for pair in self.renamed_labels for x in pair if self.display_label(x) == shown]
        return list(dict.fromkeys([label, *declared]))


# A label that is only a code: digits, or two letters.
_BARE_CODE = re.compile(r"\d+|[a-z]{2}", re.IGNORECASE)


# The edge characters label_key trims, in Python and in SQL alike: space, tab, newline, vertical tab, form feed,
# carriage return. str.strip() with no argument also trims other Unicode spaces, which DuckDB's trim() does not.
LABEL_EDGE = " \t\n\v\f\r"
# Zero-width characters, which nobody sees or types (CDC's PDFs print one after some hyphens): no key holds them.
ZERO_WIDTH = "\u200b\u200c\u200d\u2060\ufeff"
_DROP_ZERO_WIDTH = str.maketrans("", "", ZERO_WIDTH)
# The same set as an RE2 character class body, written as escapes so that no SQL holds an invisible literal.
_ZERO_WIDTH_CLASS = "".join(f"\\x{{{ord(c):04X}}}" for c in ZERO_WIDTH)


def visible_text(text: str) -> str:
    """The text without characters nobody can see (ZERO_WIDTH), otherwise unchanged."""
    return str(text).translate(_DROP_ZERO_WIDTH)


def visible_text_sql(expr: str) -> str:
    """DuckDB SQL computing visible_text of `expr` (an SQL expression)."""
    return f"regexp_replace({expr}, '[{_ZERO_WIDTH_CLASS}]', '', 'g')"


def label_key(text: str) -> str:
    """A publisher label compared ignoring case, edge whitespace, dots (U.S. RESIDENTS = US RESIDENTS) and
    zero-width characters."""
    return visible_text(text).strip(LABEL_EDGE).upper().replace(".", "")


def label_key_sql(expr: str) -> str:
    """DuckDB SQL computing label_key of `expr` (an SQL expression): the same zero-width and edge characters,
    case and dots."""
    edge = " || ".join(["' '", *(f"chr({ord(c)})" for c in LABEL_EDGE[1:])])
    seen = visible_text_sql(f"CAST({expr} AS VARCHAR)")
    return f"regexp_replace(upper(trim({seen}, {edge})), '[.]', '', 'g')"


UNRELIABLE_KINDS = ("none", "min_count", "max_relative_ci_width", "publisher_suppressed")


@dataclass(frozen=True)
class UnreliableSpec:
    """The publisher's own rule for unreliable or suppressed values (contract property unreliableRule).

    kind none: the publisher states no rule. min_count: a rate from fewer than `threshold` cases is unreliable.
    max_relative_ci_width: a rate whose 95% interval is wider than `threshold` times the rate is unreliable.
    publisher_suppressed: the publisher itself blanks cells below `threshold` (e.g. NHSN: fewer than 20 isolates
    tested), so an empty cell there is suppressed, never zero. The threshold comes only from the codebook.
    """

    kind: str
    description: str
    threshold: float | None = None


def _unreliable(value: Any, where: str) -> UnreliableSpec:
    if not isinstance(value, Mapping):
        raise RegistryError(
            f"{where}: customProperties must declare unreliableRule as {{kind, description[, threshold]}}; kind is "
            f"one of {', '.join(UNRELIABLE_KINDS)} (none when the publisher states no rule)"
        )
    kind, desc = str(value.get("kind", "")), as_fact(str(value.get("description") or "").strip())
    if kind not in UNRELIABLE_KINDS or not desc:
        raise RegistryError(
            f"{where}: unreliableRule needs a kind ({', '.join(UNRELIABLE_KINDS)}) and a description quoting the "
            "publisher"
        )
    threshold = value.get("threshold")
    if kind == "none":
        if threshold is not None:
            raise RegistryError(f"{where}: unreliableRule kind none takes no threshold")
        return UnreliableSpec(kind, desc)
    try:
        t = float(str(threshold))
    except (TypeError, ValueError):
        t = 0.0
    if not t > 0:
        raise RegistryError(
            f"{where}: unreliableRule kind {kind} needs a positive threshold from the codebook"
        )
    return UnreliableSpec(kind, desc, t)


LOAD_MODES = ("snapshot", "incremental")


@dataclass(frozen=True)
class AreaFigure:
    """A column a contract declares to be a published figure about an area (hard rule 4), never one person's value.
    On a dashboard: in the table ``table`` ("<view>/<worksheet>"), the field ``field`` holds a percent of the area's
    people, or a count of a group of them. In a spreadsheet: in the linked file ``file``, on the worksheet ``table``,
    the column headed ``field`` holds a percent or a rank of the area named in the column headed ``area``. The row
    guard (adapters/row_guard.py) takes it only there, and only while the values read as ``kind`` says."""

    table: str
    field: str
    kind: str  # "percent", "count" (a dashboard) or "rank" (a spreadsheet)
    file: str = ""  # a spreadsheet's linked file; "" for a dashboard
    area: str = ""  # a spreadsheet's area column header
    # The names, casefolded, its area column may hold: the declared state, its counties and cities, and the other
    # rows the contract names.
    areas: frozenset[str] = frozenset()
    marks: tuple[
        str, ...
    ] = ()  # marks beyond the ones every declaration accepts, as the publisher prints them


# The keys of each form of a publishedAreaFigures item, the keys it may add, and the kinds it may declare.
_AREA_FIGURE_FORMS: Final[tuple[tuple[set[str], set[str], tuple[str, ...]], ...]] = (
    ({"table", "field", "is"}, {"marks"}, ("percent", "count")),
    (
        {"file", "worksheet", "area", "state", "counties", "field", "is"},
        {"marks", "otherRows"},
        ("percent", "rank"),
    ),
)


def _area_item(item: Any) -> bool:
    if not isinstance(item, Mapping):
        return False
    lists = {"marks", "otherRows"}
    return any(
        keys <= set(item) <= keys | more and item["is"] in kinds for keys, more, kinds in _AREA_FIGURE_FORMS
    ) and all(
        isinstance(v, str) and v.strip()
        for k, value in item.items()
        for v in (value if k in lists and isinstance(value, list) and value else [value])
    )


def _area_names(item: Mapping[str, Any], columns: Sequence[Column], where: str) -> frozenset[str]:
    """What the area column may hold: the declared state, the counties the named column is asked by (askedAs), the
    cities of that state the registry knows, and the other rows the item names."""
    state = geo.place(item["state"])
    counties = next((c.asked_as for c in columns if c.name == item["counties"]), ())
    if state is None or state.level != "state" or not counties:
        raise RegistryError(
            f"{where}: publishedAreaFigures names a US state and, as counties, a column with askedAs"
        )
    cities = [n for c in geo.cities() if geo.within(geo.key_of(state), c.key) for n in (c.name, *c.aliases)]
    named = [state.name, *cities, *(n for pair in counties for n in pair), *item.get("otherRows", [])]
    return frozenset(n.strip().casefold() for n in named)


def _area_figures(properties: Any, columns: Sequence[Column], where: str) -> tuple[AreaFigure, ...]:
    declared = [p for p in properties or [] if p.get("property") == "publishedAreaFigures"]
    if not declared:
        return ()
    value, said = declared[0].get("value"), str(declared[0].get("description") or "")
    if not isinstance(value, list) or not value:
        raise RegistryError(f"{where}: publishedAreaFigures lists one or more figures")
    out = []
    for item in value:
        if not _area_item(item):
            raise RegistryError(
                f"{where}: each publishedAreaFigures item names a table, a field and is: percent or count, or a file, "
                f"a worksheet, an area column, a state, counties, a field and is: percent or rank, not {item!r}"
            )
        if "file" not in item:
            marks = tuple(item.get("marks", []))
            out.append(AreaFigure(item["table"], item["field"], item["is"], marks=marks))
            continue
        for key in ("worksheet", "area", "field"):
            if not re.search(rf"(?<!\w){re.escape(item[key])}(?!\w)", said):
                raise RegistryError(
                    f"{where}: publishedAreaFigures names the {key} {item[key]!r}, which its description, what the "
                    "contract says the sheet holds, does not"
                )
        out.append(
            AreaFigure(
                item["worksheet"],
                item["field"],
                item["is"],
                item["file"],
                item["area"],
                _area_names(item, columns, where),
                tuple(item.get("marks", [])),
            )
        )
    return tuple(out)


@dataclass(frozen=True)
class RawLoad:
    """How a source lands in raw (contract property rawLoad). Raw is append-only either way.

    snapshot: every fetch stores the complete table, dated (sources with no update keys: dashboards, files).
    incremental: planned, not supported yet. A fetch would store only rows new or changed since the last load,
    found by the publisher's own update field (e.g. Socrata's :updated_at), and staging would keep the latest
    version of each row by `key` (required contract columns). Staging keeps only the newest load today, so a
    contract declaring it is refused when the registry loads rather than serving only the last delta.
    """

    mode: str = "snapshot"
    key: tuple[str, ...] = ()
    updated_field: str | None = None
    declared: bool = False


def _raw_load(value: Any, where: str, columns: frozenset[str], required: frozenset[str]) -> RawLoad:
    if value is None:
        return RawLoad()
    if not isinstance(value, Mapping) or value.get("mode") not in LOAD_MODES:
        raise RegistryError(f"{where}: rawLoad needs mode: snapshot or incremental")
    if value["mode"] == "snapshot":
        if value.get("key") or value.get("updatedField"):
            raise RegistryError(f"{where}: a snapshot load takes no key or updatedField")
        return RawLoad(declared=True)
    key = tuple(str(k) for k in value.get("key") or ())
    updated = str(value.get("updatedField") or "").strip()
    if not key or not updated:
        raise RegistryError(
            f"{where}: an incremental load needs key (the reviewed row identity, contract columns) and updatedField "
            "(the publisher's own update field)"
        )
    unknown = [k for k in key if k not in columns]
    if unknown:
        raise RegistryError(f"{where}: rawLoad key names unknown column {unknown[0]}")
    optional = [k for k in key if k not in required]
    if optional:
        raise RegistryError(
            f"{where}: rawLoad key column {optional[0]} must be required: a row with no key can't be matched "
            "to its earlier version"
        )
    # Staging keeps only the newest load, so an incremental load would serve just the last delta: refused until
    # staging keeps the latest version of each row by key.
    raise RegistryError(
        f"{where}: rawLoad mode incremental is declared but not supported yet (staging keeps only the newest "
        "load); declare mode: snapshot"
    )


# --------------------------------------------------------------------------------------------- coverage

COVERAGE_KINDS = ("full", "catchment", "sentinel", "study_reported", "unknown")
DENOMINATORS = ("census_place", "catchment_population", "not_stated")
PLACE_PARTS = ("whole", "counties")
TIME_UNITS = ("year", "season")
_SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass(frozen=True)
class ConformedPlace:
    """One place a contract's conformedDimensions names: fixed for the whole table, or for one publisher label.

    `key` is its conformed key (dim_place); None for a part of a place with no key of its own (a network's sites
    combined), which names only its `parent`, and is never coverage."""

    key: str | None
    label: str | None = None  # the publisher's place label it stands for; None for the table's fixed place
    parent: str | None = None
    level: str | None = None


PLACE_MATCHES = ("state_name", "label", "fips", "iso3", "fixed", "none")
_CONFORMED_LEVELS = (
    "nation",
    "state",
    "county",
    "city",
    "country",
    "who_region",
    "catchment",
    "legislative_district",
)


@dataclass(frozen=True)
class ConformedDimensions:
    """The schema's conformedDimensions: how a row's place (and year) is read as conformed keys."""

    # state_name: a label matched by name or postal abbreviation; label: a label read only through the
    # contract's own places map; fips: built from FIPS (state, county, or a 5-digit county code);
    # iso3; fixed: one place; none
    match: str
    places: tuple[ConformedPlace, ...] = ()
    column: str | None = None  # the place label column (state_name, label, iso3, none)
    state_column: str | None = None  # fips
    county_column: str | None = None  # fips, when the rows go down to counties
    year_column: str | None = None  # time.year (or time.mmwrYear)
    # The declaration says how labels are matched in dbt and claims nothing at question time: its places are not
    # coverage, so they change no ranking and no answer.
    match_only: bool = False


@dataclass(frozen=True)
class CoveredPlace:
    """One interval of a source's declared coverage of one place (the contract's coverage block)."""

    place_key: str
    part: str  # whole: the whole place; counties: some of its counties (listed, or None when not stated)
    counties: tuple[str, ...] | None
    valid_from: int  # in the coverage's time unit: data year, or a season's first year
    valid_to: int | None  # None: still in force
    basis_url: str  # the publisher's own page or file that states it
    basis_quote: str  # what that page says, or the exact structural fact checked against the file
    declared_in_version: str  # the contract version that first declared it: when we learned it
    declared_at: str  # the date it was declared (ISO 8601)


@dataclass(frozen=True)
class NationalScope:
    """What a source's own national (USA) row includes, as its codebook or an exact structural fact states it."""

    includes: str  # plain words, e.g. "US residents of the 50 states and DC; territories reported apart"
    basis_url: str
    basis_quote: str


@dataclass(frozen=True)
class CoverageDeclaration:
    """Which places a source covers, how, and over which years: read only from the contract (hard rule 1)."""

    kind: str
    denominator: str
    time_unit: str
    places: tuple[CoveredPlace, ...]
    # What the source's USA means: the nation as this publisher reports it (maintainer decision, 27 Nov 2026).
    national_scope: NationalScope | None = None


def _semver(v: str) -> tuple[int, ...] | None:
    m = _SEMVER.fullmatch(v)
    return tuple(int(x) for x in m.groups()) if m else None


def _only(value: Any, allowed: Iterable[str], where: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise RegistryError(f"{where} must be a mapping")
    extra = sorted(str(k) for k in value if k not in set(allowed))
    if extra:
        raise RegistryError(f"{where}: unknown key {extra[0]!r} (allowed: {', '.join(allowed)})")
    return value


def _place_key(value: Any, where: str) -> str:
    key = str(value or "")
    if not geo.KEY_GRAMMAR.fullmatch(key) or not geo.is_place_key(key):
        raise RegistryError(
            f"{where}: {key!r} is not a conformed place key in dim_place (contracts/models/dim_place.odcs.yaml): "
            "USA, US-<state FIPS>, US-<state FIPS><county FIPS>, a listed city, an ISO3 country or WHO-<region>"
        )
    return key


def _conformed_entry(value: Any, where: str, label: str | None) -> ConformedPlace:
    d = _only(value, ("key", "parent", "level", "name", "note"), where)
    key = None if d.get("key") is None else _place_key(d["key"], where)
    parent = None if d.get("parent") is None else _place_key(d["parent"], f"{where}.parent")
    level = None if d.get("level") is None else str(d["level"])
    if key is None and parent is None:
        raise RegistryError(f"{where}: a place names its key, or the parent it is part of when it has no key")
    if level is not None and (
        level not in _CONFORMED_LEVELS
        or (
            key is not None
            and level not in ("catchment", "legislative_district")
            and level != geo.level_of(key)
        )
        or (level == "legislative_district" and key is not None)
    ):
        raise RegistryError(
            f"{where}: level {level!r} must be one of {', '.join(_CONFORMED_LEVELS)} and agree with the key"
        )
    return ConformedPlace(key, label, parent, level)


_PLACE_NEEDS = {
    "state_name": "column",
    "label": "column",
    "iso3": "column",
    "fixed": "fixed",
    "none": "unresolved",
}


def _place_block(raw_place: Any, at: str) -> tuple[Mapping[str, Any], str]:
    place = _only(
        raw_place,
        ("match", "column", "fixed", "places", "stateColumn", "countyColumn", "unresolved", "matchOnly"),
        at,
    )
    match = str(place.get("match") or "")
    if match not in PLACE_MATCHES:
        raise RegistryError(f"{at}: match must be one of {', '.join(PLACE_MATCHES)}")
    if match == "fips":
        if place.get("stateColumn") is None and place.get("countyColumn") is None:
            raise RegistryError(f"{at}: match fips needs stateColumn or countyColumn")
    elif place.get(_PLACE_NEEDS[match]) is None:
        raise RegistryError(f"{at}: match {match} needs {_PLACE_NEEDS[match]}")
    if match == "label" and place.get("places") is None:
        raise RegistryError(f"{at}: match label needs places")
    return place, match


def _conformed_place_entries(place: Mapping[str, Any], at: str) -> list[ConformedPlace]:
    entries: list[ConformedPlace] = []
    if place.get("fixed") is not None:
        entries.append(_conformed_entry(place["fixed"], f"{at}.fixed", None))
    labels = place.get("places")
    if labels is None:
        return entries
    if not isinstance(labels, Mapping):
        raise RegistryError(f"{at}.places must map each publisher label to {{key: ...}} or {{parent: ...}}")
    entries += [_conformed_entry(v, f"{at}.places[{k!r}]", str(k)) for k, v in labels.items()]
    return entries


def _conformed_year(dims: Mapping[str, Any], where: str) -> Any:
    time = dims.get("time")
    if time is not None and not isinstance(time, Mapping):
        raise RegistryError(f"{where}: conformedDimensions.time must be a mapping")
    return (time or {}).get("year") or (time or {}).get("mmwrYear")


def parse_conformed_dimensions(value: Any, where: str, columns: frozenset[str]) -> ConformedDimensions:
    """The schema's conformedDimensions, checked strictly (#247): an unknown key, a match it doesn't know, a place
    label written as a list, a key dim_place doesn't have (unpadded, lower case, misspelled) or a column the contract
    lacks is refused when the registry loads, never at question time."""
    dims = _only(value, ("countedUnit", "condition", "place", "time"), f"{where}: conformedDimensions")
    raw_place = dims.get("place")
    if raw_place is None:
        return ConformedDimensions(match="none")
    at = f"{where}: conformedDimensions.place"
    place, match = _place_block(raw_place, at)
    year = _conformed_year(dims, where)
    named = {
        "column": place.get("column"),
        "stateColumn": place.get("stateColumn"),
        "countyColumn": place.get("countyColumn"),
        "time.year": year,
    }
    for name, col in named.items():
        if col is not None and str(col) not in columns:
            raise RegistryError(f"{where}: conformedDimensions {name} {col!r} is not a contract column")
    return ConformedDimensions(
        match=match,
        places=tuple(_conformed_place_entries(place, at)),
        column=None if place.get("column") is None else str(place["column"]),
        state_column=None if place.get("stateColumn") is None else str(place["stateColumn"]),
        county_column=None if place.get("countyColumn") is None else str(place["countyColumn"]),
        year_column=None if year is None else str(year),
        match_only=place.get("matchOnly") is True,
    )


def sources_without_place(registry: Iterable[Dataset]) -> list[str]:
    """Source ids whose contract does not say how its place labels reach dim_place."""
    missing: list[str] = []
    for ds in registry:
        props = (ds.contract.raw.get("schema") or [{}])[0].get("customProperties") or []
        if not any(
            cp.get("property") == "conformedDimensions" and (cp.get("value") or {}).get("place")
            for cp in props
        ):
            missing.append(ds.id)
    return missing


_PLACE_FIELDS = ("placeKey", "part", "counties", "validFrom", "validTo", "basisUrl", "basisQuote",
                 "declaredInVersion", "declaredAt")  # fmt: skip


def _covered_place(item: Any, where: str, version: str) -> CoveredPlace:
    d = _only(item, _PLACE_FIELDS, where)
    key = _place_key(d.get("placeKey"), where)
    part = str(d.get("part") or "")
    if part not in PLACE_PARTS:
        raise RegistryError(f"{where}: part must be one of {', '.join(PLACE_PARTS)}")
    raw_counties = d.get("counties")
    counties: tuple[str, ...] | None = None
    if part == "whole" and raw_counties is not None:
        raise RegistryError(f"{where}: a whole place lists no counties")
    if raw_counties is not None:
        if not isinstance(raw_counties, list) or not raw_counties:
            raise RegistryError(
                f"{where}: counties is a non-empty list of county keys, or null when not stated"
            )
        counties = tuple(_place_key(c, f"{where}.counties") for c in raw_counties)
        bad = [c for c in counties if geo.level_of(c) != "county" or not geo.within(key, c)]
        if bad:
            raise RegistryError(f"{where}: {bad[0]} is not a county inside {key}")
        if len(set(counties)) != len(counties):
            raise RegistryError(f"{where}: a county is listed twice")
    start, end = d.get("validFrom"), d.get("validTo")
    if (
        not isinstance(start, int)
        or isinstance(start, bool)
        or (end is not None and (not isinstance(end, int) or isinstance(end, bool) or end < start))
    ):
        raise RegistryError(f"{where}: validFrom is a whole year and validTo is null or a year not before it")
    url, quote = str(d.get("basisUrl") or ""), str(d.get("basisQuote") or "").strip()
    if not url.startswith("https://") or not quote:
        raise RegistryError(
            f"{where}: every declared place cites its basis: basisUrl (https, the publisher's own page or file) "
            "and basisQuote (what it says)"
        )
    declared_in, declared_at = str(d.get("declaredInVersion") or ""), str(d.get("declaredAt") or "")
    v, mine = _semver(declared_in), _semver(version)
    if v is None or mine is None or v > mine:
        raise RegistryError(
            f"{where}: declaredInVersion must be the contract version (x.y.z) that first declared it, not later "
            f"than this contract's {version}"
        )
    if not _DATE.fullmatch(declared_at):
        raise RegistryError(f"{where}: declaredAt must be the date it was declared, as YYYY-MM-DD")
    return CoveredPlace(key, part, counties, start, end, url, quote, declared_in, declared_at)


def parse_coverage(value: Any, where: str, version: str) -> CoverageDeclaration:
    """The contract's coverage block (#223), checked strictly: an unknown key, kind or place is refused."""
    d = _only(value, ("kind", "denominator", "timeUnit", "places", "nationalScope"), f"{where}: coverage")
    kind, denominator = str(d.get("kind") or ""), str(d.get("denominator") or "")
    time_unit = str(d.get("timeUnit") or "year")
    if kind not in COVERAGE_KINDS:
        raise RegistryError(f"{where}: coverage.kind must be one of {', '.join(COVERAGE_KINDS)}")
    if denominator not in DENOMINATORS:
        raise RegistryError(f"{where}: coverage.denominator must be one of {', '.join(DENOMINATORS)}")
    if time_unit not in TIME_UNITS:
        raise RegistryError(f"{where}: coverage.timeUnit must be one of {', '.join(TIME_UNITS)}")
    raw_places = d.get("places") or []
    if not isinstance(raw_places, list):
        raise RegistryError(f"{where}: coverage.places must be a list")
    places = tuple(
        _covered_place(p, f"{where}: coverage.places[{i}]", version) for i, p in enumerate(raw_places)
    )
    if kind in ("study_reported", "unknown") and places:
        raise RegistryError(f"{where}: a {kind} source declares no places (each study's place is its own)")
    if kind == "catchment" and any(p.part == "whole" for p in places):
        raise RegistryError(f"{where}: a catchment covers some counties of a place, never the whole place")
    if denominator == "census_place" and kind != "full":
        raise RegistryError(f"{where}: only full coverage can use the Census population of the place")
    by_key: dict[str, list[CoveredPlace]] = {}
    for p in places:
        by_key.setdefault(p.place_key, []).append(p)
    for key, spans in by_key.items():
        spans.sort(key=lambda p: p.valid_from)
        for a, b in zip(spans, spans[1:], strict=False):
            if a.valid_to is None or a.valid_to >= b.valid_from:
                raise RegistryError(
                    f"{where}: coverage of {key} has overlapping intervals (from {b.valid_from})"
                )
    scope = None
    if d.get("nationalScope") is not None:
        n = _only(
            d["nationalScope"], ("includes", "basisUrl", "basisQuote"), f"{where}: coverage.nationalScope"
        )
        scope = NationalScope(
            str(n.get("includes") or "").strip(),
            str(n.get("basisUrl") or ""),
            str(n.get("basisQuote") or "").strip(),
        )
        if not scope.includes or not scope.basis_url.startswith("https://") or not scope.basis_quote:
            raise RegistryError(
                f"{where}: coverage.nationalScope says what the national row includes (includes) and cites the "
                "codebook or structural fact that says so (basisUrl, https, and basisQuote)"
            )
    if any(p.place_key == geo.NATION_KEY for p in places) and scope is None:
        raise RegistryError(
            f"{where}: a source that declares USA says what its national row includes (coverage.nationalScope), "
            "from its codebook or an exact structural fact; if that isn't stated, leave USA out and ask in "
            "openQuestions"
        )
    return CoverageDeclaration(kind, denominator, time_unit, places, scope)


@dataclass(frozen=True)
class CaseStatusSpan:
    """The case statuses the publisher says one condition label's counts hold over a span of years (the contract's
    caseStatusByCondition, from the publisher's own notes): None for an open end."""

    condition: str
    from_year: int | None
    to_year: int | None
    status: str

    def covers(self, year: int) -> bool:
        return (self.from_year is None or self.from_year <= year) and (
            self.to_year is None or year <= self.to_year
        )

    @property
    def years(self) -> str:
        """The span in words, e.g. "through 2022", "from 2023" or "2023-2024"."""
        if self.from_year is None:
            return f"through {self.to_year}"
        if self.to_year is None:
            return f"from {self.from_year}"
        return f"{self.from_year}-{self.to_year}" if self.from_year != self.to_year else str(self.from_year)


def _year_or_none(value: Any, where: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise RegistryError(f"{where}: a year is a whole number or null (an open end), not {value!r}")
    return value


def _case_status_by_condition(value: Any, where: str) -> tuple[CaseStatusSpan, ...]:
    """caseStatusByCondition: a list of {condition, fromYear, toYear, caseStatus}, each from the publisher's own
    notes (the property's description cites them). Spans of one condition never overlap, so a year has one status."""
    if value is None:
        return ()
    if not isinstance(value, list):
        raise RegistryError(
            f"{where}: caseStatusByCondition is a list of {{condition, fromYear, toYear, caseStatus}}"
        )
    spans: list[CaseStatusSpan] = []
    for i, item in enumerate(value):
        at = f"{where}: caseStatusByCondition[{i}]"
        if not isinstance(item, Mapping) or set(item) != {"condition", "fromYear", "toYear", "caseStatus"}:
            raise RegistryError(f"{at} has exactly the keys condition, fromYear, toYear and caseStatus")
        cond, status = str(item["condition"] or "").strip(), str(item["caseStatus"] or "").strip()
        lo, hi = _year_or_none(item["fromYear"], at), _year_or_none(item["toYear"], at)
        if not cond or not status:
            raise RegistryError(f"{at}: condition and caseStatus are words, never empty")
        if lo is None and hi is None:
            raise RegistryError(
                f"{at}: give fromYear, toYear or both (a status for every year is the series' own)"
            )
        if lo is not None and hi is not None and lo > hi:
            raise RegistryError(f"{at}: fromYear {lo} is after toYear {hi}")
        spans.append(CaseStatusSpan(cond, lo, hi, status))
    for a_i, a in enumerate(spans):
        for b in spans[a_i + 1 :]:
            if a.condition == b.condition and _overlap(a, b):
                raise RegistryError(
                    f"{where}: caseStatusByCondition gives {a.condition!r} two statuses for some year ({a.years} and "
                    f"{b.years}); one year has one status"
                )
    return tuple(spans)


def _overlap(a: CaseStatusSpan, b: CaseStatusSpan) -> bool:
    lo = max(
        a.from_year if a.from_year is not None else -(10**9),
        b.from_year if b.from_year is not None else -(10**9),
    )
    hi = min(a.to_year if a.to_year is not None else 10**9, b.to_year if b.to_year is not None else 10**9)
    return lo <= hi


# "may be revised": the publisher says earlier figures may change without calling them provisional.
DATASET_STATUSES = ("provisional", "may be revised")


@dataclass(frozen=True)
class DatasetStatus:
    """A status the publisher states for its whole dataset (idDimensions.datasetStatus), quoted with its source."""

    status: str
    statement: str
    source: str


@dataclass(frozen=True)
class ValueStatuses:
    """The named periods' statuses of the rows holding one value of a column (periodStatuses.byValue)."""

    column: str
    value: str
    by_period: tuple[tuple[str, str], ...]
    complete_after: int | None = None  # as on PeriodStatuses, for these rows


@dataclass(frozen=True)
class PeriodStatuses:
    """Statuses the publisher states in its notes for named periods (idDimensions.periodStatuses), tied to the
    file those notes were read from so a later release cannot inherit a stale label (#594)."""

    raw_sha256: str
    source: str
    period_column: str
    by_period: tuple[tuple[str, str], ...]
    # Statuses the notes give only the rows with one value of a column (an indicator whose data stop earlier than
    # the others'): (column, value, its named periods). These are read before by_period.
    by_value: tuple[ValueStatuses, ...] = ()
    # completeAfterMonths: how long after a year ends the publisher says its figures may be incomplete. In a later
    # file, a part year of by_period counts as whole once that has passed; None: never without a new reading.
    complete_after: int | None = None


def _provisional_flag(flag: Any, where: str, cols: Sequence[Column]) -> str | None:
    """The contract column idDimensions.provisionalFlag names, by its name or, as idDimensions' other entries may
    be, by its publisher field; None for a mark written into the period itself ('2024*'), which is read from that
    column's periodMarks, which quote what the mark means."""
    if flag is None:
        return None
    by_name = next((c for c in cols if c.name == str(flag)), None)
    by_field = next((c for c in cols if c.source_field == str(flag)), None)
    if by_name is not None and by_field is not None and by_name is not by_field:
        raise RegistryError(
            f"{where}: idDimensions.provisionalFlag {flag!r} names column {by_name.name} and is the publisher "
            f"field of column {by_field.name}; name the column meant, so it is never settled silently"
        )
    col = by_name or by_field
    if col is None or col.physical_type != "VARCHAR":
        raise RegistryError(
            f"{where}: idDimensions.provisionalFlag must name a VARCHAR column of the contract, the column in "
            f"which the publisher marks provisional rows (got {flag!r})"
        )
    return None if col.period_marks else col.name


# What a contract, catalog or semantic-model text says about its own unfinished work, and how an answer says it: a
# fact about the data with no claim about the publisher, and no pointer to the maintainer's open questions, which no
# answer shows (the maintainer's decision of 25 Dec 2026). In order; applied to every such text as it loads.
_OPEN = r"open ?[Qq]uestions?(?: '[^']*')?"
_AS_FACT = tuple(
    (re.compile(pattern), words)
    for pattern, words in (
        (r"is one of the contract's open questions", "isn't established"),
        (r"(?:is|remains) an open question(?: in the contract)?", "isn't established"),
        (r"are an open question(?: in the contract)?", "aren't established"),
        (r"(is) not yet confirmed(?: with [A-Z]\w+)?", "isn't established"),
        (r"(are) not yet confirmed(?: with [A-Z]\w+)?", "aren't established"),
        (r"not yet confirmed|not confirmed yet", "not established"),
        (r"\bis not confirmed\b", "isn't established"),
        (r"\bare not confirmed\b", "aren't established"),
        (rf"\bis {_OPEN}", "isn't established"),
        (rf"\bare {_OPEN}", "aren't established"),
        (
            rf"\s*\((?:an |see |see the |see the contract's |the contract's )?{_OPEN}(?: in the contract)?\)",
            "",
        ),
        (rf"[;,:] (?:an |see )?(?:the |the contract's )?{_OPEN}(?: in the contract)?", ""),
        (rf"\s*See (?:the )?{_OPEN}\.", ""),
        # A clause that sends the reader to one of the contract's own fields (#1064).
        (r",\s*(?:and\s+)?[^,;.()]*\bidDimensions\b[^;.()]*(?=[.;])", ""),
        (r" and openQuestions", ""),
        (r"[;,] not yet in the contract", ""),
        (r"\s*\(warn until(?:[^()]|\([^()]*\))*\)", ""),
        (r"\s*\((?:ADR \d{4}|#\d+(?:, #\d+)*)\)", ""),
        (r"[;,] a maintainer confirms it", ""),
        (r"\s*\(maintainer's declaration[^)]*\)", ""),
        (r"the contract records no codebook statement on whether", "it isn't established whether"),
        (r"\bunconfirmed\b", "not established"),
        (r" until [^.;)]*? is read\b", ""),
        (r"\s*\(the maintainer's decision of [^)]*\)", ""),
        (r"wait(s?) for a maintainer", "shouldn't be made"),
    )
)


def as_fact(text: str) -> str:
    """A registry file's text as an answer says it."""
    for pattern, words in _AS_FACT:
        text = pattern.sub(words, text)
    return text


def _facts(value: Any) -> Any:
    """as_fact over every string of a parsed YAML file."""
    if isinstance(value, str):
        return as_fact(value)
    if isinstance(value, dict):
        return {k: _facts(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_facts(v) for v in value]
    return value


def _plain_basis(text: str | None) -> str | None:
    """geographyBasis as an answer says it."""
    return None if text is None else as_fact(text)


def _denominator(text: str | None) -> str | None:
    """rateDenominator as an answer says it: without the word that marks it as still being settled."""
    return None if text is None else as_fact(text).removeprefix("unresolved: ")


def _coded(codes: tuple[tuple[str, str], ...]) -> tuple[tuple[str, str], ...]:
    """A flag column's codes with each meaning as an answer says it."""
    return tuple((code, as_fact(means)) for code, means in codes)


def _dataset_status(raw: Any, where: str) -> DatasetStatus | None:
    """idDimensions.datasetStatus, checked: a status it knows, the publisher's statement quoted in plain text, and
    the https page it was read from (hard rule 1)."""
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise RegistryError(f"{where}: idDimensions.datasetStatus must be a mapping")
    st, said, src = (str(raw.get(k) or "").strip() for k in ("status", "statement", "source"))
    if _UNSAFE_STATEMENT.search(said):
        # The statement is written into the generated SQL that dbt renders as a template: a brace would run there
        # and differ from the answer's own text, and a control character never belongs in a quote.
        raise RegistryError(
            f"{where}: idDimensions.datasetStatus.statement quotes the publisher in plain text, with no brace or "
            "control character"
        )
    url = urlsplit(src)
    if st not in DATASET_STATUSES or not said or url.scheme != "https" or not url.hostname:
        raise RegistryError(
            f"{where}: idDimensions.datasetStatus needs status ({' or '.join(DATASET_STATUSES)}), the publisher's "
            "own statement quoted, and the https source it was read from (hard rule 1)"
        )
    return DatasetStatus(st, said, src)


_SHA256 = re.compile(r"[0-9a-f]{64}")


def _https_source(src: str) -> bool:
    url = urlsplit(src)
    return url.scheme == "https" and bool(url.hostname)


def _period_status_pairs(by: Any, where: str) -> tuple[tuple[str, str], ...]:
    if not isinstance(by, Mapping) or not by:
        raise RegistryError(
            f"{where}: idDimensions.periodStatuses.byPeriod maps each named period to its status"
        )
    pairs: list[tuple[str, str]] = []
    for key, said in by.items():
        period_key, status = str(key).strip(), str(said or "").strip()
        if not period_key or not status or _UNSAFE_STATEMENT.search(status):
            raise RegistryError(
                f"{where}: idDimensions.periodStatuses.byPeriod quotes each status in plain text, with no brace "
                "or control character"
            )
        if not re.fullmatch(r"[12]\d{3}", str(key)):
            raise RegistryError(
                f"{where}: idDimensions.periodStatuses.byPeriod names each period as a four-digit year, as the "
                f"period column holds it (got {key!r}), or its status would never be read"
            )
        pairs.append((period_key, status))
    return tuple(pairs)


def _complete_after(raw: Mapping[str, Any], where: str) -> int | None:
    months = raw.get("completeAfterMonths")
    if months is not None and (isinstance(months, bool) or not isinstance(months, int) or months < 0):
        raise RegistryError(
            f"{where}: idDimensions.periodStatuses.completeAfterMonths is a whole number of months (got {months!r})"
        )
    return months


def _statuses_by_value(raw: Any, where: str, cols: Sequence[Column]) -> tuple[ValueStatuses, ...]:
    """periodStatuses.byValue: the statuses given to the rows holding one value of a column, read first. A value the
    column's enum doesn't list is refused: its statuses would never be read."""
    said = f"{where}: idDimensions.periodStatuses.byValue"
    if raw is not None and not isinstance(raw, list):
        raise RegistryError(f"{said} is a list, each entry with a column, one value of it and byPeriod")
    by_name = {c.name: c for c in cols}
    out: list[ValueStatuses] = []
    for item in raw or []:
        if not isinstance(item, Mapping):
            raise RegistryError(
                f"{said}: each entry is a mapping of column, value and byPeriod (got {item!r})"
            )
        column, value = str(item.get("column") or ""), str(item.get("value") or "")
        if column not in by_name or not value or _UNSAFE_STATEMENT.search(value):
            raise RegistryError(f"{said} names a column of the contract and one value of it")
        if (enum := by_name[column].enum) and value not in enum:
            raise RegistryError(f"{said} names {value!r}, which {column}'s enum doesn't list")
        pairs = _period_status_pairs(item.get("byPeriod"), where)
        out.append(ValueStatuses(column, value, pairs, _complete_after(item, where)))
    return tuple(out)


def _period_statuses(raw: Any, where: str, cols: Sequence[Column], period: Any) -> PeriodStatuses | None:
    """idDimensions.periodStatuses: named periods' statuses from the publisher's notes, tied to the file's sha256."""
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise RegistryError(f"{where}: idDimensions.periodStatuses must be a mapping")
    sha = str(raw.get("rawSha256") or "").strip().lower()
    src = str(raw.get("source") or "").strip()
    names = {c.name for c in cols}
    period_col = str(period or "").strip()
    if not _SHA256.fullmatch(sha) or not _https_source(src):
        raise RegistryError(
            f"{where}: idDimensions.periodStatuses needs the file's sha256 (64 hex digits) and the https source "
            "the notes were read from (hard rule 1)"
        )
    if period_col not in names:
        raise RegistryError(
            f"{where}: idDimensions.periodStatuses reads the period from idDimensions.period, which must name a "
            f"column of the contract (got {period!r})"
        )
    if not {"document_sha256", "document_retrieved_at"} <= names:
        raise RegistryError(
            f"{where}: idDimensions.periodStatuses needs the document_sha256 and document_retrieved_at columns, so "
            "a later file cannot inherit a status recorded for an earlier one"
        )
    pairs = _period_status_pairs(raw.get("byPeriod"), where)
    by_value = _statuses_by_value(raw.get("byValue"), where, cols)
    return PeriodStatuses(sha, src, period_col, pairs, by_value, _complete_after(raw, where))


def _id_dimensions(
    value: Any, where: str, cols: Sequence[Column]
) -> tuple[str | None, DatasetStatus | None, PeriodStatuses | None]:
    """The provisional column, the dataset-wide status and the notes-based period statuses an idDimensions
    declaration names, checked: the column is a text column of the contract, and a dataset-wide status quotes
    the publisher with an https source."""
    if value is None:
        return None, None, None
    if not isinstance(value, Mapping):
        raise RegistryError(f"{where}: idDimensions value must be a mapping")
    flag = _provisional_flag(value.get("provisionalFlag"), where, cols)
    status = _dataset_status(value.get("datasetStatus"), where)
    notes = _period_statuses(value.get("periodStatuses"), where, cols, value.get("period"))
    declared = [x is not None for x in (flag, status, notes)]
    if sum(declared) > 1:
        raise RegistryError(
            f"{where}: idDimensions declares more than one of a provisional column, a dataset-wide status and "
            "period statuses from the publisher's notes; declare one of them"
        )
    marked = next((c.name for c in cols if c.period_marks), None)
    if (status is not None or notes is not None) and marked is not None:
        raise RegistryError(
            f"{where}: idDimensions declares a dataset-wide or notes-based status, but column {marked} has "
            "periodMarks; the publisher's mark on each period is the one to read, so declare one of them"
        )
    return flag, status, notes


@dataclass(frozen=True)
class Constraint:
    """One thing a contract's `context` says not to do with the data, with the addresses it cites."""

    id: str
    text: str
    sources: tuple[str, ...] = ()


@dataclass(frozen=True)
class VerifiedStatement:
    """A question people ask of the source and, where one was checked, its answer (a query)."""

    question: str
    answer: str | None = None


@dataclass(frozen=True)
class Context:
    """A contract's ODCS `context` blocks, the contract's and then its table's (ADR 0007): guidance for a reader,
    which never refuses, drops or changes a figure."""

    instructions: tuple[str, ...] = ()
    constraints: tuple[Constraint, ...] = ()
    verified: tuple[VerifiedStatement, ...] = ()


@dataclass(frozen=True)
class Contract:
    """The subset of an ODCS v3 contract the server relies on. `raw` keeps the whole document."""

    id: str
    version: str
    status: str
    columns: tuple[Column, ...]
    total_rows: str | None
    table_shape: str
    open_questions: tuple[str, ...]
    raw: Mapping[str, Any] = field(repr=False, compare=False)
    # (top-level customProperty, question) for each open question that says which declaration it leaves
    # unconfirmed, e.g. ("caseDefinitions", "which CSTE definition applies each year ..."): an answer that reads
    # across that declaration quotes it, rather than assuming the declaration is complete.
    open_questions_about: tuple[tuple[str, str], ...] = ()
    # Every openQuestions item, with its physician's wording and the conditions it affects where declared (#1063).
    open_question_items: tuple[OpenQuestion, ...] = ()
    # The rule, if any, by which the publisher suppresses or marks unreliable values (from its own codebook).
    unreliable: UnreliableSpec = field(default_factory=lambda: UnreliableSpec("none", "Not stated."))
    # What a place means here (e.g. "patient residence"); "unresolved: ..." blocks GBD comparisons by place.
    geography_basis: str | None = None
    # The population a published rate divides by, in plain words.
    rate_denominator: str | None = None
    # The contract's quality rules (quality.Rule), run on every snapshot and live read and as named dbt tests.
    quality: tuple[Any, ...] = ()
    # The contract's dbt-expectations checks (dq_checks.Check): reconciliation, freshness and value ranges, run as
    # named dbt tests in the transform build only.
    checks: tuple[Any, ...] = ()
    raw_load: RawLoad = field(default_factory=RawLoad)
    # How a row's place and year are read as conformed keys (the schema's conformedDimensions, checked on load).
    conformed: ConformedDimensions | None = None
    # Which places the source covers, how and when (the coverage block); None when not declared yet.
    coverage: CoverageDeclaration | None = None
    # How the GBD cause or pathogen a catalog crosswalk names relates to each observed condition (#902): condition ->
    # same, broader or narrower, from the contract's gbdScope declaration with its sources. A condition not listed is
    # undeclared. get_aligned_with_gbd reads it into each row's relationship to GBD (gbd_relation.py).
    gbd_scope: Mapping[str, GbdScope] = field(default_factory=dict)
    # The case statuses each condition label's counts hold, by year, where the publisher says they changed.
    case_status_spans: tuple[CaseStatusSpan, ...] = ()
    # The published area figures the row guard may take as figures (publishedAreaFigures); none by default.
    area_figures: tuple[AreaFigure, ...] = ()

    def case_status_in(self, condition: str, year: int) -> str | None:
        """The case status the publisher says this label's counts hold in this year, if the contract declares one."""
        return next(
            (s.status for s in self.case_status_spans if s.condition == condition and s.covers(year)), None
        )

    def case_status_spans_of(self, condition: str) -> list[CaseStatusSpan]:
        """The declared spans of one condition label, oldest first."""
        mine = [s for s in self.case_status_spans if s.condition == condition]
        return sorted(mine, key=lambda s: -(10**9) if s.from_year is None else s.from_year)

    @property
    def conformed_places(self) -> tuple[ConformedPlace, ...]:
        """The places conformedDimensions names (fixed, or per publisher label) that questions are answered by: none
        for a matchOnly declaration, which only dbt reads."""
        return self.conformed.places if self.conformed and not self.conformed.match_only else ()

    # idDimensions.provisionalFlag: the column in which the publisher marks a row provisional (not empty on exactly
    # those rows, its mark kept as published), so every answer row says how final the publisher says it is.
    provisional_column: str | None = None
    # idDimensions.datasetStatus: the publisher's own statement of a status that holds for every row, where it
    # marks none per row (issue #191).
    dataset_status: DatasetStatus | None = None
    # idDimensions.periodStatuses: a status the publisher states in its notes for named periods, tied to the
    # file those notes were read from (issue #594).
    period_statuses: PeriodStatuses | None = None
    # The `context` blocks, None when the contract has none.
    context: Context | None = None

    @property
    def unreliable_rule(self) -> str:
        """The rule in the contract's words, for display."""
        return self.unreliable.description

    @property
    def geography_basis_unresolved(self) -> bool:
        return (self.geography_basis or "").lower().startswith("unresolved")

    def column(self, name: str) -> Column:
        for c in self.columns:
            if c.name == name:
                return c
        raise KeyError(name)

    @property
    def column_names(self) -> frozenset[str]:
        return frozenset(c.name for c in self.columns)

    def flag_column(self, column: str) -> Column | None:
        """The publisher's flag column for a measure column, if the contract declares one."""
        return next((c for c in self.columns if c.flag_for == column), None)

    def suppression_marker(self, column: str) -> str | None:
        """The flag the publisher shows in place of a small value of this column, e.g. '<16': only where the
        unreliableRule is publisher_suppressed with a threshold and the column's flag column declares that very
        code. Any other rule of that kind may withhold a label or an estimate, not this count, so None."""
        rule, flag = self.unreliable, self.flag_column(column)
        if rule.kind != "publisher_suppressed" or rule.threshold is None or flag is None:
            return None
        marker = f"<{rule.threshold:g}"
        return marker if marker in dict(flag.flag_codes) else None

    def margin_column(self, column: str) -> Column | None:
        """The column of the unexplained number the publisher prints beside a measure column, if there is one."""
        return next((c for c in self.columns if c.printed_beside == column), None)

    def note_columns(self, column: str) -> list[Column]:
        """The text columns that say something about each of a measure column's figures, in contract order."""
        return [c for c in self.columns if c.note_for == column]

    def display_column(self, column: str) -> Column | None:
        """The column holding the publisher's own printed text for a measure column, if the contract declares one."""
        return next((c for c in self.columns if c.display_for == column), None)

    @property
    def stored_columns(self) -> dict[str, str]:
        """For a store of contract rows (private.write_rows, each column under its own name): each source field
        staging reads, and the one stored column it is read from. One rule for every reader (Engine._read_private
        and the dbt raw source, transform_gen.stored_as): the column named as the field when there is one, else the
        first column in contract order that reads it. Two columns reading one field (CROI's page_url and
        source_url, both the page's address) are written from that field, so they hold the same value; a test over
        the fixture stores checks that they do."""
        out: dict[str, str] = {}
        for c in self.columns:
            if c.source_field == c.name:
                out[c.source_field] = c.name
            else:
                out.setdefault(c.source_field, c.name)
        return out

    @property
    def excerpt_only(self) -> list[Column]:
        """The text columns that declare an excerpt limit (Column.excerpt)."""
        return [c for c in self.columns if c.excerpt is not None]


def _custom(props: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for item in props or []:
        if not isinstance(item, Mapping) or "property" not in item:
            raise RegistryError(f"customProperties entries need 'property' and 'value': {item!r}")
        out[str(item["property"])] = item.get("value")
    return out


_PAIR_PROPS = (
    "flagCodes",
    "partialPlaces",
    "renamedLabels",
    "notIncidence",
    "notIncidenceLabel",
    "incidenceCounterpart",
    "countsDeaths",
    "codeList",
)


def _enum(value: Any, where: str) -> list[Any]:
    """A property's enum: ODCS's list of values, each {value: ...} or, as older contracts have it, the value alone."""
    enum = value or []
    if not isinstance(enum, list) or not all(
        (isinstance(v, Mapping) and isinstance(v.get("value"), str | int)) or isinstance(v, str | int)
        for v in enum
    ):
        raise RegistryError(f"{where}: enum is a list of values, each {{value: ...}}")
    return enum


def _flag_codes(
    flag_for: Any, enum: Sequence[Any], listed: tuple[tuple[str, str], ...], where: str
) -> tuple[tuple[str, str], ...]:
    """A flag column's codes and their meanings, from the one place that holds them (ADR 0007).

    `enum` is ODCS's complete list of allowed values, so it holds them where the publisher documents every code:
    `description` is the full meaning where the publisher gives more than the short `label`. customProperties.flagCodes
    (`listed`) holds the codes known so far, where the list may not be complete."""
    if flag_for is None or not enum:
        return listed
    if listed:
        raise RegistryError(f"{where}: a flag's codes go in enum or in flagCodes, never both")
    out = []
    for v in enum:
        meaning = (v.get("description") or v["label"]) if isinstance(v, Mapping) and v.get("label") else ""
        if not str(meaning).strip():
            raise RegistryError(
                f"{where}: each enum value of a flag column needs a label saying what the code means"
            )
        out.append((str(v["value"]), str(meaning)))
    return tuple(out)


def _label_ages(value: Any, where: str) -> tuple[tuple[str, AgeBand], ...]:
    """countsDeathsAges: each label's ages as {min, max} in completed years (max left out: "and over")."""
    if value is None:
        return ()
    if not isinstance(value, Mapping) or not all(isinstance(v, Mapping) for v in value.values()):
        raise RegistryError(f"{where} must map each label to its ages, {{min: ..., max: ...}}")
    try:
        return tuple((str(k), AgeBand(**v)) for k, v in value.items())
    except ValidationError as e:
        raise RegistryError(f"{where}: {e.errors()[0]['msg']}") from e


def _longest_first(marks: tuple[tuple[str, str], ...]) -> tuple[tuple[str, str], ...]:
    """periodMarks in the order both readers try them (Column.period_mark, query.period_mark_sql): the longest first,
    so '2023-24***' ends with '***', never with '*' and a stray '**' left on the season."""
    return tuple(sorted(marks, key=lambda pair: -len(pair[0])))


def _pairs(value: Any, where: str) -> tuple[tuple[str, str], ...]:
    if value is None:
        return ()
    if not isinstance(value, Mapping) or not all(str(v or "").strip() for v in value.values()):
        raise RegistryError(f"{where} must map each label or code to a non-empty text")
    return tuple((str(k), str(v)) for k, v in value.items())


def _percent_sign(value: Any, ptype: str, where: str) -> bool:
    if not isinstance(value, bool) or (value and ptype != "DOUBLE"):
        raise RegistryError(f"{where}: percentSign is true or false, and true only on a DOUBLE column")
    return value


def _asked_as(value: Any, ptype: str, role: str, where: str) -> tuple[tuple[str, str], ...]:
    """customProperties.askedAs: other names people ask by, each with the column's own label for it."""
    names = _pairs(value, f"{where}.askedAs")
    if names and (ptype != "VARCHAR" or role != "dimension"):
        raise RegistryError(
            f"{where}: askedAs belongs on a text (VARCHAR) dimension column and maps each name people ask by to "
            "the column's own label"
        )
    return names


def _period_spans(value: Any, ptype: str, role: str, where: str) -> tuple[tuple[str, str], ...]:
    """customProperties.periodSpans: each whole-span period of a text dimension, and what it covers."""
    spans = _pairs(value, f"{where}.periodSpans")
    if spans and (ptype != "VARCHAR" or role != "dimension" or any(k[:1].isdigit() for k, _ in spans)):
        raise RegistryError(
            f"{where}: periodSpans belongs on a text (VARCHAR) dimension column and maps each period that is a "
            "whole span, not a year, to what it covers"
        )
    return spans


def _out_of_order(value: Any, within: list[str], where: str) -> tuple[tuple[tuple[str, int | str], ...], ...]:
    """printedUnder's outOfOrder: a non-empty list of printed tables, each once, all naming the same columns."""
    words = (
        f"{where}: printedUnder's outOfOrder lists the printed tables whose rows aren't in heading order, each "
        "once, naming the same columns of within with the number or text each has there, such as "
        "{year: 2023, week: 12}"
    )
    if not isinstance(value, list) or not value or not all(isinstance(t, Mapping) and t for t in value):
        raise RegistryError(words)
    columns = set(value[0])
    if not columns <= set(within) or any(set(t) != columns for t in value):
        raise RegistryError(words)
    if not all(type(v) in (int, str) for t in value for v in t.values()):
        raise RegistryError(words)
    tables = tuple(tuple((n, t[n]) for n in within if n in t) for t in value)
    if len(set(tables)) != len(tables):
        raise RegistryError(words)
    return tables


def _printed_under(value: Any, ptype: str, role: str, where: str) -> PrintedUnder | None:
    """customProperties.printedUnder: {heading, orderBy, within, outOfOrder?}, on a text dimension (a place
    column)."""
    if value is None:
        return None
    if ptype != "VARCHAR" or role != "dimension":
        raise RegistryError(f"{where}: printedUnder belongs on a text (VARCHAR) dimension column")
    if not isinstance(value, Mapping) or set(value) - {"outOfOrder"} != {"heading", "orderBy", "within"}:
        raise RegistryError(
            f"{where}: printedUnder holds exactly heading, orderBy and within, with outOfOrder beside them if "
            "it has one"
        )
    heading, order_by, within = value["heading"], value["orderBy"], value["within"]
    if (
        not isinstance(heading, str)
        or not isinstance(order_by, str)
        or not isinstance(within, list)
        or not within
        or not all(isinstance(w, str) for w in within)
    ):
        raise RegistryError(
            f"{where}: printedUnder names its heading column and order column, and lists the columns one printed "
            "table is within"
        )
    odd = _out_of_order(value["outOfOrder"], within, where) if "outOfOrder" in value else ()
    return PrintedUnder(heading, order_by, tuple(within), odd)


def _check_printed_under(contract_id: str, cols: list[Column]) -> None:
    types = {c.name: c.physical_type for c in cols}
    fits = {int: ("BIGINT", "INTEGER"), str: ("VARCHAR",)}
    for c in cols:
        if (under := c.printed_under) is None:
            continue
        unknown = [n for n in (under.heading, under.order_by, *under.within) if n not in types]
        if unknown:
            raise RegistryError(
                f"{contract_id}.{c.name}: printedUnder names {unknown[0]}, which is not a column"
            )
        for name, value in (pair for table in under.out_of_order for pair in table):
            if types[name] not in fits[type(value)]:
                raise RegistryError(
                    f"{contract_id}.{c.name}: printedUnder's outOfOrder gives {name} the value {value!r}, which "
                    f"a {types[name]} column can't hold"
                )


def _meaning(value: Any, role: str, where: str) -> tuple[str, str] | None:
    """customProperties.measureMeaning: {is, isNot}, both plain words, on a measure column only."""
    if value is None:
        return None
    if role != "measure":
        raise RegistryError(f"{where}: measureMeaning belongs on a measure column")
    if not isinstance(value, Mapping) or set(value) != {"is", "isNot"}:
        raise RegistryError(f"{where}: measureMeaning holds exactly 'is' and 'isNot'")
    is_, is_not = (str(value[k] or "").strip() for k in ("is", "isNot"))
    if not is_ or not is_not:
        raise RegistryError(f"{where}: measureMeaning's 'is' and 'isNot' each need plain words")
    return as_fact(is_), as_fact(is_not)


def _value_bands(value: Any, ptype: str, role: str, where: str) -> tuple[tuple[str, int, int | None], ...]:
    """customProperties.valueBands: [{label, low, high}] on a whole-number dimension column, in order, contiguous
    (each low is the last high + 1) and never overlapping (high omitted only on the last: 'and over'). Refused
    otherwise, so a group can't count a value twice or leave one out between groups."""
    if value is None:
        return ()
    if ptype not in ("BIGINT", "INTEGER") or role != "dimension" or not isinstance(value, list) or not value:
        raise RegistryError(
            f"{where}: valueBands is a list of {{label, low, high}} groups on a whole-number dimension column"
        )
    out: list[tuple[str, int, int | None]] = []
    for i, band in enumerate(value):
        if not isinstance(band, Mapping) or set(band) - {"label", "low", "high"}:
            raise RegistryError(f"{where}: each valueBands entry is {{label, low, high}}")
        label, low, high = band.get("label"), band.get("low"), band.get("high")
        last = i == len(value) - 1
        if (
            not isinstance(label, str)
            or not label.strip()
            or not isinstance(low, int)
            or isinstance(low, bool)
            or (high is None and not last)
            or (high is not None and (not isinstance(high, int) or isinstance(high, bool) or high < low))
            or (out and (out[-1][2] is None or low != out[-1][2] + 1))
        ):
            raise RegistryError(
                f"{where}: valueBands groups are labelled, in increasing order, each starting one above the last "
                "group's high (no overlap and no gap); only the last may leave out high ('and over')"
            )
        out.append((label.strip(), low, high))
    if len({b[0] for b in out}) != len(out):
        raise RegistryError(f"{where}: valueBands repeats a label")
    return tuple(out)


def _excerpt(value: Any, ptype: str, where: str) -> Excerpt | None:
    """customProperties.excerpt: {maxChars: a whole number from 1, maxShare: a share above 0 and below 1}, on a
    text column only."""
    if value is None:
        return None
    chars = value.get("maxChars") if isinstance(value, Mapping) else None
    share = value.get("maxShare") if isinstance(value, Mapping) else None
    if (
        ptype != "VARCHAR"
        or not isinstance(value, Mapping)
        or set(value) != {"maxChars", "maxShare"}
        or not isinstance(chars, int)
        or isinstance(chars, bool)
        or chars < 1
        or not isinstance(share, int | float)
        or isinstance(share, bool)
        or not 0 < share < 1
    ):
        raise RegistryError(
            f"{where}: excerpt goes on a text (VARCHAR) column as {{maxChars: a whole number from 1, maxShare: a "
            "share of the text above 0 and below 1}"
        )
    return Excerpt(max_chars=chars, max_share=float(share))


def definitions(node: Any, *, kinds: tuple[str, ...] = ()) -> list[str]:
    """Every address a contract names under authoritativeDefinitions, at any level; of the given types, if any."""
    out: list[str] = []
    if isinstance(node, Mapping):
        for key, value in node.items():
            if key == "authoritativeDefinitions" and isinstance(value, list):
                out += [
                    str(d["url"])
                    for d in value
                    if isinstance(d, Mapping) and d.get("url") and (not kinds or d.get("type") in kinds)
                ]
            else:
                out += definitions(value, kinds=kinds)
    elif isinstance(node, list):
        for value in node:
            out += definitions(value, kinds=kinds)
    return out


def _constraint(c: Any, where: str) -> Constraint:
    if not isinstance(c, Mapping) or not str(c.get("constraint") or "").strip():
        raise RegistryError(f"{where}: each context constraint says what not to do (constraint)")
    return Constraint(str(c.get("id") or ""), str(c["constraint"]).strip(), tuple(definitions(c)))


def _verified(v: Any, where: str) -> VerifiedStatement:
    if not isinstance(v, Mapping) or not str(v.get("question") or "").strip():
        raise RegistryError(f"{where}: each context verifiedStatements entry has a question")
    answer = str(v.get("answer") or "").strip()
    return VerifiedStatement(str(v["question"]).strip(), answer or None)


def _context_block(block: Any, where: str) -> Mapping[str, Any]:
    """One `context` as a mapping: a plain string is instructions only (ODCS v3.2.0), none is empty."""
    if block is None:
        return {}
    if isinstance(block, str):
        return {"instructions": block}
    if not isinstance(block, Mapping):
        raise RegistryError(f"{where}: context is a text or a mapping")
    return block


def _context(blocks: Iterable[Any], where: str) -> Context | None:
    """The `context` blocks as one, in the order given: the contract's, then its table's. As ODCS merges them, a
    question both levels ask keeps the later (the table's) answer. A constraint is named by its id, so no two share
    one."""
    read = [_context_block(b, where) for b in blocks]
    constraints = tuple(_constraint(c, where) for b in read for c in b.get("constraints") or [])
    ids = [c.id for c in constraints if c.id]
    if repeated := sorted({i for i in ids if ids.count(i) > 1}):
        raise RegistryError(f"{where}: two context constraints have the id {repeated[0]!r}")
    asked = (_verified(v, where) for b in read for v in b.get("verifiedStatements") or [])
    said = (str(b.get("instructions") or "").strip() for b in read)
    context = Context(
        instructions=tuple(text for text in said if text),
        constraints=constraints,
        verified=tuple({v.question: v for v in asked}.values()),
    )
    return context if context != Context() else None


def parse_contract(doc: Mapping[str, Any], *, expected_id: str) -> Contract:
    if doc.get("kind") != "DataContract":
        raise RegistryError(f"{expected_id}: contract kind must be DataContract")
    if not str(doc.get("apiVersion", "")).startswith("v3."):
        raise RegistryError(f"{expected_id}: contract apiVersion must be ODCS v3.x")
    schema = doc.get("schema") or []
    if len(schema) != 1:
        raise RegistryError(f"{expected_id}: contract must have exactly one schema object")
    obj = schema[0]
    if obj.get("name") != expected_id:
        raise RegistryError(f"{expected_id}: schema object name must equal the dataset id")
    obj_custom = _custom(obj.get("customProperties"))
    if "partialAreas" in obj_custom:
        # One fact, one place: the get_rate check and the answer's note both read partialPlaces on the column.
        raise RegistryError(
            f"{expected_id}: declare places that cover only part of a place once, as partialPlaces on the place "
            "column, not as a schema-level partialAreas"
        )
    total = obj_custom.get("totalRows")
    if total is None:
        raise RegistryError(
            f"{expected_id}: schema customProperties must declare totalRows (a predicate or 'none')"
        )
    cols: list[Column] = []
    for p in obj.get("properties") or []:
        name = str(p.get("name", ""))
        if not _SQL_IDENT.fullmatch(name):
            raise RegistryError(f"{expected_id}: column name {name!r} must be a lower-case SQL identifier")
        cp = _custom(p.get("customProperties"))
        role = cp.get("role")
        if role not in ("dimension", "measure", "attribute"):
            raise RegistryError(
                f"{expected_id}.{name}: customProperties.role must be dimension, measure or attribute"
            )
        ptype = str(p.get("physicalType", "")).upper()
        if ptype not in DUCKDB_TYPES:
            raise RegistryError(
                f"{expected_id}.{name}: physicalType {ptype!r} is not a supported DuckDB type"
            )
        logical = str(p.get("logicalType", ""))
        if logical not in LOGICAL_TYPES[ptype]:
            raise RegistryError(
                f"{expected_id}.{name}: logicalType {logical!r} does not match physicalType {ptype} "
                f"(expected {' or '.join(sorted(LOGICAL_TYPES[ptype]))})"
            )
        desc = str(p.get("description") or "").strip()
        if not desc:
            raise RegistryError(f"{expected_id}.{name}: every column needs a description in clinical words")
        missing = cp.get("missingCodes") or []
        if not isinstance(missing, list):
            raise RegistryError(f"{expected_id}.{name}: missingCodes must be a list")
        if missing and cp.get("flagFor") is not None:
            # Hard rule 4: publishers' suppression and availability flags are kept as published, never blanked.
            raise RegistryError(
                f"{expected_id}.{name}: a flag column keeps its codes; it can't have missingCodes"
            )
        source_field = str(cp.get("sourceField") or name)
        if _UNSAFE_FIELD.search(source_field):
            raise RegistryError(
                f"{expected_id}.{name}: sourceField {source_field!r} has a brace, double quote, backtick, backslash or "
                "control character, which generated SQL, dbt and a Socrata query can't carry safely"
            )
        may_be_empty = cp.get("mayBeEmpty", False)
        if not isinstance(may_be_empty, bool):
            raise RegistryError(f"{expected_id}.{name}: mayBeEmpty must be true or false")
        sep = cp.get("thousandsSeparator")
        if sep is not None and (
            ptype not in ("BIGINT", "INTEGER", "DOUBLE")
            or not isinstance(sep, str)
            or sep not in (",", " ", "'")
        ):
            raise RegistryError(
                f"{expected_id}.{name}: thousandsSeparator is one character (a comma, a space or an apostrophe) "
                "on a numeric column"
            )
        inline = cp.get("inlineCodes", False)
        if not isinstance(inline, bool) or (inline and (cp.get("flagFor") is None or ptype != "VARCHAR")):
            raise RegistryError(
                f"{expected_id}.{name}: inlineCodes is true or false, and true only on a VARCHAR flag column "
                "(flagFor)"
            )
        pairs = {k: _pairs(cp.get(k), f"{expected_id}.{name}.{k}") for k in _PAIR_PROPS}
        marks = _pairs(cp.get("periodMarks"), f"{expected_id}.{name}.periodMarks")
        if marks and (ptype != "VARCHAR" or role != "dimension" or any(not m.strip() for m, _ in marks)):
            raise RegistryError(
                f"{expected_id}.{name}: periodMarks belongs on a text (VARCHAR) dimension column and maps each "
                "mark the publisher writes after a period to its footnote's words"
            )
        spans = _period_spans(cp.get("periodSpans"), ptype, role, f"{expected_id}.{name}")
        bands = _value_bands(cp.get("valueBands"), ptype, role, f"{expected_id}.{name}")
        date_format = cp.get("dateFormat")
        if date_format is not None and (
            ptype not in ("DATE", "TIMESTAMP")
            or not isinstance(date_format, str)
            or not _DATE_FORMAT.fullmatch(date_format)
            or "%Y" not in date_format
        ):
            raise RegistryError(
                f"{expected_id}.{name}: dateFormat goes on a DATE or TIMESTAMP column and is a strptime format of "
                "%Y, %m, %d, %H, %M and %S with '/', '-', '.', ':', 'T' or space between them (e.g. '%m/%d/%Y')"
            )
        printed = _printed_under(cp.get("printedUnder"), ptype, role, f"{expected_id}.{name}")
        excerpt = _excerpt(cp.get("excerpt"), ptype, f"{expected_id}.{name}")
        through = cp.get("periodThrough")
        if through is not None and (not isinstance(through, str) or role != "dimension" or marks):
            raise RegistryError(
                f"{expected_id}.{name}: periodThrough belongs on a dimension column without periodMarks and names "
                "the date column holding the last day each row's figure covers"
            )
        enum = _enum(p.get("enum"), f"{expected_id}.{name}")
        codes = _flag_codes(cp.get("flagFor"), enum, pairs["flagCodes"], f"{expected_id}.{name}")
        zero = cp.get("noCasesCode")
        if zero is not None and (cp.get("flagFor") is None or str(zero) not in dict(codes)):
            raise RegistryError(
                f"{expected_id}.{name}: noCasesCode must be one of this flag column's codes (enum or flagCodes), "
                "quoted from the publisher's codebook"
            )
        cols.append(
            Column(
                name=name,
                physical_type=ptype,
                logical_type=logical,
                description=as_fact(desc),
                required=bool(p.get("required", False)),
                role=role,
                source_field=source_field,
                unit=None if cp.get("unit") is None else as_fact(str(cp.get("unit"))),
                missing_codes=tuple(str(m) for m in missing),
                flag_for=None if cp.get("flagFor") is None else str(cp.get("flagFor")),
                display_for=_text(cp.get("displayFor")),
                printed_beside=_text(cp.get("printedBeside")),
                note_for=_text(cp.get("noteFor")),
                note_unless=_text(cp.get("noteUnless")),
                flag_codes=_coded(codes),
                partial_places=pairs["partialPlaces"],
                renamed_labels=pairs["renamedLabels"],
                not_incidence=pairs["notIncidence"],
                not_incidence_label=pairs["notIncidenceLabel"],
                incidence_counterpart=pairs["incidenceCounterpart"],
                counts_deaths=pairs["countsDeaths"],
                counts_deaths_ages=_label_ages(
                    cp.get("countsDeathsAges"), f"{expected_id}.{name}.countsDeathsAges"
                ),
                code_list=pairs["codeList"],
                label_links=_label_links(cp.get("labelCrosswalk"), f"{expected_id}.{name}.labelCrosswalk"),
                no_cases_code=None if zero is None else str(zero),
                may_be_empty=may_be_empty,
                thousands_separator=sep,
                percent_sign=_percent_sign(cp.get("percentSign", False), ptype, f"{expected_id}.{name}"),
                asked_as=_asked_as(cp.get("askedAs"), ptype, role, f"{expected_id}.{name}"),
                inline_codes=inline,
                enum=tuple(str(v["value"] if isinstance(v, Mapping) else v) for v in enum),
                meaning=_meaning(cp.get("measureMeaning"), role, f"{expected_id}.{name}"),
                period_marks=_longest_first(marks),
                period_spans=spans,
                value_bands=bands,
                date_format=date_format,
                printed_under=printed,
                period_through=through,
                excerpt=excerpt,
            )
        )
    if not cols:
        raise RegistryError(f"{expected_id}: contract declares no properties")
    _check_inline_codes(expected_id, cols)
    _check_printed_under(expected_id, cols)
    dates = {c.name for c in cols if c.physical_type == "DATE"}
    for c in cols:
        if c.period_through is not None and c.period_through not in dates:
            raise RegistryError(
                f"{expected_id}.{c.name}: periodThrough names {c.period_through!r}, which is not a DATE column of "
                "this contract"
            )
    names = [c.name for c in cols]
    if len(set(names)) != len(names):
        raise RegistryError(f"{expected_id}: duplicate column names in contract")
    top_custom = _custom(doc.get("customProperties"))
    _check_evidence(top_custom.get("evidence"), expected_id)
    oq = top_custom.get("openQuestions") or []
    _check_case_definitions(top_custom.get("caseDefinitions"), expected_id)
    version = str(doc.get("version", ""))
    if "conformedDimensions" in top_custom:
        raise RegistryError(
            f"{expected_id}: declare conformedDimensions on the schema object, not the contract"
        )
    # A model computed in dbt (its schema names its `layer`: a generated mart, a data product view or a hand-written
    # model, ADR 0020) binds its own columns to the conformed dimensions in another shape, which
    # transform_gen.conformed_dimensions checks; the checks here are a source's (#247).
    is_mart = "source" in obj_custom or "layer" in obj_custom
    misnamed = [
        k
        for k in (*obj_custom, *top_custom)
        if k.lower().startswith("conformed") and k != "conformedDimensions" and not is_mart
    ]
    if misnamed:
        raise RegistryError(
            f"{expected_id}: {misnamed[0]!r} is not a property; did you mean conformedDimensions?"
        )
    conformed = (
        parse_conformed_dimensions(obj_custom["conformedDimensions"], expected_id, frozenset(names))
        if "conformedDimensions" in obj_custom and not is_mart
        else None
    )
    coverage = (
        parse_coverage(top_custom["coverage"], expected_id, version)
        if top_custom.get("coverage") is not None
        else None
    )
    cols = _with_place_names(cols, conformed)
    total_s = str(total).strip()
    provisional_column, dataset_status, period_statuses = _id_dimensions(
        obj_custom.get("idDimensions"), expected_id, cols
    )
    return Contract(
        id=expected_id,
        version=version,
        status=str(doc.get("status", "")),
        columns=tuple(cols),
        total_rows=None if total_s.lower() == "none" else total_s,
        table_shape=str(obj_custom.get("tableShape", "")),
        open_questions=tuple(q.question for q in _open_questions(oq, expected_id)),
        open_questions_about=tuple(
            (q.about, q.question) for q in _open_questions(oq, expected_id) if q.about
        ),
        open_question_items=_open_questions(oq, expected_id),
        raw=doc,
        unreliable=_unreliable(top_custom.get("unreliableRule"), expected_id),
        geography_basis=_plain_basis(_text(top_custom.get("geographyBasis"))),
        rate_denominator=_denominator(_text(top_custom.get("rateDenominator"))),
        quality=_quality(doc, expected_id),
        checks=_checks(doc, expected_id),
        raw_load=_raw_load(
            top_custom.get("rawLoad"),
            expected_id,
            frozenset(names),
            frozenset(c.name for c in cols if c.required),
        ),
        conformed=conformed,
        coverage=coverage,
        case_status_spans=_case_status_by_condition(top_custom.get("caseStatusByCondition"), expected_id),
        area_figures=_area_figures(obj.get("customProperties"), cols, expected_id),
        gbd_scope=_gbd_scope(top_custom.get("gbdScope"), expected_id),
        provisional_column=provisional_column,
        dataset_status=dataset_status,
        period_statuses=period_statuses,
        context=_context((doc.get("context"), obj.get("context")), expected_id),
    )


def _with_place_names(cols: list[Column], conformed: ConformedDimensions | None) -> list[Column]:
    """The columns, the place label column with the names of the places its contract maps its labels to."""
    if conformed is None or conformed.match != "label" or conformed.match_only:
        return cols
    from health_data_registry import geo  # geo loads the registry's places

    names = tuple((p.label, geo.name_of(p.key)) for p in conformed.places if p.label and p.key)
    return [replace(c, place_names=names) if c.name == conformed.column else c for c in cols]


def _gbd_scope(value: Any, where: str) -> dict[str, GbdScope]:
    """gbdScope: a list of {condition, gbdCause, gbdPathogen, scope, reason, sources}, one per condition whose GBD
    crosswalk's scope is declared (an exact structural fact or a maintainer's reviewed declaration, hard rule 1). Each
    names the GBD cause and pathogen it is about, so validate can check them against the catalog's gbd.causes, and
    at least one source."""
    if value is None:
        return {}
    if not isinstance(value, list):
        raise RegistryError(
            f"{where}: gbdScope is a list of {{condition, gbdCause, gbdPathogen, scope, reason, sources}}"
        )
    out: dict[str, GbdScope] = {}
    for item in value:
        if not isinstance(item, Mapping) or not {
            "condition",
            "gbdCause",
            "scope",
            "reason",
            "sources",
        } <= set(item):
            raise RegistryError(
                f"{where}: each gbdScope item names condition, gbdCause, gbdPathogen (or null), scope, reason and "
                "sources"
            )
        cond, scope = str(item["condition"]), str(item["scope"])
        if scope not in GBD_SCOPES:
            raise RegistryError(
                f"{where}: gbdScope for {cond!r} is {scope!r}; use one of {', '.join(GBD_SCOPES)}"
            )
        if not str(item["reason"]).strip() or not item["sources"]:
            raise RegistryError(f"{where}: gbdScope for {cond!r} needs a reason and at least one source")
        if cond in out:
            raise RegistryError(f"{where}: gbdScope declares {cond!r} twice")
        out[cond] = cast(GbdScope, scope)
    return out


def _check_evidence(value: Any, where: str) -> None:
    """Each evidence entry (a list of mappings, or one mapping) says when it was read (retrieved_at), and every
    sha256 anywhere inside it is whole."""
    for entry in value if isinstance(value, list) else [value]:
        if isinstance(entry, Mapping) and not entry.get("retrieved_at"):
            raise RegistryError(
                f"{where}: an evidence entry has no retrieved_at: add the date you read the publisher's page or file "
                f"(entry: {entry.get('url') or entry.get('read') or sorted(entry)})"
            )
    _check_evidence_hashes(value, where)


def _check_evidence_hashes(value: Any, where: str) -> None:
    """Every key ending in sha256 (raw_sha256, rendered_text_sha256, ...), at any depth of mappings and lists, holds a
    whole SHA-256, so a mistyped one fails validate. No hash is required."""
    if isinstance(value, list):
        for item in value:
            _check_evidence_hashes(item, where)
    if not isinstance(value, Mapping):
        return
    for key, got in value.items():
        if not str(key).endswith("sha256"):
            _check_evidence_hashes(got, where)
        elif not (isinstance(got, str) and _SHA256.fullmatch(got)):
            raise RegistryError(
                f"{where}: the evidence entry's {key} is {got!r}, which is not a SHA-256: write the 64 lower-case "
                "hex characters (0-9 and a-f), in quotes"
            )


def _check_case_definitions(value: Any, where: str) -> None:
    """caseDefinitions: a list of {condition, effectiveYear (a whole year), definition}, checked when the contract
    loads, so a bad entry fails validate rather than refusing every answer that reads it (analysis.py)."""
    if value is None:
        return
    if not isinstance(value, list):
        raise RegistryError(f"{where}: caseDefinitions is a list of {{condition, effectiveYear, definition}}")
    for i, item in enumerate(value):
        at = f"{where}: caseDefinitions[{i}]"
        if not isinstance(item, Mapping) or not {"condition", "effectiveYear", "definition"} <= set(item):
            raise RegistryError(f"{at} gives condition, effectiveYear and definition")
        year = item["effectiveYear"]
        if isinstance(year, bool) or not isinstance(year, int):
            raise RegistryError(f"{at}: effectiveYear is a whole year, not {year!r}")
        if not str(item["condition"] or "").strip() or not str(item["definition"] or "").strip():
            raise RegistryError(f"{at}: condition and definition are words, never empty")


# The top-level customProperties an open question may be marked as about: the ones an answer reads and quotes the
# question beside (analysis.py, caseDefinitions). A name outside this list, such as a typo, would quietly quote
# nothing, so it fails to load instead.
OPEN_QUESTION_ABOUT = frozenset({"caseDefinitions"})


def data_notes(ds: Dataset, conditions: Iterable[str] | None = None) -> list[str]:
    """The notes an answer that returns this source's figures carries from the contract's openQuestions: each one
    with a physician's wording (`plain`), which states a fact about the data that changes how a figure reads. The
    others are written for the maintainer and no answer shows or counts them. A question that declares the
    conditions it affects is left out of an answer about none of them; no conditions (an answer not about named
    conditions, such as query_sql) carries every one, the side that never hides one."""
    asked = set(conditions or ()) or None
    return [
        q.plain
        for q in ds.contract.open_question_items
        if q.plain and (asked is None or not q.conditions or asked & q.conditions)
    ]


@dataclass(frozen=True)
class OpenQuestion:
    """One openQuestions item: the question as written for the maintainer, the top-level customProperty it leaves
    unconfirmed (`about`, or ''), its physician's wording (`plain`, or ''), and the condition labels it affects
    (empty: every figure of the source)."""

    question: str
    about: str = ""
    plain: str = ""
    conditions: frozenset[str] = frozenset()


_OPEN_QUESTION_KEYS = frozenset({"question", "about", "plain", "affects"})
# A word written the way a field or a function is named (caseDefinitions, get_series): never in a physician's words.
_FIELD_WORD = re.compile(r"\b(?:[a-z]+[A-Z]\w*|[a-z]+_[a-z_]+)\b")


def _affected_conditions(item: Mapping[str, Any], where: str) -> frozenset[str]:
    """An openQuestions item's `affects: {conditions: [...]}`: the condition labels whose figures it may change;
    empty without it (every figure of the source)."""
    if "affects" not in item:
        return frozenset()
    affects = item["affects"]
    labels = affects.get("conditions") if isinstance(affects, Mapping) else None
    ok = (
        isinstance(affects, Mapping)
        and set(affects) == {"conditions"}
        and isinstance(labels, list)
        and labels
    )
    if not ok or not all(isinstance(c, str) and c.strip() for c in labels or ()):
        raise RegistryError(
            f"{where}: an openQuestions item's affects is {{conditions: [...]}}, a non-empty list of the condition "
            "labels whose figures it may change"
        )
    return frozenset(labels or ())


def _open_question(item: Mapping[str, Any], where: str) -> OpenQuestion:
    """One openQuestions mapping, checked: its question, and any of about, plain and affects."""
    texts = [item[k] for k in ("question", "about", "plain") if k in item]
    if (
        "question" not in item
        or not set(item) <= _OPEN_QUESTION_KEYS
        or not all(isinstance(v, str) and v.strip() for v in texts)
    ):
        raise RegistryError(
            f"{where}: an openQuestions item is a string, or {{question}} with any of about, plain and affects, "
            "each about and plain as text"
        )
    about = str(item.get("about") or "")
    if about and about not in OPEN_QUESTION_ABOUT:
        raise RegistryError(
            f"{where}: an openQuestions item's about is one of {', '.join(sorted(OPEN_QUESTION_ABOUT))}, not "
            f"{about!r}"
        )
    plain = " ".join(str(item.get("plain") or "").split())
    if bad := _FIELD_WORD.search(plain):
        raise RegistryError(
            f"{where}: an openQuestions item's plain wording is for a physician, so it names no field or tool "
            f"({bad.group(0)!r})"
        )
    return OpenQuestion(str(item["question"]), about, plain, _affected_conditions(item, where))


def _open_questions(items: Any, where: str) -> tuple[OpenQuestion, ...]:
    """Each openQuestions item: a plain string (the question), or a mapping with `question` and any of `about` (the
    top-level customProperty the question leaves unconfirmed, one of OPEN_QUESTION_ABOUT), `plain` (the question in
    a physician's words, which answers quote) and `affects: {conditions: [...]}` (the condition labels whose figures
    it may change; without it, every figure of the source)."""
    if not isinstance(items, list):
        raise RegistryError(f"{where}: openQuestions is a list")
    return tuple(_open_question(q, where) if isinstance(q, Mapping) else OpenQuestion(str(q)) for q in items)


def _check_open_question_conditions(dataset: str, contract: Contract, answered: set[str]) -> None:
    """An open question's affected conditions are matched to the conditions an answer is about, as condition
    caveats are, so each must be one a series answers: else the question would never reach an answer (#1063)."""
    if stray := sorted({c for q in contract.open_question_items for c in q.conditions} - answered):
        raise RegistryError(
            f"{dataset}: an openQuestions item's affects names {', '.join(map(repr, stray))}, which no series "
            "answers; name a series' condition in the semantic model (or, with generic series, a label in "
            "conditions.labels)"
        )


def _quality(doc: Mapping[str, Any], where: str) -> tuple[Any, ...]:
    from health_data_registry.quality import QualityRuleInvalid, parse_rules

    try:
        return parse_rules(_facts(doc), where)
    except QualityRuleInvalid as e:
        raise RegistryError(str(e)) from e


def _checks(doc: Mapping[str, Any], where: str) -> tuple[Any, ...]:
    from health_data_registry.dq_checks import CheckInvalid, parse_checks

    try:
        return parse_checks(doc, where)
    except CheckInvalid as e:
        raise RegistryError(str(e)) from e


def _text(value: Any) -> str | None:
    return None if value is None else str(value)


# --------------------------------------------------------------------------------------------- semantic

# count: a frequency count, added up. running_count: a running total (year to date), read at a single value of the
# dimensions in the metric's single_value_of; asked across several, the running totals are added with a note that
# each case is counted again for each value (ADR 0018). maximum: a published maximum, never added.
# running_rate: a published rate that runs within a period (a season's cumulative rate to date), never added; a
# cumulative_latest metric reads it at the period's last week, as it reads a running_count. record_count: how many
# records there are, one per distinct value of its column (the record's key, e.g. an abstract's DOI), never a
# number the publisher sent; summed by counting those values.
MeasureKind = Literal[
    "count",
    "record_count",
    "running_count",
    "maximum",
    "rate",
    "running_rate",
    "estimate",
    "lower_bound",
    "upper_bound",
    "percent",
]
RUNNING_KINDS = frozenset({"running_count", "running_rate"})
COUNT_KINDS = frozenset({"count", "running_count", "maximum"})


class Dimension(_Strict):
    name: str
    column: str
    type: Literal["categorical", "time"]
    description: str = ""
    # True when the dimension's values overlap (a Total or All row beside its parts, Confirmed + Probable = Total)
    # or count different things (different conditions, a count beside a rate): a summed metric must then pin it to
    # one value or group by it, never add across it; the time dimension a running total is kept along (weeks) is
    # the one exception, added when asked, with a note (ADR 0018). A model with a summed metric says true or false
    # for every dimension, so a new model can't forget; so does any model that declares one (query_sql reads them).
    non_additive: bool | None = None
    # Why the values can't be added, in plain clinical words: refusals and describe_dataset show it to clinicians.
    non_additive_reason: str | None = None
    # Count measures (kind count) that may still be added across this non_additive dimension, because each value of
    # it holds its own, separate events: a week's deaths are deaths in that week only, so weeks add up even though
    # a percent for one week never adds to the next. A structural fact of the publisher's table, declared here and
    # read by query_sql only; every other measure, and every other dimension, is still never added across.
    additive_measures: list[str] = Field(default_factory=list)
    # For a time dimension: what one value is, so an analysis reads the period as declared, never guessed from the
    # value: week (a week's date, its MMWR week by CDC's rule), year, season or school_year (a span of two years,
    # e.g. 2023-24), survey_cycle (a survey period, e.g. 2015-2016), period_end (a reporting period named by the date
    # of its last day, such as CMS's 12-month window: read as the year it ends in). The marts carry the same
    # declaration.
    grain: Literal["week", "year", "season", "school_year", "survey_cycle", "period_end"] | None = None
    # For a week grain whose dates the publisher gives as the Sunday that ends a Monday to Sunday week: the analysis
    # tools read each by the day before, so it falls in the MMWR week holding six of its days, never the next.
    week_ends: Literal["sunday"] | None = None
    # How a computed figure (a trend, a signal) treats rows that differ on this breakdown (published.one_series_each).
    # separates: its values name separate series (units, sampling sites, targets), never joined into one, even when
    # no two share a period. per_figure: a fact of a single figure (a sample's identifier, whether it was detected),
    # which never names a series. Neither: its values are apart only where two of them share a period.
    separates: bool = False
    per_figure: bool = False
    # A figure means nothing without it (a wastewater sample's identifier): an answer grouped by it says every
    # breakdown on every row, a lone row included.
    said_always: bool = False
    # Set when one row holds several values of this dimension in one text value, joined by this separator (a
    # research abstract's word-rule tags: 'hiv; tuberculosis'). A metric grouped by it counts each row once under
    # each of its values, and one filtered to a value reads the rows that hold it among others; never the whole
    # joined text as one value (query.compile_metric). A categorical dimension on a text column only.
    separator: str | None = None
    # For a time dimension over a DATE column of days: each value is the MMWR week (Sunday to Saturday) that holds the
    # day, named by its Saturday, so a daily count is read by week. query.compile_metric groups and filters by it.
    bucket: Literal["mmwr_week"] | None = None

    @model_validator(mode="after")
    def _reason_goes_with_flag(self) -> Dimension:
        if self.grain is not None and self.type != "time":
            raise ValueError(f"dimension {self.name}: grain only goes on a time dimension")
        if self.bucket is not None and self.grain != "week":
            raise ValueError(f"dimension {self.name}: bucket goes only on a time dimension of grain week")
        if self.separator is not None and (self.type != "categorical" or not self.separator.strip()):
            raise ValueError(
                f"dimension {self.name}: separator goes only on a categorical dimension, and is not blank"
            )
        if self.non_additive and not (self.non_additive_reason or "").strip():
            raise ValueError(
                f"dimension {self.name}: non_additive: true needs a non_additive_reason saying why"
            )
        if self.non_additive_reason is not None and not self.non_additive:
            raise ValueError(f"dimension {self.name}: non_additive_reason only goes with non_additive: true")
        if self.additive_measures and not self.non_additive:
            raise ValueError(f"dimension {self.name}: additive_measures only goes with non_additive: true")
        return self


class Suppression(_Strict):
    """The range a publisher suppresses a count in, [low, high] from its codebook, and the column flagging it."""

    low: int
    high: int
    flag: str

    @model_validator(mode="after")
    def _a_range(self) -> Suppression:
        if not 0 < self.low <= self.high:
            raise ValueError("suppressed: low and high are whole numbers from 1 up, low no more than high")
        return self


class Measure(_Strict):
    name: str
    column: str
    kind: MeasureKind
    unit: str = ""
    description: str = ""
    # The publisher hasn't confirmed how to read the unit's scale (a share labelled %): an answer that says the
    # figures another way says so too.
    scale_unconfirmed: bool = False
    # How the measure may be added up, in plain words, when the kind's default wording would mislead (a count of
    # one year's cases that is never a total over years unless asked). describe_dataset shows it in place of the
    # default.
    added_up: str | None = None
    # A count the publisher leaves empty when it falls in a range its codebook gives, on rows it marks in a flag
    # column (NCHS: death counts from 1 to 9, the suppressed note). query_sql then sums the column as a lower
    # bound, with the flagged rows it left out counted beside it (sql_guard.SumRules.lower_bound); an empty value
    # without the flag is left out too and counted with the other values that have no number (ADR 0018). validate
    # checks the range against the contract's unreliableRule and the flag against its columns.
    suppressed: Suppression | None = None
    # A flag column whose code is, by the contract's own description, for the whole row, though the contract ties it
    # to another measure (flagFor names one): CDC AtlasPlus's suppression, tied to the cases, is the rate's too.
    row_flag: str | None = None
    # For a record_count whose records are keyed by more than one column (a CROI abstract: its number and its
    # meeting year): the model's primary entity, whose columns are counted together, each distinct key once. Its
    # column is then one of the entity's columns. Unset, a record_count counts its one-column primary key.
    entity: str | None = None

    @model_validator(mode="after")
    def _suppressed_on_a_count(self) -> Measure:
        if self.suppressed is not None and self.kind != "count":
            raise ValueError(f"measure {self.name}: suppressed goes only on a count measure")
        if self.entity is not None and self.kind != "record_count":
            raise ValueError(f"measure {self.name}: entity goes only on a record_count measure")
        return self


class Entity(_Strict):
    """A key the semantic model shares with other models (MetricFlow's entities). ``primary`` is this model's own
    key, the contract's primary key columns; ``foreign`` names another model's primary entity, on columns of this
    model that hold the same values (CROI's text store points at its metadata index's abstracts). A join between two
    models' rows goes only through a declared entity; validate checks both ends."""

    name: str
    type: Literal["primary", "foreign"]
    columns: list[str] = Field(min_length=1)
    description: str = ""


class Uncertainty(_Strict):
    lower: str
    upper: str
    # False where the publisher doesn't say what level its range is (an open question in the contract). A range is
    # then named as published, and an interval worked out from it says 95% was assumed (hard rules 1 and 2).
    level_stated: bool = True


# Measure kinds a publisher may give an uncertainty range for: a metric reading one names its bound measures, or
# says `uncertainty: none` with a reason, so a published range is never dropped silently (hard rule 2). Rates are
# included: age-adjusted and estimated rates often come with an interval, and so are running rates (a season's
# cumulative rate).
UNCERTAIN_KINDS = frozenset({"estimate", "percent", "rate", "running_rate"})


class Restatement(_Strict):
    """A later table's running total for the earlier period (e.g. NNDSS's prior-year year-to-date column).

    It is returned beside the period's own running total, never in its place: nothing in the publisher's
    codebook says the two count the same thing. It covers the whole earlier period only once it reaches that
    period's own last order_by value (week 53 in a 53-week MMWR year).
    """

    measure: str  # cumulative count for the previous period, as published in the current period's table
    # How the two figures are reconciled. The only policy so far: a domain reviewer must approve that they count
    # the same thing before either is called final; until then the restatement is an unverified observation.
    resolution_policy: Literal["require_domain_review"]


class FinalizedLabel(_Strict):
    """One condition label of a provisional source and the label its finalized table prints it under, with the
    publisher's words that make them the same condition (hard rule 1: a declaration, never a guess from spelling)."""

    provisional: str  # the condition label in the provisional source's own rows
    finalized: str  # the label this (finalized) source prints for it
    evidence: str  # https URL of the publisher's page or table saying so
    quote: str  # the words on that page


class FinalizedArea(_Strict):
    """One area name of the provisional source and the name the finalized table prints for the same area, with the
    publisher's words (hard rule 1): areas the two tables spell differently, or that no geo place names, are matched
    only through one of these, never by spelling (#955's review)."""

    provisional: str
    finalized: str
    evidence: str
    quote: str


class Finalizes(_Strict):
    """A finalized table's figures for the periods another, provisional source publishes weekly (NNDSS annual Table
    2 for the weekly tables): read beside the provisional figures, never in their place (#903, #11)."""

    dataset: str  # the provisional source's id
    condition_dimension: str  # the dimension of this source the finalized label is read from
    labels: list[FinalizedLabel]
    areas: list[FinalizedArea] = Field(default_factory=list)


class Metric(_Strict):
    name: str
    description: str
    measure: str
    # sum: add counts; none: read as published; cumulative_latest: read a running total at the last
    # order_by value of each period, or the next period's restatement of it once that is complete.
    aggregation: Literal["sum", "none", "cumulative_latest"]
    exclude_total_rows: bool = True
    filters: list[str] = Field(default_factory=list)
    # The publisher's own bounds, or "none" with uncertainty_reason saying why there are none to return.
    uncertainty: Uncertainty | Literal["none"] | None = None
    uncertainty_reason: str | None = None
    order_by: str | None = None
    restated_by: Restatement | None = None
    # Dimensions a summed running total is read at one value of (NNDSS year to date: the week). Asked across several,
    # the compiler adds the running totals up with a note that each case is counted again for each value (ADR
    # 0018; across weeks, the running total at the last week goes beside them). For a plain count, the dimensions whose values overlap
    # or count different things (Detroit within Michigan; one condition and another): each answer row then holds
    # one value of them, by a filter or by grouping, and the compiler refuses the metric otherwise.
    single_value_of: list[str] = Field(default_factory=list)
    # The dimension naming the publisher's release (CDC's variant table: creation_date), for a table that publishes
    # every period again in each release, each time as a new estimate. A reading of one period is the figure from
    # the newest release that has it; the earlier releases' figures stay in the table, never combined with it.
    # Only for a figure read as published (aggregation none). The release dimension orders by time (a DATE,
    # TIMESTAMP or integer column every row fills: _cross_check), so max() picks the newest and no row is lost.
    newest_release: str | None = None
    # The dimensions the newest release is chosen across, not per value: for CDC's variants, the newest release
    # that has the place and period, whatever variants it lists, since a lineage is folded into its parent or Other
    # once it falls below CDC's threshold. A variant that release doesn't list has no row; an older release's
    # figure, made under a different grouping, is never read in its place.
    newest_release_across: list[str] = Field(default_factory=list)
    # Which publication of the publisher's this metric reads, where the publisher says: provisional (weekly
    # tables revised later) or finalized (a closed year). Declared beside finalizes, which may go only on a finalized
    # metric; None means not declared, never "final".
    publication_stage: Literal["provisional", "finalized"] | None = None
    # For a finalized metric: the provisional source whose figures it finalizes, label by label (compare_publications).
    finalizes: Finalizes | None = None

    @model_validator(mode="after")
    def _finalizes_is_finalized(self) -> Metric:
        if self.finalizes is not None and self.publication_stage != "finalized":
            raise ValueError(
                f"metric {self.name}: finalizes goes only on a metric with publication_stage finalized"
            )
        links: list[FinalizedLabel | FinalizedArea] = (
            [*self.finalizes.labels, *self.finalizes.areas] if self.finalizes else []
        )
        for link in links:
            if not link.evidence.startswith("https://") or not link.quote.strip():
                raise ValueError(
                    f"metric {self.name}: each finalizes label and area cites an https page and quotes it"
                )
        return self


def _check_asked_with(words: list[str]) -> list[str]:
    """Each asked_with entry must hold a word: an empty or punctuation-only entry would match every question
    and so turn the gate off."""
    empty = [w for w in words if not norm_label(w)]
    if empty:
        raise ValueError(
            f"asked_with entries {empty!r} hold no word, so they would let every question through"
        )
    return words


SeriesMeasure = Literal["cases", "deaths", "hospitalized", "rate", "percent", "estimate", "population"]
SERIES_MEASURES: tuple[str, ...] = get_args(SeriesMeasure)
# The series measures that are counts of people (or the population they are counted in): the ones whose metric must
# read a count, and the only ones that may declare `ages`.
COUNT_OR_POPULATION: tuple[str, ...] = ("cases", "deaths", "hospitalized", "population")


class CoversAges(_Strict):
    """The ages a coverage series is of, as declared group names and the plain words an answer uses (#204).
    `groups` are keys of _question_words.yaml age_groups, so a question's age words can be compared with them."""

    groups: list[str]
    said: str

    @model_validator(mode="after")
    def _named(self) -> CoversAges:
        if not self.groups or any(not g.strip() for g in self.groups) or not self.said.strip():
            raise ValueError("covers_ages needs at least one group name and the plain words for those ages")
        return self


AdviceUse = Literal["places", "years", "trend"]


class PublisherAdvice(_Strict):
    """A publisher's own advice on how its figures should not be used, or should be used with care: comparing places,
    comparing years, or reading a trend. The analysis tools say it beside the figure, which is always still given
    (publisher_advice.py; hard rule 2). Declared once for the source, never repeated in code."""

    limits: list[AdviceUse] = Field(min_length=1)
    # against: the publisher says not to. caution: it says to do it with care. leaves_out: it leaves these years out
    # of its own trends (years needed).
    kind: Literal["against", "caution", "leaves_out"] = "against"
    quote: str  # the publisher's exact words
    source: str  # the https page or file those words are published in
    # What it covers: these series (by label) and conditions; neither named means every series of the source.
    series: list[str] = Field(default_factory=list)
    conditions: list[str] = Field(default_factory=list)
    years: list[int] = Field(
        default_factory=list
    )  # only the figures of these years; none named means every year
    since: int | None = None  # figures from this year on are not to be set against earlier ones
    # The file the years were read from, by its sha256: in any other file the years named are not said. None: the
    # years hold in every file (2020 is 2020).
    raw_sha256: str | None = None
    # A rule about recent years: the publisher calls a year incomplete until this many months after it ended, so the
    # years covered follow from when the copy was fetched, besides any named.
    incomplete_for_months: int | None = Field(default=None, ge=0)
    beside: str | None = None  # the series of this source the publisher points to instead, shown beside these

    @model_validator(mode="after")
    def _quoted(self) -> PublisherAdvice:
        if not self.quote.strip() or not _https_source(self.source):
            raise ValueError("publisher_advice needs the publisher's words and the https page they are from")
        if len(set(self.limits)) != len(self.limits):
            raise ValueError("publisher_advice.limits names a use twice")
        if self.raw_sha256 is not None and not (self.years and _SHA256.fullmatch(self.raw_sha256)):
            raise ValueError(
                "publisher_advice.raw_sha256 is the 64-digit sha256 of the file its years are from"
            )
        if (self.years or self.incomplete_for_months is not None) and self.since is not None:
            raise ValueError("publisher_advice covers named years or the years since one, not both")
        if self.since is not None and "places" in self.limits:
            raise ValueError(
                "publisher_advice.since is about earlier years, so it can't limit comparing places"
            )
        if self.kind == "leaves_out" and not (self.years and self.limits == ["trend"]):
            raise ValueError("publisher_advice leaves_out names the years left out of the publisher's trends")
        return self

    def covers(self, s: Series) -> bool:
        """Whether this advice is about the series: one it names, one of a condition it names, or any."""
        return _covers(self.series, self.conditions, s)


def _covers(series: Sequence[str], conditions: Sequence[str], s: Series) -> bool:
    """Whether a declaration naming these series (by label) and conditions is about series s; neither named means
    every series of the source."""
    if not series and not conditions:
        return True
    return s.label in series or s.condition in conditions


class DataFinding(_Strict):
    """What a contract rule's finding means for a reader, as a fact about the publisher's data (data_findings.py).
    One no model declares is said in general words."""

    rule: str  # its id in the source's contract
    says: str  # one sentence, true whatever the count, with {n} where the count goes
    # What it is about: series of these metrics or conditions; neither named means every series of the source.
    metrics: list[str] = Field(default_factory=list)
    conditions: list[str] = Field(default_factory=list)
    # False: about figures or fields no series reads, so only an answer from the whole table (query_sql) says it.
    in_series: bool = True

    @model_validator(mode="after")
    def _counted(self) -> DataFinding:
        if self.says.count("{n}") != 1 or not self.says.rstrip().endswith("."):
            raise ValueError("data_findings.says is one sentence with {n} once, where the count goes")
        if not self.in_series and (self.metrics or self.conditions):
            raise ValueError("data_findings: one no series reads names no metrics or conditions")
        return self

    def covers(self, s: Series) -> bool:
        return self.in_series and (
            not (self.metrics or self.conditions)
            or s.metric in self.metrics
            or s.condition in self.conditions
        )


class ConstraintNote(_Strict):
    """A contract constraint (`context.constraints`) that travels with the answers that give figures of these
    series (publisher_advice.py). One no model declares is in describe_dataset only."""

    constraint: str  # its id in the source's contract
    # What it covers, as PublisherAdvice: these series (by label) and conditions; neither named means every series.
    series: list[str] = Field(default_factory=list)
    conditions: list[str] = Field(default_factory=list)
    beside_source: str | None = None  # said only when the same answer also shows figures from this source
    said_in_caveats: bool = (
        False  # the catalog's general caveats say it, so an answer with those leaves it out
    )
    # Condition synonyms (condition_synonyms) whose own note says it, so an answer with that note leaves it out.
    said_with_synonyms: list[str] = Field(default_factory=list)

    def covers(self, s: Series) -> bool:
        return _covers(self.series, self.conditions, s)


class AgeBand(_Strict):
    """The ages a series' count or population covers, in completed years: `min` to `max`, both included; `max`
    None means "and over". A series with no `ages` covers people of every age. The rate tools divide a count by the
    population series of the same ages, so a count of people aged 13 and over is never set against everyone."""

    min: int = Field(ge=0)
    max: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _ordered(self) -> AgeBand:
        if self.max is not None and self.max < self.min:
            raise ValueError(f"ages: max {self.max} is below min {self.min}")
        return self

    @property
    def key(self) -> tuple[int, int | None]:
        return (self.min, self.max)

    def words(self) -> str:
        """The ages in plain words: "people aged 13 and over", "people aged 13 to 64", "people aged under 5"."""
        if self.max is None:
            return f"people aged {self.min} and over"
        if self.min == 0:
            return f"people aged under {self.max + 1}"
        return f"people aged {self.min} to {self.max}"


def _bounds_ages(filters: Sequence[str], dims: Mapping[str, Any], ages: AgeBand) -> bool:
    """Whether a population metric's filters bound one dimension's column to exactly `ages`: `<column> >= min`, and
    `<column> <= max` when there is a max, and no other filter on that column. The band a population series declares
    (`ages`) and the SQL that reads it are written apart, so this keeps the two from drifting."""
    for column in dict.fromkeys(d.column for d in dims.values()):
        want = {f"{column} >= {ages.min}"} | ({f"{column} <= {ages.max}"} if ages.max is not None else set())
        on_column = {f.strip() for f in filters if re.search(rf"\b{re.escape(column)}\b", f)}
        if on_column == want:
            return True
    return False


class LabelScope(_Strict):
    """Whom one publisher condition label's count is limited to, declared because the label says so (hard rule 1),
    never matched from words in code: `ages` (as on Series), `per_live_births` (infections of the fetus or
    newborn, rated per 100,000 live births), or `everyone` for a label that names ages or births and limits
    neither ("all ages", "non-congenital", a total that includes congenital cases)."""

    ages: AgeBand | None = None
    per_live_births: bool = False
    everyone: bool = False

    @model_validator(mode="after")
    def _one(self) -> LabelScope:
        if (self.ages is not None) + self.per_live_births + self.everyone != 1:
            raise ValueError("a label scope declares exactly one of ages, per_live_births or everyone")
        return self

    def apply(self, s: Series) -> Series:
        """Series s with the label's limit: the ages or births go on a count, never on a rate or percent."""
        if s.measure not in COUNT_OR_POPULATION or self.everyone:
            return s
        return s.model_copy(update={"ages": self.ages, "per_live_births": self.per_live_births})


class PublisherAgeAdjusted(_Strict):
    """Where the publisher's own age-adjusted figure for a series is: a metric of the same measure, read with the
    series' filters. `by`: a dimension the publisher splits only its adjusted figure by (for example race and
    ethnicity, when it adjusts each group's rate to compare groups); the series' filter on it is dropped and every
    value of it comes back on its own row, beside the series' own figure for that value."""

    metric: str
    by: str | None = None


class GroupChange(_Strict):
    """A dated change in who a series' group counts (#824): from `year` on, `change` in plain words, from the
    publisher's own footnote at `source` (an exact structural fact, hard rule 1). get_trend is split there and
    compare_rates(other_year) across it says so."""

    year: int
    change: str = Field(min_length=1)
    source: str = Field(pattern=r"^https://")


class SameFigure(_Strict):
    """Another source's series that prints the same figure as this one (#882): the dataset and series label, and
    the publisher's pages or the checked structural fact that says so. An answer that shows both says they are one
    figure printed twice, never two counts to add or compare."""

    dataset: str
    series: str
    source: str = Field(min_length=1)


class GbdCounterpart(_Strict):
    """A series' own GBD measure, from the measures the hand-off knows, and how the two still differ (said beside
    its rows)."""

    measure: Literal["incidence", "deaths"]
    note: str = Field(min_length=1)


class Series(_Strict):
    """How a clinical question ("legionellosis cases in Michigan by year") maps onto one metric.

    `condition` is the internal code shared with the catalog's gbd.causes, so get_aligned_with_gbd can key
    a series to its GBD cause and pathogen. Case status and case definition are stated, never inferred.
    """

    condition: str
    label: str
    metric: str
    measure: SeriesMeasure
    # What a modelled estimate is an estimate of, where the question's measure must still reach it: "deaths" for
    # WHO's estimated malaria deaths, so asking for deaths reads it and GBD's deaths call is offered.
    estimate_of: Literal["deaths"] | None = None
    filters: dict[str, str | int | list[str | int]] = Field(default_factory=dict)
    location_dimension: str | None = None
    # For a series with no location_dimension: what its one figure per period covers, in plain words.
    # Places the publisher's file has no rows for, each with the sentence a question naming it is given.
    absent_places: dict[str, str] = Field(default_factory=dict)
    # What an answer says when two of its rows read the same (place, period and the names beside them): the
    # publisher lists them apart without saying what tells them apart.
    shared_names: str | None = None
    place_coverage: str | None = None
    # Places (US states or the nation, as geo.place reads them) that the one figure may be for but the publisher does
    # not say it is, e.g. the United States for ABCs counts that may be CDC's national estimates. A question for one
    # of them is told the figure is not shown as that place's, never that it is not for that place.
    place_unconfirmed: list[str] = Field(default_factory=list)
    time_dimension: str
    case_status: str | None = None
    case_definition: str | None = None
    # Figures by week that the rate, trend and comparison tools never add into a year (the publisher gives the
    # year's own count): get_series shows them, week by week.
    by_week_only: bool = False
    # A weekly series (check_signal): its metric adds up counts per week, grouped by this within-year week.
    # get_series never reads weekly series, so a year is never built by adding up provisional weeks.
    week_dimension: str | None = None
    # An age-specific series (age_adjust): counts or populations split by this age-group dimension.
    age_dimension: str | None = None
    # The ages the series' count or population covers, where it is not everyone (CDC's HIV counts are of people
    # aged 13 and over). The rate tools divide such a count by the population series of the same ages, and say so
    # when none is loaded for the place and year asked. None: every age.
    ages: AgeBand | None = None
    # Words of which a question must use at least one for this series to answer it, e.g. "vaccination" and
    # "coverage" for a vaccination coverage series, or "deaths" for a percent of deaths. Such a figure names a
    # disease but is not a measure of the disease itself, so a plain disease question ("COVID-19 in Ohio") never
    # gets it unasked. Empty: any question that names the series' condition.
    # asked_with words (a drug's name) that open the series only beside the condition's name or another asked_with
    # word: by themselves they never make the source a candidate ("amphotericin B for leishmaniasis").
    never_alone: list[str] = Field(default_factory=list)
    # For a gated series whose labels are names on their own (a SARS-CoV-2 variant: "XFG"): a question that is
    # exactly the label gets it with no asked_with word, except for the labels listed here (words like "Other").
    # None: only asked_with opens it.
    bare_label_asks: list[str] | None = None
    asked_with: list[str] = Field(default_factory=list)
    # A question that names this source by source_id gets its asked_with series without their words. With this set, a
    # question whose condition is another series of the source ("HIV") gets that one, and is told of this series ("HIV
    # transmission: sex with men") and how to ask for it: for a source with many series, each about a part.
    offered_when_pinned: bool = False
    # The publisher's own age-adjusted figure for this series, where it publishes one (age_adjust shows it beside
    # the series' crude figure, each named for what it is).
    publisher_age_adjusted: PublisherAgeAdjusted | None = None
    # The metric that reads this series' figure for each published group (age, sex, onset), where the series'
    # own metric reads only the total: compare_rates(group_by=...) compares two groups with it.
    group_metric: str | None = None
    # Why no GBD measure counts what this series counts, in plain words, where its series measure alone would
    # suggest one (a count series whose figure is not what GBD's measure for it counts).
    # get_aligned_with_gbd then names the GBD cause but suggests no call, and says this. None: the measure's
    # declared GBD measure (_question_words.yaml gbd_measure_for_series_measure) applies.
    no_gbd_measure: str | None = None
    # The GBD measure a maintainer declares for this series alone, where its series measure names none.
    gbd_counterpart: GbdCounterpart | None = None
    # The metric whose figure this series is a published confidence limit of, where the publisher writes each limit
    # as a row of its own (CMS's CILOWER and CIUPPER rows) rather than beside the figure. get_series and get_rate
    # return it beside its figure; compare_rates, get_trend and check_signal leave it out, since a ratio, trend or
    # signal of a limit is not a finding about the figure.
    limit_of: str | None = None
    # The one published group a count series counts in, as the publisher names it (e.g. "Female"), where its filters
    # pin it to that group and no population of that group is loaded: the count tools give it no rate per 100,000,
    # since a group's count divided by everyone's population would understate its rate. None: the whole population.
    count_of_group: str | None = None
    # The count is of infections passed from mother to child, rated per 100,000 live births. No live births are
    # loaded, so the count tools give it no rate per 100,000 residents.
    per_live_births: bool = False
    # Phrases that alone name this series, for a split no breakdown reads (born in or outside the U.S.): it answers a
    # question holding one of them beside its condition, and no other question, pinned to its source or not; that
    # question gets no other series of the source.
    named_by: list[str] = Field(default_factory=list)
    # Dated changes in who the series' group counts (#824), oldest first.
    group_changes: list[GroupChange] = Field(default_factory=list)
    # Series of other sources that print the same figure (#882).
    same_figure_as: list[SameFigure] = Field(default_factory=list)
    # The one place this series' single figure is for, where the publisher says so (e.g. "Detroit" for the city's own
    # health department): a question naming that place reads the figure. Its place_coverage says the same in words.
    place_is: str | None = None
    # The ages this series covers, where they are not everyone. A question naming another age group still gets the
    # figure, with a note saying which ages it is of (#204). None: the model's covers_ages, else every age.
    covers_ages: CoversAges | None = None

    @field_validator("asked_with")
    @classmethod
    def _asked_with_words(cls, v: list[str]) -> list[str]:
        return _check_asked_with(v)

    @model_validator(mode="after")
    def _estimate_of_is_an_estimate(self) -> Series:
        if self.estimate_of and self.measure != "estimate":
            raise ValueError("estimate_of goes only on a series whose measure is estimate")
        return self

    def is_of(self, measure: str | None) -> bool:
        """Whether a question for this measure is answered by the series."""
        return measure is None or measure in (self.measure, self.estimate_of)

    @model_validator(mode="after")
    def _never_alone_is_asked_with(self) -> Series:
        if not set(self.never_alone) <= set(self.asked_with):
            raise ValueError("never_alone lists only words the series also has in asked_with")
        return self

    @field_validator("place_unconfirmed")
    @classmethod
    def _unconfirmed_places_are_places(cls, v: list[str]) -> list[str]:
        from health_data_registry import (
            geo,
        )  # geo imports nothing of ours; kept local to keep registry's imports flat

        unknown = [p for p in v if geo.place(p) is None]
        if unknown:
            raise ValueError(
                f"place_unconfirmed names places geo can't read (a US state or the nation): {unknown}"
            )
        return v

    @model_validator(mode="after")
    def _place_is_one_known_place(self) -> Series:
        if self.place_is is None:
            return self
        from health_data_registry import geo  # as below

        if self.place_unconfirmed:
            raise ValueError("place_is goes only on a series with no place_unconfirmed")
        if geo.key_for(self.place_is) is None or self.place_is not in (self.place_coverage or ""):
            raise ValueError("place_is must name a place dim_place lists, and place_coverage must mention it")
        return self

    @model_validator(mode="after")
    def _unconfirmed_places_need_one_figure(self) -> Series:
        if self.place_unconfirmed and (self.location_dimension is not None or not self.place_coverage):
            raise ValueError(
                "place_unconfirmed goes only on a series with no location_dimension and a place_coverage, which "
                "says what the one figure covers"
            )
        from health_data_registry import geo  # as above

        # The coverage text says the same fact in words: a place it no longer names is a stale declaration.
        unsaid = [
            p
            for p in self.place_unconfirmed
            if (g := geo.place(p)) and g.name not in (self.place_coverage or "")
        ]
        if unsaid:
            raise ValueError(f"place_unconfirmed names places its place_coverage doesn't mention: {unsaid}")
        return self

    @field_validator("no_gbd_measure")
    @classmethod
    def _no_gbd_measure_says_why(cls, v: str | None) -> str | None:
        if v is not None and not v.strip():
            raise ValueError("no_gbd_measure must say why no GBD measure matches, or be left out")
        return v

    @model_validator(mode="after")
    def _one_gbd_answer(self) -> Series:
        if self.no_gbd_measure and self.gbd_counterpart:
            raise ValueError(
                "a series declares a GBD measure (gbd_counterpart) or why none matches, not both"
            )
        return self

    def gbd_measure(self, declared: Mapping[str, str]) -> str | None:
        """The GBD measure that counts what this series counts: the series' own (gbd_counterpart), else the one
        declared for its series measure, unless the series says why none does (no_gbd_measure)."""
        if self.no_gbd_measure:
            return None
        own = self.gbd_counterpart.measure if self.gbd_counterpart else None
        return own or declared.get(self.estimate_of or self.measure)

    def why_no_gbd_measure(self, declared_none: Mapping[str, str]) -> str | None:
        """Why no GBD measure counts what this series counts, in plain words: the series' own reason
        (no_gbd_measure), else the one declared for its series measure (_question_words.yaml
        no_gbd_measure_for_series_measure). None when neither says so."""
        return self.no_gbd_measure or declared_none.get(self.measure)

    def held_dimensions(self) -> list[str]:
        """The dimensions each answer row of this series holds at one value: filtered to one value
        (is_single_value) or grouped by (time, place, week, age). The load-time check uses these, and get_series
        compiles the same filters and grouping, so the two can't drift apart."""
        fixed = [d for d, v in self.filters.items() if is_single_value(v)]
        grouped = [self.time_dimension, self.location_dimension, self.week_dimension, self.age_dimension]
        return [*fixed, *(d for d in grouped if d)]


def metrics_by_name(metrics: list[Metric]) -> set[str]:
    return {m.name for m in metrics}


def is_single_value(value: Any) -> bool:
    """A filter value that pins a dimension to exactly one value: a scalar, or a one-item list or tuple."""
    if value is None:
        return False
    return len(value) == 1 if isinstance(value, list | tuple) else True


class GenericSeries(_Strict):
    """A series for ANY of the catalog's condition labels: the same metric, places and years as a named series,
    with the condition dimension pinned to one publisher label at query time (bind). It reads the source's count
    measure through a reviewed metric, so every aggregation rule of that metric still applies: a frequency count
    summed without total rows, a running total read at one week, a rate never summed."""

    metric: str
    measure: SeriesMeasure
    filters: dict[str, str | int | list[str | int]] = Field(default_factory=dict)
    location_dimension: str | None = None
    place_coverage: str | None = None
    time_dimension: str
    case_status: str | None = None
    case_definition: str | None = None
    week_dimension: str | None = None
    age_dimension: str | None = None
    ages: AgeBand | None = None  # as on Series
    no_gbd_measure: str | None = None  # as on Series
    # The same, for one publisher label among those the template serves (a late stage beside the other infections).
    no_gbd_measure_labels: dict[str, str] = Field(default_factory=dict)
    asked_with: list[str] = Field(default_factory=list)  # as on Series
    bare_label_asks: list[str] | None = None  # as on Series
    # How a bound series names itself in answers, with {label} for the publisher's label, e.g. "Kindergarten
    # {label} vaccination coverage", so a vaccine named like a disease ("Hepatitis B") never reads as the disease.
    # None: the publisher's label as it is. The condition stays the publisher's label either way.
    label_template: str | None = None
    publisher_age_adjusted: PublisherAgeAdjusted | None = None  # as on Series
    group_metric: str | None = None  # as on Series
    covers_ages: CoversAges | None = None  # as on Series
    # The catalog labels this template serves (#537): only these (labels), or every label but these (except_labels);
    # neither for every label. A template whose metric filters it to some labels declares them, so a question about
    # another label never runs a query that is empty by construction. The registry checks each is catalogued.
    labels: list[str] = Field(default_factory=list)
    except_labels: list[str] = Field(default_factory=list)

    @field_validator("asked_with")
    @classmethod
    def _asked_with_words(cls, v: list[str]) -> list[str]:
        return _check_asked_with(v)

    @model_validator(mode="after")
    def _one_label_list(self) -> GenericSeries:
        if self.labels and self.except_labels:
            raise ValueError("a generic series gives labels or except_labels, not both")
        return self

    def serves(self, label: str) -> bool:
        """Whether this template answers for the catalog label (labels / except_labels)."""
        if self.labels:
            return label in self.labels
        return label not in self.except_labels

    @field_validator("label_template")
    @classmethod
    def _template_names_the_label(cls, v: str | None) -> str | None:
        if v is not None and "{label}" not in v:
            raise ValueError(
                "label_template must hold {label}, the publisher's label, so answers still name it"
            )
        return v

    def bind(self, label: str, dimension: str | None, shown: str | None = None) -> Series:
        """The series for one publisher label: the template with `dimension` filtered to exactly that label, named
        `shown` in answers when given (the semantic model's series_labels), else by label_template."""
        fields = self.model_dump(
            exclude={"label_template", "labels", "except_labels", "no_gbd_measure_labels"}
        )
        if why := self.no_gbd_measure_labels.get(label):
            fields["no_gbd_measure"] = why
        if dimension is not None:
            fields["filters"] = {**self.filters, dimension: label}
        if shown is None:
            shown = self.label_template.replace("{label}", label) if self.label_template else label
        return Series(condition=label, label=shown, **fields)


def label_parts(label: str) -> tuple[str, str]:
    """A series label as (head, aside): the aside is its closing parenthetical, parentheses kept ("(BRFSS, by
    year)"), or "" when it has none, so a breakdown label can name a group before it."""
    if label.endswith(")"):
        depth = 0
        for i in range(len(label) - 1, -1, -1):
            depth += {")": 1, "(": -1}.get(label[i], 0)
            if depth == 0:
                return label[:i].rstrip(), label[i:]
    return label, ""


BreakdownKind = Literal["sex", "age_group", "race_ethnicity"]
BREAKDOWN_KINDS: tuple[str, ...] = get_args(BreakdownKind)
# get_series' sex, age_group and race_ethnicity arguments, in this order
BREAKDOWN_SEX, BREAKDOWN_AGE_GROUP, BREAKDOWN_RACE_ETHNICITY = BREAKDOWN_KINDS


def breakdown_words(kind: str) -> str:
    """A breakdown kind in an answer's words: "sex", "age group", "race and ethnicity"."""
    return "race and ethnicity" if kind == BREAKDOWN_RACE_ETHNICITY else kind.replace("_", " ")


class UnreadGroup(_Strict):
    """A group a source's rows hold that get_series has no way to ask for (CDC's priority populations: neither a
    sex, an age group nor a race or ethnicity). A question asking by one of ``asked_as`` is told the source holds
    it and the query_sql call that reads it, never that nobody publishes it."""

    dimension: str
    value: str  # the group as the source's rows name it
    asked_as: list[str] = Field(min_length=1)  # the publisher's own words for it, and their short forms

    @field_validator("asked_as")
    @classmethod
    def _asked_as_words(cls, v: list[str]) -> list[str]:
        return _check_asked_with(v)


class Breakdown(_Strict):
    """A subgroup the publisher splits its figures by (sex, age group, race and ethnicity), declared once per model so
    get_series can answer "in women", "in people 65 and older" or "in Hispanic adults" from the publisher's own
    subgroup rows, never by working one out. Each source keeps its own labels: a race and ethnicity group is never
    re-grouped or matched to another source's group except by a declared synonym (_question_words.yaml).

    A series answers for one subgroup when its metric is a key of `metrics` (read the subgroup rows through the
    metric it maps to), or, with no `metrics`, when it pins `dimension` in its filters (the all-groups row). Its
    filters then pin `dimension` to the subgroup asked, plus `filters` (e.g. the grouping column set to "Sex").
    A series that places rows along `dimension` never has the breakdown (the subgroup rows sit in place of
    places). The subgroup's values are the publisher's own, read from the loaded copy."""

    by: BreakdownKind
    dimension: str
    filters: dict[str, str] = Field(default_factory=dict)
    metrics: dict[str, str] = Field(default_factory=dict)
    # How a subgroup row names itself, with {label} (the series' label), {condition} and {value} (the subgroup).
    # {label_head} and {label_aside} are the series' label without its closing parenthetical and that parenthetical,
    # so the group can sit before a long method aside ("{label_head}, {value} {label_aside}").
    label: str = "{label}, {value}"
    # Where the breakdown comes from: the publisher's own grouping columns (hard rule 1).
    source: str
    # What group a publisher label is, where the label alone would read as a wider group: a key of
    # _question_words.yaml subgroup_words for this kind, from the publisher's own codebook (AtlasPlus: "each race
    # category is non-Hispanic", so its "White" is non-Hispanic White). A listed label is matched by its group's
    # words, and by the label as written only when those words name no other group. Labels not listed are matched
    # as before.
    label_groups: dict[str, str] = Field(default_factory=dict)
    # Said beside every answer that reads this breakdown, in plain words: what its groups leave out (e.g. cases whose
    # sex the publisher suppressed are in no group), so a group's figure is never read as more than it is (hard rule 2).
    note: str | None = None
    # A publisher label said in words for the answer, where the label as printed carries the table's layout or a
    # footnote marker (CDC's 'Non-Hispanic | Asian2' is "non-Hispanic Asian (Pacific Islander persons included
    # 1993-2002)", footnote 2 in words). Only the name shown changes: the filter still pins the label as printed,
    # and the words shown are matched too, so a label listed in a note can be asked for as written.
    value_labels: dict[str, str] = Field(default_factory=dict)
    # Each series that pins `dimension` is one group's own figure (CDC's coverage of adults 75 and older), not the
    # all-groups row: it is kept when its group is asked and never re-read as another group. Where no series is the
    # group asked, the answer names the groups held.
    own_groups: bool = False
    # The publisher prints this split only inside another one (MDHHS's race and sex tables print no total by sex),
    # so a question asked by this kind alone is not one this source answers.
    printed_within: BreakdownKind | None = None

    @model_validator(mode="after")
    def _worded(self) -> Breakdown:
        blank = next((k for k, v in self.value_labels.items() if not norm_label(v)), None)
        if blank is not None:
            raise ValueError(f"breakdown by {self.by}: value_labels gives {blank!r} no words")
        if self.own_groups and (self.metrics or self.filters):
            raise ValueError(f"breakdown by {self.by}: own_groups takes no metrics or filters")
        return self

    def said(self, value: str) -> str:
        """A publisher's subgroup label as the answer names it: its declared words, else the label as printed."""
        return self.value_labels.get(value, value)

    def applies_to(self, s: Series) -> bool:
        if self.dimension in (s.location_dimension, s.time_dimension, s.week_dimension, s.age_dimension):
            return False
        if self.own_groups:  # nothing to re-read: each series is already one group's figure
            return False
        return s.metric in self.metrics if self.metrics else self.dimension in s.filters

    def reaches(self, series: list[Series], generic: list[GenericSeries]) -> bool:
        """Whether any series could ever be asked for by this breakdown."""
        if self.own_groups:
            return any(isinstance(s.filters.get(self.dimension), str) for s in series)
        bound = (g.bind("(any catalogued condition)", None) for g in generic)
        return any(map(self.applies_to, series)) or any(map(self.applies_to, bound))

    def bind(self, s: Series, value: str) -> Series:
        """Series s for one subgroup: its filters with this dimension (and the declared filters) pinned.

        The subgroup keeps s's `ages` unchanged: that band names the ages of the all-groups row s reads, not the
        subgroup's own ages or population (one age group, one sex or one race and ethnicity group), and nothing
        that reads a bound subgroup reads `ages`: get_series, and get_rate and compare_rates, which read only the
        publisher's own figures for one. No rate is computed from a bound count. Its
        `covers_ages` is dropped where the subgroup's rows come from another grouping of the table (an age series
        read for a race and ethnicity group), since those ages are not theirs."""
        fields = s.model_dump()
        fields["filters"] = {**s.filters, **self.filters, self.dimension: value}
        fields["metric"] = self.metrics.get(s.metric, s.metric)
        fields["same_figure_as"] = []  # one group's figure is not the figure the series prints for all groups
        if any(k in s.filters and s.filters[k] != v for k, v in self.filters.items()):
            fields["covers_ages"] = None
        head, aside = label_parts(s.label)
        fields["label"] = (
            self.label.replace("{label}", s.label)
            .replace("{label_head}", head)
            .replace(" {label_aside}", f" {aside}" if aside else "")
            .replace("{label_aside}", aside)
            .replace("{condition}", s.condition)
            .replace("{value}", self.said(value))
        )
        if s.count_of_group is not None:  # a group's count, bound to another group, counts in that one
            fields["count_of_group"] = value
        return Series(**fields)


class CombinedBreakdown(Breakdown):
    """A grouping the publisher prints for two kinds at once, each label naming one group of each (NCHS's
    'Female: 20-29 years'): read when a question asks for both kinds, `by` naming the label's part before the
    separator and `and_by` the part after. Each part is matched to the words asked as a single breakdown's label
    is, so only the publisher's own labels are ever read."""

    and_by: BreakdownKind
    separator: str = Field(min_length=1)

    @model_validator(mode="after")
    def _two_kinds(self) -> CombinedBreakdown:
        if self.and_by == self.by:
            raise ValueError(f"combined breakdown by {self.by}: and_by names a second kind")
        if self.own_groups or self.printed_within or self.label_groups or self.value_labels:
            raise ValueError(
                f"combined breakdown by {self.by}: its labels are read as the publisher prints them"
            )
        return self

    @property
    def kinds(self) -> tuple[BreakdownKind, BreakdownKind]:
        return self.by, self.and_by

    def parts(self, value: str) -> tuple[str, str] | None:
        """A label's two groups, in the order of `kinds`; None when it isn't written that way."""
        first, found, second = value.partition(self.separator)
        return (first, second) if found else None


class ConditionSynonym(_Strict):
    """Another name a physician uses for one or more of the publisher's condition labels (hard rule 1).

    Declared in the semantic model (for a one-condition source, in its contract's `synonyms`; contract_names),
    never in code, and only with its source: `source` is the https page of the
    publisher's own codebook or case definition (or a clinical vocabulary the repo allows) and `quote` the words on
    it that tie the name to the labels. `kind` says how the name relates to the labels (the closed list and what
    each code means are the condition_synonyms model contract's codeList, which dbt checks), and `note` says it
    in plain words with every answer read through it, e.g. that a label counts more than the name asked for.
    """

    synonym: str
    labels: list[str] = Field(min_length=1)
    kind: str
    source: str
    quote: str
    note: str

    @model_validator(mode="after")
    def _sourced(self) -> ConditionSynonym:
        if not norm_label(self.synonym):
            raise ValueError("a condition synonym needs words")
        if not self.source.startswith("https://") or any(c.isspace() for c in self.source):
            raise ValueError(
                f"synonym {self.synonym!r}: source must be one https page (the codebook or case definition)"
            )
        for name in ("kind", "quote", "note"):
            if not str(getattr(self, name)).strip():
                raise ValueError(f"synonym {self.synonym!r} needs a {name}")
        if len(set(self.labels)) != len(self.labels):
            raise ValueError(f"synonym {self.synonym!r} lists a label twice")
        return self


class SemanticModel(_Strict):
    dataset: str
    version: str
    dimensions: list[Dimension]
    measures: list[Measure]
    metrics: list[Metric]
    series: list[Series] = Field(default_factory=list)
    # Metrics that are one condition measured different ways for the same people (a case rate and a death rate):
    # get_series says so of their rows. Never inferred from shared filters (#234).
    measured_two_ways: list[list[str]] = Field(default_factory=list)
    # Templates for any catalogued condition label (catalog conditions.labels), pinned on conditions.dimension.
    generic_series: list[GenericSeries] = Field(default_factory=list)
    # How answers name some publisher labels in clinical words (publisher label -> name), e.g. "Candida auris,
    # clinical" -> "C. auris (clinical cases)". Each label becomes named series by binding every generic template
    # to it (with_labelled_series), so a named series is never a second definition that can drift from the
    # template (#31). Only the name differs; what the series reads is the template's.
    series_labels: dict[str, str] = Field(default_factory=dict)
    # Publisher condition labels whose counts are of some ages or of births only (LabelScope), applied to every
    # series bound to the label.
    label_scopes: dict[str, LabelScope] = Field(default_factory=dict)
    # Other names physicians use for the publisher's condition labels, each with its source (ConditionSynonym).
    condition_synonyms: list[ConditionSynonym] = Field(default_factory=list)
    # The subgroups the publisher splits its figures by: what get_series' sex, age_group and race_ethnicity read.
    breakdowns: list[Breakdown] = Field(default_factory=list)
    unread_groups: list[UnreadGroup] = Field(default_factory=list)
    # Groupings the publisher prints for two kinds at once (sex and age group), read when both are asked.
    combined_breakdowns: list[CombinedBreakdown] = Field(default_factory=list)
    # The keys this model shares with other models (Entity): at most one primary entity, its own.
    entities: list[Entity] = Field(default_factory=list)
    # The ages every series of this model covers, where a series does not declare its own (#204).
    covers_ages: CoversAges | None = None
    # The metrics that are vaccination coverage. A question for vaccination that names no vaccine gets the series of
    # these and no other: an exemption percentage is about vaccination and is not coverage of it.
    vaccination_coverage: list[str] = Field(default_factory=list)
    # What the publisher advises against, or urges care with, when its figures are compared or read as a trend.
    publisher_advice: list[PublisherAdvice] = Field(default_factory=list)
    # The contract's constraints that are said beside this source's figures.
    constraint_notes: list[ConstraintNote] = Field(default_factory=list)
    # What the contract's rules find in the data, as a reader is told it.
    data_findings: list[DataFinding] = Field(default_factory=list)

    def primary_entity(self) -> Entity | None:
        return next((e for e in self.entities if e.type == "primary"), None)

    @model_validator(mode="after")
    def _entities_and_multi_valued(self) -> SemanticModel:
        """At most one primary entity, entity names unique; a record_count's entity is the primary one; a dimension
        holding several values a row (separator) is never a series' dimension or a metric's single value, order or
        release, which each read one value a row."""
        names = [e.name for e in self.entities]
        if len(set(names)) != len(names):
            raise ValueError("a semantic model names each entity once")
        if sum(e.type == "primary" for e in self.entities) > 1:
            raise ValueError("a semantic model has at most one primary entity, its own key")
        primary = self.primary_entity()
        for m in self.measures:
            if m.entity is None:
                continue
            if primary is None or m.entity != primary.name or m.column not in primary.columns:
                raise ValueError(
                    f"measure {m.name}: entity names this model's primary entity, and its column is one of that "
                    "entity's columns"
                )
        multi = {d.name for d in self.dimensions if d.separator is not None}
        for metric in self.metrics:
            used = [*metric.single_value_of, *(x for x in (metric.order_by, metric.newest_release) if x)]
            if found := sorted(multi.intersection(used)):
                raise ValueError(
                    f"metric {metric.name} reads one value a row of {found[0]}, which holds several values a row"
                )
        for ser in self.series:
            reads = [ser.time_dimension, ser.location_dimension, ser.week_dimension, ser.age_dimension]
            named = [*ser.filters, *(x for x in reads if x)]
            if found := sorted(multi.intersection(named)):
                raise ValueError(
                    f"series {ser.condition} reads one value a row of {found[0]}, which holds several values a row"
                )
        return self

    @model_validator(mode="after")
    def _group_changes_in_order(self) -> SemanticModel:
        for s in self.series:
            if s.group_changes and s.measure in ("cases", "deaths", "hospitalized"):
                raise ValueError(f"series {s.label!r}: the count tools don't read group_changes")
            years = [c.year for c in s.group_changes]
            if years != sorted(set(years)):
                raise ValueError(f"series {s.label!r}: group_changes are oldest first, one per year")
        return self

    @model_validator(mode="after")
    def _breakdowns_apart(self) -> SemanticModel:
        """Two breakdowns on one column must differ in their grouping filters, so the labels read for one (a
        question's match, or the labels a note lists) are never the other's. Two that each name the metrics they
        read (``metrics``), with none in common, are apart already: a series is bound by the one its metric names,
        and its labels are read from its own rows."""
        every = [*self.breakdowns, *self.combined_breakdowns]
        for i, a in enumerate(every):
            for b in every[i + 1 :]:
                own_metrics = bool(a.metrics) and bool(b.metrics) and not set(a.metrics) & set(b.metrics)
                if a.dimension == b.dimension and a.filters == b.filters and not own_metrics:
                    raise ValueError(
                        f"breakdowns {a.by} and {b.by} both read {a.dimension} with the same filters; give each the "
                        "filter that picks its own grouping rows (e.g. the view column)"
                    )
        return self

    @model_validator(mode="after")
    def _rules(self) -> SemanticModel:
        keys = [spelling_key(x.synonym) for x in self.condition_synonyms]
        twice = sorted({k for k in keys if keys.count(k) > 1})
        if twice:
            raise ValueError(f"condition_synonyms declares {twice[0]!r} twice; give it once with every label")
        measures = {m.name: m for m in self.measures}
        for metric in self.metrics:
            m = measures.get(metric.measure)
            if m is None:
                raise ValueError(f"metric {metric.name} names unknown measure {metric.measure}")
            # The spec's core rule: sum a frequency count, never sum a rate, an estimate or a maximum; a running
            # total only at one value of its order (single_value_of).
            if metric.aggregation == "sum" and m.kind not in ("count", "running_count", "record_count"):
                raise ValueError(f"metric {metric.name} would sum a {m.kind}; only counts may be summed")
            if metric.aggregation == "sum" and m.kind == "running_count" and not metric.single_value_of:
                raise ValueError(
                    f"metric {metric.name} would sum a running total over every week; name the dimension it is "
                    "read at in single_value_of"
                )
            unknown = [d for d in metric.single_value_of if d not in {x.name for x in self.dimensions}]
            if unknown:
                raise ValueError(
                    f"metric {metric.name}: single_value_of names unknown dimension {unknown[0]}"
                )
            if metric.aggregation == "cumulative_latest":
                if m.kind not in RUNNING_KINDS:
                    raise ValueError(
                        f"metric {metric.name}: cumulative_latest needs a running_count or running_rate measure"
                    )
                if metric.order_by is None or metric.order_by not in {d.name for d in self.dimensions}:
                    raise ValueError(f"metric {metric.name}: cumulative_latest needs order_by, a dimension")
                if isinstance(metric.uncertainty, Uncertainty):
                    # query._compile_cumulative reads only the running value at its last week, so bounds would be
                    # dropped without a word (hard rule 2): refused until that path carries them.
                    raise ValueError(
                        f"metric {metric.name}: cumulative_latest can't carry uncertainty bounds yet; say "
                        "uncertainty: none with an uncertainty_reason"
                    )
                if metric.restated_by:
                    r = measures.get(metric.restated_by.measure)
                    if r is None:
                        raise ValueError(f"metric {metric.name}: restated_by names an unknown measure")
                    if r.kind != "running_count":
                        raise ValueError(f"metric {metric.name}: restated_by needs a running_count measure")
            elif metric.order_by is not None or metric.restated_by is not None:
                raise ValueError(
                    f"metric {metric.name}: order_by and restated_by only apply to cumulative_latest"
                )
            if metric.newest_release is not None:
                if metric.aggregation != "none":
                    raise ValueError(
                        f"metric {metric.name}: newest_release only applies to a figure read as published "
                        "(aggregation none)"
                    )
                by_name = {d.name: d for d in self.dimensions}
                if metric.newest_release not in by_name:
                    raise ValueError(f"metric {metric.name}: newest_release names unknown dimension")
                places = {s.location_dimension for s in self.series} | {
                    g.location_dimension for g in self.generic_series
                }
                if by_name[metric.newest_release].type != "categorical" or metric.newest_release in places:
                    raise ValueError(
                        f"metric {metric.name}: newest_release names a time or place dimension; it names the "
                        "dimension holding the publisher's release"
                    )
                across = [
                    d for d in metric.newest_release_across if d not in by_name or d == metric.newest_release
                ]
                if across:
                    raise ValueError(
                        f"metric {metric.name}: newest_release_across names {across[0]}, which is not another "
                        "dimension"
                    )
            elif metric.newest_release_across:
                raise ValueError(f"metric {metric.name}: newest_release_across needs newest_release")
            _check_uncertainty(metric, m, measures)
        dims = {d.name: d for d in self.dimensions}
        for b in [*self.breakdowns, *self.combined_breakdowns]:
            unknown = [d for d in [b.dimension, *b.filters] if d not in dims]
            if unknown:
                raise ValueError(f"breakdown by {b.by} names unknown dimension {unknown[0]}")
            names = [m for pair in b.metrics.items() for m in pair if m not in metrics_by_name(self.metrics)]
            if names:
                raise ValueError(f"breakdown by {b.by} names unknown metric {names[0]}")
            if not b.reaches(self.series, self.generic_series):
                raise ValueError(f"breakdown by {b.by} applies to no series, so it could never be asked for")
        kinds = {m.name: m.kind for m in self.measures}
        for dim in self.dimensions:
            for name in dim.additive_measures:
                if kinds.get(name) != "count":
                    raise ValueError(
                        f"dimension {dim.name}: additive_measures names {name}, which is not a count measure; only "
                        "counts of separate events add up, never a running total, rate, percent or estimate"
                    )
        # A running total kept within each period (cumulative_latest's order_by) makes that dimension one whose
        # per-period counts never add up to the period (late reports reach only the running total): the model
        # declares it non_additive, and every such metric names the same one (query.within_period reads it).
        within = {
            str(m.order_by) for m in self.metrics if m.aggregation == "cumulative_latest" and m.order_by
        }
        if len({dims[w].column for w in within}) > 1:
            raise ValueError(
                "cumulative_latest metrics keep running totals along different columns "
                f"({', '.join(sorted(within))}); order them all by one"
            )
        for w in within:
            if dims[w].additive_measures:
                raise ValueError(
                    f"dimension {w}: a cumulative_latest metric keeps a running total along it, so late reports "
                    "reach only the running total and no count adds up across it; it can't list additive_measures"
                )
            if not dims[w].non_additive:
                raise ValueError(
                    f"dimension {w}: a cumulative_latest metric keeps a running total along it, so counts never "
                    "add up across it; declare non_additive: true with a non_additive_reason"
                )
        summed = [m.name for m in self.metrics if m.aggregation == "sum"]
        undeclared = [d.name for d in self.dimensions if d.non_additive is None]
        declared = len(undeclared) < len(self.dimensions)
        if (summed or declared) and undeclared:
            why = f"metric {summed[0]} adds up counts" if summed else "the model declares non_additive"
            raise ValueError(
                f"{why}, so every dimension must say non_additive: true (its values "
                f"overlap or count different things) or false; not declared on: {', '.join(undeclared)}"
            )
        named = {
            b
            for x in self.metrics
            if isinstance(x.uncertainty, Uncertainty)
            for b in (x.uncertainty.lower, x.uncertainty.upper)
        }
        unused = [
            m.name for m in self.measures if m.kind in ("lower_bound", "upper_bound") and m.name not in named
        ]
        if unused:
            raise ValueError(
                f"bound measure {unused[0]} is named by no metric's uncertainty, so its range would never be "
                "returned"
            )
        metrics = {m.name: m for m in self.metrics}
        templates = [g.bind("(any catalogued condition)", None) for g in self.generic_series]
        for ser in [*self.series, *templates]:
            met = metrics.get(ser.metric)
            if met is None:
                raise ValueError(f"series {ser.condition} names unknown metric {ser.metric}")
            for d in [
                *ser.filters,
                ser.time_dimension,
                *([ser.location_dimension] if ser.location_dimension else []),
                *([ser.week_dimension] if ser.week_dimension else []),
                *([ser.age_dimension] if ser.age_dimension else []),
            ]:
                if d not in dims:
                    raise ValueError(f"series {ser.condition} names unknown dimension {d}")
            if dims[ser.time_dimension].type != "time":
                raise ValueError(f"series {ser.condition}: {ser.time_dimension} is not a time dimension")
            if ser.week_dimension is not None and (
                dims[ser.week_dimension].type != "time" or met.aggregation != "sum"
            ):
                raise ValueError(
                    f"series {ser.condition}: a weekly series needs a time week_dimension and a summed metric"
                )
            kind = measures[met.measure].kind
            if ser.ages is not None and ser.measure not in COUNT_OR_POPULATION:
                raise ValueError(
                    f"series {ser.condition}: ages is for a count or a population, not a {ser.measure}"
                )
            if ser.ages is not None and ser.age_dimension is not None:
                raise ValueError(
                    f"series {ser.condition}: ages names the ages one figure covers; an age_dimension series splits "
                    "them into groups instead"
                )
            if (
                ser.ages is not None
                and ser.measure == "population"
                and not _bounds_ages(met.filters, dims, ser.ages)
            ):
                raise ValueError(
                    f"series {ser.condition}: it declares {ser.ages.words()}, but its metric {met.name} doesn't "
                    f"bound one age column to exactly those ages (a filter '<column> >= {ser.ages.min}'"
                    + (
                        f" and '<column> <= {ser.ages.max}'"
                        if ser.ages.max is not None
                        else ", and no upper bound"
                    )
                    + "), so the population it reads may not be of the ages it says"
                )
            if ser.measure in COUNT_OR_POPULATION and kind not in (
                "count",
                "running_count",
            ):
                raise ValueError(f"series {ser.condition} says {ser.measure} but its metric reads a {kind}")
            if ser.measure in ("rate", "percent", "estimate") and kind in COUNT_KINDS:
                raise ValueError(f"series {ser.condition} says {ser.measure} but its metric reads a count")
            if ser.limit_of is not None and (ser.limit_of not in metrics or ser.limit_of == ser.metric):
                raise ValueError(
                    f"series {ser.condition}: limit_of {ser.limit_of} is not another metric of this model"
                )
            if ser.group_metric is not None and (
                ser.group_metric not in metrics or metrics[ser.group_metric].measure != met.measure
            ):
                raise ValueError(
                    f"series {ser.condition}: group_metric {ser.group_metric} is not a metric of the same measure"
                )
            if (adj := ser.publisher_age_adjusted) is not None:
                other = metrics.get(adj.metric)
                if other is None or other.measure != met.measure:
                    raise ValueError(
                        f"series {ser.condition}: publisher_age_adjusted names {adj.metric}, which is not a metric "
                        f"of the same measure as {ser.metric}"
                    )
                if adj.by is not None and adj.by not in dims:
                    raise ValueError(
                        f"series {ser.condition}: publisher_age_adjusted.by names unknown dimension {adj.by}"
                    )
        for group in (self.dimensions, self.measures, self.metrics):
            names = [g.name for g in group]
            if len(set(names)) != len(names):
                raise ValueError("duplicate names in semantic model")
        return self

    def metric(self, name: str) -> Metric:
        for m in self.metrics:
            if m.name == name:
                return m
        raise KeyError(name)

    def measure(self, name: str) -> Measure:
        for m in self.measures:
            if m.name == name:
                return m
        raise KeyError(name)

    def dimension(self, name: str) -> Dimension:
        for d in self.dimensions:
            if d.name == name:
                return d
        raise KeyError(name)


def _check_uncertainty(metric: Metric, m: Measure, measures: Mapping[str, Measure]) -> None:
    """A percent, estimate or rate names its publisher's bounds, or says there are none and why (hard rule 2)."""
    u = metric.uncertainty
    if u == "none":
        if not (metric.uncertainty_reason or "").strip():
            raise ValueError(
                f"metric {metric.name}: uncertainty: none needs an uncertainty_reason saying why"
            )
        return
    if metric.uncertainty_reason is not None:
        raise ValueError(f"metric {metric.name}: uncertainty_reason only goes with uncertainty: none")
    if u is None:
        if m.kind in UNCERTAIN_KINDS:
            raise ValueError(
                f"metric {metric.name} reads a {m.kind}: name its uncertainty bound measures (uncertainty: "
                "{lower, upper}), or say uncertainty: none with an uncertainty_reason"
            )
        return
    for b, kind in ((u.lower, "lower_bound"), (u.upper, "upper_bound")):
        bound = measures.get(b)
        if bound is None:
            raise ValueError(f"metric {metric.name} uncertainty names unknown measure {b}")
        if bound.kind != kind:
            raise ValueError(f"metric {metric.name} uncertainty {b} is a {bound.kind}, not a {kind}")
        if bound.unit != m.unit:
            raise ValueError(
                f"metric {metric.name} uncertainty {b} is in {bound.unit!r}, but {m.name} is in {m.unit!r}"
            )


@functools.cache
def _pinned_columns(filters: tuple[str, ...]) -> frozenset[str]:
    import sqlglot
    from sqlglot import exp

    from health_data_registry.sql_guard import pinned_columns

    out: set[str] = set()
    for f in filters:
        out |= {c for _q, c in pinned_columns(sqlglot.parse_one(f, dialect="duckdb", into=exp.Condition))}
    return frozenset(out)


def filter_pins(filters: Sequence[str], dimensions: Sequence[Dimension]) -> frozenset[str]:
    """Dimensions a metric's own reviewed filters fix to one value, by sql_guard.pinned_columns (the one rule
    query_sql uses too): `column = 'literal'` (the column may be wrapped in lower, upper or trim), or `column IN
    (...)` of one label spelled several ways, joined by AND. Anything under OR or NOT pins nothing."""
    cols = _pinned_columns(tuple(filters))
    return frozenset(d.name for d in dimensions if d.column.casefold() in cols)


def unpinned_non_additive(semantic: SemanticModel, metric: Metric, pinned: Iterable[str]) -> list[str]:
    """The non-additive dimensions a summed metric would add across: neither fixed by its own filters nor in
    `pinned` (the dimensions a question filters to one value or groups by). Empty for any other aggregation."""
    if metric.aggregation != "sum":
        return []
    fixed = set(pinned) | filter_pins(metric.filters, semantic.dimensions)
    return [d.name for d in semantic.dimensions if d.non_additive and d.name not in fixed]


# --------------------------------------------------------------------------------------------- registry


class SpellingTolerance(_Strict):
    """Words of at least `min_length` letters are read as a near spelling of a known word within `max_edits`
    edits (a letter added, dropped, changed, or two side by side swapped)."""

    min_length: int = Field(ge=1)
    max_edits: int = Field(ge=0)


class ConditionMatching(_Strict):
    """How a physician's words are matched to the publishers' condition labels and their declared synonyms
    (config/condition_matching.yaml, the control plane's config). Nothing about matching is kept in code: an absent file means no general
    words, no connectors and no tolerance for misspellings (the strictest reading)."""

    version: str = ""
    # Words too general to name a condition on their own ("acute", "virus"): a label is matched by its specific
    # words, never by these alone.
    general_words: list[str] = Field(default_factory=list)
    # Words that join a disease to a word like "deaths" without changing what is asked ("deaths from RSV").
    connector_words: list[str] = Field(default_factory=list)
    # The shortest text (letters and digits, spaces counted) read as naming a label by the words it contains.
    min_phrase_length: int = Field(default=0, ge=0)
    # The shortest specific word that offers a label as nearest served when nothing matches.
    nearest_min_word_length: int = Field(default=0, ge=0)
    # The most labels offered as nearest served.
    nearest_max_labels: int = Field(default=0, ge=0)
    # Misspelling tolerance by word length; a word shorter than every min_length is never read as a misspelling.
    misspelling: list[SpellingTolerance] = Field(default_factory=list)

    def max_edits(self, word: str) -> int:
        """How many edits a word of this length may be from a known word and still be offered as its spelling."""
        fits = [t.max_edits for t in self.misspelling if len(word) >= t.min_length]
        return max(fits, default=0)

    @functools.cached_property
    def general(self) -> frozenset[str]:
        return frozenset(norm_label(w) for w in self.general_words)

    @functools.cached_property
    def connectors(self) -> frozenset[str]:
        return frozenset(norm_label(w) for w in self.connector_words)


CONDITION_MATCHING = Path("config") / "condition_matching.yaml"


@functools.lru_cache(maxsize=8)
def load_matching(root: Path) -> ConditionMatching:
    """The condition-matching declaration under `root`, or the strictest reading when there is none."""
    path = root / CONDITION_MATCHING
    if not path.is_file():
        return ConditionMatching()
    try:
        return ConditionMatching.model_validate(_yaml(path))
    except ValidationError as e:
        raise RegistryError(f"{CONDITION_MATCHING}: {e}") from e


@dataclass(frozen=True)
class Dataset:
    entry: CatalogEntry
    contract: Contract
    semantic: SemanticModel
    # The sha256 of the contract file's bytes: the exact text decisions, releases and snapshots name.
    contract_sha256: str = ""
    # The sha256 of its mart model contract's bytes (contracts/models/fct_<id>.odcs.yaml), where it has one: the text
    # a live read's compiled models must have been made from (live.models_for). Empty: none installed.
    mart_contract_sha256: str = ""
    # The earlier (contract version, contract sha256) pairs whose releases and snapshots this contract's readers
    # may read: the maintainer's decisions in force (decisions.py), never a list kept in code. Empty: only the same
    # version is read (fail closed).
    compatible_from: frozenset[tuple[str, str]] = frozenset()
    # The earlier (version, sha256) texts this contract reads with no owner decision, because every path that
    # changed since is metadata (the maintainer's decision of 20 Dec 2026; contract_history.py): computed at load from
    # the texts kept in contracts/_history, never trusted from a label. Empty: none, or any doubt.
    metadata_from: frozenset[tuple[str, str]] = frozenset()
    # How words are matched to condition labels (config/condition_matching.yaml), shared by every dataset.
    matching: ConditionMatching = field(default_factory=ConditionMatching)
    # Whether it passed the go-live checks for this contract text, and what it lacks (golive.py, hard rule 17): the
    # runs every reader can check. Not assessed (never counted as passed) until load_registry sets it.
    golive: GoLive = NOT_ASSESSED
    # The registry root it was loaded from: its control plane is the one that applies to it.
    root: Path | None = None

    @property
    def id(self) -> str:
        return self.entry.id

    @property
    def condition_labels(self) -> list[str]:
        """The publisher's own condition labels, as catalogued."""
        return list(self.entry.conditions.labels)

    def unlisted_labels(self, values: Iterable[object]) -> list[str]:
        """The publisher's condition labels among `values` that the catalog doesn't list, as published. Each is
        compared as answers show it (Column.display_label), so a label the contract renames counts as listed."""
        dim = self.entry.conditions.dimension
        if dim is None:
            return []
        column = self.contract.column(self.semantic.dimension(dim).column)
        listed = set(self.condition_labels)
        return sorted({str(v) for v in values if column.display_label(str(v)) not in listed})

    def label_spellings(self, name: str, value: Any) -> list[Any]:
        """The values a filter of `name` (a dimension or its column) to `value` has to match: every spelling the
        contract declares for a condition label (Column.spellings), else the value alone."""
        dim = self.entry.conditions.dimension
        if dim is None or not isinstance(value, str):
            return [value]
        column = self.semantic.dimension(dim).column
        return self.contract.column(column).spellings(value) if name in (dim, column) else [value]

    def meaning(self, s: Series | GenericSeries) -> tuple[str, str] | None:
        """What the figure a series reads is, and what it is not, from its measure column's measureMeaning in the
        contract; None when the contract declares none."""
        column = self.semantic.measure(self.semantic.metric(s.metric).measure).column
        return self.contract.column(column).meaning if column in self.contract.column_names else None

    def not_a_human_case_count(self, label: str) -> str | None:
        """Why this label's counts are not cases in people (a rate from them is labelled so), or None."""
        return self.entry.conditions.not_a_human_case_count.get(label)

    def _condition_column(self) -> Column | None:
        dim = self.entry.conditions.dimension
        return None if dim is None else self.contract.column(self.semantic.dimension(dim).column)

    def not_incidence(self, label: str) -> str | None:
        """Why this publisher label's counts are not new cases of disease, or None. A rate from them is still
        worked out when asked, labelled with this reason (ADR 0018).

        Read only from the contract's notIncidence on the condition column, never guessed from the label's words.
        """
        column = self._condition_column()
        return None if column is None else dict(column.not_incidence).get(label)

    def not_incidence_label(self, label: str) -> str:
        """The words a rate from this notIncidence label is labelled with: the contract's notIncidenceLabel, or
        "not incidence" when it gives none."""
        column = self._condition_column()
        return (None if column is None else dict(column.not_incidence_label).get(label)) or "not incidence"

    def incidence_counterpart(self, label: str) -> str | None:
        """The label whose counts are the incidence figure beside a notIncidence label's (the contract's
        incidenceCounterpart on the condition column), or None. Never guessed from the label's words."""
        column = self._condition_column()
        return None if column is None else dict(column.incidence_counterpart).get(label)

    def counts_deaths_ages(self, label: str) -> AgeBand | None:
        """The ages a countsDeaths label's deaths are of (the contract's countsDeathsAges, from the publisher's case
        definition), or None when the case definition sets no age limit."""
        column = self._condition_column()
        return None if column is None else dict(column.counts_deaths_ages).get(label)

    def counts_deaths(self, label: str) -> str | None:
        """Why this publisher label's counts are deaths, not cases (the contract's countsDeaths on the condition
        column, from the publisher's case definition), or None. Never guessed from the label's words."""
        column = self._condition_column()
        return None if column is None else dict(column.counts_deaths).get(label)

    def condition_series(self, label: str) -> list[Series]:
        """Series for one catalogued label: the generic templates pinned to it, or, for a dataset that is one
        condition throughout (no condition dimension), its own named series. A countsDeaths label's counts are
        served under the deaths measure (#471)."""
        if label not in self.entry.conditions.labels:
            raise KeyError(label)
        dim = self.entry.conditions.dimension
        if dim is None:
            return list(self.semantic.series)
        bound = [g.bind(label, dim) for g in self.semantic.generic_series if g.serves(label)]
        if scope := self.semantic.label_scopes.get(label):
            bound = [scope.apply(s) for s in bound]
        if self.counts_deaths(label) is None:
            return bound
        ages = self.counts_deaths_ages(label)
        update: dict[str, Any] = {"measure": "deaths"}
        if ages is not None:
            # The deaths are of these ages only, so a rate divides by their population, and no GBD call for every
            # age is suggested beside them.
            update["ages"] = ages
            update["no_gbd_measure"] = (
                f"counts deaths of {ages.words()} only, and the IHME GBD connector call here would be for every age."
            )
        return [s.model_copy(update=update) if s.measure == "cases" else s for s in bound]


@functools.lru_cache(maxsize=1 << 16)
def spelling_key(text: str) -> str:
    """A label reduced to its letters and digits, lower case: two labels with the same key are the same words
    spelled differently ("Hepatitis, B, acute" = "Hepatitis B, acute"; "SalmonellaParatyphi infection" = "Salmonella
    Paratyphi infection"). Used to find every spelling, never to merge them."""
    return re.sub(r"[^a-z0-9]+", "", str(text).lower())


@functools.lru_cache(maxsize=1 << 16)
def norm_label(text: str) -> str:
    """A label compared ignoring case, punctuation and repeated spaces ("Jamestown Canyon  virus" = "jamestown
    canyon virus")."""
    return re.sub(r"[^a-z0-9]+", " ", str(text).lower()).strip()


@dataclass(frozen=True)
class Registry:
    root: Path
    datasets: Mapping[str, Dataset]
    # Every owner decision (decisions.py), from the control-plane export beside the registry.
    decisions: DecisionLog = field(default_factory=DecisionLog)
    # Why decisions couldn't be used as recorded, for maintainers: a damaged export (the server then reads none),
    # or a catalog review no decision records. The server still loads (every answer carries a caveat);
    # `validate` and the CI check fail on any of these.
    decision_problems: tuple[str, ...] = ()
    # Why the go-live config or run export couldn't be used (golive.py): nothing counts as passed; `validate` fails.
    golive_problems: tuple[str, ...] = ()

    @property
    def words(self) -> QuestionWords:
        """The plain words of a question mapped to declared names (semantic/_question_words.yaml)."""
        return load_question_words(self.root)

    def get(self, dataset_id: str) -> Dataset:
        try:
            return self.datasets[dataset_id]
        except KeyError:
            known = ", ".join(sorted(self.datasets)) or "none"
            raise UnknownDataset(f"unknown dataset {dataset_id!r}; catalogued: {known}") from None

    def __iter__(self) -> Iterator[Dataset]:
        return iter(self.datasets[k] for k in sorted(self.datasets))

    @functools.cached_property
    def conditions(self) -> ConditionDim:
        """dim_condition and dim_condition_link for this registry (conditions.py), built once on first use."""
        from health_data_registry.conditions import ConditionDim

        return ConditionDim(self)

    def served(self) -> Registry:
        """The sources a question can be asked of: every one but the place-code reference lists, which are inputs
        of dbt's dim_place only (hard rule 11, ADR 0030). To every tool a list is a source the registry doesn't
        have; validate, refresh, publishing and dbt see it."""
        kept = {k: v for k, v in self.datasets.items() if REFERENCE not in v.entry.research_areas}
        return self if len(kept) == len(self.datasets) else replace(self, datasets=kept)

    def switched(self, off: str | None = None) -> Registry:
        """This registry without the sources a deployment has switched off: SOURCES_OFF_ENV's ids, separated by
        commas or spaces. Every source is served unless it is named there (ADR 0027), and to every tool a source
        switched off is one the registry doesn't have. Only a server applies it: validate, refresh and publishing
        always see every source."""
        ids = set((os.environ.get(SOURCES_OFF_ENV, "") if off is None else off).replace(",", " ").split())
        if unknown := sorted(ids - set(self.datasets)):
            # Refused, never passed over: a mistyped id would leave on a source someone believes is off.
            raise RegistryError(
                f"{SOURCES_OFF_ENV} names no catalogued source: {', '.join(unknown)}. Write each id as "
                "list_sources gives it, separated by commas, with no quotes or brackets."
            )
        if not ids:
            return self.served()
        return replace(self, datasets={k: v for k, v in self.datasets.items() if k not in ids}).served()

    @functools.cached_property
    def gbd_scopes(self) -> ScopeDim:
        """dim_gbd_scope for this registry (gbd_scope.py): each crosswalk's declared scope, built once on first use."""
        from health_data_registry.gbd_scope import ScopeDim

        return ScopeDim(self)

    @property
    def hosts(self) -> frozenset[str]:
        """Every source's own publisher host: the allowlist of every fetcher but a DOI harvest's. A doi source's
        enrich_hosts are left out, so they are reachable only from that harvest's fetcher (Source.hosts), and so is
        the host of a source that only looks records up (OpenAlex, ADR 0032): no other fetcher reaches it."""
        from health_data_registry.adapters import capabilities  # it imports this module

        return frozenset(
            d.entry.source.host for d in self.datasets.values() if not capabilities(d.entry).looks_up_stores
        )


class ModelledMeasure(_Strict):
    measure: str  # the IHME GBD connector's own measure name (get_cause_burden's `measure`)
    words: list[str]


class QuestionWords(_Strict):
    """semantic/_question_words.yaml: plain words of a question mapped to names the semantic models declare."""

    version: str
    measures: dict[str, list[str]] = Field(default_factory=dict)
    modelled_measures: list[ModelledMeasure] = Field(default_factory=list)
    subgroup_words: dict[str, dict[str, list[str]]] = Field(default_factory=dict)
    question_words: list[str] = Field(default_factory=list)
    geography_words: dict[str, list[str]] = Field(default_factory=dict)
    site_words: dict[str, list[str]] = Field(default_factory=dict)
    subgroup_value_noise: dict[str, list[str]] = Field(default_factory=dict)
    gbd_measure_for_series_measure: dict[str, str] = Field(default_factory=dict)
    no_gbd_measure_for_series_measure: dict[str, str] = Field(default_factory=dict)
    subgroup_question_words: dict[str, list[str]] = Field(default_factory=dict)
    # Words that ask for no subgroup of one kind ("all races"): get_series returns the rows for everyone.
    no_subgroup_words: dict[str, list[str]] = Field(default_factory=dict)
    cause_ranking_phrases: list[str] = Field(default_factory=list)
    cause_ranking_measure: str = ""
    # Words that ask about laboratory isolates or specimens, not people (suggest_datasets' roles, #904).
    not_people_words: list[str] = Field(default_factory=list)
    # Words that ask for a percent of tests positive, which counts without the number tested can't give.
    positivity_words: list[str] = Field(default_factory=list)
    # Words that ask for positivity only beside a percent word (measures.percent); alone they ask for a count.
    positive_words: list[str] = Field(default_factory=list)
    # Words for what no count answers (risk factors, a regimen): suggest_datasets adds a search for papers.
    paper_phrases: list[str] = Field(default_factory=list)
    count_phrases: list[str] = Field(default_factory=list)
    search_terms: list[str] = Field(default_factory=list)
    search_organisms: list[str] = Field(default_factory=list)
    # Phrasings that ask for a rate without the word "rate" ("per 100,000", "how common"): suggest_datasets names a
    # population as the denominator for them (#925). Their own key, so they never rank a source as measures.rate do.
    rate_phrases: list[str] = Field(default_factory=list)
    # Words for people as a rate's base ("per 100,000 people", "population"): a declared unit per anything else
    # ("per 100,000 live births") is a rate a Census population is never the denominator of (#1067).
    people_words: list[str] = Field(default_factory=list)
    # Age-group words a question uses ("childhood", "teens") mapped to the group names series declare in
    # covers_ages (#204). Never a condition's words: they say who the figure is of.
    age_groups: dict[str, list[str]] = Field(default_factory=dict)
    # Vaccine names no disease shares, and the words that ask for vaccination by themselves (the first is the one a
    # question naming such a vaccine beside an age group means).
    vaccine_names: list[str] = Field(default_factory=list)
    vaccination_words: list[str] = Field(default_factory=list)
    coverage_words: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _names_are_declared(self) -> QuestionWords:
        unknown = [m for m in self.measures if m not in SERIES_MEASURES]
        if unknown:
            raise ValueError(
                f"_question_words.yaml: {unknown[0]} is not a series measure the models can declare"
            )
        unknown = [m for m in self.gbd_measure_for_series_measure if m not in SERIES_MEASURES]
        if unknown:
            raise ValueError(
                f"_question_words.yaml: gbd_measure_for_series_measure names {unknown[0]}, not a series measure"
            )
        unknown = [m for m in self.no_gbd_measure_for_series_measure if m not in SERIES_MEASURES]
        if unknown:
            raise ValueError(
                f"_question_words.yaml: no_gbd_measure_for_series_measure names {unknown[0]}, not a series measure"
            )
        both = [m for m in self.no_gbd_measure_for_series_measure if m in self.gbd_measure_for_series_measure]
        if both:
            raise ValueError(
                f"_question_words.yaml: {both[0]} is both mapped to a GBD measure and declared to have none"
            )
        blank = [m for m, why in self.no_gbd_measure_for_series_measure.items() if not why.strip()]
        if blank:
            raise ValueError(
                f"_question_words.yaml: no_gbd_measure_for_series_measure must say why for {blank[0]}"
            )
        kinds = [
            k
            for k in [*self.subgroup_words, *self.subgroup_question_words, *self.no_subgroup_words]
            if k not in BREAKDOWN_KINDS
        ]
        if kinds:
            raise ValueError(
                f"_question_words.yaml: {kinds[0]} is not a breakdown kind the models can declare"
            )
        blank = [g for g, words in self.age_groups.items() if not g.strip() or not words]
        if blank:
            raise ValueError(
                f"_question_words.yaml: age_groups {blank[0]!r} needs a name and at least one word"
            )
        return self


QUESTION_WORDS = Path("semantic") / "_question_words.yaml"


@functools.cache
def _read_question_words(path: Path) -> QuestionWords:
    try:
        return QuestionWords.model_validate(load_yaml(path.read_text(encoding="utf-8")))
    except (OSError, yaml.YAMLError, ValidationError) as e:
        raise RegistryError(f"{path}: {e}") from e


def load_question_words(root: Path) -> QuestionWords:
    """The registry's question words; a registry without the file (a test's synthetic one) reads the installed
    registry's, so every registry routes questions the same way."""
    path = root / QUESTION_WORDS
    if not path.is_file():
        # default_root() is HDR_REGISTRY when a test points it at a synthetic registry, so the fallback is the
        # registry that ships with this code, not the active registry.
        path = code_root() / QUESTION_WORDS
    return _read_question_words(path.resolve())


def default_root() -> Path:
    """HDR_REGISTRY, else the repo checkout (when run from source), else the copy packed in the wheel."""
    env = os.environ.get("HDR_REGISTRY")
    if env:
        return Path(env)
    return code_root()


def code_root() -> Path:
    """The registry that ships with this code: the repo checkout (when run from source), else the copy packed in
    the wheel. Model contracts (dim_place, dim_condition) are read from here when a registry has none."""
    here = Path(__file__).resolve()
    repo = here.parents[2]
    if (repo / "catalog").is_dir() and (repo / "contracts").is_dir():
        return repo
    return here.parent / "_registry"


# Reading YAML: what yaml.safe_load returns, parsed by libyaml's C parser where PyYAML was built with it.
# SafeLoader and CSafeLoader share the same constructor (SafeConstructor) and resolver; only the parser differs, so
# they build the same Python objects from the same text and raise yaml.YAMLError on the same bad input (the wording
# of the message differs). The pure-Python parser was most of the time spent loading the registry and generating
# transform/, in the server and in the offline tests. PyYAML's wheels ship libyaml; a build without it falls back to
# the pure-Python parser. Every YAML read in the package goes through load_yaml, except the Trusted gate's
# (ratchet.py), which changes only in a pull request of its own. Private and Final: nothing may swap in another
# loader; load_yaml still checks it is one of the two safe ones before it parses.
_YAML_LOADER: Final[type[yaml.SafeLoader] | type[yaml.CSafeLoader]] = getattr(
    yaml, "CSafeLoader", yaml.SafeLoader
)
_SAFE_LOADERS: Final = (yaml.SafeLoader, getattr(yaml, "CSafeLoader", yaml.SafeLoader))


def load_yaml(stream: str | bytes | IO[str] | IO[bytes]) -> Any:
    """What yaml.safe_load(stream) returns: yaml.load's own body, with the safe loader fixed."""
    if _YAML_LOADER not in _SAFE_LOADERS:
        raise TypeError(f"YAML is read only with PyYAML's safe loaders, not {_YAML_LOADER!r}")
    loader = _YAML_LOADER(stream)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def _yaml(path: Path) -> Any:
    try:
        return load_yaml(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise RegistryError(f"{path}: not valid YAML: {e}") from e


def mart_contract_path(root: Path, dataset_id: str) -> Path | None:
    """The dataset's mart model contract (contracts/models/fct_<id>.odcs.yaml): the registry's own, else the one
    that ships with this code, as other model contracts are read; None when neither has one."""
    for base in (root, code_root()):
        path = base / "contracts" / "models" / f"fct_{dataset_id}.odcs.yaml"
        if path.is_file():
            return path
    return None


def _contract_name(dataset: str, label: str, item: Mapping[str, Any]) -> tuple[bool, dict[str, Any]]:
    """One ODCS synonym of a one-condition table: (is it the older alias form, its declaration)."""
    name, custom = str(item.get("synonym") or ""), _custom(item.get("customProperties"))
    if item.get("status") != "active" or not item.get("source"):
        raise RegistryError(
            f"{dataset}: synonym {name!r} needs a source and status: active (remove one no longer used)"
        )
    kind = str(custom.pop("kind", ""))
    alias = kind == CATALOG_ALIAS_KIND
    if unread := sorted(set(custom) - {"review" if alias else "quote"}):
        raise RegistryError(f"{dataset}: synonym {name!r}: nothing reads its {unread[0]!r}")
    if alias:
        said = {"label": label, "review": custom.get("review"), "source": item["source"]}
        return True, {"alias": name, **said}
    said = {"labels": [label], "kind": kind, "source": item["source"]}
    words = {"quote": str(custom.get("quote", "")), "note": str(item.get("description", ""))}
    return False, {"synonym": name, **said, **words}


def contract_names(
    entry: CatalogEntry, contract: Contract
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The other names a contract gives its table (ODCS `synonyms`), as the semantic model's condition_synonyms
    and the catalog's aliases are written. A table of one condition is named by its condition's names, so each
    names that one label."""
    declared = _facts((contract.raw.get("schema") or [{}])[0].get("synonyms") or [])
    if not declared:
        return [], []
    if entry.conditions.dimension is not None or len(entry.conditions.labels) != 1:
        raise RegistryError(
            f"{entry.id}: the contract's table has synonyms, which name a source's one condition, and this one has "
            "none or several; give the name to its label in the semantic model's condition_synonyms"
        )
    read = [_contract_name(entry.id, entry.conditions.labels[0], item) for item in declared]
    return [d for alias, d in read if not alias], [d for alias, d in read if alias]


def _semantic_model(
    entry: CatalogEntry, contract: Contract, contract_path: Path, semantic_path: Path
) -> tuple[CatalogEntry, SemanticModel]:
    """The semantic model and catalog entry, holding the other names the contract declares (contract_names).
    A one-condition source declares them there and nowhere else, so each name has one home."""
    synonyms, aliases = contract_names(entry, contract)
    model = _facts(_yaml(semantic_path))
    one_condition = entry.conditions.dimension is None and len(entry.conditions.labels) == 1
    if one_condition and (model.get("condition_synonyms") or entry.conditions.aliases):
        raise RegistryError(
            f"{entry.id}: this source has one condition, so its other names are its contract's table synonyms, "
            "not condition_synonyms or conditions.aliases"
        )
    try:
        if synonyms:
            model["condition_synonyms"] = synonyms
        if aliases:
            conditions = Conditions.model_validate({**entry.conditions.model_dump(), "aliases": aliases})
            entry = entry.model_copy(update={"conditions": conditions})
        return entry, SemanticModel.model_validate(model)
    except ValidationError as e:
        named = contract_path if synonyms or aliases else semantic_path
        raise RegistryError(f"{named.name}: {e}") from e


def load_dataset(root: Path, entry_path: Path) -> Dataset:
    raw = _facts(_yaml(entry_path))
    try:
        entry = CatalogEntry.model_validate(raw)
    except ValidationError as e:
        raise RegistryError(f"{entry_path.name}: {e}") from e
    if entry.id != entry_path.stem:
        raise RegistryError(f"{entry_path.name}: id {entry.id!r} must equal the file name")
    contract_path = root / entry.contract
    semantic_path = root / entry.semantic_model
    for p in (contract_path, semantic_path):
        if not p.is_file():
            raise RegistryError(f"{entry.id}: missing {p.relative_to(root)}")
    contract = parse_contract(_yaml(contract_path), expected_id=entry.id)
    if contract.checks and not entry.licence.redistribution:
        # dbt-expectations checks run only in the dbt build, which reads stored sources (transform_gen.stored):
        # on a live or restricted source such a check would be accepted and never run.
        raise RegistryError(
            f"{entry.id}: dbt-expectations checks run only in the dbt build, which reads stored sources, and "
            f"{entry.licence.id} keeps this source out of the lake; declare a library or sql quality rule, "
            "which runs on every live read"
        )
    entry, semantic = _semantic_model(entry, contract, contract_path, semantic_path)
    semantic = with_labelled_series(entry, semantic)
    _cross_check(entry, contract, semantic)
    _check_infection_tags(root, entry, contract)
    _check_covers_ages(entry.id, semantic, load_question_words(root))
    sha = hashlib.sha256(contract_path.read_bytes()).hexdigest()
    from health_data_registry.contract_history import readable_without_decision

    mart = mart_contract_path(root, entry.id)

    return Dataset(
        entry=entry,
        contract=contract,
        semantic=semantic,
        contract_sha256=sha,
        mart_contract_sha256=hashlib.sha256(mart.read_bytes()).hexdigest() if mart is not None else "",
        root=root,
        matching=load_matching(root),
        metadata_from=readable_without_decision(root, contract.id, contract.version, contract.raw),
    )


def _check_infection_tags(root: Path, entry: CatalogEntry, contract: Contract) -> None:
    """Each tag of infection_tags is a condition tag the word rules have, so a misspelled one can't silently drop
    abstracts, and the contract has the title the rules are read over. A rules file that can't be used doesn't stop
    the registry loading every other source: `validate` reports it, and reading this source refuses
    (private.served_rows)."""
    if entry.infection_tags is None:
        return
    from health_data_registry import research_tags  # reads its config through this module's load_yaml

    if "title" not in contract.column_names:
        raise RegistryError(
            f"{entry.id}: infection_tags reads each abstract's title, which the contract lacks"
        )
    try:
        known = research_tags.load(root)["condition_tags"]
    except research_tags.ResearchTagsError:
        return
    if unknown := sorted(set(entry.infection_tags) - set(known)):
        raise RegistryError(
            f"{entry.id}: infection_tags names {', '.join(map(repr, unknown))}, which is no condition tag in "
            f"{research_tags.CONFIG_PATH.as_posix()}"
        )


_PREDICATE_FUNCS = frozenset(
    {"lower", "upper", "trim", "coalesce", "starts_with", "ends_with", "contains", "length"}
)


def _check_additive_needs_totals_excluded(
    dataset_id: str, contract: Contract, semantic: SemanticModel
) -> None:
    """A place or group declared additive (non_additive: false) adds up only once the publisher's total rows are
    gone (NNDSS: the states add up to US RESIDENTS only without TOTAL, US RESIDENTS and the census divisions). So a
    summed metric that keeps the total rows must say which side of the split it reads: filter that dimension to
    one value, or a dimension the totalRows predicate tests (census: the state rows, sumlev = '040')."""
    if contract.total_rows is None:
        return
    import sqlglot
    from sqlglot import exp

    tree = sqlglot.parse_one(contract.total_rows, dialect="duckdb", into=exp.Condition)
    tested = {c.name.casefold() for c in tree.find_all(exp.Column)}
    for metric in semantic.metrics:
        if metric.aggregation != "sum" or metric.exclude_total_rows:
            continue
        pins = filter_pins(metric.filters, semantic.dimensions)
        if any(semantic.dimension(d).column.casefold() in tested for d in pins):
            continue
        loose = [
            d.name
            for d in semantic.dimensions
            if d.type == "categorical" and d.non_additive is False and d.name not in pins
        ]
        if loose:
            raise RegistryError(
                f"{dataset_id}: metric {metric.name} keeps the publisher's total rows (exclude_total_rows: false) "
                f"but adds up {', '.join(loose)}, declared additive only once total rows are excluded; set "
                "exclude_total_rows: true, or filter it to one value"
            )


def check_predicate(sql: str, columns: frozenset[str], *, where: str) -> None:
    """A reviewed predicate (totalRows, metric filters) may only compare contract columns with literals.

    These strings are spliced into SQL, so they get the same suspicion as user SQL: one boolean expression,
    no subqueries, no table references, only contract columns and a few string functions.
    """
    import sqlglot
    from sqlglot import exp

    try:
        tree = sqlglot.parse_one(sql, dialect="duckdb", into=exp.Condition)
    except Exception as e:  # sqlglot raises several error types
        raise RegistryError(f"{where}: not a valid predicate: {sql!r} ({e})") from e
    for node in tree.walk():
        if isinstance(node, exp.Subquery | exp.Select | exp.Table | exp.Placeholder | exp.Parameter):
            raise RegistryError(f"{where}: predicate may not contain {type(node).__name__}: {sql!r}")
        if isinstance(node, exp.Column):
            if node.table or node.name not in columns:
                raise RegistryError(f"{where}: predicate names unknown column {node.sql()!r}")
        elif isinstance(node, exp.Anonymous):
            raise RegistryError(f"{where}: predicate calls unknown function {node.name!r}")
        elif isinstance(node, exp.Func) and not isinstance(
            node, exp.Cast | exp.TryCast | exp.Connector | exp.Predicate | exp.Binary | exp.Unary | exp.Paren
        ):
            name = (node.sql_name() or "").lower()
            if name not in _PREDICATE_FUNCS:
                raise RegistryError(f"{where}: predicate function {name!r} is not allowed")


def _check_row_flag(dataset: str, contract: Contract, m: Measure) -> None:
    """A measure's row_flag is a contract column with declared codes, and the measure has no flag of its own."""
    if m.row_flag is None:
        return
    flag = next((c for c in contract.columns if c.name == m.row_flag), None)
    if flag is None or not flag.flag_codes:
        raise RegistryError(
            f"{dataset}: measure {m.name} names row_flag {m.row_flag!r}, which is not a contract column with flagCodes"
        )
    if (own := contract.flag_column(m.column)) is not None:
        raise RegistryError(
            f"{dataset}: measure {m.name} names row_flag {m.row_flag!r}, but the contract gives its column the flag "
            f"{own.name!r}"
        )


def _check_suppressed(dataset: str, contract: Contract, m: Measure) -> None:
    """A measure's suppressed range is the contract's own rule, so the two can't drift: the contract declares
    unreliableRule publisher_suppressed, the range ends just below its threshold, and the flag is a contract
    column."""
    sup = m.suppressed
    if sup is None:
        return
    rule = contract.unreliable
    if rule.kind != "publisher_suppressed" or rule.threshold is None or sup.high != rule.threshold - 1:
        raise RegistryError(
            f"{dataset}: measure {m.name} declares suppressed {sup.low} to {sup.high}, but the contract's "
            f"unreliableRule is {rule.kind}"
            + (f" with threshold {rule.threshold:g}" if rule.threshold is not None else "")
            + "; the range must end just below a publisher_suppressed threshold"
        )
    if sup.flag not in contract.column_names:
        raise RegistryError(
            f"{dataset}: measure {m.name} names suppressed flag {sup.flag}, not a contract column"
        )


# The column types a newest_release dimension may have: ones max() orders by time.
RELEASE_TYPES = frozenset({"DATE", "TIMESTAMP", "TIMESTAMPTZ", "INTEGER", "BIGINT"})


def _check_label_scopes(dataset_id: str, labels: Sequence[str], semantic: SemanticModel) -> None:
    if unknown := sorted(set(semantic.label_scopes) - set(labels)):
        raise RegistryError(f"{dataset_id}: label_scopes names labels the catalog doesn't list: {unknown}")


def with_labelled_series(entry: CatalogEntry, semantic: SemanticModel) -> SemanticModel:
    """The semantic model with a named series for each series_labels entry: every generic template bound to the
    label, named as the entry says. Year templates come first, then weekly ones, each over the labels in order.

    Refused: a label the catalog doesn't list, labels with no generic templates or no condition dimension to pin
    them on, and a label that also has a hand-written named series (two definitions of one series)."""
    # A label's ages or births go on the hand-written count series of that condition as on the bound ones.
    written = [
        scope.apply(s) if (scope := semantic.label_scopes.get(s.condition)) else s for s in semantic.series
    ]
    if not semantic.series_labels:
        return semantic.model_copy(update={"series": written})
    dim = entry.conditions.dimension
    if not semantic.generic_series or dim is None:
        raise RegistryError(
            f"{entry.id}: series_labels names labels to bind to the generic templates, so the model needs "
            "generic_series and the catalog needs conditions.dimension"
        )
    declared = {label for g in semantic.generic_series for label in g.no_gbd_measure_labels}
    if unknown := sorted(declared - set(entry.conditions.labels)):
        raise RegistryError(
            f"{entry.id}: no_gbd_measure_labels names {unknown[0]!r}, which the catalog's conditions don't list"
        )
    named = {s.condition for s in semantic.series}
    for label in semantic.series_labels:
        if label not in entry.conditions.labels:
            raise RegistryError(
                f"{entry.id}: series_labels names {label!r}, which the catalog's conditions don't list"
            )
        if label in named:
            raise RegistryError(
                f"{entry.id}: {label!r} has both a series_labels entry and a named series; keep the series_labels "
                "entry, so the series is defined once, by its template"
            )
    blocks = (
        [g for g in semantic.generic_series if g.week_dimension is None],
        [g for g in semantic.generic_series if g.week_dimension is not None],
    )
    bound = [
        scope.apply(x) if (scope := semantic.label_scopes.get(label)) else x
        for block in blocks
        for label, shown in semantic.series_labels.items()
        for g in block
        if g.serves(label)
        for x in [g.bind(label, dim, shown)]
    ]
    return semantic.model_copy(update={"series": [*written, *bound]})


def _check_place_is(entry: CatalogEntry, contract: Contract, semantic: SemanticModel) -> None:
    """Which place a figure is for is the contract's fact (conformedDimensions.place); a series only names it."""
    from health_data_registry import geo  # geo loads the registry's places

    # A matchOnly declaration ("X" on national rows is the United States) claims no coverage, but it does say which
    # place those rows are, so a series' place_is may rest on it.
    known = {p.key for p in (contract.conformed.places if contract.conformed else ())}
    if odd := sorted(
        {s.place_is for s in semantic.series if s.place_is and geo.key_for(s.place_is) not in known}
    ):
        raise RegistryError(
            f"{entry.id}: place_is {odd} is no place the contract's conformedDimensions declares; declare it there"
        )


def _check_bucket(entry: CatalogEntry, contract: Contract, d: Dimension) -> None:
    if d.bucket is not None and contract.column(d.column).physical_type != "DATE":
        raise RegistryError(f"{entry.id}: dimension {d.name} buckets days, so its column is a DATE")


def _check_history_key(entry: CatalogEntry, contract: Contract) -> None:
    """Each field of history.key is a publisher field the source reads, once: a misspelt one would leave every
    stored read out, and each run would store another copy."""
    if entry.history is None:
        return
    from health_data_registry.staging import raw_fields  # staging imports this module

    # The stored reads are keyed as the publisher sent them, so a field a staging step reads counts too.
    fields = raw_fields(entry, sorted({c.source_field for c in contract.columns}))
    read = {f for f in fields if not f.startswith("hdr_")}
    if unknown := [k for k in entry.history.key if k not in read]:
        raise RegistryError(f"{entry.id}: history.key names {unknown[0]!r}, which no contract column reads")
    if unknown := [f for f in entry.history.retired_fields if f not in read]:
        raise RegistryError(
            f"{entry.id}: history.retired_fields names {unknown[0]!r}, which the source doesn't read"
        )
    if unknown := [f for f in entry.history.added_fields if f not in read]:
        raise RegistryError(
            f"{entry.id}: history.added_fields names {unknown[0]!r}, which the source doesn't read"
        )
    if unknown := sorted(set(entry.history.earlier_values) - set(entry.history.added_fields)):
        raise RegistryError(
            f"{entry.id}: history.earlier_values names {unknown[0]!r}, which is not in history.added_fields"
        )
    for name in ("replaced_whole_by",):
        if unknown := [f for f in getattr(entry.history, name) if f not in entry.history.key]:
            raise RegistryError(
                f"{entry.id}: history.{name} names {unknown[0]!r}, which is not in history.key"
            )
    if entry.history.replaced_whole_by and entry.history.keep != "latest_of_each":
        raise RegistryError(f"{entry.id}: history.replaced_whole_by only applies to keep: latest_of_each")
    if len(set(entry.history.key)) != len(entry.history.key):
        raise RegistryError(f"{entry.id}: history.key names a field twice")


def _check_template_labels(
    dataset_id: str, labels: Sequence[str], templates: Sequence[GenericSeries], named: Sequence[Series]
) -> None:
    """A template's labels and except_labels name catalogued labels, and every catalogued label has a template or a
    series of its own."""
    for g in templates:
        if unknown := sorted((set(g.labels) | set(g.except_labels)) - set(labels)):
            raise RegistryError(
                f"{dataset_id}: generic series {g.metric} names {', '.join(map(repr, unknown))}, which "
                "conditions.labels doesn't list; a template's labels and except_labels name catalogued labels"
            )
    own = {n.condition for n in named}
    if templates and (
        unserved := [x for x in labels if x not in own and not any(g.serves(x) for g in templates)]
    ):
        raise RegistryError(
            f"{dataset_id}: no generic series serves {', '.join(map(repr, unserved))}, and no series of its own "
            "is named for it; every catalogued label needs one or the other"
        )


def _check_left_out_labels(dataset_id: str, semantic: SemanticModel) -> None:
    """A template leaves a label out only where its metric's own filters name that label, so none is dropped by
    mistake (tests compare the two lists in full)."""
    for g in semantic.generic_series:
        filters = " ".join(semantic.metric(g.metric).filters)
        for label in g.except_labels:
            if "'" + label.replace("'", "''") + "'" not in filters:
                raise RegistryError(
                    f"{dataset_id}: generic series {g.metric} leaves out {label!r}, which its metric's filters don't "
                    "name; a label its metric reads is served"
                )


def _text_is_readable_in_the_store(entry: CatalogEntry) -> None:
    """A source whose text a staging step makes on each read says which stored columns the text is in
    (research_columns.text_stored), every one of them, or the release leak check would miss some."""
    from health_data_registry.adapters.extensions import EXTENSIONS
    from health_data_registry.staging import made_fields, raw_fields

    cols = entry.research_columns
    if cols is None or cols.text not in made_fields(entry):
        return
    if not cols.text_stored and cols.text in raw_fields(entry, [cols.text]):
        return
    needed = {
        f for choice in entry.source.extensions for f in EXTENSIONS[choice.name].made_from.get(cols.text, ())
    }
    if not cols.text_stored or needed - set(cols.text_stored):
        named = f" ({', '.join(sorted(needed))})" if needed else ""
        raise RegistryError(
            f"{entry.id}: {cols.text} is made on each read, so research_columns.text_stored names every stored "
            f"column it is made from{named}"
        )


def _group_one(pattern: str) -> str:
    """The source of a pattern's one capturing group."""
    depth, start, inside = 0, None, 0
    for token in re.finditer(r"\\.|\[(?:\\.|[^\]])*\]|\(\?P<\w+>|\(\?|\(|\)", pattern):
        if token[0] == ")":
            if start is not None and depth == inside:
                return pattern[start : token.start()]
            depth -= 1
        elif token[0].startswith("("):
            depth += 1
            if start is None and (token[0] == "(" or token[0].startswith("(?P<")):
                start, inside = token.end(), depth
    return pattern


def _sheet_is_read(entry: CatalogEntry, a: AreaFigure, file_field: str) -> bool:
    """Whether a column rule of the entry reads the declared column: that file, worksheet and header."""
    wanted = {"sheet_name": a.table, "column_header": a.field, file_field: a.file}
    rules = [
        rule.get("when") or {}
        for use in entry.source.extensions
        for column in (use.args.get("columns") or {}).values()
        for rule in column
    ]
    return any(
        {"sheet_name", "column_header"} <= set(when)
        and all(re.fullmatch(when[k], v) for k, v in wanted.items() if k in when)
        for when in rules
    )


def _check_sheet_figure(entry: CatalogEntry, linked: LinkedFiles | None, a: AreaFigure) -> None:
    if linked is None or re.fullmatch(_group_one(linked.link_text_pattern), a.file) is None:
        raise RegistryError(
            f"{entry.id}: publishedAreaFigures names the file {a.file!r}, which is not a linked spreadsheet this "
            "source reads cell by cell"
        )
    if not _sheet_is_read(entry, a, linked.field):
        raise RegistryError(
            f"{entry.id}: publishedAreaFigures names the column {a.field!r} of worksheet {a.table!r}, which no "
            "column rule of this source reads"
        )


def _check_area_figures(entry: CatalogEntry, contract: Contract) -> None:
    """Each declared area figure names a table this source's dashboard reads, or a file this source's spreadsheet
    links, read cell by cell, with a worksheet and column one of its column rules reads: a declaration that names
    anything else is refused when the catalog loads, so it can never widen what another source is read with."""
    if not contract.area_figures:
        return
    spec = entry.source.tableau
    tables = {f"{v.view}/{w}" for v in spec.views for w in v.worksheets} if spec else set()
    sheets = entry.source.https_file
    linked = sheets.linked if sheets is not None and sheets.cells else None
    areas: dict[tuple[str, str], tuple[str, frozenset[str]]] = {}
    for a in contract.area_figures:
        if not a.file and a.table not in tables:
            raise RegistryError(
                f"{entry.id}: publishedAreaFigures names the table {a.table!r}, which is not a view/worksheet this "
                "source reads"
            )
        if a.file:
            _check_sheet_figure(entry, linked, a)
        if areas.setdefault((a.file, a.table), (a.area, a.areas)) != (a.area, a.areas):
            raise RegistryError(f"{entry.id}: publishedAreaFigures describes one worksheet's areas two ways")


def _cross_check(entry: CatalogEntry, contract: Contract, semantic: SemanticModel) -> None:
    if semantic.dataset != entry.id:
        raise RegistryError(f"{entry.id}: semantic model names dataset {semantic.dataset!r}")
    _check_place_is(entry, contract, semantic)
    _check_history_key(entry, contract)
    _check_area_figures(entry, contract)
    # The contract's gbdScope is about the catalog's own crosswalk: each declaration names a condition the catalog
    # maps, to the same GBD cause and pathogen, so the two can never disagree (#913).
    crosswalk = {g.condition: (g.cause, g.pathogen) for g in entry.gbd.causes}
    for item in _custom(contract.raw.get("customProperties")).get("gbdScope") or []:
        scoped = str(item["condition"])
        about = (str(item["gbdCause"]), None if item.get("gbdPathogen") is None else str(item["gbdPathogen"]))
        if crosswalk.get(scoped) != about:
            raise RegistryError(
                f"{entry.id}: the contract's gbdScope declares {scoped!r} against GBD {about[0]!r}"
                + (f" ({about[1]})" if about[1] else "")
                + ", but the catalog's gbd.causes "
                + (f"maps it to {crosswalk[scoped]!r}" if scoped in crosswalk else "has no such condition")
                + "; keep the two the same"
            )
    # A condition caveat is looked up by the condition an answer's series carries (tools._dataset_notes), so its key
    # must be one: else it would pass here and never reach an answer.
    answered = {s.condition for s in semantic.series} | (
        set(entry.conditions.labels) if semantic.generic_series else set()
    )
    if unknown := sorted(set(entry.condition_caveats) - answered):
        raise RegistryError(
            f"{entry.id}: condition_caveats names {', '.join(map(repr, unknown))}, which no series answers; key each "
            "condition's caveats by a series' condition in the semantic model (or, with generic series, a label in "
            "conditions.labels)"
        )
    _check_open_question_conditions(entry.id, contract, answered)
    # A case status is looked up by the label a row's series carries (tools.row_case_status), so each must be one.
    labels = {s.condition for s in semantic.series} | set(entry.conditions.labels)
    if stray := sorted({s.condition for s in contract.case_status_spans} - labels):
        raise RegistryError(
            f"{entry.id}: caseStatusByCondition names {', '.join(map(repr, stray))}, which is no condition label "
            "of the catalog or the semantic model"
        )
    if entry.research_columns is not None and (
        stray := sorted(set(entry.research_columns.named()) - contract.column_names)
    ):
        raise RegistryError(
            f"{entry.id}: research_columns names {', '.join(map(repr, stray))}, which the contract doesn't declare"
        )
    _text_is_readable_in_the_store(entry)
    top = _custom(contract.raw.get("customProperties"))
    if "redistribution" in top and bool(top["redistribution"]) != entry.licence.redistribution:
        raise RegistryError(f"{entry.id}: the contract and the catalog disagree on redistribution")
    if "tier" in top and top["tier"] != entry.tier:
        raise RegistryError(
            f"{entry.id}: the contract says tier {top['tier']!r} but the catalog says {entry.tier!r}"
        )
    if entry.tier == "private" and top.get("tier") != "private":
        raise RegistryError(f"{entry.id}: a private-store source's contract must say tier: private too")
    listed = set(entry.conditions.labels)
    own = {spelling_key(x) for x in listed}
    for syn in semantic.condition_synonyms:
        unknown = [x for x in syn.labels if x not in listed]
        if unknown:
            raise RegistryError(
                f"{entry.id}: condition synonym {syn.synonym!r} names {unknown[0]!r}, which is not in the catalog's "
                "conditions.labels"
            )
        if spelling_key(syn.synonym) in own:
            raise RegistryError(
                f"{entry.id}: condition synonym {syn.synonym!r} is already one of the publisher's own labels"
            )
    cols = contract.column_names
    if contract.total_rows:
        check_predicate(contract.total_rows, cols, where=f"{entry.id}: totalRows")
    for metric in semantic.metrics:
        for f in metric.filters:
            check_predicate(f, cols, where=f"{entry.id}: metric {metric.name} filter")
    for d in semantic.dimensions:
        if d.column not in cols:
            raise RegistryError(f"{entry.id}: dimension {d.name} uses unknown column {d.column}")
        _check_bucket(entry, contract, d)
        if d.separator is not None and contract.column(d.column).physical_type.upper() != "VARCHAR":
            raise RegistryError(
                f"{entry.id}: dimension {d.name} holds several values a row (separator), so its column "
                f"{d.column} is text (VARCHAR)"
            )
    keys = _primary_key(contract)
    for ent in semantic.entities:
        if unknown := [c for c in ent.columns if c not in cols]:
            raise RegistryError(f"{entry.id}: entity {ent.name} uses unknown column {unknown[0]}")
        if ent.type == "primary" and sorted(ent.columns) != sorted(keys):
            raise RegistryError(
                f"{entry.id}: primary entity {ent.name} is {', '.join(ent.columns)}, but the contract's primary key "
                f"is {', '.join(keys) or 'not declared'}"
            )
    for metric in semantic.metrics:
        if metric.newest_release is None:
            continue
        rel = contract.column(semantic.dimension(metric.newest_release).column)
        # max() must order releases by time (text would put '9/1/2025' after '10/1/2025'), and a row with no
        # release would never equal the newest, so it would be dropped without a word.
        if rel.physical_type.upper() not in RELEASE_TYPES or not rel.required:
            raise RegistryError(
                f"{entry.id}: metric {metric.name}'s newest_release column {rel.name} must be required and one of "
                f"{', '.join(sorted(RELEASE_TYPES))}, so the newest release is found by time and no row is lost"
            )
    for m in semantic.measures:
        if m.column not in cols:
            raise RegistryError(f"{entry.id}: measure {m.name} uses unknown column {m.column}")
        if m.kind == "record_count":
            # A record count counts distinct keys: the contract's one-column primary key, or, keyed by several
            # columns, the model's primary entity (whose columns validate holds to the primary key, above).
            if m.entity is None and keys != [m.column]:
                raise RegistryError(
                    f"{entry.id}: record_count measure {m.name} must count the contract's one-column primary key, "
                    f"not {m.column}, or name the model's primary entity (entity) when the key has several columns"
                )
        elif contract.column(m.column).role != "measure":
            raise RegistryError(
                f"{entry.id}: measure {m.name} column {m.column} is not a measure in the contract"
            )
        _check_suppressed(entry.id, contract, m)
        _check_row_flag(entry.id, contract, m)
    years = {d.column for d in semantic.dimensions if d.type == "time" and d.grain == "year"}
    for c in contract.columns:
        if c.period_through is not None and c.name not in years:
            raise RegistryError(
                f"{entry.id}: {c.name} declares periodThrough, which only a yearly time dimension of the semantic "
                "model reads, and no such dimension uses it"
            )
    loc = entry.gbd.location_column
    if loc is not None and loc not in cols:
        raise RegistryError(f"{entry.id}: gbd.location_column {loc} is not a contract column")
    cond = entry.conditions
    dims = {d.name: d for d in semantic.dimensions}
    if cond.dimension is not None and (
        cond.dimension not in dims or dims[cond.dimension].type != "categorical"
    ):
        raise RegistryError(
            f"{entry.id}: conditions.dimension {cond.dimension!r} is not a categorical dimension of the semantic model"
        )
    if semantic.generic_series and cond.dimension is None:
        raise RegistryError(
            f"{entry.id}: generic_series needs conditions.dimension, the dimension each label is pinned on"
        )
    for g in semantic.generic_series:
        if cond.dimension in g.filters:
            raise RegistryError(
                f"{entry.id}: a generic series may not fix {cond.dimension}; the label asked for pins it"
            )
    _check_template_labels(entry.id, cond.labels, semantic.generic_series, semantic.series)
    _check_label_scopes(entry.id, cond.labels, semantic)
    _check_left_out_labels(entry.id, semantic)
    # Every series of a summed metric pins or groups each non-additive dimension, so no question routed through
    # it can add overlapping labels; the compiler refuses the same at run time for any other caller.
    templates = [g.bind("(any catalogued condition)", cond.dimension) for g in semantic.generic_series]
    for ser in [*semantic.series, *templates]:
        loose = unpinned_non_additive(semantic, semantic.metric(ser.metric), ser.held_dimensions())
        if loose:
            raise RegistryError(
                f"{entry.id}: series {ser.label} adds up {ser.metric} across {', '.join(loose)}, whose values "
                "overlap or count different things; filter each to one value"
            )
    _check_additive_needs_totals_excluded(entry.id, contract, semantic)
    _check_period_status_readable(entry.id, contract, semantic)
    _check_publisher_advice(entry.id, entry, semantic)
    _check_constraint_notes(entry.id, entry, contract, semantic)
    _check_data_findings(entry.id, entry, contract, semantic)
    _check_vaccination_coverage(entry.id, semantic)
    _check_load_metadata(entry, contract)
    _check_coverage_years(entry, contract)
    _check_covariate(entry, semantic)
    _check_reference(entry, semantic)
    _check_display_columns(entry.id, contract)
    for c in contract.columns:
        if c.flag_for is not None and c.flag_for not in cols:
            raise RegistryError(f"{entry.id}: {c.name} flags unknown column {c.flag_for}")
        if c.flag_codes and c.flag_for is None:
            raise RegistryError(f"{entry.id}: {c.name} lists flagCodes but flags no column (flagFor)")
        if c.code_list:
            raise RegistryError(
                f"{entry.id}: {c.name} declares codeList, which is for the project's own records (control-plane "
                "exports); a publisher's codes come from its codebook, as enum or flagCodes"
            )
        if c.label_links:
            label_col = dims[cond.dimension].column if cond.dimension in dims else None
            if c.name != label_col:
                raise RegistryError(
                    f"{entry.id}: {c.name} declares labelCrosswalk, which belongs on the condition column "
                    f"({label_col or 'none: the catalog names no conditions.dimension'})"
                )
            named = [x for link in c.label_links for x in (link.earlier, *link.later)]
            unknown = [x for x in named if x not in cond.labels]
            if unknown:
                raise RegistryError(
                    f"{entry.id}: labelCrosswalk names {unknown[0]!r}, which is not in the catalog's conditions.labels"
                )
        _check_label_properties(entry.id, c, cond, dims)

    # After every column's own checks, so a misplaced notIncidence is named first.
    for c in contract.columns:
        _check_label_property_pairs(entry.id, c)
        undeclared = [label for label, _ in c.not_incidence_label if label not in dict(c.not_incidence)]
        if undeclared:
            raise RegistryError(
                f"{entry.id}: notIncidenceLabel names {undeclared[0]!r}, which notIncidence on the same column "
                "doesn't declare"
            )
        if c.incidence_counterpart:
            declared = dict(c.not_incidence)
            for label, other in c.incidence_counterpart:
                if label not in declared:
                    raise RegistryError(
                        f"{entry.id}: incidenceCounterpart names {label!r}, which notIncidence on the same column "
                        "doesn't declare"
                    )
                if other not in cond.labels or other in declared:
                    raise RegistryError(
                        f"{entry.id}: incidenceCounterpart gives {other!r} for {label!r}; it must be a catalogued "
                        "condition label that is not itself declared notIncidence"
                    )
                # Each of the label's series needs one of the counterpart's, read the same way (same metric), or
                # the figure promised beside it would silently be missing.
                generic = {g.metric for g in semantic.generic_series}
                for ser in semantic.series:
                    if ser.condition != label:
                        continue
                    if ser.metric not in generic and not any(
                        o.condition == other and o.metric == ser.metric for o in semantic.series
                    ):
                        raise RegistryError(
                            f"{entry.id}: incidenceCounterpart gives {other!r} for {label!r}, but the semantic "
                            f"model has no {other!r} series on {ser.metric} to put beside {ser.label!r}"
                        )


def _check_label_properties(dataset: str, c: Column, cond: Conditions, dims: Mapping[str, Dimension]) -> None:
    label_col = dims[cond.dimension].column if cond.dimension is not None and cond.dimension in dims else None
    for prop, by_label in (("notIncidence", c.not_incidence), ("countsDeaths", c.counts_deaths)):
        if not by_label:
            continue
        if c.name != label_col:
            raise RegistryError(
                f"{dataset}: {c.name} declares {prop}, which belongs on the condition column "
                f"({label_col or 'none: the catalog names no conditions.dimension'})"
            )
        unknown = [label for label, _ in by_label if label not in cond.labels]
        if unknown:
            raise RegistryError(
                f"{dataset}: {prop} names {unknown[0]!r}, which is not in the catalog's conditions.labels"
            )


def _check_label_property_pairs(dataset: str, c: Column) -> None:
    aged = [label for label, _ in c.counts_deaths_ages if label not in dict(c.counts_deaths)]
    if aged:
        raise RegistryError(
            f"{dataset}: countsDeathsAges names {aged[0]!r}, which countsDeaths on the same column doesn't declare"
        )


def _check_coverage_years(entry: CatalogEntry, contract: Contract) -> None:
    """A declared interval lies inside the catalog's years: coverage never claims a year the source doesn't have."""
    for p in contract.coverage.places if contract.coverage else ():
        first, last = entry.years.start, entry.years.end
        if p.valid_from < first or (last is not None and (p.valid_to is None or p.valid_to > last)):
            raise RegistryError(
                f"{entry.id}: coverage of {p.place_key} from {p.valid_from} to {p.valid_to or 'now'} lies outside "
                f"the catalog's years ({first} to {last or 'now'})"
            )


def series_covers_ages(semantic: SemanticModel, s: Series) -> CoversAges | None:
    """The ages this series covers: its own declaration, else the model's, else None (every age)."""
    return s.covers_ages or semantic.covers_ages


def _check_covers_ages(dataset: str, semantic: SemanticModel, words: QuestionWords) -> None:
    """covers_ages.groups names only groups _question_words.yaml declares."""
    declared = [
        semantic.covers_ages,
        *(s.covers_ages for s in semantic.series),
        *(g.covers_ages for g in semantic.generic_series),
    ]
    unknown = sorted({g for c in declared if c is not None for g in c.groups if g not in words.age_groups})
    if unknown:
        raise RegistryError(
            f"{dataset}: covers_ages names {unknown[0]!r}, which _question_words.yaml age_groups doesn't declare"
        )


def _check_vaccination_coverage(dataset: str, semantic: SemanticModel) -> None:
    """vaccination_coverage names only metrics of the model."""
    if unknown := set(semantic.vaccination_coverage) - {m.name for m in semantic.metrics}:
        raise RegistryError(
            f"{dataset}: vaccination_coverage names {min(unknown)!r}, not a metric of this source"
        )


def _check_publisher_advice(dataset: str, entry: CatalogEntry, semantic: SemanticModel) -> None:
    """Every series, condition and year publisher_advice names exists, so no advice is declared and never said."""
    labels = {s.label for s in semantic.series}
    conditions = {s.condition for s in semantic.series} | set(entry.conditions.labels)
    for a in semantic.publisher_advice:
        unknown = [x for x in a.series if x not in labels] + [x for x in a.conditions if x not in conditions]
        if a.beside is not None and (a.beside not in labels or a.beside in a.series or not a.series):
            unknown.append(a.beside)
        if unknown:
            raise RegistryError(
                f"{dataset}: publisher_advice names {unknown[0]!r}, which is not a series or condition of this "
                "source (beside names a series the advice doesn't cover)"
            )
        early = [y for y in a.years if y < entry.years.start]
        if early:
            raise RegistryError(
                f"{dataset}: publisher_advice names {early[0]}, before this source's first year"
            )


def _check_data_findings(
    dataset: str, entry: CatalogEntry, contract: Contract, semantic: SemanticModel
) -> None:
    """Every rule, metric and condition data_findings names exists, and no rule is declared twice."""
    from health_data_registry.quality import rules_for

    rules = {r.id for r in rules_for(contract)}
    metrics = {s.metric for s in semantic.series}
    conditions = {s.condition for s in semantic.series} | set(entry.conditions.labels)
    seen: set[str] = set()
    for f in semantic.data_findings:
        unknown = [f.rule] if f.rule not in rules or f.rule in seen else []
        unknown += [x for x in f.metrics if x not in metrics] + [
            x for x in f.conditions if x not in conditions
        ]
        if unknown:
            raise RegistryError(
                f"{dataset}: data_findings names {unknown[0]!r}, which is not a rule, series metric or "
                "condition of this source, or is declared twice"
            )
        seen.add(f.rule)


def _check_constraint_notes(
    dataset: str, entry: CatalogEntry, contract: Contract, semantic: SemanticModel
) -> None:
    """Every constraint, series, condition and synonym constraint_notes names exists. beside_source is checked once every
    source is loaded (_check_beside_sources)."""
    ids = {c.id for c in contract.context.constraints if c.id} if contract.context else set()
    labels = {s.label for s in semantic.series}
    conditions = {s.condition for s in semantic.series} | set(entry.conditions.labels)
    synonyms = {spelling_key(x.synonym) for x in semantic.condition_synonyms}
    for n in semantic.constraint_notes:
        if n.constraint not in ids:
            raise RegistryError(
                f"{dataset}: constraint_notes names {n.constraint!r}, which is not a constraint id in the "
                "contract's context"
            )
        unknown = [x for x in n.series if x not in labels] + [x for x in n.conditions if x not in conditions]
        if unknown:
            raise RegistryError(
                f"{dataset}: constraint_notes names {unknown[0]!r}, which is not a series or condition of this "
                "source"
            )
        if undeclared := [x for x in n.said_with_synonyms if spelling_key(x) not in synonyms]:
            raise RegistryError(
                f"{dataset}: constraint_notes names {undeclared[0]!r}, which is not one of this source's "
                "condition_synonyms"
            )


def _check_beside_sources(datasets: Mapping[str, Dataset]) -> None:
    """Each constraint_notes beside_source is another catalogued source, so no note waits for one that can't come."""
    for ds in datasets.values():
        for n in ds.semantic.constraint_notes:
            if n.beside_source is not None and (n.beside_source == ds.id or n.beside_source not in datasets):
                raise RegistryError(
                    f"{ds.id}: constraint_notes beside_source {n.beside_source!r} is not another catalogued source"
                )


def _check_period_status_readable(dataset: str, contract: Contract, semantic: SemanticModel) -> None:
    """A running total says how final it is from the week it is read at (query._compile_cumulative), which adds a
    dataset-wide status but reads neither a per-row provisional column nor the notes' period statuses: refuse those
    pairs rather than let a declared mark go unread."""
    if not (contract.provisional_column or contract.dataset_status or contract.period_statuses):
        return
    running = [m.name for m in semantic.metrics if m.aggregation == "cumulative_latest"]
    if running and (contract.provisional_column or contract.period_statuses):
        raise RegistryError(
            f"{dataset}: idDimensions declares a provisional status, but metric {running[0]} is a running total "
            "(cumulative_latest), whose answers don't read that declaration yet; drop one of them"
        )
    newest = [m.name for m in semantic.metrics if m.newest_release is not None]
    if newest:
        # A newest-release read fills a period a release leaves out with an empty row, which would carry no status.
        raise RegistryError(
            f"{dataset}: idDimensions declares a provisional status, but metric {newest[0]} reads the newest "
            "release (newest_release), whose filled-in rows carry no status yet; drop one of them"
        )


# Every geography level a catalog entry's `geography` names, each in plain words, in the order a tool lists them
# (list_sources' geography_level; tests/test_geography_levels.py fails when a level the catalog uses is missing).
GEOGRAPHY_LEVELS: Mapping[str, str] = {
    "nation": "the United States as a whole",
    "region": "a group of states, such as an HHS or Census region",
    "state": "a US state or territory",
    "county": "a US county",
    "city": "a city or other local area",
    "country": "a country or area, as WHO or a reporting-area table lists it",
    "who_region": "a WHO region",
    "world": "no one place: conference abstracts and published case reports",
    "surveillance_sites": "pooled sites such as CDC's Emerging Infections Program, not a whole place",
    "sewershed": "a wastewater sampling site: the area draining to one sewage plant, not a whole place",
    "legislative_district": "a state legislative district, named by its chamber and number; not a county or city",
    "hospital": "one hospital building, not the place its patients live in",
}


def geography_levels_said() -> str:
    """The levels as a tool's description lists them: each value the filter takes, with its plain words."""
    return "; ".join(f"{level} ({said})" for level, said in GEOGRAPHY_LEVELS.items())


# The research area of a covariate that explains infectious-disease rates (hard rule 11, ADR 0019).
COVARIATE = "covariate"
# The research area of a place-code reference list that keys places (hard rule 11, ADR 0030).
REFERENCE = "reference"


def _check_note_unless(where: str, c: Column, columns: frozenset[str]) -> None:
    if c.note_unless is not None and (c.note_for is None or c.note_unless not in columns):
        raise RegistryError(
            f"{where}: {c.name}: noteUnless goes beside noteFor and names another column of the contract"
        )


def _check_display_columns(where: str, contract: Contract) -> None:
    for c in contract.columns:
        if c.printed_beside is not None and c.printed_beside not in contract.column_names:
            raise RegistryError(f"{where}: {c.name} is printed beside unknown column {c.printed_beside}")
        if c.note_for is not None and (
            c.physical_type != "VARCHAR" or c.note_for not in contract.column_names
        ):
            raise RegistryError(
                f"{where}: {c.name} is a note for {c.note_for!r}; noteFor goes on a text (VARCHAR) column and names "
                "another column of the contract"
            )
        _check_note_unless(where, c, contract.column_names)
        if c.display_for is None:
            continue
        if c.physical_type != "VARCHAR" or c.display_for not in contract.column_names:
            raise RegistryError(
                f"{where}: {c.name} must be a text column that displays a declared one, not {c.display_for}"
            )


def _check_covariate(entry: CatalogEntry, semantic: SemanticModel) -> None:
    """A covariate (ADR 0019) is set beside an infectious-disease answer, never answers on its own: no research
    area but covariate, no conditions, no GBD cause and no series, so get_series, get_rate and the other analysis
    tools never read it, and its population column is never a denominator."""
    if COVARIATE not in entry.research_areas:
        return
    why = (
        "a covariate is read beside an infectious-disease answer, never as a topic of its own (hard rule 11, "
        "ADR 0019)"
    )
    if entry.research_areas != [COVARIATE] or entry.id_areas:
        raise RegistryError(
            f"{entry.id}: a covariate's only research area is covariate, with no id_areas: {why}"
        )
    if entry.conditions.labels or entry.gbd.causes:
        raise RegistryError(f"{entry.id}: a covariate lists no conditions and no GBD causes: {why}")
    if semantic.series or semantic.generic_series:
        raise RegistryError(f"{entry.id}: a covariate's semantic model has no series: {why}")


def _check_reference(entry: CatalogEntry, semantic: SemanticModel) -> None:
    """A place-code reference list (ADR 0030) keys places, never answers on its own: research areas exactly
    [reference], no id_areas, no conditions, no GBD cause and no series."""
    if REFERENCE not in entry.research_areas:
        return
    why = (
        "a place-code reference list is used only to key places, never as a topic of its own (hard rule 11, "
        "ADR 0030)"
    )
    if entry.research_areas != [REFERENCE] or entry.id_areas:
        raise RegistryError(
            f"{entry.id}: a reference source's only research area is reference, with no id_areas: {why}"
        )
    if entry.conditions.labels or entry.gbd.causes:
        raise RegistryError(f"{entry.id}: a reference source lists no conditions and no GBD causes: {why}")
    if semantic.series or semantic.generic_series:
        raise RegistryError(f"{entry.id}: a reference source's semantic model has no series: {why}")


def _check_inline_codes(contract_id: str, cols: list[Column]) -> None:
    """A flag reading its number's own publisher field declares inlineCodes, and only such a flag does."""
    by_name = {c.name: c for c in cols}
    for c in cols:
        number = by_name.get(c.flag_for) if c.flag_for is not None else None
        shares = number is not None and number.source_field == c.source_field
        numeric = number is not None and number.physical_type in ("BIGINT", "INTEGER", "DOUBLE")
        if c.inline_codes and not (shares and numeric):
            raise RegistryError(
                f"{contract_id}.{c.name}: inlineCodes needs flagFor to name a numeric column that reads the same "
                "sourceField"
            )
        if shares and numeric and not c.inline_codes:
            raise RegistryError(
                f"{contract_id}.{c.name}: it reads the same sourceField as {c.flag_for}, so the publisher writes "
                "codes in place of the number; declare inlineCodes: true to keep them, or read another field"
            )


def _catalog_added_fields(cfg: Strict) -> list[str]:
    """Fields the catalog names on each row: https_file's ``added_fields``, else ``row_field`` and each
    ``printed_fields`` entry."""
    named = getattr(cfg, "added_fields", None)
    if callable(named):  # https_file: row_field, member_field, printed_fields and section_rows
        return [str(f) for f in named()]
    row_field = getattr(cfg, "row_field", None)
    catalog_added = [str(row_field)] if row_field is not None else []
    catalog_added.extend(str(p.field) for p in getattr(cfg, "printed_fields", None) or [])
    return catalog_added


def _adapter_added_fields(entry: CatalogEntry) -> list[str]:
    """Fields the adapter type adds to every row, plus ``failed_checks`` when the source reconciles."""
    from health_data_registry.adapters import TYPES

    t = TYPES.get(entry.source.kind)
    added = list(t.adds_fields) if t is not None else []
    if getattr(entry.source.config(), "reconcile", None) is not None:
        added.append("failed_checks")
    return added


def _check_added_fields_declared(
    entry: CatalogEntry, added: list[str], by_field: dict[str, list[Column]]
) -> None:
    """Each added field is a contract column; ``document_retrieved_at`` is TIMESTAMP."""
    missing = [f for f in added if f not in by_field]
    if missing:
        raise RegistryError(
            f"{entry.id}: a {entry.source.kind} source adds {', '.join(missing)} to every row; its contract declares "
            "a column reading each (sourceField), with its type, so the metadata is kept and typed in staging"
        )
    for c in by_field.get("document_retrieved_at", []) if "document_retrieved_at" in added else []:
        if c.physical_type.upper() != "TIMESTAMP":
            raise RegistryError(
                f"{entry.id}: {c.name} reads document_retrieved_at, a time (UTC), so its physicalType is TIMESTAMP"
            )


def _check_staging_step(
    entry: CatalogEntry,
    i: int,
    ext: Any,
    args: Any,
    by_field: dict[str, list[Column]],
    keyed: set[str],
    catalog_added: list[str],
) -> None:
    """One staging step: a row-picking step is first, it does not reuse a catalog-added name, and a key field it
    makes is in the contract's primary key."""
    reads = list(ext.input_fields(args)) if ext.input_fields is not None else []
    step = ext.run(args, "raw", reads)
    if step.raw_rows_where and i:
        raise RegistryError(
            f"{entry.id}: staging extension {ext.name} picks which raw records are staged, so it is the first "
            "staging step (only the first reads the raw records), and the only one that picks them"
        )
    made = {f.casefold() for f in (*step.key_fields, *(f for f in step.fields if f not in reads))}
    clash = [f for f in catalog_added if f.casefold() in made]
    if clash:
        raise RegistryError(
            f"{entry.id}: {clash[0]}, a field the catalog adds to every row, is also a field staging extension "
            f"{ext.name} makes; give it another name"
        )
    for f in step.key_fields:
        if not any(c.name in keyed for c in by_field.get(f, [])):
            raise RegistryError(
                f"{entry.id}: staging extension {ext.name} makes one row per {f}, so the contract's primary key "
                f"includes the column reading {f}"
            )


def _check_staging_steps(
    entry: CatalogEntry,
    by_field: dict[str, list[Column]],
    keyed: set[str],
    catalog_added: list[str],
) -> None:
    """Each staging step's grain and names, as ``_check_load_metadata`` requires."""
    from health_data_registry.adapters.extensions import resolved

    for i, (ext, args) in enumerate(resolved(entry.source.extensions, "staging")):
        _check_staging_step(entry, i, ext, args, by_field, keyed, catalog_added)


def _check_load_metadata(entry: CatalogEntry, contract: Contract) -> None:
    """What the adapter adds to each row, and the grain a staging step makes, are declared in the contract up front
    (hard rule 15, ADR 0016): a type that adds per-row metadata (a document's provenance; ``failed_checks`` when
    the source reconciles; a ``row_field``, an https file's ``member_field``, each of its ``printed_fields`` and
    each level of its ``section_rows`` when the catalog names them) needs a contract column reading each, typed; a
    column a staging step makes never takes one of those names; and a staging step that adds to the grain
    (wide_to_long's ``key_field``) needs the contract's primary key to include it, so the staged model's
    one-row-per-key test checks the grain the step makes instead of failing on good data."""
    by_field: dict[str, list[Column]] = {}
    for c in contract.columns:
        by_field.setdefault(c.source_field, []).append(c)
    catalog_added = _catalog_added_fields(entry.source.config())
    added = [*_adapter_added_fields(entry), *catalog_added]
    _check_added_fields_declared(entry, added, by_field)
    schema = (contract.raw.get("schema") or [{}])[0]
    keyed = {str(p.get("name")) for p in schema.get("properties") or [] if p.get("primaryKey") is True}
    _check_staging_steps(entry, by_field, keyed, catalog_added)


def load_registry(root: Path | None = None) -> Registry:
    root = (root or default_root()).resolve()
    catalog_dir = root / "catalog"
    if not catalog_dir.is_dir():
        raise RegistryError(f"no catalog/ directory under {root}")
    datasets: dict[str, Dataset] = {}
    for path in sorted(catalog_dir.glob("*.yaml")):
        ds = load_dataset(root, path)
        datasets[ds.id] = ds
    _check_hosts_agree(datasets.values())
    _check_entities(datasets.values())
    _check_finalizes(datasets)
    _check_same_figures(datasets)
    _check_beside_sources(datasets)
    _check_label_groups(root, datasets.values())
    log, problems = _owner_decisions(root)
    state = golive.load_state(root)
    ready = {k: golive.assess(ds, state) for k, ds in datasets.items()}
    decided = {
        k: _decided(ds, log, damaged=bool(problems), passed=_eval_reviewed(ready[k]))
        for k, ds in datasets.items()
    }
    problems += [why for _, why in decided.values() if why]
    for why in problems:
        logger.warning("owner decisions: %s", why)
    for why in state.problems:
        logger.warning("go-live checks: %s", why)
    return Registry(
        root=root,
        datasets={k: _passed(ds, ready[k]) for k, (ds, _) in decided.items()},
        decisions=log,
        decision_problems=tuple(problems),
        golive_problems=state.problems,
    )


def _primary_key(contract: Contract) -> list[str]:
    """The contract's primary key columns, in the order its properties list them."""
    return [str(p.get("name")) for o in contract.raw.get("schema") or [] for p in o.get("properties") or []
            if p.get("primaryKey") is True]  # fmt: skip


def entity_owner(datasets: Iterable[Dataset], name: str) -> Dataset | None:
    """The dataset whose semantic model declares ``name`` as its primary entity, or None."""
    return next((ds for ds in datasets if (e := ds.semantic.primary_entity()) and e.name == name), None)


def _check_entities(datasets: Iterable[Dataset]) -> None:
    """Each primary entity is declared by one model only, and every foreign entity names another model's primary
    entity, on columns of the same types in the same order, so a join on it compares like with like."""
    every = list(datasets)
    owners: dict[str, str] = {}
    for ds in every:
        if (own := ds.semantic.primary_entity()) is not None:
            if own.name in owners:
                raise RegistryError(
                    f"{ds.id}: primary entity {own.name} is already {owners[own.name]}'s; each key has one owner"
                )
            owners[own.name] = ds.id
    for ds in every:
        for ent in ds.semantic.entities:
            if ent.type != "foreign":
                continue
            owner = entity_owner(every, ent.name)
            if owner is None or owner.id == ds.id:
                raise RegistryError(
                    f"{ds.id}: foreign entity {ent.name} names no other model's primary entity"
                )
            theirs = owner.semantic.primary_entity()
            keyed = theirs.columns if theirs is not None else []
            mine = [ds.contract.column(c).physical_type.upper() for c in ent.columns]
            other = [owner.contract.column(c).physical_type.upper() for c in keyed]
            if mine != other:
                raise RegistryError(
                    f"{ds.id}: foreign entity {ent.name} is {', '.join(ent.columns)} ({', '.join(mine)}), but "
                    f"{owner.id}'s is {', '.join(keyed)} ({', '.join(other)}); the same columns, of the same "
                    "types, in the same order"
                )


def _check_same_figures(datasets: Mapping[str, Dataset]) -> None:
    """A series' same_figure_as names another catalogued source's series by its label, never one of its own source."""
    labels = {ds.id: {s.label for s in ds.semantic.series} for ds in datasets.values()}
    for ds in datasets.values():
        for s in ds.semantic.series:
            for same in s.same_figure_as:
                if same.dataset == ds.id or same.series not in labels.get(same.dataset, set()):
                    raise RegistryError(
                        f"{ds.id}: series {s.label!r} says it prints the same figure as {same.dataset}'s "
                        f"{same.series!r}, which is not another catalogued source's series"
                    )


def _check_finalizes(datasets: Mapping[str, Dataset]) -> None:
    """A finalized metric names a provisional source that is catalogued, and labels each source really has, so a
    comparison never looks for a label nobody publishes."""
    for ds in datasets.values():
        for m in ds.semantic.metrics:
            if m.finalizes is None:
                continue
            other = datasets.get(m.finalizes.dataset)
            dims = {d.name: d for d in ds.semantic.dimensions}
            cond = dims.get(m.finalizes.condition_dimension)
            if cond is None or cond.type != "categorical":
                raise RegistryError(
                    f"{ds.id}: metric {m.name} reads its labels from {m.finalizes.condition_dimension!r}, which is not "
                    "a categorical dimension of its semantic model"
                )
            if not any(g.metric == m.name and g.location_dimension for g in ds.semantic.generic_series):
                raise RegistryError(
                    f"{ds.id}: metric {m.name} finalizes figures by area but has no series by area"
                )
            if other is None:
                raise RegistryError(
                    f"{ds.id}: metric {m.name} finalizes {m.finalizes.dataset!r}, which is not catalogued"
                )
            for link in m.finalizes.labels:
                if link.finalized not in ds.entry.conditions.labels:
                    raise RegistryError(
                        f"{ds.id}: metric {m.name} names {link.finalized!r}, not one of its condition labels"
                    )
                theirs = set(other.entry.conditions.labels) | {s.condition for s in other.semantic.series}
                if link.provisional not in theirs:
                    raise RegistryError(
                        f"{ds.id}: metric {m.name} names {link.provisional!r}, not a condition label of {other.id}"
                    )


def _check_label_groups(root: Path, datasets: Iterable[Dataset]) -> None:
    """Every label a breakdown declares a group for names a group _question_words.yaml declares for its kind, so a
    label is never matched by words nobody declared."""
    words: QuestionWords | None = None
    for ds in datasets:
        for b in ds.semantic.breakdowns:
            if not b.label_groups:
                continue
            unworded = sorted(set(b.label_groups) - set(b.value_labels)) if b.value_labels else []
            if unworded:
                # A breakdown that words its labels words every label it groups: a grouped label left unworded is
                # most often a typo or a renamed label in one of the two lists.
                raise RegistryError(
                    f"{ds.id}: breakdown by {b.by} declares a label group for {unworded[0]!r}, which its "
                    "value_labels do not word"
                )
            words = words or load_question_words(root)
            known = words.subgroup_words.get(b.by, {})
            unknown = sorted(g for g in b.label_groups.values() if g not in known)
            if unknown:
                raise RegistryError(
                    f"{ds.id}: breakdown by {b.by} declares label group {unknown[0]!r}, which "
                    f"{QUESTION_WORDS} does not declare under subgroup_words.{b.by}"
                )


logger = logging.getLogger(__name__)


def _owner_decisions(root: Path) -> tuple[DecisionLog, list[str]]:
    """The owner decisions in force, from the control-plane export (decisions.py). A damaged or rule-breaking export
    gives no decisions at all (fail closed: no compatibility, every contract a draft) and the reason, so the server
    still starts; `validate` and the CI check fail on the reason. A compatibility decision must name a change class
    contracts/_change_classes.yaml declares compatible, so that file is read whenever there is one."""
    from health_data_registry.contract_changes import ChangeConfigError, load_config

    try:
        log = load_export(root)
        if log.in_force("contract_compatibility"):
            config = load_config(root)
            if bad := log.check({c.name: c.compatible for c in config.classes}):
                raise DecisionError("; ".join(bad))
    except (DecisionError, ChangeConfigError) as e:
        return DecisionLog(), [str(e)]
    return log, []


def _eval_reviewed(ready: GoLive) -> bool:
    """The contract's exact text passed the go-live runs, which are its review (hard rule 3 as of 2 Dec 2026)."""
    return ready.ready and bool(ready.passing_sets)


def _decided(
    ds: Dataset, log: DecisionLog, *, damaged: bool, passed: bool = False
) -> tuple[Dataset, str | None]:
    """The dataset with what the maintainer decided: its review state for this exact contract text (hard rule 3)
    and the earlier texts its readers may read; and, when the catalog claims a review no decision records, why.
    That dataset is then held as a draft, never refused, so one entry can't stop the server; no answer says so
    (the reason is for `validate`)."""
    state = (
        "reviewed" if passed else log.review_state(ds.contract.id, ds.contract.version, ds.contract_sha256)
    )
    problem = None
    if not damaged and ds.entry.status == "reviewed" and state != "reviewed":
        problem = (
            f"{ds.id}: the catalog says reviewed, but no maintainer's decision records a review of contract version "
            f"{ds.contract.version} (sha256 {ds.contract_sha256[:12]}...), so it is shown as a draft. The "
            f"maintainer records one with: health-data-registry decide review {ds.id} --version "
            f'{ds.contract.version} --state reviewed --by "YOUR NAME" --reason "WHY"; until then write '
            "status: draft"
        )
    return (
        replace(
            ds,
            entry=ds.entry.model_copy(update={"status": state}),
            compatible_from=log.compatible_from(ds.contract.id, ds.contract.version, ds.contract_sha256),
        ),
        problem,
    )


def _passed(ds: Dataset, ready: GoLive) -> Dataset:
    """The dataset with its go-live readiness (its review state was already set by _decided: a contract whose exact
    text passed the go-live runs is reviewed; otherwise a maintainer's recorded review, if any; else a draft)."""
    return replace(ds, golive=ready)


def _check_hosts_agree(datasets: Iterable[Dataset]) -> None:
    """The access policy is per host (robots.txt, the pace, a block), so every entry on one host must state it alike.

    crawl.py decides browser and portal per dataset (by its URLs), but whether robots.txt binds is a property of
    the host: two entries on one host that disagree on `government_host` would leave it to file order.
    """
    seen: dict[str, tuple[str, bool]] = {}
    for ds in datasets:
        s = ds.entry.source
        first = seen.setdefault(s.host, (ds.id, s.government_host))
        if first[1] != s.government_host:
            raise RegistryError(
                f"{ds.id} and {first[0]} are both on {s.host} but disagree on government_host; the access policy "
                "is per host, so they must agree"
            )
