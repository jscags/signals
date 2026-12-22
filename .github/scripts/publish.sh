#!/usr/bin/env bash
# Commit generated files and push them, whoever else is pushing.
#
#   publish.sh <bot name> <file>...
#
# Two workflows publish to main and land on top of each other. A plain push is
# rejected when the other got there first, which failed the run and threw away
# its results. So: rebase onto whatever is there and try again.
#
# `-X theirs` keeps this run's copy on a conflict (in a rebase, "theirs" is the
# commit being replayed). That is only safe because the commit contains nothing
# but the generated files named here: a hand-edited file is never in it, so it
# can never be the thing that gets overwritten.
set -euo pipefail
bot="$1"; shift
git config user.name "$bot"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
for f in "$@"; do
  if [ -e "$f" ]; then git add -- "$f"; fi
done
if git diff --staged --quiet; then
  echo "nothing new"
  exit 0
fi
git commit -q -m "${bot%-bot}: $(date -u +%Y-%m-%d)"
for try in 1 2 3 4 5; do
  if git pull -q --rebase -X theirs && git push -q; then
    echo "published on try $try"
    exit 0
  fi
  git rebase --abort 2>/dev/null || true
  sleep $((try * 3))
done
echo "::error::could not publish after 5 tries"
exit 1
