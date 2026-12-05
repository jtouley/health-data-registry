"""printed_line (hook parse): facts a document prints once on a line of its own, such as its title's year.

Each field names a pattern with exactly one group, matched whole (RE2, linear time) against each printed line of
the document's text. The field's value is the group as printed. A field no line matches, or one whose lines give
two different values (a title repeated on every page must say the same thing), is refused rather than guessed.
No value is changed; what the fact means is staging's and the contract's business.
"""

from __future__ import annotations

from pydantic import Field, field_validator

from health_data_registry.adapters.extensions import Extension, ExtensionLayoutRefused, register
from health_data_registry.source_config import Strict, match_whole, safe_pattern

# A field name as an extension's own name is written: it becomes a column beside the publisher's labels.
_NAME = r"[a-z][a-z0-9_]{2,40}"


class Args(Strict):
    fields: dict[str, str] = Field(min_length=1, max_length=10)  # field name -> pattern with one group

    @field_validator("fields")
    @classmethod
    def _patterns(cls, v: dict[str, str]) -> dict[str, str]:
        for name, pattern in v.items():
            if match_whole(_NAME, name) is None:
                raise ValueError(
                    f"a printed fact's field name is lower-case letters, digits and underscores, not {name!r}"
                )
            safe_pattern(pattern, groups=1)
        return v


def parse(args: Args, content: bytes, url: str) -> list[dict[str, str]]:
    text = content.decode("utf-8")
    found: dict[str, str] = {}
    for name, pattern in args.fields.items():
        values = {
            m.group(1) for line in text.splitlines() if (m := match_whole(pattern, line.strip())) is not None
        }
        if not values:
            raise ExtensionLayoutRefused(
                f"no line of {url or 'the document'} prints {name} as the catalog describes"
            )
        if len(values) > 1:
            raise ExtensionLayoutRefused(
                f"{url or 'the document'} prints {name} as {', '.join(sorted(repr(v) for v in values))}, not one value"
            )
        found[name] = values.pop()
    return [found]


EXTENSION = register(
    Extension(
        name="printed_line",
        hook="parse",
        args_model=Args,
        run=parse,
        summary="Facts the document prints once on a line of its own (its title's year), each read by a pattern.",
    )
)
