import asyncio, os, sys
from pathlib import Path
from zoneinfo import ZoneInfo

from aiohttp import web
from aiohttp.test_utils import TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from outlawbot.app_data import AppData, calendar_row
from outlawbot.config import Config

EXPORT = '''OutlawOSExport = {
["v"] = 1, ["at"] = 1797000000, ["guild"] = "Eastern Kingdoms Outlaws", ["addon"] = "2.00.03",
["calendar"] = {
 { ["id"] = "e1", ["title"] = "Molten Core", ["start"] = 1797123456, ["kind"] = "RAID", ["size"] = 40, ["going"] = 12, ["canceled"] = false },
 { ["id"] = "e2", ["title"] = "Ally night", ["start"] = 1797123999, ["alliance"] = true },
 { ["title"] = "no id" },
},
}
GuildOSDB = { ["huge"] = true }
'''


def test_calendar_row():
    row = calendar_row({"v": 1, "at": 5, "guild": "G", "calendar": [{"id": "a", "start": 1, "title": "T", "note": None}, {"title": "x"}]})
    assert row["kind"] == "calendar"
    assert row["data"]["events"] == [{"id": "a", "start": 1, "title": "T"}]
    assert calendar_row({"v": 2}) is None
    assert calendar_row(None) is None


def test_sends_when_the_game_saves(tmp_path):
    path = tmp_path / "OutlawOS.lua"
    path.write_text(EXPORT, encoding="utf-8")
    got = []

    async def handle(request):
        got.append((request.headers.get("apikey"), request.query.get("on_conflict"), await request.json()))
        return web.Response(status=201)

    async def run():
        app = web.Application()
        app.router.add_post("/rest/v1/guild_data", handle)
        server = TestServer(app)
        await server.start_server()
        try:
            cfg = Config(token="x", timezone=ZoneInfo("America/New_York"), savedvars=str(path),
                         supabase_url=str(server.make_url("")).rstrip("/"), supabase_service_key="svc")
            data = AppData(cfg)
            assert await data.tick() is True
            assert await data.tick() is False            # nothing new
            os.utime(path, (1, 2))                       # saved again, same export
            assert await data.tick() is False
            assert len(got) == 1
            key, conflict, row = got[0]
            assert key == "svc" and conflict == "kind"
            assert row["kind"] == "calendar" and row["updated_by"] == "OutlawBot"
            assert [e["id"] for e in row["data"]["events"]] == ["e1"]
            assert row["data"]["events"][0]["going"] == 12
            await data._session.close()
        finally:
            await server.close()

    asyncio.run(run())


def test_wanted():
    base = dict(token="x", timezone=ZoneInfo("America/New_York"))
    assert not AppData.wanted(Config(**base))
    assert AppData.wanted(Config(**base, savedvars="a.lua", supabase_url="https://x.supabase.co", supabase_service_key="k"))
