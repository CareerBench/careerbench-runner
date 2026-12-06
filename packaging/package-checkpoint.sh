#!/usr/bin/env bash
# Builds a reviewer checkpoint folder from a branch of the Runner and a branch of the bench content.
# It does not zip: review the folder first.
#
#   dist/careerbench-checkpoint-<date>/
#   ├── README.md              copied from packaging/checkpoint-README.md
#   ├── careerbench-explorer/  static, browse-only snapshot of the Explorer (no Docker needed)
#   ├── careerbench-runner/    Runner branch (git archive, no history, no packaging/) + a one-line .env
#   └── careerbench-content/   content branch as a fresh one-commit git repo (the Runner needs git)
#
# The snapshot runs a throwaway Runner (Compose project careerbench-snapshot, port 1082) on a fresh
# database with the checkpoint content only (no demo fixture), then removes it with its volume.
#
# Usage: packaging/package-checkpoint.sh --date YYYY-MM-DD [options]
#   --date DATE       checkpoint date; names the folder (required)
#   --branch NAME     branch to package in both repos (default: checkpoint/DATE)
#   --content DIR     the bench content checkout (default: ../careerbench-content next to this repo,
#                     or ../eval-persona-goal-content if that is the one that exists)
#   --out DIR         where to build (default: dist/ in this repo, which git ignores)
#   --skip-explorer   skip the static Explorer snapshot (no Docker needed)
set -euo pipefail

RUNNER_REPO="$(cd "$(dirname "$0")/.." && pwd)"
PACKAGING="$RUNNER_REPO/packaging"
DATE="" BRANCH="" CONTENT_REPO="" OUT="$RUNNER_REPO/dist" SKIP_EXPLORER=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --date) DATE="$2"; shift 2 ;;
    --branch) BRANCH="$2"; shift 2 ;;
    --content) CONTENT_REPO="$2"; shift 2 ;;
    --out) OUT="$2"; shift 2 ;;
    --skip-explorer) SKIP_EXPLORER=1; shift ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
[[ -n "$DATE" ]] || { echo "usage: $0 --date YYYY-MM-DD [--branch NAME] [--content DIR] [--out DIR] [--skip-explorer]" >&2; exit 2; }
BRANCH="${BRANCH:-checkpoint/$DATE}"
if [[ -z "$CONTENT_REPO" ]]; then
  for candidate in "$RUNNER_REPO/../careerbench-content" "$RUNNER_REPO/../eval-persona-goal-content"; do
    [[ -d "$candidate/.git" ]] && { CONTENT_REPO="$candidate"; break; }
  done
fi
[[ -d "${CONTENT_REPO:-}/.git" ]] || { echo "can't find the content repo; pass --content DIR" >&2; exit 2; }
CONTENT_REPO="$(cd "$CONTENT_REPO" && pwd)"
NAME="careerbench-checkpoint-$DATE"
DIST="$OUT/$NAME"
SNAP_PROJECT="careerbench-snapshot"
SNAP_PORT=1082

content_commit="$(git -C "$CONTENT_REPO" rev-parse --short "$BRANCH")"
runner_commit="$(git -C "$RUNNER_REPO" rev-parse --short "$BRANCH")"
for repo in "$CONTENT_REPO" "$RUNNER_REPO"; do
  if [[ -n "$(git -C "$repo" status --porcelain)" ]]; then
    echo "note: $(basename "$repo") has uncommitted changes; they are NOT packaged (only $BRANCH is)." >&2
  fi
done
echo "content $BRANCH @ $content_commit, runner $BRANCH @ $runner_commit"

rm -rf "$DIST"
mkdir -p "$DIST/careerbench-content" "$DIST/careerbench-runner"

# Content: a fresh repo with one commit, so no history ships.
git -C "$CONTENT_REPO" archive "$BRANCH" | tar -x -C "$DIST/careerbench-content"
git -C "$DIST/careerbench-content" init -q -b main
git -C "$DIST/careerbench-content" add -A
git -C "$DIST/careerbench-content" -c user.name="CareerBench" -c user.email="hello@careerbench.org" \
  commit -q -m "CareerBench content checkpoint $DATE (from $content_commit)"

# Runner: no history and no packaging kit; the .env only points it at the renamed content folder.
git -C "$RUNNER_REPO" archive "$BRANCH" | tar -x -C "$DIST/careerbench-runner"
rm -rf "$DIST/careerbench-runner/packaging"
cat > "$DIST/careerbench-runner/.env" <<'EOF'
# Points the Runner at the content folder next to it. Keep this line if you copy
# .env.example over this file. API keys can go here, or on the Explorer's Settings page.
CAREERBENCH_CONTENT_DIR=../careerbench-content
EOF

# The README comes from this kit, so the packaged branch doesn't need a packaging/ folder.
cp "$PACKAGING/checkpoint-README.md" "$DIST/README.md"

if [[ "$SKIP_EXPLORER" == 0 ]]; then
  # A throwaway Runner copy outside dist/, so containers running as root can't leave files in it.
  build="$(mktemp -d)"
  trap 'docker compose -p "$SNAP_PROJECT" --project-directory "$build/runner" down -v >/dev/null 2>&1 || true; rm -rf "$build"' EXIT
  mkdir "$build/runner"
  git -C "$RUNNER_REPO" archive "$BRANCH" | tar -x -C "$build/runner"
  export CAREERBENCH_CONTENT_DIR="$DIST/careerbench-content"
  export CAREERBENCH_PORT=$SNAP_PORT CAREERBENCH_DB_PORT=5435 CAREERBENCH_REDIS_PORT=6383
  compose=(docker compose -p "$SNAP_PROJECT" --project-directory "$build/runner")
  "${compose[@]}" down -v >/dev/null 2>&1 || true
  "${compose[@]}" up -d --build --quiet-pull >/dev/null 2>&1
  for _ in $(seq 1 60); do
    curl -sf -o /dev/null "http://127.0.0.1:$SNAP_PORT/start/" && break
    sleep 2
  done
  "${compose[@]}" exec -T api python manage.py load_content /eval-persona-goal-content | tail -4
  # Every snapshot page carries the content's canary string, so the content branch must have one.
  canary_file="$DIST/careerbench-content/CANARY.txt"
  [[ -f "$canary_file" ]] || { echo "the content branch $BRANCH has no CANARY.txt; add it there first" >&2; exit 2; }
  python3 -I "$PACKAGING/snapshot_explorer.py" "http://127.0.0.1:$SNAP_PORT" "$DIST/careerbench-explorer" "$canary_file"
  # Links only: the live-only placeholder pages name http://127.0.0.1:1080 in their instructions on purpose.
  leak='(href|src)="(https?://(127\.0\.0\.1|localhost)|/[a-z])'
  if grep -rlqE "$leak" "$DIST/careerbench-explorer"; then
    echo "warning: snapshot links still point at the live server or the site root:" >&2
    grep -rlE "$leak" "$DIST/careerbench-explorer" | head >&2
  fi
fi

echo "built $DIST"
