# SPDX-License-Identifier: AGPL-3.0-or-later
"""Run the Fluxer link service on the private Compose network."""

import argparse
import asyncio
import json
import logging
import os
import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import discord
from aiohttp import web
from discord.ext import commands

from link import ID, Link
from mapping import propose_channels
from mirror import Mirror
from roles import Roles, propose_roles

log = logging.getLogger("discord_link")


def configure(path):
    c = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    for key in ("discord_guild", "fluxer_guild", "client_id", "panel_channel"):
        if not ID.fullmatch(c[key]):
            raise ValueError("invalid id for " + key)
    if not re.fullmatch(r"https://[a-zA-Z0-9.-]+", c["fluxer_url"]):
        raise ValueError("invalid Fluxer origin")
    if not all(c[k] for k in ("discord_token", "client_secret", "fluxer_token")):
        raise ValueError("missing credentials")
    c["key"] = os.environ["DISCORD_LINK_KEY"]
    if len(c["key"]) < 48:
        raise ValueError("invalid service key")
    return c


class Panel:
    def __init__(self, db, http, c):
        self.db, self.http, self.c = db, http, c
        self.channel = c["panel_channel"]
        self.route = "/channels/" + self.channel
        self.message = {
            "content": "**Discordで参加確認**\n[Discordと連携する]("
            + c["fluxer_url"]
            + "/discord-link)\n"
            "このFluxerにログインし、元のDiscordサーバーに参加しているアカウントで認証してください。本人確認後にロールを引き継げます。\n"
            "投稿の同期は任意です。同意した投稿は本人名義で元の投稿日時に表示されます。過去ログとリアクションは個別に選べます。リアクションを同期すると、押した人の一覧にあなたのFluxer名が表示されます。転送をオフにしてもロールは維持されます。",
            "allowed_mentions": {"parse": []},
        }

    async def api(self, method, path, **kwargs):
        async with self.http.request(
            method,
            self.c["fluxer_url"] + "/api/v1" + path,
            headers={"Authorization": "Bot " + self.c["fluxer_token"]},
            allow_redirects=False,
            **kwargs,
        ) as res:
            if res.status == 204:
                return None
            if res.status == 404 and method == "GET":
                return None
            if res.status not in (200, 201):
                raise ValueError("panel request failed")
            return await res.json()

    async def sync(self, force=False):
        row = self.db.execute(
            "SELECT message,cursor FROM panel WHERE channel=?", (self.channel,)
        ).fetchone()
        saved, cursor = row or (None, None)
        target = await self.api("GET", self.route)
        if (
            not target
            or target.get("guild_id") != self.c["fluxer_guild"]
            or target.get("type") != 0
        ):
            raise ValueError("panel channel unavailable")
        messages = self.route + "/messages"
        recent = await self.api("GET", messages, params={"limit": "25"})
        if recent is None:
            raise ValueError()
        fresh = [
            m
            for m in recent
            if int(m["id"]) > int(cursor or "0")
            and not m.get("webhook_id")
            and not m["author"].get("bot")
            and m.get("content", "").strip() in ("/init", "!init")
        ]
        if fresh:
            guild = await self.api("GET", "/guilds/" + self.c["fluxer_guild"])
            force = force or any(m["author"]["id"] == guild["owner_id"] for m in fresh)
        cursor = str(max([int(cursor or "0")] + [int(m["id"]) for m in recent]))
        if saved or force:
            old = await self.api("GET", messages + "/" + saved) if saved else None
            if not old:
                saved = (await self.api("POST", messages, json=self.message))["id"]
                with self.db:
                    self.db.execute(
                        "INSERT OR REPLACE INTO panel VALUES(?,?,?)",
                        (self.channel, saved, cursor),
                    )
            elif old["content"] != self.message["content"]:
                await self.api("PATCH", messages + "/" + saved, json=self.message)
            if not old or not old.get("pinned"):
                await self.api("PUT", self.route + "/pins/" + saved)
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO panel VALUES(?,?,?)",
                (self.channel, saved, cursor),
            )


async def periodic(label, job, interval):
    while True:
        try:
            await job()
        except Exception as exc:  # noqa: BLE001 - isolate jobs without leaking tokens
            log.warning("%s retry pending (%s)", label, type(exc).__name__)
        await asyncio.sleep(interval)


def finish_removals(db):
    """Release an old pair only after its copies and managed grants are gone."""
    with db:
        db.execute("""
        DELETE FROM links WHERE active=0
          AND NOT EXISTS (SELECT 1 FROM mirror_messages WHERE author=links.discord)
          AND NOT EXISTS (SELECT 1 FROM mirror_work WHERE author=links.discord)
          AND NOT EXISTS (SELECT 1 FROM mirror_reactors WHERE actor=links.discord)
          AND NOT EXISTS (SELECT 1 FROM mirror_reaction_state WHERE actor=links.discord)
          AND NOT EXISTS (SELECT 1 FROM discord_role_grants WHERE member=links.fluxer)
        """)


