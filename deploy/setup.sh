#!/usr/bin/env bash
# Set Kestrel up on an Ubuntu server, once. DEPLOY.md says when to run it.
#
#   cd ~/Kestrel
#   bash deploy/setup.sh
#
# It installs Python and git, makes the virtual environment, installs the
# libraries, closes the secret files to other users and installs the systemd
# service. It does NOT start the bot: the copy on the laptop must be stopped
# first. It is safe to run again.

set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_AS="$(id -un)"
UNIT=/etc/systemd/system/kestrel.service

say() { printf '\n== %s\n' "$*"; }

if [ "$(id -u)" -eq 0 ]; then
    echo "Run this as your normal user (for example ubuntu), not as root and not with sudo."
    echo "It asks for sudo itself where it needs to."
    exit 1
fi
case "$DIR" in
    *" "*) echo "The project folder has a space in its name ($DIR). Move it to a folder without one."; exit 1 ;;
esac
if ! command -v systemctl >/dev/null; then
    echo "This server has no systemd. DEPLOY.md, \"Other places to run it\", lists the other ways to run the bot."
    exit 1
fi

say "Installing Python and git (sudo may ask for your password)"
sudo apt-get update -q
sudo apt-get install -y -q python3 python3-venv python3-pip git

if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    echo "Kestrel needs Python 3.11 or newer; this server has $(python3 --version). Use Ubuntu 24.04 or newer."
    exit 1
fi

say "Making the virtual environment in $DIR/.venv"
cd "$DIR"
[ -x .venv/bin/python ] || python3 -m venv .venv
.venv/bin/python -m pip install -q --upgrade pip
.venv/bin/python -m pip install -q -r requirements.txt

say "Closing the secret files to other users"
for secret in .env kestrel_listener.session kestrel.db; do
    if [ -e "$secret" ]; then
        chmod 600 "$secret"
        echo "  $secret: only $RUN_AS can read it"
    else
        echo "  $secret: not here yet (DEPLOY.md, step 7, copies it over)"
    fi
done
mkdir -p logs backups
chmod 700 logs backups

say "Installing the service as $UNIT"
sed -e "s|@USER@|$RUN_AS|g" -e "s|@DIR@|$DIR|g" deploy/kestrel.service | sudo tee "$UNIT" >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable kestrel >/dev/null
echo "  installed and switched on for every boot, but not started"

say "Done"
echo "Next, in DEPLOY.md: stop the bot on the laptop, copy the files over, then"
echo "  .venv/bin/python -m kestrel check"
echo "  sudo systemctl start kestrel"
