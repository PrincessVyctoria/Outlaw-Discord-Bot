"""The OutlawOS calendar, roster and the rest, in the Outlaws app.

The same export the Discord calendar reads (OutlawOSExport in SavedVariables\\OutlawOS.lua, written on /reload and
logout) is copied to the app's shared server each time the game writes it: the calendar as guild_data 'calendar', and
the roster (there when OutlawOS's web companion is switched on) as guild_data 'roster'. The app shows those events
beside its own, and its members, ranks and classes follow the roster.

With the web companion on, the export also holds the message of the day, polls, the bulletin, the Gazette, the showcase and the guild bank
(each its own guild_data row, supabase/migrations/0003 in the app), recruit trials, the roster log and the officer notes
from an officer's client (officer_data, which only officers read; 0003 and 0004) and who is on leave (member_leave, merged with leave set in the app).

On when OUTLAWOS_SAVEDVARS, SUPABASE_URL and SUPABASE_SERVICE_KEY are all set.
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timezone

import aiohttp

from . import luaparse
from .config import Config

log = logging.getLogger("outlawbot.appdata")

EXPORT_VERSION = 1
FIELDS = ("id", "title", "start", "kind", "size", "note", "location", "author", "level", "lead", "repeats",
          "canceled", "going")


def calendar_row(export: dict) -> dict | None:
    """The row the app reads, from OutlawOSExport, or None if the export is not one this reads."""
    if not isinstance(export, dict) or export.get("v") != EXPORT_VERSION:
        return None
    events = []
    for e in export.get("calendar") or []:
        if not isinstance(e, dict) or "id" not in e or "start" not in e:
            continue
        if e.get("alliance"):
            continue   # the export leaves these out already; kept out here too
        events.append({k: e[k] for k in FIELDS if k in e and e[k] is not None})
    return {
        "kind": "calendar",
        "data": {"guild": export.get("guild"), "realm": export.get("realm"), "at": export.get("at"),
                 "addon": export.get("addon"), "events": events},
    }


ROLES = {"TANK", "HEALER", "MELEE", "RANGED"}


def _str(v, n=200):
    return v[:n] if isinstance(v, str) and v else None


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _list(v):
    if isinstance(v, list):
        return v
    if isinstance(v, dict) and not v:
        return []   # an empty Lua table
    return None


SPEC_ROLES = {"T", "H", "D"}


def spec_of(v) -> dict | None:
    """A spec chosen in My Toon: {key, name, role}, or None."""
    if not isinstance(v, dict) or not _str(v.get("name"), 40):
        return None
    return {"key": _str(v.get("key"), 20), "name": v["name"][:40], "role": v.get("role") if v.get("role") in SPEC_ROLES else "D"}


def member(m) -> dict | None:
    """One roster line in the app's shape (src/codec/goscomp.ts memberFromExport), or None."""
    if not isinstance(m, dict):
        return None
    key = _str(m.get("key"), 100)
    name = _str(m.get("name"), 64) or key
    if not key or not name:
        return None
    out = {
        "key": key, "name": name, "class": _str(m.get("class"), 20) or "", "race": _str(m.get("race"), 30) or "",
        "level": _num(m.get("level")) or 0, "rank": _str(m.get("rank"), 40) or "",
        "rankIndex": _num(m.get("rankIndex")) if _num(m.get("rankIndex")) is not None else 9,
    }
    roles = [r for r in (_list(m.get("prefRoles")) or []) if r in ROLES]
    profs = []
    for p in _list(m.get("professions")) or []:
        if isinstance(p, str):
            profs.append({"name": p[:40]})
        elif isinstance(p, dict) and _str(p.get("name"), 40):
            prof = {"name": p["name"][:40]}
            skill = _num(p.get("skill", p.get("rank")))
            if skill is not None:
                prof["skill"] = skill
            profs.append(prof)
    extra = {
        "avgIlvl": _num(m.get("avgIlvl")) or None, "spec": _str(m.get("spec"), 40), "prefRoles": roles or None,
        "professions": profs or None, "att25": _num(m.get("att25")), "main": _str(m.get("main"), 100),
        "joinedAt": _num(m.get("joinedAt")), "lastSeen": _num(m.get("lastUpdate")) or None,
        "mainSpec": spec_of(m.get("mainSpec")), "offSpec": spec_of(m.get("offSpec")),
    }
    out.update({k: v for k, v in extra.items() if v is not None})
    if m.get("online") is True:
        out["online"] = True   # online when the game wrote the export, not now
    return out


