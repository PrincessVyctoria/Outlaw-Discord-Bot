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
    # the realm's clock goes with it, when the game gave a sensible one
    assert roster_data({**export, "realmOffset": -300}, {})["realmOffset"] == -300
    assert "realmOffset" not in roster_data({**export, "realmOffset": 9999}, {})
    assert "realmOffset" not in roster_data(export, {})


def test_who_was_online_at_the_save():
    export = {"v": 1, "at": 200, "roster": {"complete": False, "members": [
        {"key": "A", "name": "A", "online": True}, {"key": "C", "name": "C", "online": "yes"}]}}
    d = roster_data(export, {"at": 100, "members": [{"key": "B", "name": "B", "online": True}]})
    by = {m["key"]: m for m in d["members"]}
    assert by["A"]["online"] is True and "online" not in by["C"]
    assert "online" not in by["B"]   # online at an older save
    assert d["onlineAt"] == 200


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


from outlawbot.app_data import leave_changes, officer_rows, roster_keys, section_rows, spec_of, tidy, trials_row


def test_spec_and_tidy():
    assert spec_of({"key": "bear", "name": "Feral (Tank)", "role": "T"}) == {"key": "bear", "name": "Feral (Tank)", "role": "T"}
    assert spec_of({"name": "X", "role": "?"})["role"] == "D" and spec_of({}) is None
    m = member({"key": "A", "name": "A", "mainSpec": {"key": "restodr", "name": "Restoration", "role": "H"}})
    assert m["mainSpec"]["role"] == "H" and "offSpec" not in m
    assert tidy({"a": {}, "b": [1.0, None, {"c": 2.5}]}) == {"a": [], "b": [1, {"c": 2.5}]}


def test_section_rows():
    export = {"v": 1, "at": 9, "polls": [{"id": "a", "options": ["Y", "N"], "counts": [1, 2]}], "bulletin": {},
              "gazette": [{"week": "7", "text": "Hi"}], "showcase": {"members": {}, "milestones": {}},
              "bank": {"money": 5, "tabs": [], "needs": {}}}
    rows = {r["kind"]: r["data"] for r in section_rows(export)}
    assert rows["polls"] == {"polls": [{"id": "a", "options": ["Y", "N"], "counts": [1, 2]}], "at": 9}
    assert rows["bulletin"] == {"posts": [], "at": 9} and rows["gazette"]["issues"][0]["text"] == "Hi"
    assert rows["showcase"] == {"members": [], "milestones": [], "at": 9}
    assert rows["bank"]["money"] == 5 and rows["bank"]["needs"] == []
    assert section_rows({"v": 1, "at": 1}) == [] and section_rows({"v": 2, "polls": []}) == []
    assert trials_row({"v": 1, "at": 3, "trials": {}}) == {"kind": "trials", "data": {"at": 3, "trials": []}}
    assert trials_row({"v": 1}) is None


def test_motd_row():
    rows = {r["kind"]: r["data"] for r in section_rows({"v": 1, "at": 4, "motd": {"text": "Raid Thursday at 8"}})}
    assert rows == {"motd": {"motd": "Raid Thursday at 8", "at": 4, "from": "game"}}
    assert section_rows({"v": 1, "motd": {"text": ""}}) == [] and section_rows({"v": 1, "motd": "x"}) == []


def test_officer_rows():
    export = {"v": 1, "at": 4, "trials": [], "rosterlog": [{"action": "join", "target": "Hal", "at": 3.0}],
              "notes": [{"key": "Hal-Realm", "notes": [{"text": "Kind", "at": 2}]}]}
    rows = {r["kind"]: r["data"] for r in officer_rows(export)}
    assert rows["rosterlog"] == {"at": 4, "events": [{"action": "join", "target": "Hal", "at": 3}]}
    assert rows["notes"]["notes"][0]["key"] == "Hal-Realm" and rows["trials"] == {"at": 4, "trials": []}
    assert officer_rows({"v": 1, "at": 1}) == [] and officer_rows({"v": 9, "notes": []}) == []
    assert [r["kind"] for r in officer_rows({"v": 1, "notes": {}})] == ["notes"]


