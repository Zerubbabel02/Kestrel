"""The listener: reads the signal channel as a Telegram user account. Read-only.

A normal Telegram bot cannot read a channel it does not run, so the listener
logs in as a Telegram user (the account that joined the channel), through
Telethon. It only ever reads. It never sends, joins, reacts or forwards, and
nothing in this file calls a method that would.

* New posts arrive as events, the moment the channel publishes them. There is
  no polling.
* Edited posts arrive as events too.
* After a start, and after every reconnect, the posts missed meanwhile are
  fetched: everything newer than the last post handled. Telethon reconnects by
  itself after a short drop, but it does not fetch what was missed (that is a
  TODO in its own code), so the listener does it.
* If Telethon gives up reconnecting, the listener waits RETRY_SEC seconds and
  starts again, for as long as the bot runs.

What happens to each post is decided in `pipeline.py`.

Logging in is a separate step, done once by hand: python -m kestrel login.
It saves a session file, which is as good as the account's password: whoever
has the file can use the account. It is never committed to git.
"""

from __future__ import annotations

import asyncio
import logging
import os
from html import escape
from pathlib import Path

from telethon import TelegramClient, errors, events, types, utils

from . import config
from .pipeline import SIGNAL, Pipeline, Post

log = logging.getLogger(__name__)

RETRY_SEC = 30           # wait before connecting again after Telethon gave up
CATCH_UP_LIMIT = 500     # at most this many missed posts are fetched in one go
TELETHON_RETRIES = 5     # Telethon's own tries to reconnect after a drop, RETRY_DELAY_SEC apart
RETRY_DELAY_SEC = 5
MARKED_CHANNEL = -10**12  # numbers at or below this are channel IDs written with -100 in front


class ListenerError(Exception):
    """The listener cannot work until the owner does something: log in, or fix CHANNEL."""


class ListenerClient(TelegramClient):
    """Telethon's client, with one addition: it says when it has reconnected by itself."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.on_reconnect = None   # an async function to call after Telethon reconnected

    async def _handle_auto_reconnect(self) -> None:
        # Telethon calls this method after it reconnects on its own. It is not a
        # public hook, so tests/test_listener.py checks that Telethon still has it.
        await super()._handle_auto_reconnect()
        if self.on_reconnect is not None:
            await self.on_reconnect()


def make_client(api_id: int, api_hash: str, session: Path | None = None) -> ListenerClient:
    """The Telegram user client, logged in with the saved session file (if there is one)."""
    return ListenerClient(
        str(session or config.SESSION_FILE), api_id, api_hash,
        connection_retries=TELETHON_RETRIES, retry_delay=RETRY_DELAY_SEC,
        device_model="Kestrel listener",   # how it shows in the account's list of devices
    )


def protect_session(session: Path | None = None) -> None:
    """Let only this user read the session file.

    On Linux (the server) that is the file mode 600. On Windows a file in
    the user's own folders is already closed to other users, so nothing is
    changed there.
    """
    session = session or config.SESSION_FILE
    if os.name == "posix" and session.exists():
        os.chmod(session, 0o600)


def channel_peer(channel: int | str):
    """What Telethon needs to find the channel.

    A channel's number is written in several ways: -1001234567890 (how bots
    and Telethon write it), or 1234567890 and -1234567890 (how some Telegram
    apps show it). Telethon would take the last one for a small group, but
    CHANNEL is always a channel, so every form is read as one.
    """
    if isinstance(channel, int):
        if channel <= MARKED_CHANNEL:
            return channel                       # already -100...: Telethon reads it as a channel
        return types.PeerChannel(abs(channel))
    return channel


async def resolve_channel(client: TelegramClient, channel: int | str):
    """Find the channel. Raises ListenerError when CHANNEL does not lead to one."""
    peer = channel_peer(channel)
    try:
        try:
            entity = await client.get_entity(peer)
        except ValueError:
            # A numeric ID Telethon has not met yet. Reading the list of chats
            # (only reading it) teaches it every channel the account has joined.
            await client.get_dialogs()
            entity = await client.get_entity(peer)
    except (ValueError, errors.RPCError) as error:
        raise ListenerError(f"CHANNEL in .env ({channel}) does not lead to a channel: {error}") from None
    if not isinstance(entity, types.Channel):
        raise ListenerError(f"CHANNEL in .env ({channel}) is not a channel")
    return entity


def to_post(message, channel_id: int) -> Post:
    """A Telethon message as a `Post`. A picture's caption counts as its text."""
    return Post(
        channel_id=channel_id,
        message_id=message.id,
        posted_at=message.date,
        text=getattr(message, "message", None) or "",   # a service message has none
        edited_at=getattr(message, "edit_date", None),
    )