def roster_data(export: dict, current: dict | None) -> dict | None:
    """The roster row's data from the export, merged with what the server has; None when there is nothing newer."""
    if not isinstance(export, dict) or export.get("v") != EXPORT_VERSION:
        return None
    r = export.get("roster")
    if not isinstance(r, dict):
        return None
    members = [x for x in map(member, _list(r.get("members")) or []) if x]
    if not members:
        return None
    at = export.get("at")
    current = current if isinstance(current, dict) else {}
    if _num(current.get("at")) and _num(at) and current["at"] >= at:
        return None   # an officer brought in a roster as new as this one, or newer
    if not r.get("complete"):
        # Only part of the guild: whoever is not in it stays as the server has them.
        mine = {m["key"] for m in members}
        # Their "online" was true at an older save, so it is dropped.
        members = [{k: v for k, v in m.items() if k != "online"}
                   for m in current.get("members") or [] if isinstance(m, dict) and m.get("key") not in mine] + members
    data = {"guild": export.get("guild"), "realm": export.get("realm"), "at": at, "members": members, "source": "OutlawOS"}
    if _num(at):
        data["onlineAt"] = at   # who was online is as of this save
    offset = _num(export.get("realmOffset"))
    if offset is not None and -840 <= offset <= 840:
        data["realmOffset"] = offset   # the realm's clock minus UTC, in minutes, for realm time in the app
    officer_max = _num(r.get("officerMax"))
    if officer_max is None:
        officer_max = _num(current.get("officerMaxRank"))
    if officer_max is not None:
        data["officerMaxRank"] = officer_max
    return data


def tidy(v):
    """The export as JSON: an empty Lua table is an empty list (every object in the export has fields)."""
    if isinstance(v, dict):
        if not v:
            return []
        return {str(k): tidy(x) for k, x in v.items() if x is not None}
    if isinstance(v, list):
        return [tidy(x) for x in v if x is not None]
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v


# guild_data kind -> the export's section and the field it goes under in the row's data
SECTIONS = {"polls": "polls", "bulletin": "posts", "gazette": "issues", "showcase": None, "bank": None}


def section_rows(export: dict) -> list[dict]:
    """The guild_data rows for the sections the export has. A section the game left out is not sent."""
    if not isinstance(export, dict) or export.get("v") != EXPORT_VERSION:
        return []
    rows = []
    for kind, field in SECTIONS.items():
        if kind not in export:
            continue
        value = tidy(export[kind])
        if field:
            data = {field: value if isinstance(value, list) else []}
        elif isinstance(value, dict):
            data = dict(value)
        else:
            continue
        data["at"] = export.get("at")
        rows.append({"kind": kind, "data": data})
    # The game's message of the day, in the same row the app's own goes in. Left out while the game had none.
    motd = export.get("motd")
    text = _str(motd.get("text"), 255) if isinstance(motd, dict) else None
    if text:
        rows.append({"kind": "motd", "data": {"motd": text, "at": export.get("at"), "from": "game"}})
    return rows


# What only officers read (officer_data): there only when an officer's client wrote the export.
OFFICER_SECTIONS = {"trials": "trials", "rosterlog": "events", "notes": "notes"}


def officer_rows(export: dict) -> list[dict]:
    """officer_data rows: recruit trials (0003), the roster log and OutlawOS's officer notes (0004)."""
    if not isinstance(export, dict) or export.get("v") != EXPORT_VERSION:
        return []
    rows = []
    for kind, field in OFFICER_SECTIONS.items():
        if kind in export:
            value = tidy(export[kind])
            rows.append({"kind": kind, "data": {"at": export.get("at"), field: value if isinstance(value, list) else []}})
    return rows


def trials_row(export: dict) -> dict | None:
    """officer_data 'trials', there only when an officer's client wrote the export."""
    return next((r for r in officer_rows(export) if r["kind"] == "trials"), None)