def test_leave_changes():
    keys = roster_keys({"members": [{"name": "Hal", "key": "Hal-Realm"}, {"name": "Nell", "key": "Nell-Realm"}]})
    assert keys == {"hal": "Hal-Realm", "nell": "Nell-Realm"}
    export = {"v": 1, "leave": [{"name": "Hal", "untilAt": 2000, "note": "Trip", "at": 100},
                                {"name": "Nell", "untilAt": 3000, "at": 100}, {"name": "Zed", "untilAt": 4000, "at": 1}]}
    rows = [
        {"member_key": "Nell-Realm", "leave_until": 9999, "note": None, "source": "app", "updated_at": "1970-01-01T00:05:00+00:00"},
        {"member_key": "Old-Realm", "leave_until": 5000, "note": "x", "source": "game", "updated_at": "1970-01-01T00:00:01Z"},
        {"member_key": "Kept-Realm", "leave_until": 5000, "note": None, "source": "app", "updated_at": "1970-01-01T00:00:01Z"},
    ]
    out = {c["member_key"]: c for c in leave_changes(export, rows, keys)}
    assert out["Hal-Realm"] == {"member_key": "Hal-Realm", "leave_until": 2000, "note": "Trip", "source": "game"}
    assert "Nell-Realm" not in out          # set in the app after the game's word: waits for /timeaway
    assert out["Zed"]["leave_until"] == 4000    # not on the roster: kept under the name
    assert out["Old-Realm"]["leave_until"] is None   # came back early in game
    assert "Kept-Realm" not in out          # set in the app, never seen in game: left alone
    # nothing changes when the server already matches
    same = [{"member_key": "Hal-Realm", "leave_until": 2000, "note": "Trip", "source": "game"}]
    assert "Hal-Realm" not in {c["member_key"] for c in leave_changes(export, same, keys)}
    assert leave_changes({"v": 1}, rows, keys) == []


def test_sends_the_rest(tmp_path):
    path = tmp_path / "OutlawOS.lua"
    path.write_text(ROSTER_EXPORT.replace('["calendar"] = {', '''["polls"] = { { ["id"] = "a", ["question"] = "Q", ["options"] = { "Y", "N" } } },
["bank"] = { ["money"] = 7, ["tabs"] = {} },
["trials"] = { { ["name"] = "Hal", ["state"] = "trial" } },
["leave"] = { { ["name"] = "Hal", ["untilAt"] = 1798000000, ["note"] = "Trip", ["at"] = 1796000000 } },
["calendar"] = {'''), encoding="utf-8")
    posted = []

    async def get_guild(request):
        return web.json_response([])

    async def get_leave(request):
        return web.json_response([])

    def post(table):
        async def handle(request):
            posted.append((table, request.query.get("on_conflict"), await request.json()))
            return web.Response(status=201)
        return handle

    async def run():
        app = web.Application()
        app.router.add_get("/rest/v1/guild_data", get_guild)
        app.router.add_get("/rest/v1/member_leave", get_leave)
        for t in ("guild_data", "officer_data", "member_leave"):
            app.router.add_post(f"/rest/v1/{t}", post(t))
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
    what = [(t, b["kind"]) if isinstance(b, dict) else (t, len(b)) for t, _, b in posted]
    assert what == [("guild_data", "calendar"), ("guild_data", "roster"), ("guild_data", "polls"), ("guild_data", "bank"),
                    ("officer_data", "trials"), ("member_leave", 1)]
    leave = posted[-1]
    assert leave[1] == "member_key" and leave[2][0]["member_key"] == "Hal" and leave[2][0]["source"] == "game"
    assert "updated_by" not in leave[2][0]
    assert posted[4][2]["data"]["trials"][0]["name"] == "Hal"


def test_a_refused_roster_holds_back_nothing(tmp_path):
    """The roster the server refuses is tried again each minute; the calendar and the rest go regardless."""
    path = tmp_path / "OutlawOS.lua"
    path.write_text(ROSTER_EXPORT.replace("OutlawOSExport = {", 'OutlawOSExport = {\n  motd = { text = "Raid at 8" },', 1), encoding="utf-8")
    posted, refuse = [], {"roster": True}

    async def get(request):
        return web.json_response([{"data": {"at": 1, "members": []}}])

    async def post(request):
        row = await request.json()
        if row.get("kind") == "roster" and refuse["roster"]:
            return web.json_response({"message": "cannot call jsonb_each on a non-object"}, status=400)
        posted.append(row["kind"])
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
            assert posted == ["calendar", "motd"]          # the roster was refused, the rest still went
            assert await data.tick() is False
            assert posted == ["calendar", "motd"]          # tried again, still refused
            refuse["roster"] = False
            assert await data.tick() is False
            assert posted == ["calendar", "motd", "roster"]
            assert await data.tick() is False
            assert posted == ["calendar", "motd", "roster"]  # sent once
            await data._session.close()
        finally:
            await srv.close()

    asyncio.run(run())
