# shellcheck shell=bash
# The sealed TEST use-log issue's number, for .github/workflows/sealed-test.yml (#145). Sourced, never run: it
# defines use_log_issue, which prints the number and fails the step when the issue can't be trusted.
#
# Pinned: eval/sealed_run.py's USE_LOG_ISSUE, changed only by a reviewed pull request. The issue must exist with
# its exact title, so renaming or deleting it stops the run instead of starting the count again. Not pinned yet
# (before the first run): the issue the workflow created, found by title, or a new one; the step asks for it to
# be pinned. With USE_LOG_CREATE=no (a reader), nothing is created: it prints nothing when there is no log yet.
# Needs GH_TOKEN (issues: write to create it) and GITHUB_REPOSITORY.

USE_LOG_TITLE="Sealed TEST use log"

use_log_issue() {
  local line pinned title found issue
  # Anything but a number or None on the pin line stops the run: an unread pin must never start a new count.
  line=$(grep '^USE_LOG_ISSUE' eval/sealed_run.py) || line=""
  if [[ ! "$line" =~ ^USE_LOG_ISSUE:\ int\ \|\ None\ =\ ([0-9]+|None)$ ]]; then
    echo "::error::eval/sealed_run.py's USE_LOG_ISSUE line must be exactly a number or None, with no comment." >&2
    return 1
  fi
  pinned=${BASH_REMATCH[1]}
  if [ "$pinned" != "None" ]; then
    title=$(gh api "repos/$GITHUB_REPOSITORY/issues/$pinned" --jq .title) || {
      echo "::error::The pinned use-log issue #$pinned (eval/sealed_run.py USE_LOG_ISSUE) can't be read. Restore it; the count is never started again." >&2
      return 1
    }
    if [ "$title" != "$USE_LOG_TITLE" ]; then
      echo "::error::The pinned use-log issue #$pinned is no longer titled \"$USE_LOG_TITLE\". Restore its title." >&2
      return 1
    fi
    echo "$pinned"
    return 0
  fi
  # The first match is taken in bash, not with head, so a closed pipe can't fail the step under pipefail.
  found=$(gh api --paginate "repos/$GITHUB_REPOSITORY/issues?state=all&creator=github-actions[bot]&per_page=100" \
    --jq ".[] | select(.title == \"$USE_LOG_TITLE\" and (.pull_request | not)) | .number") || {
    echo "::error::The use-log issue can't be searched for, so none is created: run again later." >&2
    return 1
  }
  issue=${found%%$'\n'*}
  if [ -z "$issue" ]; then
    if [ "${USE_LOG_CREATE:-yes}" = "no" ]; then
      return 0
    fi
    issue=$(gh api "repos/$GITHUB_REPOSITORY/issues" -f title="$USE_LOG_TITLE" \
      -f body="One comment per run of the sealed TEST workflow (sealed-test.yml) that reached the decrypt step, and one intent comment before each. Written by the workflow; aggregate facts only, never a question or a label (hard rule 14)." \
      --jq .number) || {
      echo "::error::The use-log issue can't be created: run again later." >&2
      return 1
    }
  fi
  echo "::warning::Pin the use-log issue: set USE_LOG_ISSUE = $issue in eval/sealed_run.py in a reviewed pull request (#145)." >&2
  echo "$issue"
}
