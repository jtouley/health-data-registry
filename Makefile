# Developer and CI entry points. `make help` lists the targets.
.DEFAULT_GOAL := help
.PHONY: help install lint fmt typecheck test test-network smoke mutate docs kit fuzz-requirements check precheck refresh serve check-contracts eval golden hooks serve-http contracts transform transform-fixtures transform-gate transform-checks transform-repeat ratchet contract-versions cov-floor changelog changelog-preview sprawl sprawl-update sprawl-accept-new source

UV ?= uv
COV_FLOOR ?= 85
MUTATION_FLOOR ?= 70
BASE ?= origin/main
KIT_DIR ?= dist/projects-kit

help: ## Show this help
	@awk 'BEGIN {FS = ":.*## "} /^[a-zA-Z_-]+:.*## / {printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)

install: ## Install the locked environment, dev tools included (uv sync)
	$(UV) sync

hooks: ## Install the git commit hooks from .pre-commit-config.yaml
	$(UV) run pre-commit install --hook-type pre-commit

lint: ## Lint and check formatting (ruff check, ruff format --check)
	$(UV) run ruff check src tests eval tools
	$(UV) run ruff format --check src tests eval tools

fmt: ## Fix lint findings and format the code
	$(UV) run ruff check --fix src tests eval tools
	$(UV) run ruff format src tests eval tools

typecheck: ## Type check with mypy (strict, settings in pyproject.toml)
	$(UV) run mypy

test: ## Offline tests with coverage, one worker per core (pytest-xdist; fails under COV_FLOOR, default 85%)
	$(UV) run pytest -m "not network" -n auto --dist worksteal --cov --cov-report=term-missing --cov-fail-under=$(COV_FLOOR)

cov-floor: ## Print the coverage floor (COV_FLOOR), which CI result applies to the combined test shards
	@echo $(COV_FLOOR)

test-network: ## Tests that hit live publishers (network marker)
	$(UV) run pytest -m network

smoke: ## The C. auris in Michigan journey on a synthetic lake, scored with eval/scorer.py (smoke marker; offline)
	$(UV) run pytest -m smoke tests/smoke -rxX

mutate: ## Optional: mutation tests on the functions changed since BASE (default origin/main); fails under MUTATION_FLOOR
	$(UV) run python scripts/mutate_changed.py --base $(BASE) --floor $(MUTATION_FLOOR)

docs: ## Regenerate docs/helpers.md, the template's skills, the plugin, the tool lists (README, docs/tools.md, CLAUDE.md), the install steps (README, docs/setup.md), and the site pages with the README blocks they share
	$(UV) run python scripts/write_template.py

changelog-preview: ## Print the unreleased changes, assembled from changelog.d/
	$(UV) run python scripts/changelog.py preview

changelog: ## Cut VERSION's section in CHANGELOG.md from changelog.d/ and delete the fragments (the release PR)
	@test "$(origin VERSION)" = "command line" || { echo "Usage: make changelog VERSION=X.Y.Z (on the command line)"; exit 1; }
	$(UV) run python scripts/changelog.py release "$(VERSION)"

kit: ## Build the Claude Projects kit into KIT_DIR (default dist/projects-kit, not committed)
	$(UV) run python scripts/write_template.py --kit $(KIT_DIR)

fuzz-requirements: ## Regenerate fuzz/requirements.txt from uv.lock (hash-pinned, for the fuzz image's Python 3.11); needs PyPI
	$(UV) run python scripts/fuzz_requirements.py write

ratchet: ## The Trusted gate's ratchet on HEAD against BASE (default origin/main); required checks are checked in CI only
	$(UV) run python -m health_data_registry.ratchet --base $(BASE) --head HEAD

contract-versions: ## Check that every contract changed since BASE carries the version bump its change class needs (contracts/_change_classes.yaml), every new owner decision matches git history, and the owner-decision export only grows
	@base="$$(git merge-base $(BASE) HEAD)" || { echo "contract versions: no merge base with $(BASE); fetch it (git fetch origin +main:refs/remotes/origin/main, or git fetch --unshallow origin +main:refs/remotes/origin/main in a shallow clone) and run again" >&2; exit 1; }; \
	$(UV) run python -m health_data_registry.contract_check --base "$$base"

sprawl: ## No new test-to-test imports, duplicate fixtures, dead code, dead fixtures or copy-paste (against .sprawl-baseline.json and .jscpd-baseline.json)
	$(UV) run python scripts/check_sprawl.py --ci
	$(UV) run python scripts/jscpd.py --baseline .jscpd-baseline.json --fail-on-new-clones --new-only
	$(UV) run python scripts/check_jscpd_baseline.py

