# The hosted, read-only MCP server on a Hugging Face Docker Space (CPU Basic hardware).
# The Space repo holds only space/ (this Dockerfile, README.md with the Space's config header, PRIVACY.md).
# The package source is one release of the public GitHub repository: a vX.Y.Z tag that release.yml built from a
# commit on main (HDR_TAG), checked against the commit that tag named when the deploy was prepared (HDR_COMMIT), so
# a deploy is reproducible and a moved tag fails the build. Both are left empty here on purpose:
# .github/workflows/deploy-space.yml fills them in from the release it deploys, and a build without them stops.
# Never point them at a branch or an unreleased commit. Nothing secret is read at build time; the
# private-tier token (HDR_PRIVATE_HF_TOKEN) is a Space secret, read from the environment at run time only.
ARG HDR_REPO=https://github.com/jtouley/health-data-registry.git
ARG HDR_TAG=
ARG HDR_COMMIT=

# Stage 1: fetch exactly that release (git checks every object against its hash) and verify it.
# Base images are pinned by digest (the tag in front is for people), so a re-pushed tag can't change the build;
# Dependabot (docker ecosystem, /space) bumps the digests.
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS source
ARG HDR_REPO
ARG HDR_TAG
ARG HDR_COMMIT
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
RUN case "$HDR_TAG" in v[0-9]*.[0-9]*.[0-9]*) ;; *) echo "HDR_TAG must be a release tag vX.Y.Z" >&2; exit 1 ;; esac \
    && test -n "$HDR_COMMIT" \
    && git init -q . \
    && git remote add origin "$HDR_REPO" \
    && git fetch -q --depth 1 origin "refs/tags/$HDR_TAG:refs/tags/$HDR_TAG" \
    && git checkout -q --detach "refs/tags/$HDR_TAG^{commit}" \
    && test "$(git rev-parse HEAD)" = "$HDR_COMMIT"

# Stage 2: the server, without git.
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
ARG HDR_TAG
ARG HDR_COMMIT

# uv, pinned to the release the maintainers use.
COPY --from=ghcr.io/astral-sh/uv:0.11.32@sha256:df4cae8f3a96d175e2e5f992e597550000edbe78fdc2594d5cd8de1a217f504c /uv /usr/local/bin/uv

# Spaces run the container as user id 1000.
RUN useradd --create-home --uid 1000 user
USER user
ENV HOME=/home/user \
    PATH=/home/user/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    HF_HUB_DISABLE_TELEMETRY=1 \
    DO_NOT_TRACK=1 \
    HDR_SOURCE_TAG=$HDR_TAG \
    HDR_SOURCE_COMMIT=$HDR_COMMIT
WORKDIR /home/user/app

# Only what the server needs: the package, the reviewed registry and the lock file. Never a lake.
COPY --from=source --chown=user /src/pyproject.toml /src/uv.lock /src/README.md /src/LICENSE /src/NOTICE ./
COPY --from=source --chown=user /src/src ./src
COPY --from=source --chown=user /src/catalog ./catalog
COPY --from=source --chown=user /src/contracts ./contracts
COPY --from=source --chown=user /src/semantic ./semantic
# The condition-matching rules (general words, thresholds, misspelling tolerance): the wheel packs this one file, and
# the build stops without it (pyproject.toml's force-include; tests/test_space_image.py). Only this file: the rest
# of config/ is repository config the server never reads.
COPY --from=source --chown=user /src/config/condition_matching.yaml ./config/condition_matching.yaml
# The control-plane exports (owner decisions, go-live runs and config): the wheel packs them, and the go-live gate
# reads them (hard rule 17); without them nothing would be served.
COPY --from=source --chown=user /src/control_plane ./control_plane
COPY --from=source --chown=user /src/licenses ./licenses
# uv installs into the base image's own Python; UV_PYTHON_DOWNLOADS=never makes it fail, never fetch another Python,
# if that Python ever falls outside requires-python, so the pinned digest alone decides what runs.
RUN uv sync --frozen --no-dev --no-editable --extra browser

# The headless browser that reads the Tableau dashboards (Detroit's and Michigan's: sources with browser: true), at the
# version uv.lock's Playwright expects, with the system libraries it needs. Installed as root, run as the user.
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/browsers
USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 \
    && /home/user/app/.venv/bin/playwright install --with-deps --only-shell chromium \
    && rm -rf /var/lib/apt/lists/*
USER user

# app_port in README.md. The cache goes to HDR_CACHE_DIR, else /data when storage is attached there, else /tmp.
EXPOSE 7860
HEALTHCHECK --interval=60s --timeout=5s --start-period=60s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:7860/healthz', timeout=4)"
CMD ["health-data-registry", "serve", "--http", "--host", "0.0.0.0", "--port", "7860"]
