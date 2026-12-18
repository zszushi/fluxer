# SPDX-License-Identifier: AGPL-3.0-or-later
"""One-way, opt-in guild sticker import. No target edits, deletes or arbitrary URLs."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import re
import sqlite3
import struct
import time
import unicodedata
from urllib.parse import urlsplit

import aiohttp
import discord

log = logging.getLogger(__name__)
FORMATS = {
    discord.StickerFormatType.png,
    discord.StickerFormatType.apng,
    discord.StickerFormatType.gif,
}
MAX_BYTES = 512 * 1024
BATCH_SIZE = 5


def _id(value):
    if not re.fullmatch("[1-9][0-9]{0,19}", str(value)):
        raise ValueError("Invalid sticker or community ID")
    return str(value)


def _text(value, limit):
    value = "".join(
        c
        for c in str(value or "")
        if unicodedata.category(c) not in {"Cc", "Cs"}
        and c not in "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
    )
    return (
        value.encode("utf-16-le")[: 2 * limit]
        .decode("utf-16-le", errors="ignore")
        .strip()
    )


def _key(name):
    return unicodedata.normalize("NFKC", name).strip().casefold()


def _metadata(sticker):
    name = _text(sticker.name, 30)
    if len(name) < 2:
        raise ValueError("Invalid sticker name")
    tags = [_text(tag, 30) for tag in (sticker.emoji or "").split(",")]
    return {
        "name": name,
        "description": _text(sticker.description, 500) or None,
        "tags": list(dict.fromkeys(tag for tag in tags if tag))[:10],
    }


def _image_uri(data, kind):
    # GuildSticker.read() reads a Discord CDN asset. Reject malformed and oversized headers
    # before encoding. The Fluxer asset service performs actual decoding and validation.
    if not isinstance(data, bytes) or not 13 <= len(data) <= MAX_BYTES:
        raise ValueError("Invalid sticker size")
    if kind == discord.StickerFormatType.gif:
        if not data.startswith((b"GIF89a", b"GIF87a")):
            raise ValueError("Expected GIF")
        width, height = struct.unpack_from("<HH", data, 6)
        mime = "gif"
    elif (
        kind in {discord.StickerFormatType.png, discord.StickerFormatType.apng}
        and len(data) >= 33
        and data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
    ):
        width, height = struct.unpack_from(">II", data, 16)
        mime = "apng" if kind == discord.StickerFormatType.apng else "png"
    else:
        raise ValueError("Unsupported sticker format")
    if not (128 <= width <= 512 and 128 <= height <= 512):
        raise ValueError("Unsupported sticker dimensions")
    return f"data:image/{mime};base64," + base64.b64encode(data).decode("ascii")


class StickerSync:
    """The SQLite database and bot tokens are scoped to one Discord/Fluxer guild pair."""

    def __init__(
        self, bot, db: sqlite3.Connection, http: aiohttp.ClientSession, config: dict
    ):
        self.bot, self.db, self.http = bot, db, http
        self.source, self.target = (
            _id(config["discord_guild"]),
            _id(config["fluxer_guild"]),
        )
        self.enabled = config.get("sync_stickers") is True
        self.token = config.get("fluxer_token")
        ids = config.get("sticker_ids")
        if ids is not None and not isinstance(ids, list):
            raise TypeError("sticker_ids must be a list of Discord sticker IDs")
        self.allow = None if ids is None else {_id(uid) for uid in ids}
        origin = config["fluxer_url"].rstrip("/")
        parsed = urlsplit(origin)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.path
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("fluxer_url must be an HTTPS origin")
        self.endpoint = f"{origin}/api/v1/guilds/{self.target}/stickers"
        self.next_run = 0
        self.last_attempt = 0
        self.lock = asyncio.Lock()
        db.executescript("""
            CREATE TABLE IF NOT EXISTS sticker_links(
                discord TEXT PRIMARY KEY, fluxer TEXT NOT NULL, name TEXT NOT NULL,
                animated INTEGER NOT NULL, digest TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS discord_sticker_pending(
                discord TEXT PRIMARY KEY, name TEXT NOT NULL, digest TEXT UNIQUE NOT NULL
            );
            CREATE TABLE IF NOT EXISTS discord_sticker_retired(
                discord TEXT PRIMARY KEY, digest TEXT NOT NULL
            );
        """)

    async def _request(self, payload=None):
        async with self.http.request(
            "GET" if payload is None else "POST",
            self.endpoint,
            headers={"Authorization": f"Bot {self.token}"},
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=25),
            json=payload,
        ) as response:
            if response.status == 429:
                self.next_run = time.monotonic() + max(
                    1, float(response.headers.get("Retry-After", 60))
                )
            if response.status not in (200, 201):
                # Explicit rejection can be retried; ambiguous failures must not duplicate a POST.
                if (
                    payload is not None
                    and 400 <= response.status < 500
                    and response.status != 408
                ):
                    with self.db:
                        self.db.execute(
                            "DELETE FROM discord_sticker_pending WHERE name=?",
                            (payload["name"],),
                        )
                raise RuntimeError(f"Fluxer sticker HTTP {response.status}")
            return await response.json()

    def _link(self, source, target, digest):
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO sticker_links VALUES(?,?,?,?,?)",
                (
                    source,
                    _id(target["id"]),
                    target["name"],
                    int(bool(target["animated"])),
                    digest,
                ),
            )
            self.db.execute(
                "DELETE FROM discord_sticker_pending WHERE discord=?", (source,)
            )

    def _reconcile(self, targets):
        known = {}
        for source, target, digest in self.db.execute(
            "SELECT discord,fluxer,digest FROM sticker_links"
        ).fetchall():
            item = targets.get(target)
            if item:
                known[source] = target
                self._link(source, item, digest)
            else:
                # Removal on Fluxer is deliberate. Do not resurrect by source ID or by content.
                with self.db:
                    self.db.execute(
                        "DELETE FROM sticker_links WHERE discord=?", (source,)
                    )
                    self.db.execute(
                        "INSERT OR IGNORE INTO discord_sticker_retired VALUES(?,?)",
                        (source, digest),
                    )
        return known

    async def sync(self):
        if (
            not self.enabled
            or not self.token
            or self.lock.locked()
            or time.monotonic() < self.next_run
        ):
            return 0
        async with self.lock:
            self.next_run = time.monotonic() + 600
            guild = self.bot.get_guild(int(self.source))
            if guild is None or guild.unavailable or str(guild.id) != self.source:
                return 0
            uploaded = 0
            try:
                targets = {_id(item["id"]): item for item in await self._request()}
                names = {_key(t["name"]) for t in targets.values()}
                known = self._reconcile(targets)
                hashes = {
                    digest: targets[target]
                    for digest, target in self.db.execute(
                        "SELECT digest,fluxer FROM sticker_links"
                    )
                }
                blocked = dict(
                    self.db.execute(
                        "SELECT discord,digest FROM discord_sticker_retired"
                    )
                )
                for uid, name, digest in self.db.execute(
                    "SELECT discord,name,digest FROM discord_sticker_pending"
                ):
                    blocked[uid] = digest
                    names.add(_key(name))
                    log.warning(
                        "Sticker upload needs reconciliation (Discord ID %s)", uid
                    )
                stickers = await guild.fetch_stickers()
                # Bound both CDN reads and POSTs. Invalid images cannot stall later assets.
                attempts = 0
                for sticker in sorted(
                    stickers, key=lambda s: (s.id <= self.last_attempt, s.id)
                ):
                    source = _id(sticker.id)
                    if (
                        source in known
                        or source in blocked
                        or str(sticker.guild_id) != self.source
                        or not sticker.available
                        or sticker.format not in FORMATS
                        or self.allow is not None
                        and source not in self.allow
                    ):
                        continue
                    if attempts >= BATCH_SIZE:
                        self.next_run = time.monotonic() + 30
                        break
                    attempts += 1
                    self.last_attempt = int(source)
                    try:
                        payload = _metadata(sticker)
                        data = await sticker.read()
                        digest = hashlib.sha256(data).hexdigest()
                        if digest in blocked.values():
                            continue
                        if digest in hashes:
                            self._link(source, hashes[digest], digest)
                            continue
                        # No trustworthy image hash in Fluxer's list response. Never infer identity by name.
                        if _key(payload["name"]) in names:
                            continue
                        payload["image"] = _image_uri(data, sticker.format)
                    except (discord.NotFound, ValueError):
                        continue
                    with self.db:
                        self.db.execute(
                            "INSERT INTO discord_sticker_pending VALUES(?,?,?)",
                            (source, payload["name"], digest),
                        )
                    result = await self._request(payload)
                    self._link(source, result, digest)
                    names.add(_key(result["name"]))
                    hashes[digest] = result
                    uploaded += 1
            except (
                discord.HTTPException,
                aiohttp.ClientError,
                TimeoutError,
                ValueError,
                RuntimeError,
                KeyError,
                TypeError,
            ) as exc:
                # Neither exception details nor image and credential data should enter the logs.
                log.warning("Discord sticker sync deferred (%s)", type(exc).__name__)
            return uploaded
