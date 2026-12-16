"""OutlawBot: the Eastern Kingdoms Outlaws' Discord bot (it started as the LotW Bot).

What it does, each part switched on by its settings in .env (see .env.example):
  * Private submissions: posts in a submissions channel (Location of the Week, the Bounty Board) are copied to an
    officers' log channel, removed, and confirmed to the player by DM. (outlawbot/submissions.py)
  * The guild calendar: OutlawOS's calendar becomes Discord Scheduled Events, kept up to date, with an
    announcement and a phone-calendar file for each new event. (outlawbot/calendar_sync.py)
  * The Outlaws app's guild chat: #in-game-chat (WoWChat's /g channel) copied into the app, and the app's Guild
    messages posted there for WoWChat to carry into /g. (outlawbot/app_chat.py)
  * The Outlaws app's calendar: OutlawOS's events copied to the app each time the game saves. (outlawbot/app_data.py)

Start it with tray_launcher.pyw (no window, an icon by the clock) or run_bot.bat.
"""
import logging
import os
from pathlib import Path

import discord

from outlawbot import config, submissions
from outlawbot.calendar_sync import CalendarSync
from outlawbot.app_chat import AppChat
from outlawbot.app_data import AppData
from outlawbot.app_push import AppPush

HERE = Path(__file__).resolve().parent
logging.basicConfig(level=logging.INFO, format="[%(asctime)s] [%(levelname)-8s] %(name)s: %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S")
log = logging.getLogger("outlawbot")

CFG = config.load()

intents = discord.Intents.default()
intents.message_content = True   # must also be switched on in the developer portal


class OutlawBot(discord.Client):
    def __init__(self):
        super().__init__(intents=intents)
        self.calendar = CalendarSync(self, CFG, str(HERE / "calendar_state.json")) if CFG.calendar_on else None
        self.app_chat = AppChat(self, CFG) if CFG.app_chat_on else None
        self.app_data = AppData(CFG) if AppData.wanted(CFG) else None
        self.app_push = AppPush(self.app_data) if self.app_data and CFG.app_push_on else None

    async def setup_hook(self):
        if self.calendar:
            self.calendar.start()
        if self.app_chat:
            self.app_chat.start()
        if self.app_data:
            self.app_data.start()
        if self.app_push:
            self.app_push.start()

    async def on_ready(self):
        log.info("Logged in as %s.", self.user)
        for r in CFG.routes:
            log.info("Private submissions: %s (channel %s -> log %s).", r.name, r.channel_id, r.log_channel_id)
        if not CFG.routes:
            log.info("No submission channels set.")
        log.info("Calendar sync: %s.", "on" if self.calendar else "off (set GUILD_ID and OUTLAWOS_SAVEDVARS in .env)")
        log.info("App chat: %s.", "on" if self.app_chat else "off (set APP_CHAT_CHANNEL_ID or OFFICER_CHAT_CHANNEL_ID, SUPABASE_URL and SUPABASE_SERVICE_KEY in .env)")
        log.info("App calendar: %s.", "on" if self.app_data else "off (set OUTLAWOS_SAVEDVARS, SUPABASE_URL and SUPABASE_SERVICE_KEY in .env)")
        log.info("App alerts: %s.", "on" if self.app_push else "off (APP_ALERTS=off in .env, or the app calendar is off)")

    async def on_message(self, message: discord.Message):
        if self.app_chat:
            try:
                if await self.app_chat.on_message(message):
                    return
            except Exception as err:   # the app being away must never break the rest of the bot
                log.warning("App chat: %s", err)
        await submissions.handle(self, CFG, message)


if __name__ == "__main__":
    os.chdir(HERE)
    OutlawBot().run(CFG.token, log_handler=None)
