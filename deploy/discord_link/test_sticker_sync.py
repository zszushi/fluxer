# SPDX-License-Identifier: AGPL-3.0-or-later
"""Offline guild sticker import and replay checks."""

import base64
import sqlite3
import struct
import zlib
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import aiohttp
import discord
import pytest

from sticker_sync import StickerSync

PNG = discord.StickerFormatType.png
APNG = discord.StickerFormatType.apng
GIF = discord.StickerFormatType.gif


def png(color=0, animated=False, size=320):
    def chunk(name, payload):
        return (
            struct.pack(">I", len(payload))
            + name
            + payload
            + struct.pack(">I", zlib.crc32(name + payload))
        )

    def pixels(value):
        return zlib.compress((b"\0" + bytes([value]) * size) * size)

    def frame(seq):
        return chunk(
            b"fcTL", struct.pack(">IIIIIHHBB", seq, size, size, 0, 0, 1, 5, 0, 0)
        )

    data = b"\x89PNG\r\n\x1a\n" + chunk(
        b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 0, 0, 0, 0)
    )
    if animated:
        data += chunk(b"acTL", struct.pack(">II", 2, 0)) + frame(0)
    data += chunk(b"IDAT", pixels(color))
    if animated:
        data += frame(1) + chunk(b"fdAT", struct.pack(">I", 2) + pixels(255 - color))
    return data + chunk(b"IEND", b"")


def sticker(uid, name="にゃー", **overrides):
    return NS(
        **{
            "id": uid,
            "name": name,
            "format": PNG,
            "available": True,
            "guild_id": 100,
            "description": "ねこ",
            "emoji": "😺,cat,cat",
            "read": AsyncMock(return_value=png(uid)),
            **overrides,
        }
    )


class Response:
    def __init__(self, body, status=200):
        self.body, self.status, self.headers = body, status, {"Retry-After": "60"}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def json(self):
        return self.body


class HTTP:
    def __init__(self):
        self.posts = []
        self.existing = [{"id": "800", "name": "reserved", "animated": False}]
        self.status = 200
        self.ambiguous = False

    def request(self, method, url, *, headers, allow_redirects, timeout, json):
        assert url == "https://test.invalid/api/v1/guilds/200/stickers"
        assert not allow_redirects and timeout.total <= 25
        assert headers == {"Authorization": "Bot fake"}
        if method == "GET":
            return Response(list(self.existing))
        assert method == "POST"
        assert set(json) == {"name", "description", "tags", "image"}
        self.posts.append(json)
        if self.ambiguous:
            raise aiohttp.ClientError("credential must never be logged")
        if self.status != 200:
            return Response({}, self.status)
        item = {
            "id": str(800 + len(self.existing)),
            "name": json["name"],
            "animated": json["image"].startswith(("data:image/apng", "data:image/gif")),
        }
        self.existing.append(item)
        return Response(item)


@pytest.fixture
def fx():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    config = {
        "discord_guild": "100",
        "fluxer_guild": "200",
        "fluxer_url": "https://test.invalid",
        "sync_stickers": True,
        "fluxer_token": "fake",
    }
    http = HTTP()
    guild = NS(
        id=100, unavailable=False, fetch_stickers=AsyncMock(return_value=[sticker(1)])
    )
    bot = NS(get_guild=lambda source: guild)

    def instance(**options):
        return StickerSync(bot, con, http, {**config, **options})

    yield NS(make=instance, http=http, guild=guild, db=con)
    con.close()


@pytest.mark.asyncio
async def test_opt_in_source_and_scope(fx):
    assert await fx.make(sync_stickers=False).sync() == 0
    assert await fx.make(sync_stickers="yes").sync() == 0
    assert await fx.make(fluxer_token=None).sync() == 0
    assert not fx.guild.fetch_stickers.called
    candidates = [
        sticker(1),
        sticker(2, guild_id=1234),
        sticker(3, available=False),
        sticker(4, format=discord.StickerFormatType.lottie),
        sticker(5),
    ]
    fx.guild.fetch_stickers.return_value = candidates
    assert await fx.make(sticker_ids=["2", "3", "4", "5"]).sync() == 1
    for skipped in candidates[:-1]:
        skipped.read.assert_not_called()
    with pytest.raises(ValueError):
        fx.make(fluxer_url="http://test.invalid")
    with pytest.raises(ValueError):
        fx.make(fluxer_url="https://test.invalid/other")
    with pytest.raises(TypeError):
        fx.make(sticker_ids="5")