async def start(args):
    config = configure(args.config)
    os.umask(0o077)
    db = sqlite3.connect(args.db)
    intents = discord.Intents.none()
    intents.guilds = intents.guild_messages = intents.guild_reactions = (
        intents.message_content
    ) = True
    intents.emojis_and_stickers = bool(
        config.get("sync_emojis") or args.import_stickers
    )
    bot = commands.Bot(
        command_prefix=[],
        intents=intents,
        max_messages=None,
        help_command=None,
        allowed_mentions=discord.AllowedMentions.none(),
        chunk_guilds_at_startup=False,
    )
    async with (
        aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=20), cookie_jar=aiohttp.DummyCookieJar()
        ) as http,
        bot,
    ):
        link = Link(db, http, config)
        panel = Panel(db, http, config)
        roles = Roles(bot, db, http, config)
        mirror = Mirror(bot, db, http, config)
        if args.init:
            await panel.sync(force=True)
            return
        if args.import_stickers:
            from sticker_sync import StickerSync

            if not config.get("sticker_ids"):
                raise ValueError("Specify the approved sticker IDs first")
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(bot.start(config["discord_token"]))
                await asyncio.wait_for(bot.wait_until_ready(), timeout=30)
                try:
                    if str(bot.user.id) != config["client_id"]:
                        raise ValueError("Discord application mismatch")
                    stickers = StickerSync(
                        bot, db, http, dict(config, sync_stickers=True)
                    )
                    print("Uploaded:", await stickers.sync())
                    mapped = {
                        r[0] for r in db.execute("SELECT discord FROM sticker_links")
                    }
                    missing = set(config["sticker_ids"]) - mapped
                    print("Unmapped:", len(missing))
                    if missing:
                        raise ValueError("Some stickers were not imported")
                finally:
                    await bot.close()
            return
        if args.preview:
            source = config["discord_guild"]
            target = config["fluxer_guild"]

            async def read(origin, guild, token, kind):
                items = await link.json(
                    "GET",
                    f"{origin}/guilds/{guild}/{kind}",
                    headers={"Authorization": "Bot " + token},
                )
                return [dict(i, guild_id=guild) for i in items]

            async def pair(kind):
                return (
                    await read(
                        "https://discord.com/api/v10",
                        source,
                        config["discord_token"],
                        kind,
                    ),
                    await read(
                        config["fluxer_url"] + "/api/v1",
                        target,
                        config["fluxer_token"],
                        kind,
                    ),
                )

            dc, fc = await pair("channels")
            dr, fr = await pair("roles")
            result = {
                "roles": propose_roles(
                    [
                        SimpleNamespace(
                            id=int(r["id"]),
                            name=r["name"],
                            managed=r.get("managed", False),
                        )
                        for r in dr
                    ],
                    fr,
                    source,
                    target,
                ),
                "channels": propose_channels(dc, fc),
                "panel_exists": any(x["id"] == config["panel_channel"] for x in fc),
            }
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return
        if db.execute(
            "SELECT 1 FROM consent WHERE scope!=?", (link.scope(),)
        ).fetchone():
            raise RuntimeError(
                "Revoke prior links with the old configuration before changing channel mappings"
            )
        mirror.install()
        runner = web.AppRunner(link.app(), access_log=None)
        await runner.setup()
        try:

            async def ready_jobs():
                await bot.wait_until_ready()
                if str(bot.user.id) != config["client_id"]:
                    raise ValueError("Discord application mismatch")
                if not bot.get_guild(int(config["discord_guild"])):
                    raise ValueError("Discord guild missing")
                await web.TCPSite(runner, "0.0.0.0", 8091).start()

                async def maintain():
                    link.expire()
                    await mirror.sync()
                    finish_removals(db)

                async with asyncio.TaskGroup() as jobs:
                    jobs.create_task(periodic("panel", panel.sync, 30))
                    jobs.create_task(periodic("roles", roles.sync, 120))
                    jobs.create_task(periodic("mirror", maintain, 12))
                    if config.get("sync_emojis"):
                        from emoji_sync import EmojiSync

                        emojis = EmojiSync(bot, db, http, config)
                        jobs.create_task(periodic("emoji", emojis.sync, 30))

            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(bot.start(config["discord_token"]))
                tasks.create_task(ready_jobs())
        finally:
            await runner.cleanup()
            db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="/run/link/config.json")
    parser.add_argument("--db", default="/state/link.sqlite")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--init", action="store_true")
    group.add_argument("--import-stickers", action="store_true")
    group.add_argument("--preview", action="store_true")
    logging.basicConfig(level=logging.WARNING)
    logging.getLogger("discord").setLevel(logging.CRITICAL)
    try:
        asyncio.run(start(parser.parse_args()))
    except Exception as exc:  # noqa: BLE001 - avoid logging credentials in exceptions
        raise SystemExit("Link startup failed: " + type(exc).__name__) from None
