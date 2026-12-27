#!/bin/bash
# Lets this server keep the app up to date with GitHub by itself. Run once: sudo bash server/install.sh
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run this with sudo."; exit 1; }
dir=$(cd "$(dirname "$0")/.." && pwd)
owner=$(stat -c %U "$dir")
repo=$(runuser -u "$owner" -- git -C "$dir" remote get-url origin | sed -E 's#^.*github\.com[:/]##; s#\.git$##')
[ -f "$dir/.env" ] || { echo "Create .env first, from .env.example."; exit 1; }

# Root's own copies, so that only this script can change what runs as root.
install -d -m 755 /etc/vfr-forecast-follower /var/lib/vfr-forecast-follower
install -m 755 "$dir/server/update.sh" /usr/local/sbin/vfr-forecast-follower-update
install -m 644 "$dir/compose.yaml" /etc/vfr-forecast-follower/compose.yaml
printf 'DIR=%q\nOWNER=%q\nREPO=%q\nCOMPOSE=/etc/vfr-forecast-follower/compose.yaml\nSTATE=/var/lib/vfr-forecast-follower\n' \
  "$dir" "$owner" "$repo" > /etc/vfr-forecast-follower/settings
cat > /etc/systemd/system/vfr-forecast-follower-update.service <<'UNIT'
[Unit]
Description=Update VFR Forecast Follower from GitHub
Wants=network-online.target
After=network-online.target docker.service

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/vfr-forecast-follower-update
TimeoutStartSec=15min
UNIT
cat > /etc/systemd/system/vfr-forecast-follower-update.timer <<'UNIT'
[Unit]
Description=Check for a new VFR Forecast Follower every 2 minutes

[Timer]
OnBootSec=2min
OnUnitInactiveSec=2min

[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable -q --now vfr-forecast-follower-update.timer
systemctl start vfr-forecast-follower-update.service
cat /var/lib/vfr-forecast-follower/status
echo "INSTALLED"
