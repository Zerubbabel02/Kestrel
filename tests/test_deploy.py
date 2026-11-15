"""The server files in deploy/: the systemd service and the two scripts.

They run on Linux only, so these tests read them rather than run them.
The service itself is first tried on the server (DEPLOY.md, step 7).
"""

import os
import subprocess
from pathlib import Path

import pytest

import kestrel.main as cli
from kestrel import config

DEPLOY = config.ROOT / "deploy"
SCRIPTS = [DEPLOY / "setup.sh", DEPLOY / "update.sh"]


def service(user="ubuntu", folder="/home/ubuntu/Kestrel") -> dict[str, list[str]]:
    """The service file as setup.sh installs it, as {key: [values]}."""
    text = (DEPLOY / "kestrel.service").read_text(encoding="utf-8")
    text = text.replace("@USER@", user).replace("@DIR@", folder)
    keys: dict[str, list[str]] = {}
    for line in text.splitlines():
        if line and not line.startswith(("#", "[")):
            key, _, value = line.partition("=")
            keys.setdefault(key, []).append(value)
    return keys


def test_the_service_runs_the_bot_from_the_project_folder():
    keys = service()
    assert keys["User"] == ["ubuntu"]
    assert keys["WorkingDirectory"] == ["/home/ubuntu/Kestrel"]
    assert keys["ExecStart"] == ["/home/ubuntu/Kestrel/.venv/bin/python -m kestrel run"]
    assert keys["ReadWritePaths"] == ["/home/ubuntu/Kestrel"]    # the database, logs and session live there


def test_the_service_restarts_the_bot_unless_env_must_be_fixed():
    keys = service()
    assert keys["Restart"] == ["always"]
    assert keys["StartLimitIntervalSec"] == ["0"]
    assert keys["RestartPreventExitStatus"] == [str(cli.FIX_FIRST)]


def test_the_service_has_no_placeholder_left_and_no_secret():
    text = (DEPLOY / "kestrel.service").read_text(encoding="utf-8")
    assert "@" not in text.replace("@USER@", "").replace("@DIR@", "")
    for key in service():
        assert not key.startswith(("TG_", "BITUNIX_", "OWNER")), "secrets belong in .env, not in the service"


def test_the_server_files_keep_linux_line_endings():
    rules = (config.ROOT / ".gitattributes").read_text(encoding="utf-8")
    assert "*.sh text eol=lf" in rules
    assert "deploy/kestrel.service text eol=lf" in rules


def test_the_scripts_stop_at_the_first_error():
    for script in SCRIPTS:
        assert "set -euo pipefail" in script.read_text(encoding="utf-8"), script.name


def test_setup_installs_the_service_but_does_not_start_it():
    # Starting is a step of its own: the copy on the laptop must be stopped first,
    # or two copies share one Telegram login.
    text = (DEPLOY / "setup.sh").read_text(encoding="utf-8")
    assert "systemctl enable kestrel" in text
    assert "systemctl start" not in text.replace('echo "  sudo systemctl start kestrel"', "")


def test_update_backs_the_database_up_before_restarting():
    text = (DEPLOY / "update.sh").read_text(encoding="utf-8")
    assert text.index("kestrel backup") < text.index("git pull") < text.index("systemctl restart")


@pytest.mark.skipif(os.name != "posix", reason="bash is checked on the server")
@pytest.mark.parametrize("script", SCRIPTS, ids=lambda path: path.name)
def test_the_scripts_are_valid_bash(script: Path):
    subprocess.run(["bash", "-n", str(script)], check=True)
