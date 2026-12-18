#!/bin/bash
# Grant's independent read-only exporter on Beep's host. Never source app secrets.
set -euo pipefail
umask 077
base=/srv/beep/grant-export
cd /srv/beep/app
exec 9>"$base/publish.lock"
flock -n 9 || exit 1
PYTHONPATH=/srv/beep/app /srv/beep/venv/bin/python -B "$base/grant_feed.py" export |
    /usr/bin/ssh -F /dev/null -T -a -x -o BatchMode=yes -o IdentitiesOnly=yes \
        -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$base/known_hosts" \
        -o GlobalKnownHostsFile=/dev/null -o ConnectTimeout=10 -o ServerAliveInterval=10 \
        -o ServerAliveCountMax=2 -i "$base/publish" grantwatch@143.110.134.172
