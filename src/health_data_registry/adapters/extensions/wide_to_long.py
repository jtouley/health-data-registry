"""wide_to_long (hook staging): columns named <stub><key> become one row per key, in the shared projection.

A wide file (POPESTIMATE2020 ... POPESTIMATE2025) is kept in the raw layer as the publisher wrote it; staging
unpivots it into one row per original row and key, with ``key_field`` holding the key text and each stub's column
holding that key's value exactly as published. It compiles to standard ``UNPIVOT INCLUDE NULLS`` (DuckDB), so the lake,
the live read and the generated dbt staging model run the same SQL. No value is computed, changed or dropped.

Refused: a stub missing a key, or a column that looks like ``<stub><key>`` for a key ``expected_keys`` doesn't list
(a renamed, missing or extra year). Declared cardinality: one input row makes ``len(expected_keys)`` rows.

Four optional, structural settings, all off by default so a source that doesn't set them stages exactly as before:

- ``key_first`` reads columns named ``<key><stub>`` instead: a header printed over two rows puts the year above
  each pair of columns (``2021 | No.``, ``2021 | Rate``), so the key comes first and each stub is the text after it.

- ``key_part`` adds a column beside the key holding one part of it, the one group of a catalogued pattern matched
  whole against each expected key (the year ``2020`` of the printed key ``2020 (COVID-19 pandemic)a``), worked out
  once from ``expected_keys`` when the catalog loads, so the key itself stays exactly as printed. A key the pattern
  doesn't match is refused then.
- ``value_names`` names the column each stub's values land in (default: the stub itself). A table whose year columns
  are the bare year (``2001`` ... ``2024``) has the empty stub ``""``, which needs a name here.
- ``split`` cuts one stub's text at a declared separator into two columns, both text exactly as published: what is
  before it, and what is after it (NULL when the value has no separator). A rate printed with its margin
  (``618.2±10.7``) becomes ``618.2`` and ``10.7``. A value with the separator more than once stops the load rather
  than guess which part is which, and a separator that can overlap itself (``--``, where ``---`` could be cut two
  ways) is refused at load. Nothing is trimmed, rounded or computed.
"""

from __future__ import annotations

from collections.abc import Iterable

from pydantic import Field, field_validator, model_validator

from health_data_registry.adapters.extensions import Extension, ExtensionLayoutRefused, StagingStep, register
from health_data_registry.source_config import Strict, match_whole, safe_pattern


class Split(Strict):
    """One stub's text cut at a declared separator: the stub's value name it applies to, and the two columns made."""

    value: str = Field(min_length=1)
    separator: str = Field(min_length=1, max_length=8)
    into: list[str] = Field(min_length=2, max_length=2)

    @model_validator(mode="after")
    def _names(self) -> Split:
        if len(set(self.into)) != 2 or any(not n for n in self.into):
            raise ValueError("split makes two columns with their own non-empty names")
        sep = self.separator
        if any(sep[:i] == sep[-i:] for i in range(1, len(sep))):
            # '---' holds '--' once or twice depending on where the count starts, so the separator-twice stop
            # could not hold.
            raise ValueError(
                f"split's separator {sep!r} can overlap itself (it begins the way it ends), so a value could be "
                "cut in more than one way; choose a separator that can't"
            )
        return self


class KeyPart(Strict):
    """One part of each key, in a column of its own: the one group of ``pattern`` matched whole against the key."""

    field: str = Field(min_length=1)
    pattern: str

    @field_validator("pattern")
    @classmethod
    def _pattern(cls, v: str) -> str:
        return safe_pattern(v, groups=1)