def _when(v) -> float:
    """Unix seconds from a server timestamp, 0 when it can't be read."""
    if not isinstance(v, str):
        return 0
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0


def leave_changes(export: dict, rows: list[dict], keys: dict[str, str]) -> list[dict]:
    """member_leave rows to write so the app matches the game's leave.

    rows: member_leave as the server has it. keys: lower-case name -> roster key.
    A leave set in the app after the game's newest word for that person stays until it is typed in game.
    A leave that came from the game and is no longer there (they came back early) is cleared.
    """
    if not isinstance(export, dict) or export.get("v") != EXPORT_VERSION or "leave" not in export:
        return []
    game = {}
    for e in tidy(export["leave"]) or []:
        if isinstance(e, dict) and _str(e.get("name"), 64) and _num(e.get("untilAt")):
            key = keys.get(e["name"].lower(), e["name"])
            game[key] = {"until": int(e["untilAt"]), "note": _str(e.get("note"), 80), "at": _num(e.get("at")) or 0}
    have = {r.get("member_key"): r for r in rows if isinstance(r, dict)}
    out = []
    for key, g in game.items():
        r = have.get(key)
        if r and r.get("source") == "app" and _when(r.get("updated_at")) > g["at"]:
            continue
        if r and r.get("leave_until") == g["until"] and r.get("note") == g["note"]:
            continue
        out.append({"member_key": key, "leave_until": g["until"], "note": g["note"], "source": "game"})
    for key, r in have.items():
        if key not in game and r.get("source") == "game" and r.get("leave_until") is not None:
            out.append({"member_key": key, "leave_until": None, "note": None, "source": "game"})
    return out


def roster_keys(*rosters) -> dict[str, str]:
    """Lower-case name -> member key, from the export's roster and the server's (mains win over alts)."""
    keys: dict[str, str] = {}
    for roster in rosters:
        members = roster.get("members") if isinstance(roster, dict) else None
        if isinstance(members, dict):
            members = list(members.values())
        for m in sorted((x for x in members or [] if isinstance(x, dict)), key=lambda x: bool(x.get("main"))):
            name, key = _str(m.get("name"), 64), _str(m.get("key"), 100)
            if name and key:
                keys.setdefault(name.lower(), key)
    return keys


