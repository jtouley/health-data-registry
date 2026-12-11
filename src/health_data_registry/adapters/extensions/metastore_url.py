"""metastore_url (hook resolve): the one download link a publisher's dataset metadata names for a dataset.

For a publisher that serves a dataset by a stable id while the file's own link changes with each release (a
DCAT-US metastore record: ``identifier`` and a ``distribution`` list of ``mediaType`` and ``downloadURL``). The
catalog's ``api_url`` is the metadata record; this reads the bytes the core fetched from it and returns the link
of the one distribution of the declared media type whose file name is the declared one.

Every argument is matched exactly, never as a pattern. Refused rather than guessed: metadata larger than
``max_bytes`` (a limit on what is parsed, checked once the core has read it; the download is under the fetcher's
own cap), text that isn't JSON, a record for another dataset, no distribution or more than one of the media
type, and a link that isn't a plain https link to the declared file name (a query, fragment, backslash, space or
control character in it). The link returned is not yet trusted: the core holds it, and every redirect from it, to
the entry's own hosts and ``scope_paths`` before each request (ADR 0016, section 4); nothing here fetches anything.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import Field

from health_data_registry.adapters.extensions import Extension, ExtensionLayoutRefused, register
from health_data_registry.source_config import Strict

MAX_LINK = 2048


class Args(Strict):
    dataset_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
    media_type: str = Field(pattern=r"^[a-z]+/[a-z0-9.+-]{1,60}$")
    file_name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")
    max_bytes: int = Field(default=100_000, ge=1_000, le=2_000_000)


def _record(args: Args, content: bytes) -> dict[str, Any]:
    if len(content) > args.max_bytes:
        raise ExtensionLayoutRefused(
            f"the dataset metadata is {len(content):,} bytes, past the {args.max_bytes:,}-byte limit"
        )
    try:
        doc = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as e:
        raise ExtensionLayoutRefused("the dataset metadata is not JSON") from e
    if not isinstance(doc, dict):
        raise ExtensionLayoutRefused("the dataset metadata is not one record")
    if doc.get("identifier") != args.dataset_id:
        raise ExtensionLayoutRefused(
            f"the dataset metadata is not for dataset {args.dataset_id} (it names {str(doc.get('identifier'))[:80]!r})"
        )
    return doc


def _plain_https(link: str) -> bool:
    if len(link) > MAX_LINK or not link.startswith("https://"):
        return False
    return not any(c in link for c in "?#\\") and all(0x20 < ord(c) < 0x7F for c in link)


def resolve(args: Args, content: bytes, url: str) -> str:
    """The download link the metadata at ``url`` names for the declared file."""
    doc = _record(args, content)
    dists = doc.get("distribution")
    if not isinstance(dists, list):
        raise ExtensionLayoutRefused("the dataset metadata lists no files (no distribution list)")
    of_type = [d for d in dists if isinstance(d, dict) and d.get("mediaType") == args.media_type]
    if len(of_type) != 1:
        raise ExtensionLayoutRefused(
            f"the dataset metadata lists {len(of_type)} {args.media_type} files, not one, so which to read "
            "can't be told"
        )
    link = of_type[0].get("downloadURL")
    if not isinstance(link, str) or not _plain_https(link):
        raise ExtensionLayoutRefused("the dataset metadata's download link is not a plain https link")
    if link.rsplit("/", 1)[-1] != args.file_name:
        raise ExtensionLayoutRefused(
            f"the dataset metadata links a file named {link.rsplit('/', 1)[-1][:200]!r}, not {args.file_name!r}"
        )
    return link


EXTENSION = register(
    Extension(
        name="metastore_url",
        hook="resolve",
        args_model=Args,
        run=resolve,
        summary=(
            "The file to read is the one download link the publisher's dataset metadata names for the declared "
            "dataset, media type and file name; the core checks it against the entry's own hosts and paths."
        ),
    )
)
