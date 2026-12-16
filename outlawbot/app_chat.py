"""The Outlaws app's guild chat, linked to /g through #in-game-chat.

Today the app only reads: the game's own Discord guild chat link carries /g into #in-game-chat, and Discord takes
no bot posts in a channel linked that way (error 20062), so posting app messages stays off (APP_CHAT_SEND=off).
The rest below was written for WoWChat, which does take bot posts.

WoWChat already carries /g to a Discord channel and back. This copies that channel into the app's Guild chat,
and posts the app's Guild messages into it, where WoWChat takes them into the game:

  * /g line (WoWChat posts "[Name]: message")  -> app, marked "in game"
  * someone typing in the channel on Discord   -> app, marked "Discord" (WoWChat already sends it to /g)
  * app Guild message                          -> the channel as "Name (app): message" -> WoWChat -> /g

Messages go to the app's shared server (Supabase) with its service key, kept only in .env on this PC.
OutlawBot posts as itself, never through a webhook: WoWChat reads the poster's member name, which a webhook has none of.
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone

import aiohttp
import discord

from .config import Config

log = logging.getLogger("outlawbot.appchat")

# WoWChat's default guild format towards Discord is "[%user]: %message", and it escapes Discord's markdown.
WOWCHAT_LINE = re.compile(r"^\[(?P<name>[^\[\]\n]{1,48})\]: (?P<body>.+)$", re.S)
_UNESCAPE = re.compile(r"\\([\\`*_~])")
MAX_BODY = 1000
CATCH_UP = timedelta(minutes=10)   # app messages older than this when OutlawBot starts stay in the app only


def parse_wowchat(content: str) -> tuple[str, str] | None:
    """(character, message) from one of WoWChat's /g posts, or None for anything else (logins, MOTD, system)."""
    text = (content or "").strip()
    if not text or text.startswith("`"):
        return None
    m = WOWCHAT_LINE.match(text)
    if not m:
        return None
    body = _UNESCAPE.sub(r"\1", m.group("body")).strip()
    return (m.group("name").strip(), body[:MAX_BODY]) if body else None


def from_discord(message: discord.Message) -> str:
    """What a Discord member typed, as plain text, with any attachments as links."""
    parts = [message.clean_content.strip()] + [a.url for a in message.attachments]
    return " ".join(p for p in parts if p)[:MAX_BODY]


def to_game(name: str, body: str) -> str:
    """One app message as OutlawBot posts it. WoWChat shows it in /g as "[OutlawBot]: Name (app): message".

    It always starts with the name, so it can never begin with "." (WoWChat would run that as a game command),
    sits on one line (/g has no line breaks), and doubles "|" (the game reads a single one as a colour or link code).
    """
    who = re.sub(r"\s+", " ", name or "").strip().lstrip(".") or "Someone"
    text = re.sub(r"\s+", " ", body or "").strip()
    return f"{who} (app): {text}".replace("|", "||")