class Listener:
    def __init__(self, client: TelegramClient, channel: int | str, pipeline: Pipeline, control, *,
                 retry_sec: float = RETRY_SEC) -> None:
        self._client = client
        self._channel = channel
        self._pipeline = pipeline
        self._control = control
        self._retry_sec = retry_sec
        self._entity = None
        self._stopping = False
        self.channel_id: int | None = None   # Telegram's ID for the channel, e.g. -1001234567890
        client.on_reconnect = self._reconnected

    # ----------------------------------------------------------------------
    # Running
    # ----------------------------------------------------------------------

    async def run(self) -> None:
        """Watch the channel until stopped. Connects again by itself when the connection is lost."""
        first = True
        while not self._stopping:
            try:
                await self._connect()
                self._status("watching")
                outcomes = await self._pipeline.catch_up(self, self.channel_id)
                await self._say_connected(outcomes, first)
                first = False
                await self._client.run_until_disconnected()
                if self._stopping:
                    return
                problem = "the connection was closed"
            except ListenerError as error:
                self._status("stopped")
                log.error("The listener stopped: %s", error)
                await self._tell(f"⚠️ The listener stopped, so the channel is not being read: {error}")
                return
            except errors.RPCError as error:
                if isinstance(error, (errors.AuthKeyError, errors.UnauthorizedError)):
                    self._status("stopped")
                    log.error("Telegram logged the listener out: %s", error)
                    await self._tell("⚠️ Telegram logged the listener account out, so the channel is not being "
                                     "read. Run <code>python -m kestrel login</code> and start the bot again.")
                    return
                problem = f"Telegram said: {error}"
            except (OSError, ConnectionError, asyncio.TimeoutError) as error:
                problem = f"{type(error).__name__}: {error}"
            if self._stopping:
                return
            log.warning("Lost the channel (%s). Trying again in %d s.", problem, self._retry_sec)
            if not first:
                self._status("connection lost, reconnecting")
            await asyncio.sleep(self._retry_sec)

    async def stop(self) -> None:
        self._stopping = True
        try:
            await self._client.disconnect()
        except Exception:   # it may never have connected
            log.debug("Disconnecting the listener failed", exc_info=True)

    async def _connect(self) -> None:
        if not self._client.is_connected():
            await self._client.connect()
        if not await self._client.is_user_authorized():
            raise ListenerError("the listener account is not logged in. Run: python -m kestrel login")
        if self._entity is not None:
            return
        entity = await resolve_channel(self._client, self._channel)
        self._entity = entity
        self.channel_id = utils.get_peer_id(entity)
        self._control.channel_name = entity.title
        # For the link to each post on a card. A private channel has no username; its link uses the ID.
        self._control.channel_username = getattr(entity, "username", None) or ""
        self._client.add_event_handler(self._on_new, events.NewMessage(chats=entity))
        self._client.add_event_handler(self._on_edit, events.MessageEdited(chats=entity))
        log.info("Listening to %s (%d)", entity.title, self.channel_id)
        if getattr(entity, "left", False):
            await self._tell(f"⚠️ The listener account has not joined {_escape(entity.title)}, so new posts do "
                             "not reach it. Join the channel in the Telegram app with that account. "
                             "The bot never joins by itself.")

    async def _say_connected(self, outcomes: list[str], first: bool) -> None:
        caught_up = f" {_caught_up(outcomes)}" if outcomes else ""
        title = _escape(self._control.channel_name)
        if first:
            await self._tell(f"👂 Watching {title}.{caught_up}")
        else:
            await self._tell(f"👂 Back on {title} after losing the connection.{caught_up}")

    # ----------------------------------------------------------------------
    # What the pipeline asks for, to catch up
    # ----------------------------------------------------------------------

    async def posts_after(self, message_id: int) -> list[Post]:
        posts = [to_post(message, self.channel_id) async for message in self._client.iter_messages(
            self._entity, min_id=message_id, reverse=True, limit=CATCH_UP_LIMIT)]
        if len(posts) == CATCH_UP_LIMIT:
            log.warning("Fetched the first %d missed posts only; the rest come at the next catch-up", CATCH_UP_LIMIT)
        return posts

    async def newest_id(self) -> int | None:
        messages = await self._client.get_messages(self._entity, limit=1)
        return messages[0].id if messages else None

    # ----------------------------------------------------------------------
    # Events
    # ----------------------------------------------------------------------

    async def _on_new(self, event) -> None:
        try:
            await self._pipeline.new_post(to_post(event.message, self.channel_id))
        except Exception:
            log.exception("Handling a new channel post failed")

    async def _on_edit(self, event) -> None:
        try:
            await self._pipeline.edited_post(to_post(event.message, self.channel_id))
        except Exception:
            log.exception("Handling an edited channel post failed")

    async def _reconnected(self) -> None:
        """Telethon reconnected by itself after a short drop: fetch what was missed."""
        if self._entity is None:
            return
        log.info("Telegram reconnected; catching up on missed posts")
        try:
            outcomes = await self._pipeline.catch_up(self, self.channel_id)
            if outcomes:
                await self._say_connected(outcomes, first=False)
        except Exception:
            log.exception("Catching up after a reconnect failed; it is tried again at the next one")

    # ----------------------------------------------------------------------

    def _status(self, text: str) -> None:
        self._control.channel_status = text

    async def _tell(self, text: str) -> None:
        try:
            await self._control.say(text)
        except Exception as error:   # the owner's chat is not reachable either; the log has it
            log.warning("Could not message the owner: %s", error)


def _escape(text: str) -> str:
    return escape(text or "the signal channel")


def _caught_up(outcomes: list[str]) -> str:
    """'3 posts came in while it was not watching; 1 of them was a signal, with a LATE card above.'"""
    posts, signals = len(outcomes), outcomes.count(SIGNAL)
    if posts == 1:
        return ("1 post came in while it was not watching. It was a signal, with a LATE card above."
                if signals else "1 post came in while it was not watching. It was not a signal.")
    text = f"{posts} posts came in while it was not watching; "
    if signals == 0:
        return text + "none of them was a signal."
    if signals == 1:
        return text + "1 of them was a signal, with a LATE card above."
    return text + f"{signals} of them were signals, with LATE cards above."
