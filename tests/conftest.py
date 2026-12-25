from __future__ import annotations

import discord
import pytest
from discord.ext import commands

from services.database import Database

COGS = (
    "cogs.owner",
    "cogs.help",
    "cogs.setup",
    "cogs.admin",
    "cogs.logging",
    "cogs.levels",
    "cogs.sticky",
    "cogs.starboard",
    "cogs.backup",
    "cogs.antiraid",
    "cogs.rolepanel",
    "cogs.verify",
    "cogs.tempvoice",
    "cogs.welcome",
    "cogs.sticky_roles",
    "cogs.temp_roles",
    "cogs.counters",
    "cogs.invites",
    "cogs.perm_audit",
    "cogs.tickets",
    "cogs.polls",
    "cogs.reminders",
    "cogs.tags",
    "cogs.autorespond",
    "cogs.afk",
    "cogs.giveaway",
    "cogs.event",
    "cogs.announce",
    "cogs.tools",
    "cogs.info",
    "cogs.radar",
    "cogs.suggestions",
)


@pytest.fixture
async def db(tmp_path):
    database = Database(tmp_path / "test.db")
    await database.connect()
    yield database
    await database.close()


@pytest.fixture
async def bot(db):
    intents = discord.Intents.default()
    intents.members = True
    intents.message_content = True
    bot = commands.Bot(
        command_prefix=commands.when_mentioned_or(".!"),
        intents=intents,
        help_command=None,
    )
    bot.db = db
    bot.settings = type("Settings", (), {"dev_guild_id": None})()
    for extension in COGS:
        await bot.load_extension(extension)
    yield bot
    await bot.close()