class AppData:
    def __init__(self, cfg: Config, session: aiohttp.ClientSession | None = None):
        self.cfg = cfg
        self._session = session
        self._mtime: float | None = None
        self._sent_at = None
        self._roster_waiting: dict | None = None   # an export whose roster the server refused, tried each minute
        self._task: asyncio.Task | None = None

    @staticmethod
    def wanted(cfg: Config) -> bool:
        return bool(cfg.savedvars and cfg.supabase_url and cfg.supabase_url.startswith("https://") and cfg.supabase_service_key)

    async def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
        return self._session

    def _headers(self) -> dict:
        key = self.cfg.supabase_service_key or ""
        return {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    async def current(self, kind: str):
        """The data of one guild_data row as the server has it, {} when there is none, None when it can't be read."""
        url = f"{self.cfg.supabase_url.rstrip('/')}/rest/v1/guild_data?kind=eq.{kind}&select=data"
        s = await self.session()
        async with s.get(url, headers=self._headers()) as r:
            if r.status >= 300:
                log.warning("App roster: the server said %s: %s", r.status, (await r.text())[:200])
                return None
            rows = await r.json()
        return (rows[0].get("data") or {}) if rows else {}

    async def push(self, row, table: str = "guild_data", conflict: str = "kind") -> bool:
        """Writes a row, or a list of rows, replacing what has the same key."""
        url = f"{self.cfg.supabase_url.rstrip('/')}/rest/v1/{table}?on_conflict={conflict}"
        headers = {**self._headers(), "Prefer": "return=minimal,resolution=merge-duplicates"}
        stamp = {"updated_at": datetime.now(timezone.utc).isoformat()}
        if table != "member_leave":
            stamp["updated_by"] = "OutlawBot"
        body = [{**x, **stamp} for x in row] if isinstance(row, list) else {**row, **stamp}
        what = row.get("kind") if isinstance(row, dict) else table
        s = await self.session()
        async with s.post(url, json=body, headers=headers) as r:
            if r.status >= 300:
                log.warning("App %s: the server said %s: %s", what, r.status, (await r.text())[:200])
                return False
        return True

    async def read(self, table: str, query: str):
        """Rows of a table, None when they can't be read."""
        url = f"{self.cfg.supabase_url.rstrip('/')}/rest/v1/{table}?{query}"
        s = await self.session()
        async with s.get(url, headers=self._headers()) as r:
            if r.status >= 300:
                log.warning("App %s: the server said %s: %s", table, r.status, (await r.text())[:200])
                return None
            return await r.json()

    async def delete(self, table: str, query: str) -> bool:
        url = f"{self.cfg.supabase_url.rstrip('/')}/rest/v1/{table}?{query}"
        s = await self.session()
        async with s.delete(url, headers=self._headers()) as r:
            return r.status < 300

    async def tick(self) -> bool:
        """Sends the calendar and the roster if the game wrote the file since the last time. True when it sent."""
        try:
            mtime = os.path.getmtime(self.cfg.savedvars)
        except OSError:
            return False
        if mtime == self._mtime:
            await self.retry_roster()
            return False
        export = await asyncio.to_thread(luaparse.read_file, self.cfg.savedvars, "OutlawOSExport")
        row = calendar_row(export)
        if row is None or (self.cfg.expect_guild and row["data"].get("guild") != self.cfg.expect_guild):
            self._mtime = mtime
            return False
        if row["data"].get("at") == self._sent_at:
            self._mtime = mtime
            return False
        if not await self.push(row):
            return False   # the server is away: the whole save is tried again next round
        log.info("App calendar: sent %d events.", len(row["data"]["events"]))
        self._mtime, self._sent_at = mtime, row["data"].get("at")
        # Each part goes on its own, so one the server refuses never holds back the others. The rest is sent once a
        # save (a server without 0003 is not asked every minute); a refused roster is tried again each minute, since
        # ranks and characters hang on it.
        self._roster_waiting = None if await self.send_roster(export) else export
        if self._roster_waiting is not None:
            log.warning("App roster: not taken yet; trying again each minute.")
        await self.send_rest(export)
        return True

    async def retry_roster(self) -> None:
        if self._roster_waiting is not None and await self.send_roster(self._roster_waiting):
            self._roster_waiting = None

    async def send_rest(self, export: dict) -> None:
        sent = []
        for row in section_rows(export):
            if await self.push(row):
                sent.append(row["kind"])
        for row in officer_rows(export):   # one at a time: a server without 0004 still takes the trials
            if await self.push(row, table="officer_data"):
                sent.append(row["kind"])
        if "leave" in export:
            n = await self.send_leave(export)
            if n is not None:
                sent.append(f"leave ({n} changed)")
        if sent:
            log.info("App: sent %s.", ", ".join(sent))

    async def send_leave(self, export: dict) -> int | None:
        rows = await self.read("member_leave", "select=member_key,leave_until,note,source,updated_at")
        if rows is None:
            return None
        current = await self.current("roster")
        changes = leave_changes(export, rows, roster_keys(export.get("roster"), current or {}))
        if changes and not await self.push(changes, table="member_leave", conflict="member_key"):
            return None
        return len(changes)

    async def send_roster(self, export: dict) -> bool:
        """True when the roster went up or there was nothing to send; False to try again."""
        if not isinstance(export.get("roster"), dict):
            return True   # the web companion is off in game, so the export has no roster
        current = await self.current("roster")
        if current is None:
            return False
        data = roster_data(export, current)
        if data is None:
            return True
        if not await self.push({"kind": "roster", "data": data}):
            return False
        log.info("App roster: sent %d members.", len(data["members"]))
        return True

    def start(self):
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def _run(self):
        log.info("App calendar on: copying OutlawOS's calendar, roster and the rest to the app.")
        while True:
            try:
                await self.tick()
            except Exception as err:   # the app being away must never break the rest of the bot
                log.warning("App calendar: %s", err)
            await asyncio.sleep(60)
