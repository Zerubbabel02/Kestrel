"""Shared test setup."""

import asyncio
import html
import inspect
import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

import httpx
import pytest
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import (
    AnswerCallbackQuery,
    DeleteMessage,
    EditMessageCaption,
    EditMessageMedia,
    EditMessageReplyMarkup,
    EditMessageText,
    GetMe,
    SendDocument,
    SendMessage,
    SendPhoto,
)
from aiogram.types import Chat, Message, User

from kestrel import market as market_module
from kestrel.config import default_settings

SAMPLES = Path(__file__).parent / "samples"
FIXTURES = Path(__file__).parent / "fixtures" / "bitunix"


def pytest_pyfunc_call(pyfuncitem):
    """Let a test be written as `async def test_...`: run it inside an event loop.

    This is the small part of the pytest-asyncio plugin that these tests need,
    which saves installing the plugin.
    """
    if not inspect.iscoroutinefunction(pyfuncitem.obj):
        return None
    arguments = {name: pyfuncitem.funcargs[name] for name in pyfuncitem._fixtureinfo.argnames}
    asyncio.run(pyfuncitem.obj(**arguments))
    return True


@pytest.fixture
def sample():
    """Load a real channel post from tests/samples/ by file name."""
    def load(name: str) -> str:
        return (SAMPLES / name).read_text(encoding="utf-8")
    return load


def recorded(name: str):
    """The `data` part of a Bitunix answer recorded in tests/fixtures/bitunix/."""
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))["data"]


def settings_with(**changes):
    """The default settings, with some of them changed."""
    settings = default_settings()
    for key, value in changes.items():
        assert key in settings, key
        settings[key] = value
    return settings


class Clock:
    """A clock the test moves by hand."""

    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **amount) -> None:
        self.now += timedelta(**amount)


