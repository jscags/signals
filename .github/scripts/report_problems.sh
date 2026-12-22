#!/usr/bin/env bash
# One open issue while something is broken, closed when it recovers.
#
#   report_problems.sh "Name=outcome" ...
#
# The steps this covers are allowed to fail so that one broken source cannot
# take the others down. Allowed to fail must not mean fails silently, and it
# should not mean an email twice a day either.
set -euo pipefail
failed=""
for pair in "$@"; do
  case "${pair#*=}" in
    success|skipped) ;;
    *) failed="${failed}- ${pair%%=*}"$'\n' ;;
  esac
done
run="$GITHUB_SERVER_URL/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID"
open=$(gh issue list --label pipeline --state open --json number --jq '.[0].number // empty')
if [ -n "$failed" ]; then
  echo "::warning::steps failed: $(echo "$failed" | tr '\n' ' ')"
  if [ -n "$open" ]; then echo "already reported in #$open"; exit 0; fi
  gh label create pipeline --force >/dev/null
  gh issue create --label pipeline --assignee "$GITHUB_REPOSITORY_OWNER" \
    --title "Part of the daily run is failing" \
    --body "These steps failed; everything else still ran:

$failed
[Log]($run). This closes itself when they recover.

cc @$GITHUB_REPOSITORY_OWNER"
elif [ -n "$open" ]; then
  gh issue close "$open" --comment "Recovered: [this run]($run) completed every step."
else
  echo "all steps succeeded"
fi
