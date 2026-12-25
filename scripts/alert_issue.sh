#!/usr/bin/env bash
# Open a workflow's one alert issue, or comment on the open one. Only an issue this repository's workflows opened
# counts: anyone can open an issue with the same title.
#
#   TITLE=... LABELS=... scripts/alert_issue.sh BODY [COMMENT]
#
# BODY opens the issue; COMMENT (BODY when not given) is added to the open one. Needs GH_TOKEN with issues: write.
set -euo pipefail

body=${1:?usage: alert_issue.sh BODY [COMMENT]}
comment=${2:-$body}
: "${TITLE:?}" "${LABELS:?}"

# The search only narrows; the jq filter takes the exact title.
number=$(gh issue list --repo "$GITHUB_REPOSITORY" --state open --author "app/github-actions" \
  --search "\"$TITLE\" in:title" --json number,title \
  --jq 'map(select(.title == env.TITLE)) | .[0].number // empty')
if [ -n "$number" ]; then
  gh issue comment "$number" --repo "$GITHUB_REPOSITORY" --body "$comment"
else
  gh issue create --repo "$GITHUB_REPOSITORY" --title "$TITLE" --body "$body" --label "$LABELS"
fi
