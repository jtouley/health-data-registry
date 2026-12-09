#!/usr/bin/env bash
# Run one checkout's routing ranker (eval/routing_rank.py) inside a container, for .github/workflows/routing.yml.
#
#   scripts/routing_container.sh install <checkout> <volume>
#   scripts/routing_container.sh rank <checkout> <volume> <ranker.py> <questions.jsonl> <out dir> [quiet]
#
# The checkout may be a pull request's code, and the workflow runs on pull_request_target, so nothing from it runs
# on the runner itself. Here:
# - install: the checkout's locked dependencies (uv sync --locked --no-dev --no-install-project, so its own build
#   backend never runs) go into a named Docker volume, in a container with the network and the checkout read-only.
#   Every process it starts ends with the container, before any label is decrypted.
# - rank: a second container with no network (--network none), a read-only root, no capabilities, the runner's own
#   uid, the checkout, the volume and the ranker read-only, the questions file alone (never the labels) read-only,
#   and one writable output folder. The ranker writes rankings.json there; the workflow's main-side code reads it
#   as untrusted data (eval/routing.py parse_run). With "quiet", the container's output goes nowhere, because code
#   under test can print whatever it was given (the sealed set); without it (DEV, public) it is shown.
# - The image is the python:3.12-slim digest space/Dockerfile pins (tests/test_routing_workflow.py keeps them equal);
#   uv is the runner's own binary, mounted read-only.
set -euo pipefail

IMAGE="python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b"

usage() {
  echo "usage: $0 install <checkout> <volume> | rank <checkout> <volume> <ranker.py> <questions.jsonl> <out dir> [quiet]" >&2
  exit 2
}

[ "$#" -ge 1 ] || usage
cmd=$1
shift
uv_bin=$(command -v uv)

case "$cmd" in
  install)
    [ "$#" -eq 2 ] || usage
    checkout=$(realpath "$1")
    volume=$2
    docker volume create "$volume" > /dev/null
    docker run --rm \
      -v "$checkout:/src:ro" -v "$volume:/venv" -v "$uv_bin:/usr/local/bin/uv:ro" \
      -e UV_PROJECT_ENVIRONMENT=/venv -e UV_CACHE_DIR=/tmp/uv-cache -e UV_PYTHON_DOWNLOADS=never \
      -e UV_PYTHON=/usr/local/bin/python3.12 -e UV_LINK_MODE=copy \
      -w /src "$IMAGE" uv sync --locked --no-dev --no-install-project --quiet
    ;;
  rank)
    [ "$#" -ge 5 ] && [ "$#" -le 6 ] || usage
    checkout=$(realpath "$1")
    volume=$2
    ranker=$(realpath "$3")
    questions=$(realpath "$4")
    out=$(realpath "$5")
    quiet=${6:-}
    args=(
      --rm --network none --read-only --tmpfs "/tmp:rw,size=256m" --cap-drop ALL
      --security-opt no-new-privileges --pids-limit 256 --memory 2g --user "$(id -u):$(id -g)"
      -v "$checkout:/src:ro" -v "$volume:/venv:ro" -v "$ranker:/check/routing_rank.py:ro"
      -v "$questions:/in/questions.jsonl:ro" -v "$out:/out"
      -e PYTHONPATH=/src/src -e HOME=/tmp -e HDR_LAKE=/tmp/lake -e PYTHONDONTWRITEBYTECODE=1
      "$IMAGE" /venv/bin/python -P /check/routing_rank.py --root /src --questions /in/questions.jsonl
      --out /out/rankings.json
    )
    if [ "$quiet" = "quiet" ]; then
      docker run "${args[@]}" > /dev/null 2>&1
    else
      docker run "${args[@]}"
    fi
    ;;
  *)
    usage
    ;;
esac
