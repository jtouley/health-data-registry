"""Give the hosted server's Space a signing key when it has none (.github/workflows/deploy-space.yml).

The server signs page pins with HDR_SIGNING_KEY (paging.server_key); without it each process makes its own, so a long
answer's later pages stop working after a restart. The deploy makes the key once and leaves it: an existing secret
is never read, overwritten or rotated, because pins signed with it would stop working.

The value is made in this process and handed straight to Hugging Face: never printed, and never put in a shell
variable, an argument, a file or the environment. A failed request is told by its type and HTTP status only, since
its own text may repeat what was sent. Nothing here fails the deploy: the server works without the secret.
"""

from __future__ import annotations

import argparse
import os
import secrets
from collections.abc import Sequence
from typing import Any

NAME = "HDR_SIGNING_KEY"


def ensure_signing_key(api: Any, repo_id: str) -> str:
    """Add the secret to the Space unless it has one; returns the line to log (a ::warning:: when Hugging Face
    refuses). The secrets are listed by name only, and nothing is written unless that list was read."""
    try:
        held = NAME in api.get_space_secrets(repo_id)
    except Exception as e:
        return _warning("The Space's secrets couldn't be listed", e)
    if held:
        return f"The Space already has {NAME}; it is left as it is."
    try:
        api.add_space_secret(repo_id, NAME, secrets.token_hex(32))
    except Exception as e:
        return _warning(f"{NAME} couldn't be added to the Space", e)
    return f"Added {NAME} to the Space."


def _warning(what: str, e: Exception) -> str:
    status = getattr(getattr(e, "response", None), "status_code", None)
    why = type(e).__name__ + (f", HTTP {status}" if isinstance(status, int) else "")
    return (
        f"::warning::{what} ({why}). The deploy goes on; without {NAME} a long answer's later pages stop working "
        "after the server restarts."
    )


def main(argv: Sequence[str] | None = None, *, api: Any = None) -> int:
    parser = argparse.ArgumentParser(description="Give a Space HDR_SIGNING_KEY when it has none.")
    parser.add_argument("repo_id")
    args = parser.parse_args(argv)
    if api is None:  # the real Hub client; tests pass a fake
        from huggingface_hub import HfApi

        api = HfApi(token=os.environ.get("HF_TOKEN") or None)
    print(ensure_signing_key(api, args.repo_id))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
