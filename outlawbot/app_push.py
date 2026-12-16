"""Alerts on members' phones from the Outlaws app: a new news post or app event for everyone who turned alerts on,
and a sign-in waiting to be let in for the officers. Phones register in the app's push_tokens table
(supabase/migrations/0006_push.sql in the app); this sends through Expo's push service. Off until that table exists,
and nothing is sent for what was there before the bot started."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

log = logging.getLogger("outlawbot.app_push")

EXPO_PUSH = "https://exp.host/--/api/v2/push/send"
CHUNK = 100   # Expo takes at most 100 messages in one request


def clip(text: str | None, n: int) -> str:
    t = " ".join((text or "").split())
    return t if len(t) <= n else t[: n - 1].rstrip() + "…"


def alerts(news: list, events: list, waiting: list) -> list[dict]:
    """What to say, and to whom ('all' or 'officers'), for new rows."""
    out = []
    for n in news:
        out.append({"to": "all", "title": clip(f"Guild news: {n.get('title') or 'a new post'}", 80),
                    "body": clip(n.get("body"), 140), "data": {"postId": n.get("id")}})
    for e in events:
        if e.get("canceled"):
            continue
        when = e.get("start_at")
        d = datetime.fromtimestamp(when, timezone.utc) if isinstance(when, (int, float)) else None
        day = f"{d:%a %b} {d.day}" if d else ""   # (%-d is not on Windows)
        out.append({"to": "all", "title": clip(f"New event: {e.get('title') or 'Event'}", 80),
                    "body": clip(f"{day}. Tap to sign up." if day else "Tap to sign up.", 140), "data": {"eventId": e.get("id")}})
    for p in waiting:
        out.append({"to": "officers", "title": "Someone is waiting to be let in",
                    "body": clip(f"{p.get('discord_name') or 'A new sign-in'} signed in to the Outlaws app.", 140),
                    "data": {"tab": "admin"}})
    return out


def messages(items: list[dict], tokens: list[dict], profiles: list[dict], officer_max: int) -> list[dict]:
    """Expo messages: each alert to each phone of an approved member (officers' alerts to officers only)."""
    by_id = {p.get("id"): p for p in profiles if isinstance(p, dict)}
    out = []
    for t in tokens:
        p = by_id.get(t.get("user_id"))
        if not p or not p.get("approved") or not str(t.get("token") or "").startswith(("ExponentPushToken[", "ExpoPushToken[")):
            continue
        officer = isinstance(p.get("rank_index"), int) and p["rank_index"] <= officer_max
        for a in items:
            if a["to"] == "officers" and not officer:
                continue
            out.append({"to": t["token"], "title": a["title"], "body": a["body"], "data": a["data"],
                        "sound": "default", "channelId": "news", "priority": "high"})
    return out


class AppPush:
    def __init__(self, data):
        self.data = data          # the AppData: its session and its read of the server
        self._since: str | None = None
        self._task: asyncio.Task | None = None

    async def tick(self) -> int:
        """Sends alerts for rows newer than the last look. Returns how many messages went."""
        if self._since is None:
            # Only alerts for what comes after the bot started, and only once the app's table is there.
            if await self.data.read("push_tokens", "select=token&limit=1") is None:
                return 0
            self._since = datetime.now(timezone.utc).isoformat()
            return 0
        since = self._since.replace("+", "%2B")
        news = await self.data.read("news", f"select=id,title,body,created_at&created_at=gt.{since}&order=created_at")
        events = await self.data.read("app_events", f"select=id,title,start_at,canceled,created_at&created_at=gt.{since}&order=created_at")
        waiting = await self.data.read("profiles", f"select=id,discord_name,created_at&approved=is.false&created_at=gt.{since}")
        if news is None or events is None or waiting is None:
            return 0   # tried again next round, from the same time
        # From the newest row seen, by the server's clock, so a PC clock a little off misses nothing.
        seen = [r.get("created_at") for r in news + events + waiting if isinstance(r.get("created_at"), str)]
        self._since = max([self._since, *seen])
        items = alerts(news, events, waiting)
        if not items:
            return 0
        tokens = await self.data.read("push_tokens", "select=token,user_id")
        profiles = await self.data.read("profiles", "select=id,approved,rank_index&approved=is.true")
        settings = await self.data.read("guild_settings", "select=officer_max_rank&limit=1")
        if tokens is None or profiles is None:
            return 0
        officer_max = (settings or [{}])[0].get("officer_max_rank", 3) if settings else 3
        msgs = messages(items, tokens, profiles, officer_max if isinstance(officer_max, int) else 3)
        sent = 0
        for i in range(0, len(msgs), CHUNK):
            sent += await self.send(msgs[i:i + CHUNK])
        if sent:
            log.info("App alerts: sent %d to phones.", sent)
        return sent

    async def send(self, batch: list[dict]) -> int:
        s = await self.data.session()
        async with s.post(EXPO_PUSH, json=batch, headers={"Accept": "application/json", "Content-Type": "application/json"}) as r:
            if r.status >= 300:
                log.warning("App alerts: Expo said %s: %s", r.status, (await r.text())[:200])
                return 0
            tickets = (await r.json()).get("data") or []
        gone = [m["to"] for m, t in zip(batch, tickets)
                if isinstance(t, dict) and t.get("status") == "error" and (t.get("details") or {}).get("error") == "DeviceNotRegistered"]
        for token in gone:   # an uninstalled app: its token is dropped
            await self.data.delete("push_tokens", f"token=eq.{token}")
        return sum(1 for t in tickets if isinstance(t, dict) and t.get("status") == "ok")

    def start(self):
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def _run(self):
        while True:
            try:
                await self.tick()
            except Exception as err:   # alerts being away must never break the rest of the bot
                log.warning("App alerts: %s", err)
            await asyncio.sleep(60)
