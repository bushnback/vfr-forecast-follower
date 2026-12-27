#!/bin/bash
# Lets the owner of this folder update and restart the app without a password. Run once: sudo bash server/install.sh
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run this with sudo."; exit 1; }
dir=$(cd "$(dirname "$0")/.." && pwd)
owner=$(stat -c %U "$dir")
repo=$(runuser -u "$owner" -- git -C "$dir" remote get-url origin | sed -E 's#^.*github\.com[:/]##; s#\.git$##')
command=/usr/local/sbin/vfr-forecast-follower-update

# Root's own copies, so that nothing else can change what runs as root.
install -d -m 755 /etc/vfr-forecast-follower
install -m 755 "$dir/server/update.sh" "$command"
install -m 644 "$dir/compose.yaml" /etc/vfr-forecast-follower/compose.yaml
printf 'DIR=%q\nOWNER=%q\nREPO=%q\nCOMPOSE=/etc/vfr-forecast-follower/compose.yaml\n' "$dir" "$owner" "$repo" > /etc/vfr-forecast-follower/settings

# No password for this one command, and only without arguments.
rule=$(mktemp)
echo "$owner ALL=(root) NOPASSWD: $command \"\"" > "$rule"
visudo -cqf "$rule"
install -m 440 "$rule" /etc/sudoers.d/vfr-forecast-follower
rm "$rule"
"$command"
echo "INSTALLED"
