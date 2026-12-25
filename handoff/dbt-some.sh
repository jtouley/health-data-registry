#!/bin/bash
# dbt-some.sh "<select>": build only these models on the fixtures
set -e; T=$(pwd); export UV_NATIVE_TLS=1
id="$(HDR_LAKE=$T/tests/fixtures/transform uv run -q health-data-registry pin-build --id-only --live-only-fixtures --private-tier --out transform/target/build-pin.json)"
HDR_LAKE=../tests/fixtures/transform HDR_BUILD_PIN=target/build-pin.json DBT_ENV_CUSTOM_ENV_HDR_BUILD_ID="$id" HDR_TRANSFORM_DB=target/partial.duckdb DBT_SEND_ANONYMOUS_USAGE_STATS=false uv run -q --directory transform dbt build --profiles-dir . --project-dir . --vars '{live_only_models: true, private_tier: true}' --indirect-selection cautious --select $1
