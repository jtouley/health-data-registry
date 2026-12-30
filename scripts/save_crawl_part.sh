#!/usr/bin/env bash
# Save one crawl job's progress (dashboard-scan.yml, #1293): any refusal to the jobs' shared record, and the job's
# part of the link inventory to links/parts/<run>/<PART>. It runs after each third of the crawl, so a job that dies
# loses no more than that. Reads HF_TOKEN, PART, RUNNER_TEMP and GITHUB_RUN_ID; prints no address or file name.
set -euo pipefail
shopt -s inherit_errexit  # a failed private check inside $(private ...) stops the script

private() {
  local repo
  repo=$(uv run --no-sync python -m health_data_registry.naming ops "$1")
  uv run --no-sync python -m health_data_registry.naming assert-private "$repo"
  echo "$repo"
}

# Jobs side by side commit to the same datasets, so an upload that loses the race is sent again.
send() {
  local attempt
  for attempt in 1 2 3 4 5; do
    uv run --no-sync hf upload "$1" "$2" "$3" --repo-type dataset --private --exclude "*.tmp" \
      --commit-message "Link crawl ${GITHUB_RUN_ID}" > /dev/null 2>&1 && return 0
    sleep $((attempt * 20))
  done
  return 1
}

failed=0
if [ -d "$RUNNER_TEMP/host-state/hosts" ]; then
  state=$(private host-state | tail -n 1)
  send "$state" "$RUNNER_TEMP/host-state/hosts" hosts \
    || { echo "::error::The refusal record could not be uploaded."; failed=1; }
fi

if [ -d run/links ]; then
  repo=$(private source-index | tail -n 1)
  send "$repo" run "links/parts/${GITHUB_RUN_ID}/${PART}" \
    || { echo "::error::This job's part could not be uploaded."; failed=1; }
fi
exit "$failed"
