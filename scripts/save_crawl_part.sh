#!/usr/bin/env bash
# Save one crawl job's progress (dashboard-scan.yml, #1293): any refusal to the jobs' shared record, and the job's
# part of the link inventory to links/parts/<run>/<PART>. It runs after each third of the crawl, so a job that dies
# loses no more than that. Reads HF_TOKEN, PART, RUNNER_TEMP and GITHUB_RUN_ID; prints no address or file name.
set -euo pipefail

private() {
  local repo
  repo=$(uv run --no-sync python -m health_data_registry.naming ops "$1")
  uv run --no-sync python -m health_data_registry.naming assert-private "$repo"
  echo "$repo"
}

if [ -d "$RUNNER_TEMP/host-state/hosts" ]; then
  state=$(private host-state | tail -n 1)
  uv run --no-sync hf upload "$state" "$RUNNER_TEMP/host-state/hosts" hosts --repo-type dataset --private \
    --exclude "*.tmp" --commit-message "Link crawl ${GITHUB_RUN_ID}" > /dev/null 2>&1 \
    || { echo "::error::The refusal record could not be uploaded."; exit 1; }
fi

[ -d run/links ] || exit 0
repo=$(private source-index | tail -n 1)
# Jobs side by side commit to one dataset, so an upload that loses the race is sent again.
for attempt in 1 2 3 4 5; do
  uv run --no-sync hf upload "$repo" run "links/parts/${GITHUB_RUN_ID}/${PART}" --repo-type dataset \
    --private --exclude "*.tmp" --commit-message "Link crawl ${GITHUB_RUN_ID}" > /dev/null 2>&1 && exit 0
  sleep $((attempt * 20))
done
echo "::error::This job's part could not be uploaded."
exit 1
