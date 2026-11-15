#!/usr/bin/env bash
# Bring the server's copy of Kestrel up to date with GitHub and restart it.
#
#   cd ~/Kestrel
#   bash deploy/update.sh
#
# Run it after a new milestone has been committed and pushed. It backs the
# database up first, because new code may change the database when it starts.

set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$DIR"

say() { printf '\n== %s\n' "$*"; }

say "Backing up the database"
if [ -e kestrel.db ]; then
    .venv/bin/python -m kestrel backup
else
    echo "  no database yet, nothing to back up"
fi

say "Fetching the new code"
before="$(git rev-parse --short HEAD)"
git pull --ff-only
after="$(git rev-parse --short HEAD)"
if [ "$before" = "$after" ]; then
    echo "  already up to date ($after)"
else
    git log --oneline "$before..$after"
fi

say "Installing any new libraries"
.venv/bin/python -m pip install -q -r requirements.txt

# A new version of the service file is only picked up by running setup.sh again.
if ! sed -e "s|@USER@|$(id -un)|g" -e "s|@DIR@|$DIR|g" deploy/kestrel.service \
        | cmp -s - /etc/systemd/system/kestrel.service; then
    echo
    echo "Note: deploy/kestrel.service has changed. Run  bash deploy/setup.sh  to install it."
fi

say "Restarting the bot"
sudo systemctl restart kestrel
sleep 5
systemctl status kestrel --no-pager --lines=10 || true
