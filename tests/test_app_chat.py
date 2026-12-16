import asyncio, sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import discord
from aiohttp import web
from aiohttp.test_utils import TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from outlawbot.app_chat import AppChat, parse_wowchat, to_game
from outlawbot.config import Config


def test_parse_wowchat():
    assert parse_wowchat("[Corwin]: inv pls") == ("Corwin", "inv pls")
    assert parse_wowchat("[Ezra]: 2\\*3 is 6 \\_ok\\_") == ("Ezra", "2*3 is 6 _ok_")
    assert parse_wowchat("`[Corwin] has come online.`") is None
    assert parse_wowchat("Guild Message of the Day: hi") is None
    assert parse_wowchat("[Corwin]: ") is None
    assert parse_wowchat("") is None


def test_to_game():
    assert to_game("Vyctoria", "on my\nway") == "Vyctoria (app): on my way"
    assert to_game(".who", ".kick all") == "who (app): .kick all"   # never starts with a dot
    assert to_game("", "a|cffff0000b") == "Someone (app): a||cffff0000b"


class FakeChannel:
    def __init__(self, cid):
        self.id = cid
        self.sent = []

    async def send(self, text, **kw):
        self.sent.append((text, kw))


class FakeClient:
    def __init__(self, ch):
        self.ch = ch
        self.user = SimpleNamespace(id=999)

    def get_channel(self, cid):
        return self.ch if cid == self.ch.id else None


def msg(mid, content, *, author_id=1, bot=False, name="Mags", channel_id=42, webhook_id=None):
    return SimpleNamespace(
        id=mid, content=content, clean_content=content, attachments=[], type=discord.MessageType.default,
        webhook_id=webhook_id, channel=SimpleNamespace(id=channel_id),
        author=SimpleNamespace(id=author_id, bot=bot, display_name=name))


def fake_server(rows):
    """Just enough of Supabase's REST API for the relay."""
    seen_keys = []

    async def handle(request: web.Request):
        seen_keys.append(request.headers.get("apikey"))
        q = request.rel_url.query
        if request.method == "POST":
            row = await request.json()
            if any(r.get("discord_message_id") == row["discord_message_id"] for r in rows):
                return web.Response(status=201)
            rows.append({**row, "id": len(rows) + 1, "relayed_at": None, "removed": False,
                         "created_at": datetime.now(timezone.utc).isoformat()})
            return web.Response(status=201)
        if request.method == "GET":
            out = [{"id": r["id"], "author_name": r["author_name"], "body": r["body"]} for r in rows
                   if r["source"] == "app" and r["channel"] == "guild" and r["relayed_at"] is None and not r["removed"]]
            return web.json_response(out)
        if request.method == "PATCH":
            mid = int(q["id"].split(".")[1])
            body = await request.json()
            for r in rows:
                if r["id"] == mid:
                    r.update(body)
            return web.Response(status=204)

    app = web.Application()
    app.router.add_route("*", "/rest/v1/messages", handle)
    return app, seen_keys


def test_relay_both_ways():
    async def run():
        rows = [{"id": 1, "channel": "guild", "source": "app", "author_name": "Vyctoria", "body": "omw", "relayed_at": None, "removed": False},
                {"id": 2, "channel": "guild", "source": "app", "author_name": "Nell", "body": "gone", "relayed_at": None, "removed": True}]
        app, keys = fake_server(rows)
        server = TestServer(app)
        await server.start_server()
        try:
            ch = FakeChannel(42)
            cfg = Config(token="x", timezone=ZoneInfo("America/New_York"), app_chat_channel_id=42,
                         supabase_url=str(server.make_url("")).rstrip("/"), supabase_service_key="svc", app_chat_on=True)
            chat = AppChat(FakeClient(ch), cfg)

            # app -> Discord, once, and marked
            assert await chat.relay_once() == 1
            assert ch.sent[0][0] == "Vyctoria (app): omw"
            assert ch.sent[0][1]["allowed_mentions"].everyone is False
            assert rows[0]["relayed_at"] is not None
            assert await chat.relay_once() == 0

            # Discord -> app
            assert await chat.on_message(msg(100, "[Corwin]: inv pls", author_id=7, bot=True))
            assert await chat.on_message(msg(101, "`[Corwin] has come online.`", author_id=7, bot=True))
            assert await chat.on_message(msg(102, "hello from discord"))
            assert await chat.on_message(msg(102, "hello from discord"))          # the same post twice
            assert await chat.on_message(msg(103, "Vyctoria (app): omw", author_id=999, bot=True))  # our own
            assert not await chat.on_message(msg(104, "elsewhere", channel_id=5))
            added = [(r["source"], r["author_name"], r["body"]) for r in rows[2:]]
            assert added == [("game", "Corwin", "inv pls"), ("discord", "Mags", "hello from discord")]
            assert set(keys) == {"svc"}
            await chat._session.close()
        finally:
            await server.close()

    asyncio.run(run())


