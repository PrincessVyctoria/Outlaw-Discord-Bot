import asyncio, sys
from pathlib import Path
from zoneinfo import ZoneInfo

from aiohttp import web
from aiohttp.test_utils import TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from outlawbot import app_push
from outlawbot.app_data import AppData
from outlawbot.app_push import AppPush, alerts, messages
from outlawbot.config import Config


def test_alerts_and_who_gets_them():
    items = alerts([{"id": "n1", "title": "New tabard", "body": "Pick it up\nfrom Nell."}],
                   [{"id": "e1", "title": "Onyxia", "start_at": 1797123456}, {"id": "e2", "title": "Gone", "canceled": True}],
                   [{"id": "u9", "discord_name": "newbie"}])
    assert [a["data"] for a in items] == [{"postId": "n1"}, {"eventId": "e1"}, {"tab": "admin"}]
    assert items[0]["title"] == "Guild news: New tabard" and items[0]["body"] == "Pick it up from Nell."
    assert items[1]["body"].endswith("Tap to sign up.")
    tokens = [{"token": "ExponentPushToken[a]", "user_id": "officer"}, {"token": "ExponentPushToken[b]", "user_id": "member"},
              {"token": "ExponentPushToken[c]", "user_id": "waiting"}, {"token": "junk", "user_id": "officer"}]
    profiles = [{"id": "officer", "approved": True, "rank_index": 1}, {"id": "member", "approved": True, "rank_index": 7},
                {"id": "waiting", "approved": False, "rank_index": 9}]
    msgs = messages(items, tokens, profiles, 3)
    assert sorted((m["to"], m["data"].get("tab", "")) for m in msgs) == [
        ("ExponentPushToken[a]", ""), ("ExponentPushToken[a]", ""), ("ExponentPushToken[a]", "admin"),
        ("ExponentPushToken[b]", ""), ("ExponentPushToken[b]", ""),
    ]


def test_sends_only_what_came_after_the_bot_started():
    state = {"news": [], "sent": [], "deleted": []}

    async def rows(request):
        table = request.match_info["table"]
        if table == "push_tokens":
            return web.json_response([{"token": "ExponentPushToken[a]", "user_id": "u1"}, {"token": "ExponentPushToken[old]", "user_id": "u1"}])
        if table == "news":
            assert "created_at=gt." in str(request.url)
            return web.json_response(state["news"])
        if table == "profiles":
            return web.json_response([] if "approved=is.false" in str(request.url) else [{"id": "u1", "approved": True, "rank_index": 7}])
        if table == "guild_settings":
            return web.json_response([{"officer_max_rank": 3}])
        return web.json_response([])

    async def delete(request):
        state["deleted"].append(request.query.get("token"))
        return web.Response(status=204)

    async def expo(request):
        batch = await request.json()
        state["sent"].extend(batch)
        return web.json_response({"data": [
            {"status": "ok", "id": "1"} if m["to"] != "ExponentPushToken[old]" else
            {"status": "error", "details": {"error": "DeviceNotRegistered"}} for m in batch]})

    async def run():
        app = web.Application()
        app.router.add_get("/rest/v1/{table}", rows)
        app.router.add_delete("/rest/v1/{table}", delete)
        app.router.add_post("/push", expo)
        srv = TestServer(app)
        await srv.start_server()
        base = str(srv.make_url("")).rstrip("/")
        app_push.EXPO_PUSH = base + "/push"
        try:
            cfg = Config(token="x", timezone=ZoneInfo("America/New_York"), savedvars="x", supabase_url=base, supabase_service_key="svc")
            push = AppPush(AppData(cfg))
            assert await push.tick() == 0          # the first look only notes the time
            assert await push.tick() == 0          # nothing new
            state["news"] = [{"id": "n1", "title": "Raid night", "body": "Bring flasks"}]
            assert await push.tick() == 1
            assert [m["data"] for m in state["sent"]] == [{"postId": "n1"}, {"postId": "n1"}]
            assert state["deleted"] == ["eq.ExponentPushToken[old]"]
            await push.data._session.close()
        finally:
            await srv.close()

    asyncio.run(run())