class Args(Strict):
    keep: list[str] = Field(min_length=1)
    stubs: list[str] = Field(min_length=1)
    key_field: str
    key_pattern: str = r"\d{4}"
    expected_keys: list[str] = Field(min_length=1, max_length=200)  # from the codebook's file layout
    value_names: list[str] | None = (
        None  # the column each stub's values land in, in stub order; default the stub
    )
    split: Split | None = None
    key_first: bool = False  # columns named <key><stub> (the year, then ' | No.'), not <stub><key>
    key_part: KeyPart | None = None

    def key_parts(self) -> dict[str, str]:
        """Each expected key's part (``key_part``), worked out from the keys themselves; empty without one."""
        if self.key_part is None:
            return {}
        out = {}
        for k in self.expected_keys:
            m = match_whole(self.key_part.pattern, k)
            part = m.group(1) if m is not None else None
            if not part:
                raise ValueError(
                    f"key_part's pattern doesn't read a part from the key {k!r}; every expected key needs one"
                )
            out[k] = part
        return out

    def column(self, stub: str, key: str) -> str:
        """The input column holding ``stub``'s value for ``key``."""
        return f"{key}{stub}" if self.key_first else f"{stub}{key}"

    def key_of(self, stub: str, field: str) -> str | None:
        """The key part of ``field`` read as one of ``stub``'s columns, or None when it isn't shaped like one."""
        if self.key_first:
            return field[: len(field) - len(stub)] if field.endswith(stub) else None
        return field[len(stub) :] if field.startswith(stub) else None

    def part_fields(self) -> list[str]:
        """The column ``key_part`` adds, if any: last, after the value columns."""
        return [self.key_part.field] if self.key_part is not None else []

    def names(self) -> list[str]:
        """The column each stub's values land in."""
        return list(self.value_names) if self.value_names is not None else list(self.stubs)

    def out_values(self) -> list[str]:
        """The value columns the step hands on, after any split."""
        if self.split is None:
            return self.names()
        out: list[str] = []
        for n in self.names():
            out += self.split.into if n == self.split.value else [n]
        return out

    @field_validator("key_pattern")
    @classmethod
    def _pattern(cls, v: str) -> str:
        return safe_pattern(v)

    @model_validator(mode="after")
    def _keys(self) -> Args:
        if any(not match_whole(self.key_pattern, k) for k in self.expected_keys):
            raise ValueError("every expected key must match key_pattern")
        if len(set(self.expected_keys)) != len(self.expected_keys):
            raise ValueError("expected_keys lists each key once")
        if self.key_field in self.keep or self.key_field in self.stubs:
            raise ValueError(f"key_field {self.key_field!r} would overwrite a kept column or a stub")
        if len(set(self.stubs)) != len(self.stubs):
            raise ValueError("stubs lists each stub once")
        if self.value_names is not None:
            if len(self.value_names) != len(self.stubs) or len(set(self.value_names)) != len(
                self.value_names
            ):
                raise ValueError("value_names gives one distinct name per stub, in stub order")
            if any(not n for n in self.value_names):
                raise ValueError("value_names are non-empty")
        if "" in self.names():
            raise ValueError("the empty stub needs a column name: set value_names")
        if self.key_first and "" in self.stubs:
            raise ValueError(
                "key_first reads <key><stub>, so each stub is the text after the key: none is empty"
            )
        for a in self.stubs:
            for b in self.stubs:
                if a != b and (b.endswith(a) if self.key_first else b.startswith(a)):
                    end = "ends" if self.key_first else "begins"
                    raise ValueError(
                        f"the stub {b!r} {end} with the stub {a!r}, so one column could be read under either"
                    )
        cols = [self.column(s, k) for k in self.expected_keys for s in self.stubs]
        if len(set(cols)) != len(cols):
            raise ValueError(
                "two stub and key pairs name the same column, so its value could land under either"
            )
        if self.split is not None and self.split.value not in self.names():
            raise ValueError(
                f"split names {self.split.value!r}, which is not a value column ({self.names()})"
            )
        self.key_parts()  # every key has its part
        out = [*self.keep, self.key_field, *self.out_values(), *self.part_fields()]
        if len(set(out)) != len(out):
            raise ValueError("the kept columns, key_field and the value columns each need their own name")
        return self


