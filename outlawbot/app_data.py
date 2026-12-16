"""The OutlawOS calendar, in the Outlaws app.

The same export the Discord calendar reads (OutlawOSExport in SavedVariables\\OutlawOS.lua, written on /reload and
logout) is copied to the app's shared server as one row, guild_data 'calendar', each time the game writes it. The app
shows those events beside its own and keeps its members' sign-ups next to the game's count.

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

    async def push(self, row: dict) -> bool:
        key = self.cfg.supabase_service_key or ""
        url = f"{self.cfg.supabase_url.rstrip('/')}/rest/v1/guild_data?on_conflict=kind"
        headers = {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json",
                   "Prefer": "return=minimal,resolution=merge-duplicates"}
        row = {**row, "updated_at": datetime.now(timezone.utc).isoformat(), "updated_by": "OutlawBot"}
        s = await self.session()
        async with s.post(url, json=row, headers=headers) as r:
            if r.status >= 300:
                log.warning("App calendar: the server said %s: %s", r.status, (await r.text())[:200])
                return False
        return True

    async def tick(self) -> bool:
        """Sends the calendar if the game wrote the file since the last time. True when it sent."""
        try:
            mtime = os.path.getmtime(self.cfg.savedvars)
        except OSError:
            return False
        if mtime == self._mtime:
            return False
        export = await asyncio.to_thread(luaparse.read_file, self.cfg.savedvars, "OutlawOSExport")
        row = calendar_row(export)
        if row is None:
            self._mtime = mtime
            return False
        if self.cfg.expect_guild and row["data"].get("guild") != self.cfg.expect_guild:
            self._mtime = mtime
            return False
        if row["data"].get("at") == self._sent_at:
            self._mtime = mtime
            return False
        if await self.push(row):
            self._mtime, self._sent_at = mtime, row["data"].get("at")
            log.info("App calendar: sent %d events.", len(row["data"]["events"]))
            return True
        return False   # tried again next round

    def start(self):
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def _run(self):
        log.info("App calendar on: copying OutlawOS's calendar to the app.")
        while True:
            try:
                await self.tick()
            except Exception as err:   # the app being away must never break the rest of the bot
                log.warning("App calendar: %s", err)
            await asyncio.sleep(60)
