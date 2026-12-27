#!/bin/bash
# Installs the newest version from GitHub once its checks have passed, and goes back if it does not start.
# Runs every 2 minutes as root (see install.sh). What it last did is in $STATE/status.
set -euo pipefail
source "${1:-/etc/vfr-forecast-follower/settings}"   # DIR, OWNER, REPO, COMPOSE, STATE
image=vfr-forecast-follower
say() { echo "$(date '+%F %T') $*" > "$STATE/status"; echo "$*"; }
as_owner() { runuser -u "$OWNER" -- "$@"; }
start() { docker compose --project-directory "$DIR" -p "$image" -f "$COMPOSE" up -d --no-build --force-recreate --wait --wait-timeout 90; }

as_owner git -C "$DIR" fetch -q origin main
new=$(as_owner git -C "$DIR" rev-parse origin/main)
wanted="$new $(stat -c %Y "$DIR/.env")"              # a changed or touched .env also restarts the app
[ "$wanted" != "$(cat "$STATE/done" 2>/dev/null || true)" ] || exit 0

checks=$(curl -fsS -m 20 "https://api.github.com/repos/$REPO/commits/$new/check-runs" | python3 -c '
import json, sys
runs = json.load(sys.stdin)["check_runs"]
print("waiting" if not runs or any(r["status"] != "completed" for r in runs)
      else "passed" if all(r["conclusion"] in ("success", "skipped", "neutral") for r in runs) else "failed")')
if [ "$checks" != passed ]; then
  say "${new:0:7} not installed: its checks on GitHub are $checks"
  exit 0
fi

say "${new:0:7} installing"
as_owner git -C "$DIR" merge -q --ff-only "$new"
oldest=$(docker image inspect -f '{{.Id}}' "$image:previous" 2>/dev/null || true)
docker tag "$image:latest" "$image:previous"
note=""
cmp -s "$DIR/compose.yaml" "$COMPOSE" || note=" (compose.yaml has changed: run server/install.sh again to use the new one)"
if docker build -q -t "$image" "$DIR" && start; then
  say "${new:0:7} running$note"
else
  docker tag "$image:previous" "$image:latest"
  start && say "${new:0:7} did not start, so the previous version is running" || say "${new:0:7} did not start, and neither did the previous version"
fi
echo "$wanted" > "$STATE/done"                        # do not try the same version again
[ -z "$oldest" ] || docker image rm "$oldest" > /dev/null 2>&1 || true