def _q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def _lit(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def input_fields(args: Args) -> list[str]:
    return [*args.keep, *(args.column(stub, k) for k in args.expected_keys for stub in args.stubs)]


def explain_input(args: Args, field: str) -> tuple[str, str] | None:
    """For ``<stub><key>`` (``<key><stub>`` with key_first): the stub's column it lands in, and which key's value
    it holds."""
    for stub, name in zip(args.stubs, args.names(), strict=True):
        key = args.key_of(stub, field)
        if key is not None and key in args.expected_keys:
            return (
                name,
                f"the value of {stub} for {args.key_field} = {key}, unpivoted in staging to one row per {args.key_field}",
            )
    return None


def check_fields(args: Args, present: Iterable[str]) -> None:
    """Refuse a layout this pivot would read wrongly: a missing input column, or a <stub><key> column for a key
    the codebook doesn't list."""
    have = set(present)
    missing = [f for f in input_fields(args) if f not in have]
    if missing:
        raise ExtensionLayoutRefused(f"the file no longer has the columns {', '.join(missing)}")
    extra = sorted(
        f
        for f in have
        for stub in args.stubs
        if (key := args.key_of(stub, f)) is not None
        and match_whole(args.key_pattern, key)
        and key not in args.expected_keys
    )
    if extra:
        raise ExtensionLayoutRefused(
            f"the file has {', '.join(extra)}, for keys its layout doesn't list ({', '.join(args.expected_keys)}); "
            "a renamed or extra column is not pivoted"
        )


def staging(args: Args, relation: str, fields: Iterable[str]) -> StagingStep:
    fields = list(fields)
    check_fields(args, fields)
    on = ", ".join(
        "(" + ", ".join(_q(args.column(s, k)) for s in args.stubs) + f") AS {_lit(k)}"
        for k in args.expected_keys
    )
    values = ", ".join(_q(n) for n in args.names())
    sql = (
        f"(SELECT * FROM (SELECT * FROM {relation}) UNPIVOT INCLUDE NULLS "  # noqa: S608 - quoted identifiers
        f"(({values}) FOR {_q(args.key_field)} IN ({on})))"
    )
    if args.split is not None:
        sql = _split_sql(args.split, sql)
    wide = {args.column(s, k) for k in args.expected_keys for s in args.stubs}
    kept = [f for f in fields if f not in wide]
    taken = {f.casefold() for f in kept}
    if args.key_field.casefold() in taken:
        raise ExtensionLayoutRefused(
            f"the file already has a column {args.key_field!r}, the name key_field gives each key; name it something else"
        )
    if args.key_part is not None:
        name = args.key_part.field
        if name.casefold() in taken:
            # DuckDB would rename the added column (year_1) and the publisher's own column would be read in its place.
            raise ExtensionLayoutRefused(
                f"the file already has a column {name!r}, the name key_part gives the part of each key; name it "
                "something else"
            )
        cases = " ".join(f"WHEN {_lit(k)} THEN {_lit(v)}" for k, v in args.key_parts().items())
        unknown = _lit(f"a {args.key_field} has no key_part (it is not one of expected_keys)")
        sql = f"(FROM {sql} SELECT *, CASE {_q(args.key_field)} {cases} ELSE error({unknown}) END AS {_q(name)})"
    return StagingStep(
        sql=sql,
        fields=(
            *kept,
            args.key_field,
            *args.out_values(),
            *args.part_fields(),
        ),
        rows_per_row=len(args.expected_keys),
        key_fields=(args.key_field,),
    )


def _split_sql(split: Split, relation: str) -> str:
    """``relation`` with the split value replaced by its two parts, each text exactly as published; a value with
    the separator more than once stops the load."""
    v, sep = _q(split.value), _lit(split.separator)
    before, after = (_q(n) for n in split.into)
    many = _lit(
        f"a value in {split.value} has {split.separator!r} more than once, so it can't be split in two"
    )
    count = f"(length({v}) - length(replace({v}, {sep}, ''))) // length({sep})"
    # DuckDB's FROM-first form: the relation, then the columns it keeps and the two it makes.
    first = f"CASE WHEN {count} > 1 THEN error({many}) ELSE split_part({v}, {sep}, 1) END AS {before}"
    second = f"CASE WHEN strpos({v}, {sep}) > 0 THEN split_part({v}, {sep}, 2) END AS {after}"
    return f"(FROM {relation} SELECT * EXCLUDE ({v}), {first}, {second})"


EXTENSION = register(
    Extension(
        name="wide_to_long",
        hook="staging",
        args_model=Args,
        run=staging,
        summary="Columns named <stub><key> become one row per key; every value is copied as published.",
        input_fields=input_fields,
        explain_input=explain_input,
    )
)
