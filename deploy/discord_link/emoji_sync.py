# SPDX-License-Identifier: AGPL-3.0-or-later
"""Opt-in upload of public, guild-owned emoji. No target edits or deletes."""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import sqlite3
import time
from urllib.parse import urlsplit

import aiohttp
import discord

log = logging.getLogger(__name__)
NAME = re.compile(r"[a-zA-Z0-9_]{2,32}")


def _id(value):
    if not re.fullmatch("[1-9][0-9]{0,19}", str(value)):
        raise ValueError("Invalid emoji or community ID")
    return str(value)


def _image_uri(data):
    if len(data) > 1024 * 1024:
        raise ValueError("Oversized emoji")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        fmt = "png"
    elif data.startswith((b"GIF89a", b"GIF87a")):
        fmt = "gif"
    elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        fmt = "webp"
    else:
        raise ValueError("Invalid emoji image")
    return f"data:image/{fmt};base64," + base64.b64encode(data).decode("ascii")


class EmojiSync:
    """A database belongs to one guild pair. Run this before the first mirror.sync()."""

    def __init__(
        self, bot, db: sqlite3.Connection, http: aiohttp.ClientSession, config: dict
    ):
        self.bot, self.db, self.http = bot, db, http
        self.source = _id(config["discord_guild"])
        self.target = _id(config["fluxer_guild"])
        self.enabled = config.get("sync_emojis") is True
        self.token = config.get("fluxer_token")
        ids = config.get("emoji_ids")
        if ids is not None and not isinstance(ids, list):
            raise TypeError("emoji_ids must be a list of Discord emoji IDs")
        self.allow = None if ids is None else {_id(uid) for uid in ids}
        base = config["fluxer_url"].rstrip("/")
        origin = urlsplit(base)
        if (
            origin.scheme != "https"
            or not origin.hostname
            or origin.username is not None
            or origin.path
            or origin.query
            or origin.fragment
        ):
            raise ValueError("fluxer_url must be an HTTPS origin")
        self.endpoint = f"{base}/api/v1/guilds/{self.target}/emojis"
        self.next_run = 0
        self.lock = asyncio.Lock()
        db.executescript("""
            CREATE TABLE IF NOT EXISTS emoji_links(
                discord TEXT PRIMARY KEY, fluxer TEXT NOT NULL,
                name TEXT NOT NULL, animated INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS discord_emoji_pending(
                discord TEXT PRIMARY KEY, name TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS discord_emoji_retired(discord TEXT PRIMARY KEY);
        """)

    async def _request(self, data=None):
        if not self.token:
            raise ValueError("Fluxer bot token missing")
        async with self.http.request(
            "GET" if data is None else "POST",
            self.endpoint,
            json=data,
            headers={"Authorization": f"Bot {self.token}"},
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=25),
        ) as response:
            if response.status == 429:
                self.next_run = time.monotonic() + max(
                    1, float(response.headers.get("Retry-After", 60))
                )
            if response.status not in (200, 201):
                raise RuntimeError(f"Fluxer emoji HTTP {response.status}")
            return await response.json()

    def _link(self, source, target):
        name = target["name"]
        if not NAME.fullmatch(name):
            raise ValueError("Unexpected Fluxer emoji name")
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO emoji_links VALUES (?,?,?,?)",
                (source, _id(target["id"]), name, int(bool(target["animated"]))),
            )
            self.db.execute(
                "DELETE FROM discord_emoji_pending WHERE discord=?", (source,)
            )

    async def sync(self):
        if not self.enabled or self.lock.locked() or time.monotonic() < self.next_run:
            return 0
        async with self.lock:
            # Poll at most every ten minutes when up to date. Batches resume earlier.
            self.next_run = time.monotonic() + 600
            guild = self.bot.get_guild(int(self.source))
            if not guild or guild.unavailable or str(guild.id) != self.source:
                return 0
            uploaded = 0
            try:
                targets = {_id(e["id"]): e for e in await self._request()}
                names = {t["name"].casefold() for t in targets.values()}
                known = dict(
                    self.db.execute("SELECT discord,fluxer FROM emoji_links").fetchall()
                )
                for source, target in known.items():
                    if target in targets:
                        self._link(source, targets[target])
                    else:
                        # A moderator may have removed the emoji. Never resurrect it.
                        with self.db:
                            self.db.execute(
                                "DELETE FROM emoji_links WHERE discord=?", (source,)
                            )
                            self.db.execute(
                                "INSERT OR IGNORE INTO discord_emoji_retired VALUES (?)",
                                (source,),
                            )
                retired = {
                    r[0]
                    for r in self.db.execute(
                        "SELECT discord FROM discord_emoji_retired"
                    )
                }
                pending = dict(
                    self.db.execute(
                        "SELECT discord,name FROM discord_emoji_pending"
                    ).fetchall()
                )
                for emoji in await guild.fetch_emojis():
                    source = _id(emoji.id)
                    if (
                        source in known
                        or source in retired
                        or str(emoji.guild_id) != self.source
                        or (self.allow is not None and source not in self.allow)
                        or not emoji.available
                        or emoji.managed
                        or emoji.roles
                        or not emoji.is_usable()
                        or not NAME.fullmatch(emoji.name or "")
                    ):
                        continue
                    if uploaded >= 5:
                        self.next_run = time.monotonic() + 30
                        break
                    # An ambiguous POST must never auto-bind an unrelated target after a restart.
                    if source in pending and pending[source].casefold() in names:
                        log.warning(
                            "Emoji upload needs owner reconciliation (ID %s)", source
                        )
                        continue
                    name = emoji.name
                    if name.casefold() in names:
                        suffix = "_d" + source
                        name = name[: 32 - len(suffix)] + suffix
                        if name.casefold() in names:
                            continue
                    try:
                        image = _image_uri(await emoji.read())
                    except (discord.NotFound, ValueError):
                        continue
                    with self.db:
                        self.db.execute(
                            "INSERT OR REPLACE INTO discord_emoji_pending VALUES (?,?)",
                            (source, name),
                        )
                    result = await self._request({"name": name, "image": image})
                    self._link(source, result)
                    names.add(result["name"].casefold())
                    uploaded += 1
            except (
                discord.HTTPException,
                aiohttp.ClientError,
                TimeoutError,
                ValueError,
                RuntimeError,
                KeyError,
                TypeError,
            ) as error:
                # HTTP exception representations may contain credentials or response bodies.
                log.warning("Discord emoji sync deferred (%s)", type(error).__name__)
            return uploaded
