#!/bin/bash
# Runs the bench content's own validator (same command as its CI) in a throwaway Python container.
# Checks the working tree of the content checkout, not a branch.
#
# Usage: packaging/validate-content.sh [--summary] [CONTENT_DIR]
#   --summary     group the problems by kind instead of listing every one
#   CONTENT_DIR   default: ../careerbench-content next to this repo, or ../eval-persona-goal-content
set -u
RUNNER_REPO="$(cd "$(dirname "$0")/.." && pwd)"
SUMMARY=0 REPO=""
for arg in "$@"; do
  case "$arg" in
    --summary) SUMMARY=1 ;;
    *) REPO="$arg" ;;
  esac
done
if [ -z "$REPO" ]; then
  for candidate in "$RUNNER_REPO/../careerbench-content" "$RUNNER_REPO/../eval-persona-goal-content"; do
    [ -d "$candidate" ] && { REPO="$candidate"; break; }
  done
fi
[ -d "${REPO:-}" ] || { echo "can't find the content checkout; pass it as an argument" >&2; exit 2; }
REPO="$(cd "$REPO" && pwd)"

OUT=$(docker run --rm -v "$REPO":/repo:ro python:3.12-slim sh -c \
  "pip install -q --root-user-action=ignore pyyaml jsonschema >/dev/null 2>&1 && python /repo/scripts/validate_content.py /repo" 2>&1)
STATUS=$?
if [ "$SUMMARY" = 1 ]; then
  echo "$OUT" | head -1
  echo "$OUT" | sed -n '2,10000p' | grep '^  - ' \
    | sed -E 's/^  - //; s#^(personas|goals|evals)/[^:]*: #\1: #; s#^(personas|goals|evals)/[a-z_]+_labels.yml \([a-z0-9_]+\): #\1 labels: #' \
    | sed -E "s#evals/[a-z0-9_]+/#evals/X/#g; s#'(low|medium|high)'#'BAND'#g; s#personas/[a-z0-9_]+/#personas/X/#g" \
    | cut -c1-130 | sort | uniq -c | sort -rn
else
  echo "$OUT"
fi
exit $STATUS
