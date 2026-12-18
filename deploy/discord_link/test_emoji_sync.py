# SPDX-License-Identifier: AGPL-3.0-or-later
"""Offline emoji import and rendering checks."""

import sqlite3
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from emoji_sync import EmojiSync


class Result:
    status = 200

    def __init__(self, data):
        self.data = data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def json(self):
        return self.data


class FakeHTTP:
    def __init__(self):
        self.existing = [{"id": "901", "name": "BLOB", "animated": False}]
        self.calls = []

    def request(self, method, endpoint, *, json, headers, allow_redirects, timeout):
        assert not allow_redirects and timeout.total <= 30
        assert headers == {"Authorization": "Bot fake"}
        assert endpoint == "https://test.invalid/api/v1/guilds/200/emojis"
        self.calls.append((method, json))
        if method == "GET":
            return Result(list(self.existing))
        assert method == "POST"
        assert json["image"].startswith("data:image/png;base64,")
        item = {
            "id": str(901 + len(self.existing)),
            "name": json["name"],
            "animated": False,
        }
        self.existing.append(item)
        return Result(item)


def emoji(uid, **override):
    return NS(
        **{
            "id": uid,
            "guild_id": 100,
            "name": "blob",
            "managed": False,
            "roles": [],
            "available": True,
            "is_usable": lambda: True,
            "read": AsyncMock(return_value=b"\x89PNG\r\n\x1a\ntest"),
            **override,
        }
    )


@pytest.fixture
def fx():
    config = {
        "discord_guild": "100",
        "fluxer_guild": "200",
        "fluxer_token": "fake",
        "fluxer_url": "https://test.invalid",
        "sync_emojis": True,
    }
    db = sqlite3.connect(":memory:")
    guild = NS(
        id=100,
        unavailable=False,
        fetch_emojis=AsyncMock(
            return_value=[
                emoji(1),
                emoji(2, managed=True),
                emoji(3, guild_id=111),
                emoji(4, roles=[1]),
                emoji(5, available=False),
                emoji(6, name="invalid-name"),
                emoji(7, is_usable=lambda: False),
            ]
        ),
    )
    http = FakeHTTP()

    def instance(**extra):
        return EmojiSync(NS(get_guild=lambda gid: guild), db, http, {**config, **extra})

    yield NS(instance=instance, db=db, guild=guild, http=http)
    db.close()


@pytest.mark.asyncio
async def test_non_destructive_naming_scope_and_idempotence(fx):
    assert await fx.instance().sync() == 1
    assert fx.db.execute("SELECT * FROM emoji_links").fetchall() == [
        ("1", "902", "blob_d1", 0)
    ]
    assert fx.http.existing[0]["name"] == "BLOB"
    for skipped in fx.guild.fetch_emojis.return_value[1:]:
        skipped.read.assert_not_called()
    fx.http.existing[1].update(name="renamed", animated=True)
    assert await fx.instance().sync() == 0
    assert fx.db.execute("SELECT * FROM emoji_links").fetchall() == [
        ("1", "902", "renamed", 1)
    ]
    fx.http.existing.pop()
    assert await fx.instance().sync() == 0
    assert await fx.instance().sync() == 0
    assert not fx.db.execute("SELECT * FROM emoji_links").fetchall()
    assert len([k for k, _ in fx.http.calls if k == "POST"]) == 1


@pytest.mark.asyncio
async def test_opt_in_only(fx):
    assert await fx.instance(sync_emojis=False).sync() == 0
    assert await fx.instance(sync_emojis="yes").sync() == 0
    assert fx.http.calls == []
    assert await fx.instance(emoji_ids=["4", "5"]).sync() == 0
    assert await fx.instance(emoji_ids=[]).sync() == 0
    assert await fx.instance(emoji_ids=["1"]).sync() == 1


@pytest.mark.asyncio
async def test_prior_ambiguous_upload_does_not_duplicate_or_alias(fx):
    sync = fx.instance()
    fx.db.execute("INSERT INTO discord_emoji_pending VALUES('1', 'blob')")
    assert await sync.sync() == 0
    assert not fx.db.execute("SELECT * FROM emoji_links").fetchall()
    assert fx.http.calls == [("GET", None)]


@pytest.mark.asyncio
async def test_invalid_image_skipped(fx):
    fx.guild.fetch_emojis.return_value = [
        emoji(9, read=AsyncMock(return_value=b"<svg>"))
    ]
    assert await fx.instance().sync() == 0
    assert fx.http.calls == [("GET", None)]
