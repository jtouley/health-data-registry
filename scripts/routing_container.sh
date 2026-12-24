#!/usr/bin/env bash
# Run one checkout's routing ranker (eval/routing_rank.py) inside a container, for .github/workflows/routing.yml.
#
#   scripts/routing_container.sh install <checkout> <venv dir>
#   scripts/routing_container.sh rank <checkout> <venv dir> <ranker.py> <questions.jsonl> <out dir> [quiet]
#
# The checkout is the code under test: a pull request's on the DEV run, a merged main commit on the sealed run.
# Nothing from it runs on the runner itself. Here:
# - install: the checkout's locked dependencies go into <venv dir>, a folder on the runner that the runner's own uid
#   owns. `uv sync --locked --no-dev --no-install-project --no-build` installs wheels only: the project's own build
#   backend never runs, and neither does any dependency's (an sdist, git or path dependency is refused, so a pull
#   request that adds one fails here instead of running its build). dbt-core-experimental-parser, sdist-only, is
#   left out by name for checkouts whose lock still has it (pyproject.toml now excludes it). The container has the
#   network (to download wheels) and otherwise the rank container's limits: the runner's uid, no capabilities,
#   no-new-privileges, pids and memory limits, the checkout read-only. It ends before any label is decrypted.
# - rank: a second container with no network (--network none), a read-only root, no capabilities, the runner's own
#   uid, the checkout, the venv and the ranker read-only, the questions file alone (never the labels) read-only,
#   and one writable output folder. The ranker writes rankings.json there; the workflow's main-side code reads it
#   as untrusted data (eval/routing.py read_run). The output folder is a tmpfs of OUT_CAP on the runner, owned by
#   the runner's uid (mounted with sudo, as GitHub's runners allow), so code under test can't fill the runner's
#   disk; read_run reads no more than MAX_RUN_BYTES of it, which is below the cap. The workflow unmounts it when
#   it removes its files. With "quiet", the container's output goes nowhere, because code
#   under test can print whatever it was given (the sealed set). Without it (DEV, public) it is shown, between
#   ::stop-commands:: markers with a random token, so nothing the code under test prints is read as a workflow
#   command (an annotation, a mask or an output).
# - The image is the python slim digest space/Dockerfile pins, and UV_PYTHON is that image's interpreter
#   (tests/test_routing_workflow.py keeps both equal to the Dockerfile); uv is the runner's own binary, mounted
#   read-only.
set -euo pipefail

IMAGE="python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7"
# The rank container's output folder: a size-capped tmpfs (#484). eval/routing.py MAX_RUN_BYTES (8 MiB) is the most
# the harness reads; tests/test_routing_workflow.py keeps the cap above it.
OUT_CAP="16m"

usage() {
  echo "usage: $0 install <checkout> <venv dir> | rank <checkout> <venv dir> <ranker.py> <questions.jsonl> <out dir> [quiet]" >&2
  exit 2
}

[ "$#" -ge 1 ] || usage
cmd=$1
shift
uv_bin=$(command -v uv)
confine=(--cap-drop ALL --security-opt no-new-privileges --user "$(id -u):$(id -g)")

case "$cmd" in
  install)
    [ "$#" -eq 2 ] || usage
    checkout=$(realpath "$1")
    mkdir -p "$2"
    venv=$(realpath "$2")
    docker run --rm "${confine[@]}" --pids-limit 512 --memory 4g \
      -v "$checkout:/src:ro" -v "$venv:/venv" -v "$uv_bin:/usr/local/bin/uv:ro" \
      -e HOME=/tmp -e UV_PROJECT_ENVIRONMENT=/venv -e UV_CACHE_DIR=/tmp/uv-cache -e UV_PYTHON_DOWNLOADS=never \
      -e UV_PYTHON=/usr/local/bin/python3.13 -e UV_LINK_MODE=copy \
      -w /src "$IMAGE" uv sync --locked --no-dev --no-install-project --no-build \
      --no-install-package dbt-core-experimental-parser --quiet
    ;;
  rank)
    [ "$#" -ge 5 ] && [ "$#" -le 6 ] || usage
    checkout=$(realpath "$1")
    venv=$(realpath "$2")
    ranker=$(realpath "$3")
    questions=$(realpath "$4")
    out=$(realpath "$5")
    quiet=${6:-}
    if ! mountpoint -q "$out"; then
      sudo mount -t tmpfs -o "size=$OUT_CAP,mode=0700,uid=$(id -u),gid=$(id -g),nosuid,nodev,noexec" tmpfs "$out"
    fi
    args=(
      --rm --network none --read-only --tmpfs "/tmp:rw,size=256m" "${confine[@]}" --pids-limit 256 --memory 2g
      -v "$checkout:/src:ro" -v "$venv:/venv:ro" -v "$ranker:/check/routing_rank.py:ro"
      -v "$questions:/in/questions.jsonl:ro" -v "$out:/out"
      -e PYTHONPATH=/src/src -e HOME=/tmp -e HDR_LAKE=/tmp/lake -e PYTHONDONTWRITEBYTECODE=1
      "$IMAGE" /venv/bin/python -P /check/routing_rank.py --root /src --questions /in/questions.jsonl
      --out /out/rankings.json
    )
    if [ "$quiet" = "quiet" ]; then
      docker run "${args[@]}" > /dev/null 2>&1
    else
      token=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
      echo "::stop-commands::$token"
      rc=0
      docker run "${args[@]}" 2>&1 || rc=$?
      echo "::$token::"
      exit "$rc"
    fi
    ;;
  *)
    usage
    ;;
esac
