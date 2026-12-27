#!/bin/bash
# Installs the version on GitHub once its checks have passed, and restarts the app. Goes back if it does not start.
# install.sh lets the owner run this without a password, so it takes no arguments.
set -euo pipefail
source /etc/vfr-forecast-follower/settings            # DIR, OWNER, REPO, COMPOSE
image=vfr-forecast-follower
as_owner() { runuser -u "$OWNER" -- "$@"; }
start() { docker compose --project-directory "$DIR" -p "$image" -f "$COMPOSE" up -d --no-build --force-recreate --wait --wait-timeout 90; }
exec 9> /run/lock/vfr-forecast-follower-update
flock -n 9 || { echo "An update is already running."; exit 1; }

as_owner git -C "$DIR" fetch -q origin main
new=$(as_owner git -C "$DIR" rev-parse origin/main)
for try in $(seq 20); do                               # the checks take about a minute after a push
  checks=$(curl -fsS -m 20 "https://api.github.com/repos/$REPO/commits/$new/check-runs" | python3 -c '
import json, sys
runs = json.load(sys.stdin)["check_runs"]
print("waiting" if not runs or any(r["status"] != "completed" for r in runs)
      else "passed" if all(r["conclusion"] in ("success", "skipped", "neutral") for r in runs) else "failed")')
  [ "$checks" = waiting ] || break
  [ "$try" != 1 ] || echo "Waiting for the checks on GitHub..."
  sleep 15
done
[ "$checks" = passed ] || { echo "Not installed: the checks for ${new:0:7} are $checks. The app was not touched."; exit 1; }

as_owner git -C "$DIR" merge -q --ff-only "$new"
cmp -s "$DIR/compose.yaml" "$COMPOSE" || echo "Note: compose.yaml has changed. Run server/install.sh again to use the new one."
oldest=$(docker image inspect -f '{{.Id}}' "$image:previous" 2>/dev/null || true)
docker tag "$image:latest" "$image:previous"
if docker build -q -t "$image" "$DIR" && start; then
  echo "UPDATED: ${new:0:7} is running."
  [ -z "$oldest" ] || docker image rm "$oldest" > /dev/null 2>&1 || true
else
  docker tag "$image:previous" "$image:latest"
  if start; then echo "FAILED: ${new:0:7} did not start, so the previous version is running."
  else echo "FAILED: ${new:0:7} did not start, and neither did the previous version."; fi
  exit 1
fi