@pytest.mark.asyncio
async def test_sticker_formats_and_preservation(fx):
    animated = png(9, animated=True)
    # A 320x320 GIF canvas holding a single transparent pixel.
    gif = bytearray(
        base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")
    )
    gif[6:10] = struct.pack("<HH", 320, 320)
    fx.guild.fetch_stickers.return_value = [
        sticker(1),
        sticker(2, "踊り", format=APNG, read=AsyncMock(return_value=animated)),
        sticker(3, "挨拶", format=GIF, read=AsyncMock(return_value=bytes(gif))),
    ]
    assert await fx.make().sync() == 3
    one, two, three = fx.http.posts
    assert (
        one["name"] == "にゃー"
        and one["description"] == "ねこ"
        and one["tags"] == ["😺", "cat"]
    )
    for item, kind, content in [
        (one, "png", png(1)),
        (two, "apng", animated),
        (three, "gif", gif),
    ]:
        prefix, data = item["image"].split(",", 1)
        assert prefix == "data:image/" + kind + ";base64"
        assert base64.b64decode(data) == content
    assert [
        tuple(row)
        for row in fx.db.execute(
            "SELECT discord,fluxer,animated FROM sticker_links ORDER BY discord"
        )
    ] == [("1", "801", 0), ("2", "802", 1), ("3", "803", 1)]


@pytest.mark.asyncio
async def test_no_duplicate_rebinding_or_resurrection(fx):
    fx.guild.fetch_stickers.return_value = [
        sticker(1),
        sticker(2, "別名", read=AsyncMock(return_value=png(1))),
        sticker(3, "Ｒeserved"),
        sticker(4, "にゃー"),
    ]
    assert await fx.make().sync() == 1
    assert await fx.make().sync() == 0
    assert len(fx.http.posts) == 1
    assert dict(fx.db.execute("SELECT discord,fluxer FROM sticker_links")) == {
        "1": "801",
        "2": "801",
    }
    # Remove the unrelated name collision before testing moderator changes.
    fx.guild.fetch_stickers.return_value.pop()
    fx.http.existing[1]["name"] = "変更後"
    assert await fx.make().sync() == 0
    assert {r[0] for r in fx.db.execute("SELECT name FROM sticker_links")} == {"変更後"}
    fx.http.existing.pop()
    fx.guild.fetch_stickers.return_value = [
        sticker(1),
        sticker(8, "再掲載", read=AsyncMock(return_value=png(1))),
    ]
    assert await fx.make().sync() == 0
    assert not fx.db.execute("SELECT 1 FROM sticker_links").fetchone()
    assert len(fx.http.posts) == 1


@pytest.mark.asyncio
async def test_invalid_bounds_and_batch(fx):
    invalid = [
        b"not an image",
        png(size=64),
        png(size=513),
        png() + b"x" * 524288,
        b"<svg>" + b"!" * 200,
    ]
    fx.guild.fetch_stickers.return_value = [
        sticker(i, read=AsyncMock(return_value=b)) for i, b in enumerate(invalid, 1)
    ] + [
        sticker(
            7, name="ね" * 41, description="x" * 800, emoji=",".join("abcdefghijkl")
        )
    ]
    sync = fx.make()
    assert await sync.sync() == 0
    assert not fx.guild.fetch_stickers.return_value[-1].read.called
    sync.next_run = 0
    assert await sync.sync() == 1
    assert len(fx.http.posts[0]["name"]) == 30 and len(fx.http.posts[0]["tags"]) == 10
    assert len(fx.http.posts[0]["description"]) == 500


@pytest.mark.asyncio
async def test_ambiguous_response_never_retries_blindly(fx, caplog):
    fx.http.ambiguous = True
    assert await fx.make().sync() == 0
    fx.http.ambiguous = False
    assert await fx.make().sync() == 0
    assert (
        len(fx.http.posts) == 1
        and not fx.db.execute("SELECT 1 FROM sticker_links").fetchone()
    )
    assert "credential must never be logged" not in caplog.text


@pytest.mark.asyncio
async def test_retry_after_explicit_rate_limit(fx):
    fx.http.status = 429
    sync = fx.make()
    assert await sync.sync() == 0
    assert not fx.db.execute("SELECT 1 FROM discord_sticker_pending").fetchone()
    fx.http.status = 200
    assert await sync.sync() == 0
    sync.next_run = 0
    assert await sync.sync() == 1
