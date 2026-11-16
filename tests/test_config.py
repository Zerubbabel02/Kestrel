"""Config tests: reading .env, and validating runtime settings."""

from datetime import time
from decimal import Decimal as D

import pytest

from kestrel.config import (
    SETTINGS,
    ConfigError,
    default_settings,
    load_secrets,
    parse_setting,
    setting_text,
)


def write_env(tmp_path, text):
    path = tmp_path / ".env"
    path.write_text(text, encoding="utf-8")
    return path


# --------------------------------------------------------------------------
# Secrets
# --------------------------------------------------------------------------

def test_load_secrets(tmp_path):
    env = write_env(tmp_path, (
        "TG_API_ID=12345\n"
        "TG_API_HASH=abcdef\n"
        "TG_BOT_TOKEN=999:token\n"
        "OWNER_ID=777\n"
        "CHANNEL=@wilson_space\n"
        "LIVE_ENABLED=false\n"
    ))
    secrets = load_secrets(env, environ={})
    assert secrets.tg_api_id == 12345
    assert secrets.tg_api_hash == "abcdef"
    assert secrets.owner_id == 777
    assert secrets.channel == "wilson_space"
    assert secrets.bitunix_api_key == ""
    assert secrets.live_enabled is False


def test_missing_env_file_gives_empty_secrets(tmp_path):
    secrets = load_secrets(tmp_path / "nothing.env", environ={})
    assert secrets.tg_api_id is None
    assert secrets.live_enabled is False
    assert secrets.missing("tg_api_id", "tg_bot_token") == ["TG_API_ID", "TG_BOT_TOKEN"]
    with pytest.raises(ConfigError, match="TG_BOT_TOKEN"):
        secrets.require("tg_bot_token")


def test_environment_variable_wins_over_file(tmp_path):
    env = write_env(tmp_path, "OWNER_ID=1\n")
    assert load_secrets(env, environ={"OWNER_ID": "2"}).owner_id == 2


@pytest.mark.parametrize("written, expected", [
    ("-1001234567890", -1001234567890),
    ("wilson_space", "wilson_space"),
    ("@wilson_space", "wilson_space"),
    ("https://t.me/wilson_space", "wilson_space"),
    ("", None),
])
def test_channel_formats(tmp_path, written, expected):
    env = write_env(tmp_path, f"CHANNEL={written}\n")
    assert load_secrets(env, environ={}).channel == expected


def test_bad_number_in_env_is_reported(tmp_path):
    env = write_env(tmp_path, "OWNER_ID=musa\n")
    with pytest.raises(ConfigError, match="OWNER_ID"):
        load_secrets(env, environ={})


@pytest.mark.parametrize("written, expected", [("true", True), ("TRUE", True), ("false", False), ("", False)])
def test_live_enabled(tmp_path, written, expected):
    env = write_env(tmp_path, f"LIVE_ENABLED={written}\n")
    assert load_secrets(env, environ={}).live_enabled is expected


def test_secrets_never_show_in_repr(tmp_path):
    env = write_env(tmp_path, "TG_BOT_TOKEN=999:very-secret\nBITUNIX_SECRET_KEY=also-secret\n")
    secrets = load_secrets(env, environ={})
    assert "secret" not in repr(secrets)
    assert "secret" not in str(secrets.status())
    assert secrets.status()["TG_BOT_TOKEN"] is True
    assert secrets.status()["TG_API_ID"] is False


# --------------------------------------------------------------------------
# Runtime settings
# --------------------------------------------------------------------------

def test_defaults_match_the_brief():
    defaults = default_settings()
    assert len(defaults) == 27   # the brief's 23, and four added with the risk engine and paper broker
    assert defaults["DEFAULT_LEVERAGE"] == 5
    assert defaults["LIQ_BUFFER_PCT"] == D("10")
    assert defaults["PAPER_BALANCE_USDT"] == D("100")
    assert defaults["PAPER_POLL_SEC"] == 3
    assert defaults["MODE"] == "paper"
    assert defaults["DEFAULT_AMOUNT_USDT"] == D("5")
    assert defaults["MAX_LEVERAGE"] == 5
    assert defaults["DEFAULT_SL_PCT"] == D("20")
    assert defaults["DEFAULT_TP_PCT"] == D("40")
    assert defaults["MAX_TP_PCT"] == D("300")
    assert defaults["PCT_BASIS"] == "margin"
    assert defaults["AUTO_ENABLED"] is False
    assert defaults["AUTO_WINDOW_START"] == time(0, 0)
    assert defaults["AUTO_WINDOW_END"] == time(7, 0)
    assert defaults["TIMEZONE"] == "Africa/Lagos"
    assert defaults["TP_PICK"] == "first"
    assert defaults["PAPER_TAKER_FEE"] == D("0.0006")
    assert defaults["SL_FAIL_ACTION"] == "close"


def test_every_default_survives_a_round_trip():
    for key, value in default_settings().items():
        assert parse_setting(key, setting_text(value)) == (key, value)


@pytest.mark.parametrize("key, text, expected", [
    ("max_leverage", "10", 10),
    ("MAX_LEVERAGE", "0", 0),       # no cap of the owner's: only the pair's maximum
    ("DEFAULT_AMOUNT_USDT", " 7.5 ", D("7.5")),
    ("AUTO_ENABLED", "on", True),
    ("AUTO_ENABLED", "OFF", False),
    ("AUTO_WINDOW_START", "23:30", time(23, 30)),
    ("PCT_BASIS", "PRICE", "price"),
    ("TIMEZONE", "Europe/London", "Europe/London"),
    ("MAX_TP_PCT", "0", D("0")),
])
def test_valid_values(key, text, expected):
    assert parse_setting(key, text) == (key.upper(), expected)


@pytest.mark.parametrize("key, text", [
    ("MAX_LEVERAGE", "-1"),
    ("MAX_LEVERAGE", "201"),
    ("MAX_LEVERAGE", "5.5"),
    ("MAX_LEVERAGE", "lots"),
    ("DEFAULT_AMOUNT_USDT", "0"),
    ("DEFAULT_AMOUNT_USDT", "-5"),
    ("DEFAULT_AMOUNT_USDT", "NaN"),
    ("DEFAULT_SL_PCT", "100"),
    ("AUTO_ENABLED", "maybe"),
    ("AUTO_WINDOW_START", "25:00"),
    ("AUTO_WINDOW_START", "7am"),
    ("PCT_BASIS", "equity"),
    ("TIMEZONE", "Mars/Olympus"),
    ("TIMEZONE", "Africa"),
    ("TP_PICK", "middle"),
    ("PAPER_TAKER_FEE", "0.5"),
    ("PAPER_BALANCE_USDT", "0"),
    ("PAPER_POLL_SEC", "0"),
    ("LIQ_BUFFER_PCT", "100"),
    ("LIQ_BUFFER_PCT", "-1"),
    ("DEFAULT_LEVERAGE", "0"),
    ("SL_FAIL_ACTION", "ignore"),
    ("NOT_A_SETTING", "1"),
])
def test_invalid_values_are_rejected_with_the_key_in_the_message(key, text):
    with pytest.raises(ValueError, match=key):
        parse_setting(key, text)


def test_mode_cannot_be_changed_with_set():
    assert SETTINGS["MODE"].locked
    assert [key for key, setting in SETTINGS.items() if setting.locked] == ["MODE"]
