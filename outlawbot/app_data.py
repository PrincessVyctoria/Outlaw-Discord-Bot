"""The OutlawOS calendar and roster, in the Outlaws app.

The same export the Discord calendar reads (OutlawOSExport in SavedVariables\\OutlawOS.lua, written on /reload and
logout) is copied to the app's shared server each time the game writes it: the calendar as guild_data 'calendar', and
the roster (there when OutlawOS's web companion is switched on) as guild_data 'roster'. The app shows those events
beside its own, and its members, ranks and classes follow the roster.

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
    }
    out.update({k: v for k, v in extra.items() if v is not None})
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
        members = [m for m in current.get("members") or [] if isinstance(m, dict) and m.get("key") not in mine] + members
    data = {"guild": export.get("guild"), "realm": export.get("realm"), "at": at, "members": members, "source": "OutlawOS"}
    officer_max = _num(r.get("officerMax"))
    if officer_max is None:
        officer_max = _num(current.get("officerMaxRank"))
    if officer_max is not None:
        data["officerMaxRank"] = officer_max
    return data


class AppData:
    def __init__(self, cfg: Config, session: aiohttp.ClientSession | None = None):
        self.cfg = cfg
        self._session = session
        self._mtime: float | None = None
        self._sent_at = None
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

    async def push(self, row: dict) -> bool:
        url = f"{self.cfg.supabase_url.rstrip('/')}/rest/v1/guild_data?on_conflict=kind"
        headers = {**self._headers(), "Prefer": "return=minimal,resolution=merge-duplicates"}
        row = {**row, "updated_at": datetime.now(timezone.utc).isoformat(), "updated_by": "OutlawBot"}
        s = await self.session()
        async with s.post(url, json=row, headers=headers) as r:
            if r.status >= 300:
                log.warning("App %s: the server said %s: %s", row.get("kind"), r.status, (await r.text())[:200])
                return False
        return True

    async def tick(self) -> bool:
        """Sends the calendar and the roster if the game wrote the file since the last time. True when it sent."""
        try:
            mtime = os.path.getmtime(self.cfg.savedvars)
        except OSError:
            return False
        if mtime == self._mtime:
            return False
        export = await asyncio.to_thread(luaparse.read_file, self.cfg.savedvars, "OutlawOSExport")
        row = calendar_row(export)
        if row is None or (self.cfg.expect_guild and row["data"].get("guild") != self.cfg.expect_guild):
            self._mtime = mtime
            return False
        if row["data"].get("at") == self._sent_at:
            self._mtime = mtime
            return False
        sent = await self.push(row)
        if sent:
            log.info("App calendar: sent %d events.", len(row["data"]["events"]))
            ok = await self.send_roster(export)
        if sent and ok:
            self._mtime, self._sent_at = mtime, row["data"].get("at")
            return True
        return False   # tried again next round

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
        log.info("App calendar on: copying OutlawOS's calendar and roster to the app.")
        while True:
            try:
                await self.tick()
            except Exception as err:   # the app being away must never break the rest of the bot
                log.warning("App calendar: %s", err)
            await asyncio.sleep(60)
