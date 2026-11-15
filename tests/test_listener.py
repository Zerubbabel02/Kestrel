"""Listener tests: the thin layer between Telethon and the pipeline.

Telegram's user side is played by FakeClient. It has only the methods the
listener may use, all of them for reading: if the listener ever called a
method that sends, joins, reacts or forwards, the test would fail with an
AttributeError. Messages are real Telethon message objects.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from telethon import TelegramClient, errors, events, types
from telethon.sessions import StringSession

from kestrel import listener as listener_module
from kestrel.listener import Listener, ListenerClient, channel_peer, resolve_channel, to_post
from kestrel.pipeline import SIGNAL, Post

START = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)
CHANNEL_ID = -1000000000777   # how Telegram writes the ID of channel 777


def channel_entity(left=False):
    return types.Channel(id=777, title="WILSON SPACE", photo=types.ChatPhotoEmpty(), date=START,
                         broadcast=True, left=left, access_hash=1)


def message(number, text="", *, date=START, edit_date=None, media=False):
    return types.Message(
        id=number, peer_id=types.PeerChannel(777), date=date, message=text, edit_date=edit_date,
        media=types.MessageMediaPhoto() if media else None,
    )


class FakeClient:
    """A Telethon client that can only read, and is told by the test what Telegram does."""

    def __init__(self, entity=None, history=()) -> None:
        self.entity = entity or channel_entity()
        self.history = list(history)            # the channel's messages, oldest first
        self.authorized = True
        self.known = True                       # False: get_entity fails until the chat list was read
        self.handlers: list[tuple] = []
        self.connects = 0
        self.dialogs_read = False
        self.on_reconnect = None
        self.drops: list[BaseException | None] = []   # each wait for a disconnect ends with the next one
        self._connected = False
        self._drop = asyncio.Event()

    def is_connected(self):
        return self._connected

    async def connect(self):
        self.connects += 1
        self._connected = True

    async def disconnect(self):
        self._connected = False
        self._drop.set()

    async def is_user_authorized(self):
        return self.authorized

    async def get_entity(self, peer):
        if not self.known:
            raise ValueError("Could not find the input entity")
        if peer in ("wilsonspace", types.PeerChannel(777), CHANNEL_ID):
            return self.entity
        raise ValueError(f"No user has {peer!r} as username")

    async def get_dialogs(self):
        self.dialogs_read = True
        self.known = True
        return []

    def add_event_handler(self, callback, event):
        self.handlers.append((callback, event))

    async def iter_messages(self, entity, *, min_id=0, reverse=False, limit=None):
        assert entity is self.entity and reverse
        for item in [item for item in self.history if item.id > min_id][:limit]:
            yield item

    async def get_messages(self, entity, *, limit):
        return list(reversed(self.history))[:limit]

    async def run_until_disconnected(self):
        await self._drop.wait()
        self._drop.clear()
        self._connected = False
        if self.drops:
            problem = self.drops.pop(0)
            if problem is not None:
                raise problem

    def lose_connection(self, problem=None):
        self.drops.append(problem)
        self._drop.set()

    # What the tests ask about.

    def handler(self, kind):
        return next(callback for callback, event in self.handlers if isinstance(event, kind))


class FakePipeline:
    """Records what the listener hands over. Catching up asks the listener for the posts, as the real one does."""

    def __init__(self) -> None:
        self.new: list[Post] = []
        self.edited: list[Post] = []
        self.catch_ups = 0
        self.last = 0

    async def new_post(self, post):
        self.new.append(post)
        return SIGNAL

    async def edited_post(self, post):
        self.edited.append(post)
        return "refreshed"

    async def catch_up(self, channel, channel_id):
        assert channel_id == CHANNEL_ID
        self.catch_ups += 1
        posts = await channel.posts_after(self.last)
        self.new += posts
        if posts:
            self.last = posts[-1].message_id
        return [SIGNAL for _ in posts]


class FakeControl:
    def __init__(self) -> None:
        self.channel_name = ""
        self.channel_status = ""
        self.said: list[str] = []

    async def say(self, text, **options):
        self.said.append(text)


def wiring(client=None, channel="wilsonspace"):
    client = client or FakeClient()
    pipeline, control = FakePipeline(), FakeControl()
    return client, pipeline, control, Listener(client, channel, pipeline, control, retry_sec=0)


async def until(condition, tries=200):
    for _ in range(tries):
        if condition():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("it never happened")


# --------------------------------------------------------------------------
# Starting
# --------------------------------------------------------------------------

async def test_it_connects_names_the_channel_catches_up_and_says_so():
    client, pipeline, control, listener = wiring(FakeClient(history=[message(5, "Ake/usdt long")]))
    pipeline.last = 4
    running = asyncio.create_task(listener.run())
    await until(lambda: control.said)

    assert control.channel_name == "WILSON SPACE" and control.channel_status == "watching"
    assert listener.channel_id == CHANNEL_ID
    assert {type(event) for _, event in client.handlers} == {events.NewMessage, events.MessageEdited}
    assert [post.message_id for post in pipeline.new] == [5]
    assert control.said == ["👂 Watching WILSON SPACE. 1 post came in while it was not watching. "
                            "It was a signal, with a LATE card above."]
    await listener.stop()
    await asyncio.wait_for(running, 1)


async def test_with_nothing_missed_it_just_says_it_is_watching():
    client, pipeline, control, listener = wiring()
    running = asyncio.create_task(listener.run())
    await until(lambda: control.said)
    assert control.said == ["👂 Watching WILSON SPACE."]
    await listener.stop()
    await asyncio.wait_for(running, 1)


async def test_without_a_login_it_stops_and_tells_the_owner():
    client = FakeClient()
    client.authorized = False
    _, pipeline, control, listener = wiring(client)
    await asyncio.wait_for(listener.run(), 1)
    assert control.said == ["⚠️ The listener stopped, so the channel is not being read: the listener account "
                            "is not logged in. Run: python -m kestrel login"]
    assert control.channel_status == "stopped" and pipeline.catch_ups == 0


async def test_a_channel_setting_that_leads_nowhere_stops_it():
    _, _, control, listener = wiring(channel="nosuchchannel")
    await asyncio.wait_for(listener.run(), 1)
    assert "CHANNEL in .env (nosuchchannel) does not lead to a channel" in control.said[0]


async def test_a_numeric_channel_id_is_found_through_the_chat_list():
    client = FakeClient()
    client.known = False
    assert await resolve_channel(client, 777) is client.entity
    assert client.dialogs_read


async def test_a_group_or_a_person_is_not_a_channel():
    client = FakeClient(entity=types.User(id=5, first_name="Someone"))
    with pytest.raises(listener_module.ListenerError, match="is not a channel"):
        await resolve_channel(client, "wilsonspace")


@pytest.mark.parametrize("outcomes, text", [
    (["signal"], "1 post came in while it was not watching. It was a signal, with a LATE card above."),
    (["ignored"], "1 post came in while it was not watching. It was not a signal."),
    (["ignored", "update"], "2 posts came in while it was not watching; none of them was a signal."),
    (["signal", "ignored"], "2 posts came in while it was not watching; 1 of them was a signal, "
                            "with a LATE card above."),
    (["signal", "signal", "ignored"], "3 posts came in while it was not watching; 2 of them were signals, "
                                      "with LATE cards above."),
])
def test_what_it_says_about_the_posts_it_caught_up_on(outcomes, text):
    assert listener_module._caught_up(outcomes) == text


def test_every_way_of_writing_a_channel_number_finds_the_channel():
    from telethon import utils
    assert channel_peer(777) == types.PeerChannel(777)
    assert channel_peer(-777) == types.PeerChannel(777)          # as some Telegram apps show it
    assert channel_peer(CHANNEL_ID) == CHANNEL_ID                # -100...: Telethon reads it as a channel
    assert utils.resolve_id(CHANNEL_ID) == (777, types.PeerChannel)
    assert channel_peer(-1001234567890) == -1001234567890
    assert channel_peer("wilsonspace") == "wilsonspace"


async def test_an_account_that_has_not_joined_the_channel_is_warned_about():
    _, _, control, listener = wiring(FakeClient(entity=channel_entity(left=True)))
    running = asyncio.create_task(listener.run())
    await until(lambda: len(control.said) == 2)
    assert control.said[0].startswith("⚠️ The listener account has not joined WILSON SPACE")
    await listener.stop()
    await asyncio.wait_for(running, 1)


# --------------------------------------------------------------------------
# Posts
# --------------------------------------------------------------------------

async def test_new_and_edited_posts_are_handed_to_the_pipeline():
    client, pipeline, control, listener = wiring()
    running = asyncio.create_task(listener.run())
    await until(lambda: control.said)

    await client.handler(events.NewMessage)(SimpleNamespace(message=message(9, "Eth/usdt long")))
    edited_at = START + timedelta(minutes=1)
    await client.handler(events.MessageEdited)(
        SimpleNamespace(message=message(9, "Eth/usdt short", edit_date=edited_at)))

    assert pipeline.new == [Post(CHANNEL_ID, 9, START, "Eth/usdt long")]
    assert pipeline.edited == [Post(CHANNEL_ID, 9, START, "Eth/usdt short", edited_at)]
    await listener.stop()
    await asyncio.wait_for(running, 1)


async def test_a_failure_while_handling_a_post_does_not_stop_the_listener():
    client, pipeline, control, listener = wiring()

    async def broken(post):
        raise RuntimeError("a bug")

    pipeline.new_post = broken
    running = asyncio.create_task(listener.run())
    await until(lambda: control.said)
    await client.handler(events.NewMessage)(SimpleNamespace(message=message(9, "x")))   # no exception escapes
    assert not running.done()
    await listener.stop()
    await asyncio.wait_for(running, 1)


def test_a_picture_with_a_caption_is_read_by_its_caption():
    assert to_post(message(3, "Ake/usdt long", media=True), CHANNEL_ID).text == "Ake/usdt long"
    assert to_post(message(4, media=True), CHANNEL_ID).text == ""


def test_a_service_message_has_no_text():
    service = types.MessageService(id=6, peer_id=types.PeerChannel(777), date=START,
                                   action=types.MessageActionChatEditTitle(title="New name"))
    assert to_post(service, CHANNEL_ID) == Post(CHANNEL_ID, 6, START, "")


async def test_catching_up_reads_only_what_is_newer():
    history = [message(number, f"post {number}") for number in range(1, 8)]
    _, _, _, listener = wiring(FakeClient(history=history))
    await listener._connect()
    assert [post.message_id for post in await listener.posts_after(4)] == [5, 6, 7]
    assert await listener.newest_id() == 7


# --------------------------------------------------------------------------
# Losing the connection
# --------------------------------------------------------------------------

async def test_after_telethon_gives_up_it_connects_again_and_catches_up():
    client, pipeline, control, listener = wiring()
    running = asyncio.create_task(listener.run())
    await until(lambda: control.said)
    client.history.append(message(12, "missed while away"))
    pipeline.last = 11
    client.lose_connection(ConnectionError("network is down"))
    await until(lambda: len(control.said) == 2)

    assert client.connects == 2 and pipeline.catch_ups == 2
    assert [post.message_id for post in pipeline.new] == [12]
    assert control.said[1].startswith("👂 Back on WILSON SPACE after losing the connection. 1 post came in")
    assert control.channel_status == "watching"
    await listener.stop()
    await asyncio.wait_for(running, 1)


async def test_when_telethon_reconnects_by_itself_the_missed_posts_are_fetched():
    client, pipeline, control, listener = wiring()
    running = asyncio.create_task(listener.run())
    await until(lambda: control.said)
    client.history.append(message(20, "missed during a short drop"))
    pipeline.last = 19
    await client.on_reconnect()
    assert [post.message_id for post in pipeline.new] == [20]
    await listener.stop()
    await asyncio.wait_for(running, 1)


async def test_when_telegram_logs_the_account_out_it_stops_and_says_what_to_do():
    client, pipeline, control, listener = wiring()
    running = asyncio.create_task(listener.run())
    await until(lambda: control.said)
    client.lose_connection(errors.AuthKeyUnregisteredError(request=None))
    await asyncio.wait_for(running, 1)
    assert "Telegram logged the listener account out" in control.said[-1]
    assert "python -m kestrel login" in control.said[-1]


# --------------------------------------------------------------------------
# The real Telethon client
# --------------------------------------------------------------------------

async def test_telethon_still_calls_the_method_the_reconnect_hook_relies_on(monkeypatch):
    # The hook overrides a method Telethon does not document. If a new Telethon
    # renames it, catching up after a short drop would quietly stop: this fails first.
    assert hasattr(TelegramClient, "_handle_auto_reconnect")
    client = ListenerClient(StringSession(), 1, "0" * 32)
    assert client._sender._auto_reconnect_callback.__func__ is ListenerClient._handle_auto_reconnect

    async def nothing(self):
        pass

    monkeypatch.setattr(TelegramClient, "_handle_auto_reconnect", nothing)
    called = []

    async def note():
        called.append(True)

    client.on_reconnect = note
    await client._handle_auto_reconnect()
    assert called == [True]


def test_the_session_file_is_closed_to_other_users_on_linux(tmp_path, monkeypatch):
    session = tmp_path / "kestrel_listener.session"
    session.write_text("secret")
    changed = []
    monkeypatch.setattr(listener_module.os, "name", "posix")
    monkeypatch.setattr(listener_module.os, "chmod", lambda path, mode: changed.append((path, mode)))
    listener_module.protect_session(session)
    assert changed == [(session, 0o600)]