def test_only_the_named_wowchat_bot():
    async def run():
        rows = []
        app, _ = fake_server(rows)
        server = TestServer(app)
        await server.start_server()
        try:
            cfg = Config(token="x", timezone=ZoneInfo("America/New_York"), app_chat_channel_id=42,
                         supabase_url=str(server.make_url("")).rstrip("/"), supabase_service_key="svc",
                         wowchat_bot_id=7, app_chat_on=True)
            chat = AppChat(FakeClient(FakeChannel(42)), cfg)
            await chat.on_message(msg(1, "[Someone]: fake", author_id=8, bot=True))
            await chat.on_message(msg(2, "[Corwin]: real", author_id=7, bot=True))
            assert [r["body"] for r in rows] == ["real"]
            await chat._session.close()
        finally:
            await server.close()

    asyncio.run(run())


def test_game_link_lines():
    """The game's own Discord link posts a /g line under the character's name."""
    async def run():
        rows = []
        app, _ = fake_server(rows)
        server = TestServer(app)
        await server.start_server()
        try:
            cfg = Config(token="x", timezone=ZoneInfo("America/New_York"), app_chat_channel_id=42,
                         supabase_url=str(server.make_url("")).rstrip("/"), supabase_service_key="svc", app_chat_on=True)
            chat = AppChat(FakeClient(FakeChannel(42)), cfg)
            await chat.on_message(msg(1, "anyone up for Deadmines?", author_id=50, name="Corwin", webhook_id=77))
            await chat.on_message(msg(2, "lfg", author_id=51, bot=True, name="Wren"))
            await chat.on_message(msg(3, "  ", author_id=51, bot=True, name="Wren"))
            assert [(r["source"], r["author_name"], r["body"]) for r in rows] == [
                ("game", "Corwin", "anyone up for Deadmines?"), ("game", "Wren", "lfg")]
            await chat._session.close()
        finally:
            await server.close()

    asyncio.run(run())


def test_officer_channel():
    """The officers' channel goes to the app's Officer chat, and works without the /g channel."""
    async def run():
        rows = []
        app, _ = fake_server(rows)
        server = TestServer(app)
        await server.start_server()
        try:
            cfg = Config(token="x", timezone=ZoneInfo("America/New_York"), officer_chat_channel_id=77,
                         supabase_url=str(server.make_url("")).rstrip("/"), supabase_service_key="svc", app_chat_on=True)
            chat = AppChat(FakeClient(FakeChannel(42)), cfg)
            assert await chat.on_message(msg(1, "trial review tonight", channel_id=77, name="Nell"))
            assert await chat.on_message(msg(2, "from the game", channel_id=77, bot=True, name="Selka", webhook_id=5))
            assert not await chat.on_message(msg(3, "guild line", channel_id=42))
            assert [(r["channel"], r["source"], r["author_name"]) for r in rows] == [
                ("officer", "discord", "Nell"), ("officer", "game", "Selka")]
            await chat._session.close()
        finally:
            await server.close()

    asyncio.run(run())


def test_config_switch(monkeypatch):
    from outlawbot import config
    for k in ("APP_CHAT_CHANNEL_ID", "OFFICER_CHAT_CHANNEL_ID", "SUPABASE_URL", "SUPABASE_SERVICE_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    monkeypatch.setattr(config, "load_dotenv", lambda: None)
    assert not config.load().app_chat_on
    monkeypatch.setenv("APP_CHAT_CHANNEL_ID", "1569498198144323585")
    monkeypatch.setenv("SUPABASE_URL", "https://abc.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_KEY", "secret")
    c = config.load()
    assert c.app_chat_on and c.app_chat_channel_id == 1569498198144323585
    assert not c.app_chat_send
    monkeypatch.setenv("APP_CHAT_SEND", "on")
    assert config.load().app_chat_send
    monkeypatch.delenv("APP_CHAT_CHANNEL_ID")
    monkeypatch.setenv("OFFICER_CHAT_CHANNEL_ID", "55")
    c = config.load()
    assert c.app_chat_on and c.officer_chat_channel_id == 55 and c.app_chat_channel_id is None
