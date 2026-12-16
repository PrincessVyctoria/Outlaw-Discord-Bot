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


from outlawbot.app_data import member, roster_data

ROSTER_EXPORT = EXPORT.replace('["calendar"] = {', '''["roster"] = { ["complete"] = true, ["officerMax"] = 3, ["members"] = {
 { ["key"] = "Vyctoria", ["name"] = "Vyctoria", ["class"] = "DRUID", ["level"] = 60, ["rank"] = "Guild Master", ["rankIndex"] = 0,
   ["prefRoles"] = { "HEALER", "BOGUS" }, ["professions"] = { { ["name"] = "Herbalism", ["skill"] = 300 } }, ["avgIlvl"] = 0, ["lastUpdate"] = 1796000000 },
 { ["key"] = "Hal", ["name"] = "Hal", ["class"] = "PRIEST", ["level"] = 30, ["rank"] = "Recruit", ["rankIndex"] = 9, ["prefRoles"] = {} },
} },
["calendar"] = {''')


def test_member():
    m = member({"key": "Vyc", "name": "Vyc", "class": "DRUID", "rankIndex": 0, "avgIlvl": 0, "prefRoles": ["TANK", "x"],
                "professions": [{"name": "Mining", "skill": 300}, "Fishing"], "lastUpdate": 5})
    assert m == {"key": "Vyc", "name": "Vyc", "class": "DRUID", "race": "", "level": 0, "rank": "", "rankIndex": 0,
                 "prefRoles": ["TANK"], "professions": [{"name": "Mining", "skill": 300}, {"name": "Fishing"}], "lastSeen": 5}
    assert member({"name": "no key"}) is None
    assert member("x") is None


def test_roster_data():
    export = {"v": 1, "at": 100, "guild": "G", "roster": {"complete": False, "members": [{"key": "A", "rankIndex": 3}]}}
    # part of the guild: whoever else the server has stays
    d = roster_data(export, {"at": 50, "officerMaxRank": 2, "members": [{"key": "B", "name": "B"}, {"key": "A", "name": "old"}]})
    assert [m["key"] for m in d["members"]] == ["B", "A"] and d["members"][1]["name"] == "A"
    assert d["officerMaxRank"] == 2 and d["at"] == 100 and d["source"] == "OutlawOS"
    # an officer's newer paste wins
    assert roster_data(export, {"at": 100}) is None
    # the whole guild replaces it
    export["roster"]["complete"] = True
    assert [m["key"] for m in roster_data(export, {"members": [{"key": "B"}]})["members"]] == ["A"]
    assert roster_data({"v": 1, "at": 1}, {}) is None
    assert roster_data({"v": 1, "roster": {"members": []}}, {}) is None


def test_sends_the_roster(tmp_path):
    path = tmp_path / "OutlawOS.lua"
    path.write_text(ROSTER_EXPORT, encoding="utf-8")
    posted, server = [], {"roster": [{"data": {"at": 1, "members": []}}]}

    async def get(request):
        assert request.query.get("kind") == "eq.roster"
        return web.json_response(server["roster"])

    async def post(request):
        posted.append(await request.json())
        return web.Response(status=201)

    async def run():
        app = web.Application()
        app.router.add_get("/rest/v1/guild_data", get)
        app.router.add_post("/rest/v1/guild_data", post)
        srv = TestServer(app)
        await srv.start_server()
        try:
            cfg = Config(token="x", timezone=ZoneInfo("America/New_York"), savedvars=str(path),
                         supabase_url=str(srv.make_url("")).rstrip("/"), supabase_service_key="svc")
            data = AppData(cfg)
            assert await data.tick() is True
            await data._session.close()
        finally:
            await srv.close()

    asyncio.run(run())
    kinds = [p["kind"] for p in posted]
    assert kinds == ["calendar", "roster"]
    roster = posted[1]["data"]
    assert roster["officerMaxRank"] == 3 and roster["at"] == 1797000000
    assert [m["key"] for m in roster["members"]] == ["Vyctoria", "Hal"]
    assert roster["members"][0]["prefRoles"] == ["HEALER"] and "avgIlvl" not in roster["members"][0]
    assert "prefRoles" not in roster["members"][1]