class FakeBitunix:
    """Stands in for fapi.bitunix.com, so no test touches the network.

    It starts out answering with the real responses recorded on 2026-11-14 in
    tests/fixtures/bitunix/, and it behaves like the real API where that
    matters: candles come newest first and at most 200 at a time, and one
    unknown pair makes a whole price request fail.

    Tests move the market by changing `prices` and `candles`, and read
    `requests` to see what was asked for.
    """

    def __init__(self) -> None:
        self.pairs: list[dict] = recorded("trading_pairs.json")
        self.prices: dict[str, str] = {row["symbol"]: row["lastPrice"] for row in recorded("tickers.json")}
        self.tiers: dict[str, list[dict]] = {
            path.stem.removeprefix("tiers_"): recorded(path.name) for path in FIXTURES.glob("tiers_*.json")
        }
        self.candles: dict[str, list[dict]] = {}
        self.requests: list[tuple[str, dict]] = []
        self.failures: list = []   # each request takes the next one: an HTTP status, or an exception to raise

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self._answer), base_url=market_module.BASE_URL)

    def count(self, path: str) -> int:
        return sum(1 for asked, _ in self.requests if asked == path)

    def add_candle(self, symbol: str, start: datetime, low, high, open=None, close=None) -> None:
        """Add a one-minute candle beginning at `start`."""
        self.candles.setdefault(symbol, []).append({
            "time": str(int(start.timestamp() * 1000)),
            "open": str(open if open is not None else low),
            "high": str(high),
            "low": str(low),
            "close": str(close if close is not None else high),
        })

    def _answer(self, request: httpx.Request) -> httpx.Response:
        path, params = request.url.path, dict(request.url.params)
        self.requests.append((path, params))
        if self.failures:
            failure = self.failures.pop(0)
            if isinstance(failure, Exception):
                raise failure
            return httpx.Response(failure, text="trouble")

        if path == market_module.PAIRS_PATH:
            return self._ok(self.pairs)
        if path == market_module.TICKERS_PATH:
            wanted = params["symbols"].split(",") if params.get("symbols") else list(self.prices)
            if any(symbol not in self.prices for symbol in wanted):
                return self._unknown_pair()
            return self._ok([
                {"symbol": symbol, "lastPrice": str(self.prices[symbol]), "markPrice": str(self.prices[symbol])}
                for symbol in wanted
            ])
        if path == market_module.TIERS_PATH:
            if params.get("symbol") not in self.tiers:
                return self._unknown_pair()
            return self._ok(self.tiers[params["symbol"]])
        if path == market_module.KLINE_PATH:
            rows = self.candles.get(params["symbol"], [])
            if params.get("interval") == "1h":
                rows = self._hours(rows)
            elif params.get("interval") != "1m":
                rows = []   # like the real API: an interval it does not know gets an empty answer
            if "endTime" in params:
                rows = [row for row in rows if int(row["time"]) < int(params["endTime"])]
            rows = sorted(rows, key=lambda row: int(row["time"]), reverse=True)
            return self._ok(rows[:int(params.get("limit", 100))])
        return httpx.Response(404, text="no such path")

    @staticmethod
    def _hours(minutes: list[dict]) -> list[dict]:
        """One-hour candles made from the one-minute ones, as Bitunix would serve them."""
        hours: dict[int, list[dict]] = {}
        for row in sorted(minutes, key=lambda row: int(row["time"])):
            hours.setdefault(int(row["time"]) // 3_600_000 * 3_600_000, []).append(row)
        return [
            {"time": str(start), "open": rows[0]["open"], "close": rows[-1]["close"],
             "high": str(max(D(row["high"]) for row in rows)), "low": str(min(D(row["low"]) for row in rows))}
            for start, rows in hours.items()
        ]

    def kline_intervals(self) -> list[str]:
        """The interval of every candle request so far, in order."""
        return [params.get("interval") for path, params in self.requests if path == market_module.KLINE_PATH]

    @staticmethod
    def _ok(data) -> httpx.Response:
        return httpx.Response(200, json={"code": 0, "data": data, "msg": "Success"})

    @staticmethod
    def _unknown_pair() -> httpx.Response:
        return httpx.Response(200, json={
            "code": market_module.UNKNOWN_SYMBOL, "data": None, "msg": "this Futures is not allowed to trade.",
        })


@pytest.fixture
def bitunix():
    return FakeBitunix()


_TELEGRAM_TAGS = {"b", "i", "u", "s", "code", "pre", "blockquote", "a"}
_TAG = re.compile(r'<(/?)([a-z-]+)((?: [a-z-]+(?:="[^"<>]*")?)*)>')
_ENTITY = re.compile(r"&(?:lt|gt|amp|quot|#\d+|#x[0-9a-fA-F]+);")
_ANY_TAG = re.compile(r"<[^>]+>")


def check_telegram_html(text: str) -> None:
    """Fail the way Telegram would on text it cannot parse ("can't parse entities").

    Telegram's HTML is strict: only a few tags, each one closed in order, and
    every other "<" or "&" written as an entity. A link needs its href, and a
    quote may be "expandable"; no other tag takes anything. The real Telegram
    refuses a message that breaks this, so the fake one must not let it through.
    """
    open_tags = []
    for closing, name, attributes in _TAG.findall(text):
        assert name in _TELEGRAM_TAGS, f"Telegram does not know <{name}>: {text!r}"
        if not closing:
            if name == "a":
                assert attributes.startswith(' href="'), f"a link without its href: {text!r}"
            elif name == "blockquote":
                assert attributes in ("", " expandable"), f"<blockquote{attributes}>: {text!r}"
            else:
                assert attributes == "", f"<{name}{attributes}> takes nothing: {text!r}"
            open_tags.append(name)
        else:
            assert open_tags and open_tags.pop() == name, f"</{name}> closes nothing: {text!r}"
    assert not open_tags, f"<{open_tags[-1]}> is never closed: {text!r}"
    rest = _ENTITY.sub("", _TAG.sub("", text))
    assert "<" not in rest and "&" not in rest, f"a bare < or & in: {text!r}"


def shown_length(text: str) -> int:
    """How long Telegram counts a text: without its tags, entities read, in UTF-16 units."""
    return len(html.unescape(_ANY_TAG.sub("", text)).encode("utf-16-le")) // 2


class FakeTelegram(BaseSession):
    """Stands in for Telegram, so no test needs a bot token or the network.

    The control bot is given this instead of a real connection. It records
    every call the bot makes and keeps each message as the owner would see it
    now: its latest text (or caption), its buttons, and its picture if it is a
    photo. Like Telegram, it refuses text that is not valid Telegram HTML, a
    caption over 1024 characters, a text over 4096, and button data longer
    than 64 bytes. With `refuse_photos` set it refuses every photo, the way a
    failed upload would.
    """

    def __init__(self) -> None:
        super().__init__()
        self.calls: list = []                 # every Telegram method the bot called, in order
        self.messages: dict[int, dict] = {}   # message ID -> {"text", "buttons", "reply_to", "photo"}
        self.sent: list[int] = []             # IDs of the messages the bot sent and has not deleted, oldest first
        self.failures: list[Exception] = []   # each call raises the next one, until the list is empty
        self.refuse_photos = False
        self._next_id = 1000

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if self.failures:
            raise self.failures.pop(0)
        if isinstance(method, GetMe):
            return User(id=bot.id, is_bot=True, first_name="Kestrel", username="kestrel_test_bot")
        if isinstance(method, (SendPhoto, EditMessageMedia)) and self.refuse_photos:
            raise TelegramBadRequest(method=method, message="Bad Request: IMAGE_PROCESS_FAILED")
        text, limit = self._text(method)
        if text is not None:
            check_telegram_html(text)
            assert shown_length(text) <= limit, f"too long for Telegram ({shown_length(text)} > {limit})"
        markup = getattr(method, "reply_markup", None)
        for row in self._buttons(markup):
            assert all(len(data.encode()) <= 64 for _, data in row), "button data over 64 bytes"
        if isinstance(method, AnswerCallbackQuery):
            assert len(method.text or "") <= 200, "a pop-up may be 200 characters at most"
        if isinstance(method, (SendMessage, SendDocument, SendPhoto)):
            self._next_id += 1
            reply = method.reply_parameters
            self.messages[self._next_id] = {
                "text": text or "",
                "buttons": self._buttons(markup),
                "reply_to": reply.message_id if reply else None,
                "photo": method.photo.data if isinstance(method, SendPhoto) else None,
            }
            self.sent.append(self._next_id)
            return self._message(self._next_id, method.chat_id)
        if isinstance(method, (EditMessageText, EditMessageCaption, EditMessageMedia, EditMessageReplyMarkup)):
            shown = self._shown(method)
            changed = {"buttons": self._buttons(markup)}
            if not isinstance(method, EditMessageReplyMarkup):
                changed["text"] = text
            if isinstance(method, EditMessageMedia):
                changed["photo"] = method.media.media.data
            elif isinstance(method, (EditMessageText, EditMessageCaption)):
                kind = "text" if isinstance(method, EditMessageText) else "caption"
                assert (shown["photo"] is None) == (kind == "text"), f"edited the {kind} of the wrong kind of message"
            if all(shown.get(key) == value for key, value in changed.items()):
                raise TelegramBadRequest(method=method, message="Bad Request: message is not modified")
            shown.update(changed)
            return self._message(method.message_id, method.chat_id)
        if isinstance(method, DeleteMessage):
            self._shown(method)
            del self.messages[method.message_id]
            self.sent.remove(method.message_id)
            return True
        return True

    @staticmethod
    def _text(method) -> tuple[str | None, int]:
        """The text a method sends or sets, and Telegram's limit for it."""
        if isinstance(method, (SendMessage, EditMessageText)):
            return method.text, 4096
        if isinstance(method, (SendPhoto, SendDocument, EditMessageCaption)):
            return method.caption or "", 1024
        if isinstance(method, EditMessageMedia):
            return method.media.caption or "", 1024
        return None, 0

    def _shown(self, method) -> dict:
        if method.message_id not in self.messages:
            raise TelegramBadRequest(method=method, message="Bad Request: message to edit not found")
        return self.messages[method.message_id]

    async def stream_content(self, *args, **kwargs):
        yield b""

    async def close(self) -> None:
        pass

    @staticmethod
    def _message(message_id: int, chat_id: int) -> Message:
        return Message(message_id=message_id, date=datetime.now(timezone.utc),
                       chat=Chat(id=chat_id, type="private"))

    @staticmethod
    def _buttons(markup) -> list[list[tuple[str, str]]]:
        """The rows of buttons as (label, data) pairs. No markup means no buttons."""
        if markup is None:
            return []
        return [[(button.text, button.callback_data) for button in row] for row in markup.inline_keyboard]

    # What the tests ask about.

    def count(self, kind) -> int:
        return sum(1 for call in self.calls if isinstance(call, kind))

    @property
    def texts(self) -> list[str]:
        """The current text of every message the bot sent, oldest first."""
        return [self.messages[message_id]["text"] for message_id in self.sent]

    @property
    def last(self) -> str:
        return self.texts[-1]

    def labels(self, message_id: int) -> list[list[str]]:
        return [[label for label, _ in row] for row in self.messages[message_id]["buttons"]]

    def data(self, message_id: int, label: str) -> str:
        """What tapping the button with this label sends back to the bot."""
        for row in self.messages[message_id]["buttons"]:
            for text, data in row:
                if label in text:
                    return data
        raise AssertionError(f"no button {label!r} on message {message_id}: {self.labels(message_id)}")

    @property
    def alerts(self) -> list[str]:
        """The text of every answer to a button tap, pop-ups and quiet ones alike."""
        return [call.text or "" for call in self.calls if isinstance(call, AnswerCallbackQuery)]

    @property
    def documents(self) -> list[tuple[str, str]]:
        """Each file the bot sent, as (file name, contents)."""
        return [(call.document.filename, call.document.data.decode("utf-8-sig"))
                for call in self.calls if isinstance(call, SendDocument)]


@pytest.fixture(autouse=True)
def no_waiting_between_retries(monkeypatch):
    monkeypatch.setattr(market_module, "RETRY_WAIT_SEC", 0)