class AppChat:
    def __init__(self, client: discord.Client, cfg: Config, session: aiohttp.ClientSession | None = None):
        self.client = client
        self.cfg = cfg
        self._session = session
        self._task: asyncio.Task | None = None
        self._posted: set[int] = set()
        self.since = datetime.now(timezone.utc) - CATCH_UP
        self._refused = False

    # --- the shared server -------------------------------------------------------------------
    @property
    def _headers(self) -> dict:
        key = self.cfg.supabase_service_key or ""
        return {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    def _url(self, query: str) -> str:
        return f"{self.cfg.supabase_url.rstrip('/')}/rest/v1/messages{query}"

    async def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        return self._session

    async def save(self, *, source: str, name: str, body: str, discord_id: int, channel: str = "guild") -> bool:
        """A line from the channel into the app. A message already saved (same Discord post) is skipped."""
        row = {"channel": channel, "source": source, "author_name": name[:48], "body": body, "discord_message_id": str(discord_id)}
        s = await self.session()
        async with s.post(self._url("?on_conflict=discord_message_id"), json=row,
                          headers={**self._headers, "Prefer": "return=minimal,resolution=ignore-duplicates"}) as r:
            if r.status >= 300:
                log.warning("App chat: could not save a %s line (%s): %s", source, r.status, (await r.text())[:200])
                return False
        return True

    async def waiting(self) -> list[dict]:
        """App Guild messages not yet posted to Discord."""
        q = ("?select=id,author_name,body&channel=eq.guild&source=eq.app&relayed_at=is.null&removed=is.false"
             f"&created_at=gt.{self.since.isoformat().replace('+00:00', 'Z')}&order=id.asc&limit=20")
        s = await self.session()
        async with s.get(self._url(q), headers=self._headers) as r:
            if r.status >= 300:
                log.warning("App chat: could not read the app's messages (%s).", r.status)
                return []
            return await r.json()

    async def mark(self, msg_id: int):
        s = await self.session()
        now = datetime.now(timezone.utc).isoformat()
        async with s.patch(self._url(f"?id=eq.{int(msg_id)}"), json={"relayed_at": now},
                           headers={**self._headers, "Prefer": "return=minimal"}) as r:
            if r.status >= 300:
                log.warning("App chat: posted message %s but could not mark it (%s).", msg_id, r.status)

    # --- Discord to the app ------------------------------------------------------------------
    async def on_message(self, message: discord.Message) -> bool:
        """Copies a line of the linked channel into the app. Returns whether the message was in that channel."""
        if self.cfg.app_chat_channel_id and message.channel.id == self.cfg.app_chat_channel_id:
            where = "guild"
        elif self.cfg.officer_chat_channel_id and message.channel.id == self.cfg.officer_chat_channel_id:
            where = "officer"   # only officers can read the app's Officer chat (supabase/migrations/0002)
        else:
            return False
        if self.client.user and message.author.id == self.client.user.id:
            return True   # our own post of an app message: the app has it already
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return True
        if message.author.bot or getattr(message, "webhook_id", None):
            if self.cfg.wowchat_bot_id and message.author.id != self.cfg.wowchat_bot_id:
                return True
            line = parse_wowchat(message.content)
            if line is None and not (message.content or "").lstrip().startswith("`"):
                # The game's own link posts each /g line under the character's name, with the message as is.
                body = from_discord(message)
                line = (message.author.display_name, body) if body else None
            if line:
                await self.save(source="game", name=line[0], body=line[1], discord_id=message.id, channel=where)
            return True
        body = from_discord(message)
        if body:
            await self.save(source="discord", name=message.author.display_name, body=body, discord_id=message.id, channel=where)
        return True

    # --- the app to Discord ------------------------------------------------------------------
    async def relay_once(self) -> int:
        channel = self.client.get_channel(self.cfg.app_chat_channel_id)
        if channel is None:
            log.warning("App chat: channel %s not found.", self.cfg.app_chat_channel_id)
            return 0
        sent = 0
        for m in await self.waiting():
            mid = int(m["id"])
            if mid not in self._posted:
                await channel.send(to_game(m.get("author_name", ""), m.get("body", "")),
                                   allowed_mentions=discord.AllowedMentions.none())
                self._posted.add(mid)
                sent += 1
            await self.mark(mid)
        return sent

    def start(self):
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def _run(self):
        await self.client.wait_until_ready()
        if self.cfg.officer_chat_channel_id:
            log.info("App chat: copying channel %s into the app's Officer chat (read only).", self.cfg.officer_chat_channel_id)
        if not self.cfg.app_chat_channel_id:
            return
        if not self.cfg.app_chat_send:
            log.info("App chat on: copying channel %s into the app's Guild chat (read only).", self.cfg.app_chat_channel_id)
            return
        log.info("App chat on: linking the app's Guild chat with channel %s.", self.cfg.app_chat_channel_id)
        while not self.client.is_closed():
            wait = self.cfg.app_chat_poll_seconds
            try:
                await self.relay_once()
                self._refused = False
            except discord.Forbidden as err:
                # Discord refuses every bot post in a channel linked to WoW guild chat (error 20062), and the
                # channel shows no sign of the link beforehand. Say so once and look again every few minutes.
                if not self._refused:
                    log.warning("App chat: Discord won't let OutlawBot post in channel %s (%s). If the channel is "
                                "linked to WoW guild chat in Discord, point APP_CHAT_CHANNEL_ID at a channel that "
                                "isn't. Trying again every 5 minutes.", self.cfg.app_chat_channel_id, err)
                self._refused = True
                wait = 300
            except Exception as err:   # a bad moment on the network must not stop the loop
                log.warning("App chat: %s", err)
            await asyncio.sleep(wait)
