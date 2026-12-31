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

# The REST list, not `gh issue list --search`: the search index lags, so a second failure could open a duplicate.
number=$(gh api --paginate "repos/$GITHUB_REPOSITORY/issues?state=open&creator=github-actions%5Bbot%5D&per_page=100" \
  --jq '.[] | select(.title == env.TITLE and .pull_request == null) | .number' | sort -n | head -n 1)
if [ -n "$number" ]; then
  gh issue comment "$number" --repo "$GITHUB_REPOSITORY" --body "$comment"
else
  gh issue create --repo "$GITHUB_REPOSITORY" --title "$TITLE" --body "$body" --label "$LABELS"
fi