sprawl-update: ## After fixing findings: drop them from both baselines (never adds an entry; fails if jscpd finds a new clone)
	$(UV) run python scripts/check_sprawl.py --update
	$(UV) run python scripts/jscpd.py --baseline .jscpd-baseline.json --fail-on-new-clones --new-only
	$(UV) run python scripts/jscpd.py --baseline .jscpd-baseline.json --update-baseline --silent

sprawl-accept-new: ## Add today's new findings to both baselines and record changed settings (prints NEW DEBT ACCEPTED for each; say why in the PR)
	$(UV) run python scripts/check_sprawl.py --accept-new
	$(UV) run python scripts/jscpd.py --baseline .jscpd-baseline.json --update-baseline

source: ## Check one new source before its PR: make source ID=<id> (ID="a b c" for several; ONLY=answers, ASK="q; q"); gates nothing
	@test -n "$(ID)" || { echo 'Usage: make source ID=<dataset id> (ID="a b" for several)'; exit 2; }
	$(UV) run python -m scripts.source_check $(ID)

check: lint typecheck test ## The quick local loop (not all of CI): lint, typecheck, test; `make mutate` is optional

precheck: ## Optional: the full CI run locally, plus drift (hooks, lint, types, tests, smoke, dbt, kit, generated files); stops at the first failure
	UV="$(UV)" MAKE="$(MAKE)" COV_FLOOR="$(COV_FLOOR)" bash scripts/precheck.sh

refresh: ## Fetch every catalogued source into the local lake
	$(UV) run health-data-registry refresh --all

serve: ## Run the MCP server locally
	$(UV) run health-data-registry serve

serve-http: ## Run the hosted read-only server over Streamable HTTP on port 7860 (docs/dev/hosting.md)
	$(UV) run health-data-registry serve --http --host 127.0.0.1 --port 7860

contracts: ## Regenerate transform/ raw sources, staging models and model schemas from contracts/, and the data products' ports and views' columns in contracts/
	$(UV) run python -m health_data_registry.transform_gen

transform: ## dbt deps (pinned in transform/package-lock.yml, sha256-checked; skipped when already installed), then side by side on the synthetic fixtures in tests/fixtures/transform: a pinned dbt build of everything (the live-only and private-tier sources' too) with the bad-fixture, live-parity and corrupt-raw checks, and the release gate on a normal lake build, as CI runs it
	$(UV) run python -m health_data_registry.transform_gen --check
	$(UV) run python scripts/dbt_packages.py --installed || { \
		DBT_SEND_ANONYMOUS_USAGE_STATS=false $(UV) run --directory transform dbt deps --profiles-dir . --project-dir . \
		&& git diff --exit-code transform/package-lock.yml; }
	$(UV) run python scripts/dbt_packages.py
	$(MAKE) --no-print-directory -j2 transform-fixtures transform-gate

transform-fixtures: # part of transform: everything built, then the checks on that build
	build_id="$$(HDR_LAKE=$(CURDIR)/tests/fixtures/transform $(UV) run health-data-registry pin-build --id-only \
		--live-only-fixtures --private-tier --out transform/target/build-pin.json)" && \
	HDR_LAKE=../tests/fixtures/transform HDR_BUILD_PIN=target/build-pin.json DBT_ENV_CUSTOM_ENV_HDR_BUILD_ID="$$build_id" \
		HDR_TRANSFORM_DB=target/ci.duckdb DBT_SEND_ANONYMOUS_USAGE_STATS=false \
		$(UV) run --directory transform dbt build --profiles-dir . --project-dir . --vars '{live_only_models: true, private_tier: true}'
	HDR_TRANSFORM_DB=target/ci.duckdb $(UV) run health-data-registry digest-build --out transform/target/build-outputs.json
	$(MAKE) --no-print-directory -j2 transform-checks transform-repeat

transform-checks: # part of transform: the checks on the fixture build
	$(UV) run python -m health_data_registry.transform_gen --check-compiled transform/target
	$(UV) run python scripts/dq_bad_fixtures.py
	$(UV) run python scripts/live_mart_parity.py
	$(UV) run python scripts/dbt_corrupt_raw.py

transform-repeat: # part of transform: a second build, reading the fixtures' rows in reverse, gives the same tables
	$(UV) run python scripts/dbt_repeat_build.py

transform-gate: # part of transform: the release gate passes the build the weekly refresh makes; the ingest smoke test
	$(UV) run python -m scripts.gate_normal_build

check-contracts: ## Check every source against its ODCS contract
	$(UV) run health-data-registry check-contracts

golden: ## Compare the golden questions with the figures in FIGURES=<local file> (RELEASE=, QUESTIONS= optional); no model, gates nothing
	$(UV) run python -m eval.golden $(if $(FIGURES),--figures $(FIGURES)) $(if $(RELEASE),--release $(RELEASE)) $(if $(QUESTIONS),--questions $(QUESTIONS))

eval: ## Run the evaluation over the blind question sets
	$(UV) run health-data-registry eval
