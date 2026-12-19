# SPDX-License-Identifier: AGPL-3.0-or-later
"""Run entirely offline. All identities, messages, and endpoints are fixtures."""

import json
import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import aiohttp
import discord
import pytest

from mirror import Mirror, native_text, render

CONFIG = {
    "discord_guild": "100",
    "fluxer_guild": "200",
    "static_bots": ["555"],
    "fluxer_url": "https://test.invalid",
    "channels": {"101": "https://test.invalid/api/v1/webhooks/201/fake-token"},
}


class FakeResponse:
    def __init__(self, data, status=200):
        self.data, self.status, self.headers = data, status, {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def json(self):
        return self.data


class Transport:
    def __init__(self):
        self.calls = []
        self.guild = "200"
        self.channel = "202"
        self.posts = 0

    def request(self, method, endpoint, *, json, allow_redirects, timeout):
        assert not allow_redirects and timeout.total <= 30
        self.calls.append((method, endpoint, json))
        if method == "GET":
            return FakeResponse(
                {"guild_id": self.guild, "id": "201", "channel_id": self.channel}
            )
        if method == "POST":
            assert endpoint.endswith("?wait=true")
            self.posts += 1
            return FakeResponse({"id": str(800 + self.posts)})
        if method == "PATCH":
            return FakeResponse({"id": endpoint.split("/")[-1]})
        assert method == "DELETE"
        return FakeResponse(None, 204)


class Reaction:
    emoji = "👍"
    burst_count = 1

    async def users(self, *, limit, type):
        assert limit is None
        if type == discord.ReactionType.normal:
            yield NS(id=400, bot=False)
            yield NS(id=401, bot=False)
            yield NS(id=555, bot=True)
        else:
            yield NS(id=400, bot=False)


@pytest.fixture
def fx():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE links(discord TEXT PRIMARY KEY, fluxer TEXT UNIQUE, active INTEGER, history INTEGER, reactions INTEGER, relay INTEGER);
        INSERT INTO links VALUES ('300','301',1,0,1,1), ('400','402',1,0,1,1), ('401','403',1,0,0,1);
    """)
    channel = NS(id=101, guild=NS(id=100))
    messages = {}

    def message(mid=600, uid=300, **override):
        args = {
            "id": mid,
            "author": NS(id=uid, bot=uid == 555, display_name="ds-user"),
            "guild": channel.guild,
            "channel": channel,
            "content": "こんにちは",
            "reactions": [],
            "webhook_id": None,
            "is_system": lambda: False,
            "attachments": [],
            "reference": None,
            "created_at": datetime(2025, 1, 2, 3, 4, 5, tzinfo=UTC),
        }
        messages[mid] = NS(**{**args, **override})
        return messages[mid]

    channel.fetch_message = AsyncMock(side_effect=lambda mid: messages[mid])
    handlers = {}
    bot = NS(
        get_channel=lambda cid: channel if cid == 101 else None,
        add_listener=lambda fn, event: handlers.update({event: fn}),
        http=NS(request=AsyncMock(return_value={"messages": []})),
    )
    transport = Transport()
    mirror = Mirror(bot, db, transport, CONFIG)
    mirror.install()
    yield NS(
        m=mirror,
        t=transport,
        db=db,
        message=message,
        handlers=handlers,
        source=channel,
        search=bot.http.request,
    )
    db.close()


def event(mid=600, **overrides):
    return NS(**{"message_id": mid, "guild_id": 100, "channel_id": 101, **overrides})


@pytest.mark.asyncio
async def test_posts_use_only_imported_native_stickers(fx):
    fx.db.executescript("""
        CREATE TABLE sticker_links(discord TEXT PRIMARY KEY,fluxer TEXT);
        INSERT INTO sticker_links VALUES('3001','4001'),('3002','4001'),('3003','4003');
    """)
    first = fx.message(stickers=[NS(id=x) for x in [3001, 3002, 3003, 3004]])
    await fx.handlers["on_message"](first)
    await fx.m.sync()
    post = next(body for method, _, body in fx.t.calls if method == "POST")
    assert post["sticker_ids"] == ["4001", "4003"]
    first.content = "edited"
    await fx.handlers["on_raw_message_edit"](event())
    await fx.m.sync()
    patch = next(body for method, _, body in fx.t.calls if method == "PATCH")
    assert "sticker_ids" not in patch


@pytest.mark.asyncio
async def test_relay_edit_reply_and_delete(fx):
    assert len(fx.handlers) == 11
    first = fx.message(
        content="@everyone <@300> テスト",
        reactions=[Reaction()],
        attachments=[NS(url="sensitive")],
    )
    await fx.handlers["on_message"](first)
    await fx.handlers["on_message"](first)
    await fx.handlers["on_message"](fx.message(601, reference=NS(message_id=600)))
    await fx.m.sync()
    assert fx.t.posts == 2
    body, reply = [data for method, _, data in fx.t.calls if method == "POST"]
    assert "@everyone" not in body["content"]
    assert "<@300>" not in body["content"]
    assert body["allowed_mentions"] == {"parse": [], "replied_user": False}
    assert "sensitive" not in str(body)
    card = body["embeds"][0]
    assert card["url"] == "https://discord.com/channels/100/101/600"
    assert card["timestamp"] == "2025-01-02T03:04:05Z"
    assert "<@301>" == card["description"]
    assert "👍 ×1" in card["footer"]["text"]
    assert reply["message_reference"] == {"message_id": "801"}
    assert not any("こんにちは" in line for line in fx.db.iterdump())
    first.content = "訂正"
    await fx.m.on_raw_message_edit(event())
    await fx.m.sync()
    method, path, edited = fx.t.calls[-1]
    assert method == "PATCH" and path.endswith("/messages/801")
    assert (
        edited["content"] == "訂正"
        and "username" not in edited
        and "nonce" not in edited
    )
    first.reactions = []
    await fx.handlers["on_raw_reaction_clear"](event())
    await fx.m.sync()
    assert "👍" not in str(fx.t.calls[-1])
    await fx.handlers["on_raw_bulk_message_delete"](event(message_ids={600, 601}))
    await fx.m.sync()
    assert [call[0] for call in fx.t.calls[-2:]] == ["DELETE", "DELETE"]
    assert not fx.m._record("600") and not fx.m._record("601")


@pytest.mark.asyncio
async def test_scope_opt_in_and_revoke(fx):
    for msg in [
        fx.message(uid=999),
        fx.message(guild=None),
        fx.message(guild=NS(id=999)),
        fx.message(channel=NS(id=102)),
        fx.message(webhook_id=1),
        fx.message(is_system=lambda: True),
    ]:
        await fx.m.on_message(msg)
    await fx.m.on_raw_message_edit(event())
    await fx.m.sync()
    assert not fx.t.calls and not fx.source.fetch_message.called
    await fx.m.on_message(fx.message(reactions=[Reaction()]))
    await fx.m.sync()
    fx.db.execute("UPDATE links SET reactions=0 WHERE discord='400'")
    await fx.m.sync()
    assert fx.t.calls[-1][0] == "PATCH" and "👍" not in str(fx.t.calls[-1])
    fx.db.execute("UPDATE links SET active=0 WHERE discord='300'")
    await fx.m.sync()
    assert fx.t.calls[-1][0] == "DELETE"
    assert fx.m._record("600") is None


@pytest.mark.asyncio
async def test_author_only_search_resume_and_withdrawal(fx):
    fx.db.execute("UPDATE links SET history=1 WHERE discord='300'")
    # Disable static bots in this fixture so only the consenting author is queried.
    fx.m.static.clear()
    fx.message(601)
    fx.message(602)

    def hit(mid, uid="300", channel="101"):
        return [
            {
                "id": str(mid),
                "author": {"id": uid},
                "channel_id": channel,
                "content": "stale",
            }
        ]

    fx.search.return_value = {
        "messages": [hit(602), hit(603, "401"), hit(604, channel="102"), hit(601)]
    }
    await fx.m.sync()
    (route,) = fx.search.call_args.args
    assert route.url.endswith("/guilds/100/messages/search")
    assert route.method == "GET"
    params = fx.search.call_args.kwargs["params"]
    assert (
        params["author_id"] == "300"
        and params["channel_id"] == "101"
        and params["sort_by"] == "timestamp"
        and params["limit"] == 25
        and params["sort_order"] == "asc"
    )
    assert [a.args[0] for a in fx.source.fetch_message.call_args_list] == [601, 602]
    assert "stale" not in str(fx.t.calls)
    assert all(
        body["flags"] == 4096 for method, _, body in fx.t.calls if method == "POST"
    )
    new = Mirror(fx.m.bot, fx.db, fx.t, {**CONFIG, "static_bots": []})
    await new.sync()
    assert fx.search.call_args.kwargs["params"]["min_id"] == "602"
    assert fx.t.posts == 2
    fx.db.execute("UPDATE links SET history=0")
    await new.sync()
    assert fx.db.execute("SELECT count(*) FROM mirror_cursor").fetchone()[0] == 0
    assert not new._record("601") and not new._record("602")


@pytest.mark.asyncio
async def test_static_bot_excludes_interactions_and_secrets(fx):
    msg = fx.message(
        uid=555,
        content="案内 https://example.com/captcha?id=abc 認証コード: 445001",
        components=["secret"],
        embeds=["secret"],
        attachments=[NS(url="secret")],
    )
    await fx.m.on_message(msg)
    await fx.m.sync()
    result = fx.t.calls[-1][2]
    assert result["content"].startswith("案内")
    assert all(
        item not in str(result)
        for item in ("example.com", "secret", "445001", "components")
    )
    assert "操作不可" in str(result)
    fx.m.static.clear()
    await fx.m.sync()
    assert fx.t.calls[-1][0] == "DELETE"


@pytest.mark.asyncio
async def test_destination_verification_and_safe_errors(fx, caplog):
    for url in [
        "http://test.invalid/api/webhooks/2/x",
        "https://evil.invalid/api/webhooks/2/x",
        "https://test.invalid/api/webhooks/2/x?wait=false",
        "https://test.invalid/api/webhooks/2/../target",
    ]:
        with pytest.raises(ValueError):
            Mirror(fx.m.bot, fx.db, fx.t, {**CONFIG, "channels": {"101": url}})
    fx.t.guild = "999"
    await fx.m.on_message(fx.message())
    await fx.m.sync()
    assert fx.t.posts == 0
    fx.db.execute("UPDATE mirror_work SET due=0")
    fx.t.request = lambda *a, **k: (_ for _ in ()).throw(
        aiohttp.ClientError("fake-token")
    )
    await fx.m.sync()
    assert "fake-token" not in caplog.text
    assert fx.db.execute("SELECT count(*) FROM mirror_work").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_delete_before_flush_and_after_restart(fx):
    await fx.m.on_message(fx.message())
    await fx.m.on_raw_message_delete(event())
    await fx.m.sync()
    assert not fx.t.calls
    await fx.m.on_message(fx.message(607))
    await fx.m.sync()
    fx.source.fetch_message.side_effect = discord.NotFound(
        NS(status=404, reason="missing"), {"code": 10008, "message": "Unknown Message"}
    )
    fx.db.execute("UPDATE mirror_messages SET checked=0")
    await fx.m.sync()
    assert fx.t.calls[-1][0] == "DELETE"


def test_long_unicode_message_and_private_links(fx):
    message = fx.message(content="🌊" * 2000)
    result = render(message, "100", "101", "301", {})
    assert (
        result["content"] is None
        and result["embeds"][1]["description"] == message.content
    )
    message.content = "https://cdn.discordapp.com/attachments/123/456/name?hm=secret"
    assert "secret" not in json.dumps(render(message, "100", "101", "301", {}))


@pytest.mark.asyncio
async def test_emoji_mapping_for_message_and_reaction(fx):
    fx.db.executescript("""
        CREATE TABLE emoji_links(discord TEXT PRIMARY KEY,fluxer TEXT NOT NULL,name TEXT NOT NULL,animated INTEGER NOT NULL);
        INSERT INTO emoji_links VALUES ('700','701','wave',1);
    """)
    react = Reaction()
    react.emoji = NS(id=700, name="old_wave")
    await fx.m.on_message(
        fx.message(content="<:old_wave:700> <a:unlinked:999>", reactions=[react])
    )
    await fx.m.sync()
    body = fx.t.calls[-1][2]
    assert body["content"] == "<a:wave:701> :unlinked:"
    assert "<a:wave:701> ×1" in body["embeds"][0]["description"]
    fx.db.execute("INSERT INTO emoji_links VALUES('999','998','now_linked',0)")
    await fx.m.sync()
    assert fx.t.calls[-1][0] == "PATCH"
    assert fx.t.calls[-1][2]["content"] == "<a:wave:701> <:now_linked:998>"
    assert fx.t.posts == 1
    fx.db.execute("DELETE FROM emoji_links")
    await fx.m.sync()
    assert fx.t.calls[-1][2]["content"] == ":old_wave: :unlinked:"
    await fx.m.on_raw_message_delete(event())
    await fx.m.sync()
    assert not fx.db.execute("SELECT 1 FROM mirror_emoji_refs").fetchall()


@pytest.mark.asyncio
async def test_channel_move_does_not_leak_messages(fx):
    await fx.m.on_message(fx.message())
    await fx.m.sync()
    fx.t.channel = "999"
    await fx.m.on_message(fx.message(601))
    await fx.m.sync()
    assert fx.t.posts == 1
    assert fx.m._record("601") is None
    assert fx.db.execute("SELECT count(*) FROM mirror_work").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_rapid_relink_still_purges(fx):
    await fx.m.on_message(fx.message())
    await fx.m.sync()
    await fx.m.on_message(fx.message(601))
    with fx.db:
        fx.db.execute("UPDATE links SET active=0 WHERE discord='300'")
        fx.db.execute("UPDATE links SET active=1 WHERE discord='300'")
    await fx.m.sync()
    assert fx.t.posts == 1 and fx.t.calls[-1][0] == "DELETE"
    assert not fx.m._record("600")
    assert not fx.db.execute("SELECT 1 FROM mirror_work").fetchall()


@pytest.mark.asyncio
async def test_change_during_network_call_not_lost(fx):
    await fx.m.on_message(fx.message())
    old = fx.m._api

    async def handler(channel, method, *args, **kwargs):
        if method == "POST":
            await fx.m.on_raw_message_delete(event())
        return await old(channel, method, *args, **kwargs)

    fx.m._api = handler
    await fx.m.sync()
    assert fx.t.posts == 1
    await fx.m.sync()
    assert fx.t.calls[-1][0] == "DELETE"
    assert fx.m._record("600") is None


@pytest.mark.asyncio
async def test_reconnect_catchup_never_reads_pre_consent_history(fx):
    fx.db.executescript("""
        CREATE TABLE consent(fluxer TEXT PRIMARY KEY, granted INTEGER);
        INSERT INTO consent VALUES('301', 1735689600);
        INSERT INTO mirror_heartbeat VALUES(1, 1735689500);
    """)
    relay = Mirror(fx.m.bot, fx.db, fx.t, {**CONFIG, "static_bots": []})
    floor = discord.utils.time_snowflake(datetime(2025, 1, 1, 0, 0, 1, tzinfo=UTC)) - 1
    old, fresh = floor - 10, floor + 10
    fx.message(fresh)
    await relay.on_message(fx.message(old))
    fx.search.return_value = {
        "messages": [
            [{"id": str(mid), "channel_id": "101", "author": {"id": "300"}}]
            for mid in (old, fresh)
        ]
    }
    await relay.sync()
    assert fx.search.call_args.kwargs["params"]["min_id"] == str(floor)
    assert fx.t.posts == 1 and relay._record(str(fresh))
    assert not relay._record(str(old))
    fx.search.return_value = {"messages": []}
    await relay.sync()
    assert not fx.db.execute("SELECT 1 FROM mirror_cursor").fetchone()
    await relay.sync()
    assert fx.search.call_count == 2


@pytest.mark.asyncio
async def test_roles_only_no_live_history_reactions_or_recovery(fx):
    fx.db.executescript("""
        CREATE TABLE consent(fluxer TEXT PRIMARY KEY, granted INTEGER);
        INSERT INTO consent VALUES('402', 1735689600);
        INSERT INTO mirror_heartbeat VALUES(1, 1735689500);
        UPDATE links SET relay=0 WHERE discord='400';
    """)
    relay = Mirror(fx.m.bot, fx.db, fx.t, {**CONFIG, "static_bots": []})
    await relay.sync()
    assert not fx.search.called
    fx.db.execute("UPDATE links SET history=1,reactions=1 WHERE discord='400'")
    await relay.on_message(fx.message(601, uid=400))
    await relay.sync()
    assert (
        not fx.search.called and not fx.t.calls and not fx.source.fetch_message.called
    )
    assert not fx.db.execute(
        "SELECT 1 FROM mirror_cursor WHERE author='400'"
    ).fetchone()
    assert (
        fx.db.execute("SELECT active FROM links WHERE discord='400'").fetchone()[0] == 1
    )


@pytest.mark.asyncio
async def test_role_link_survives_message_opt_out(fx):
    fx.m.static.clear()
    fx.db.execute("UPDATE links SET history=1 WHERE discord='400'")
    await fx.m.on_message(fx.message(600, reactions=[Reaction()]))
    await fx.m.on_message(fx.message(601, uid=400))
    await fx.m.sync()
    assert fx.t.posts == 2 and "👍" in str(fx.t.calls)
    assert fx.db.execute("SELECT 1 FROM mirror_cursor WHERE author='400'").fetchone()
    await fx.m.on_message(fx.message(602, uid=400))
    fx.db.execute("UPDATE links SET relay=0 WHERE discord='400'")
    assert (
        fx.db.execute("SELECT active FROM links WHERE discord='400'").fetchone()[0] == 1
    )
    assert not fx.db.execute(
        "SELECT 1 FROM mirror_cursor WHERE author='400'"
    ).fetchone()
    await fx.m.sync()
    assert not fx.m._record("601") and fx.m._record("600")
    assert fx.t.posts == 2
    assert fx.t.calls[-1][0] == "PATCH" and "👍" not in str(fx.t.calls[-1])
    assert not fx.db.execute("SELECT 1 FROM mirror_work").fetchone()
    assert not fx.db.execute(
        "SELECT 1 FROM mirror_reactors WHERE actor='400'"
    ).fetchone()


@pytest.mark.asyncio
async def test_silent_history_batch_leaves_budget_for_live(fx, monkeypatch):
    sleeper = AsyncMock()
    monkeypatch.setattr("mirror.asyncio.sleep", sleeper)
    fx.m.static.clear()
    fx.db.execute("UPDATE links SET history=1 WHERE discord='300'")
    for mid in range(600, 608):
        fx.message(mid)
    fx.search.return_value = {
        "messages": [
            [{"id": str(i), "channel_id": "101", "author": {"id": "300"}}]
            for i in range(600, 608)
        ]
    }
    await fx.m.on_message(fx.message(800, created_at=datetime.now(UTC)))
    await fx.m.sync()
    posts = [body for verb, _, body in fx.t.calls if verb == "POST"]
    assert len(posts) == 7 and sum(p.get("flags", 0) == 4096 for p in posts) == 6
    assert posts[0]["nonce"] == "dc-800" and not posts[0].get("flags")
    assert sleeper.await_count == 5
    assert (
        fx.db.execute("SELECT count(*) FROM mirror_work WHERE op='history'").fetchone()[
            0
        ]
        == 2
    )
    await fx.m.sync()
    assert fx.t.posts == 9


@pytest.fixture
def native(fx, monkeypatch):
    import sys

    config = {**CONFIG, "native_posts": True, "target_channels": {"101": "202"}}
    calls = []

    async def send(http, c, payload):
        assert http is fx.t and c is config
        assert "embeds" not in payload
        calls.append(payload)
        if payload["op"] in ("react", "unreact"):
            return {"id": payload["source"]}
        return {"id": payload.get("target", str(1000 + int(payload["source"])))}

    transport = NS(deliver=AsyncMock(side_effect=send))
    monkeypatch.setitem(sys.modules, "native_transport", transport)

    def restart():
        return Mirror(fx.m.bot, fx.db, fx.t, config)

    def grant(uid="300"):
        fx.db.execute(
            "INSERT INTO native_grants SELECT discord,fluxer FROM links WHERE discord=?",
            (uid,),
        )

    return NS(
        m=restart(),
        restart=restart,
        grant=grant,
        calls=calls,
        transport=transport,
        send=send,
    )


@pytest.mark.asyncio
async def test_native_waits_for_reconsent_including_history(fx, native):
    fx.m.static.clear()
    await fx.m.on_message(fx.message())
    await fx.m.sync()
    fx.db.execute("UPDATE links SET history=1 WHERE discord='300'")
    fx.db.execute("INSERT INTO mirror_cursor VALUES('300','301','101','599',0)")
    await fx.m.on_raw_message_edit(event())
    fx.t.calls.clear()
    fx.source.fetch_message.reset_mock()
    await native.m.sync()
    assert not fx.search.called and not fx.source.fetch_message.called
    assert (
        fx.db.execute("SELECT last FROM mirror_cursor WHERE author='300'").fetchone()[0]
        == "599"
    )
    assert (
        fx.db.execute("SELECT op FROM mirror_work WHERE source='600'").fetchone()[0]
        == "refresh"
    )
    assert native.m._record("600")[3] == "801"
    assert not native.calls and not fx.t.calls
    native.grant()
    fx.db.execute("UPDATE links SET history=0 WHERE discord='300'")
    await native.m.sync()
    assert native.m._record("600")[3] == "801" and not native.calls
    fx.db.execute("UPDATE links SET history=1 WHERE discord='300'")
    await native.m.sync()
    assert native.calls == [
        {
            "op": "create",
            "source": "600",
            "channel": "101",
            "author": "300",
            "owner": "301",
            "destination": "202",
            "historical": True,
            "content": "こんにちは",
        }
    ]
    assert native.m._record("600")[3] == "1600"
    assert [verb for verb, _, _ in fx.t.calls] == ["DELETE"]
    assert fx.t.calls[-1][1].endswith("/messages/801")
    await native.restart().sync()
    assert len(native.calls) == 1


@pytest.mark.asyncio
async def test_native_legacy_retry_is_idempotent_after_lost_ack_and_cleanup_failure(
    fx, native
):
    await fx.m.on_message(fx.message())
    await fx.m.sync()
    fx.t.calls.clear()
    native.grant()
    fx.db.execute("UPDATE links SET history=1 WHERE discord='300'")
    native.transport.deliver.side_effect = ValueError("lost")
    await native.m.sync()
    assert native.m._record("600")[3] == "801" and not fx.t.calls
    assert (
        fx.db.execute("SELECT source FROM mirror_native_pending").fetchone()[0] == "600"
    )
    fx.db.execute("UPDATE mirror_work SET due=0")
    native.transport.deliver.side_effect = native.send
    old = fx.t.request
    fx.t.request = lambda *args, **kw: FakeResponse({}, 503)
    await native.restart().sync()
    assert native.m._record("600")[3] == "1600"
    assert fx.db.execute("SELECT target FROM mirror_old_targets").fetchone()[0] == "801"
    assert not fx.db.execute("SELECT 1 FROM mirror_native_pending").fetchone()
    fx.db.execute("UPDATE mirror_old_targets SET due=0")
    fx.t.request = old
    await native.restart().sync()
    assert fx.t.calls[-1][0] == "DELETE" and fx.t.calls[-1][1].endswith("/801")
    assert not fx.db.execute("SELECT 1 FROM mirror_old_targets").fetchone()
    assert len(native.calls) == 1


@pytest.mark.asyncio
async def test_native_no_webhooks_or_bots_replies_stickers_and_text(fx, native):
    native.grant()
    native.grant("400")
    fx.db.executescript("""
        CREATE TABLE sticker_links(discord TEXT PRIMARY KEY,fluxer TEXT);
        INSERT INTO sticker_links VALUES ('444','445');
        CREATE TABLE emoji_links(discord TEXT PRIMARY KEY,fluxer TEXT,name TEXT,animated INTEGER);
        INSERT INTO emoji_links VALUES ('701','702','blob',0);
    """)
    first = fx.message(
        content="こんにちは <:foo:701>", reactions=[Reaction()], stickers=[NS(id=444)]
    )
    await native.m.on_message(first)
    await native.m.on_message(
        fx.message(
            601,
            reference=NS(message_id=600),
            attachments=[NS(id=555, filename="写真.png", url="secret")],
        )
    )
    await native.m.on_message(fx.message(602, uid=555))
    await native.m.on_message(fx.message(603, uid=401))
    await native.m.sync()
    assert len(native.calls) == 2
    a, b = native.calls
    assert a["content"] == "こんにちは <:blob:702>"
    assert a["sticker_ids"] == ["445"] and not a["historical"]
    assert (
        b["reply"] == "1600"
        and b["content"]
        == "こんにちは\n[写真.png](https://test.invalid/discord-media/601/555)"
    )
    first.content = "🌏" * 1500
    await native.m.on_raw_message_edit(event())
    await native.m.sync()
    edited = native.calls[-1]
    assert edited["op"] == "edit" and edited["target"] == "1600"
    assert len(edited["content"].encode("utf-16-le")) <= 4000
    assert edited["content"].endswith("https://discord.com/channels/100/101/600")
    fx.db.execute("DELETE FROM native_grants")
    await native.m.on_raw_message_delete(event())
    await native.m.sync()
    assert native.calls[-1]["op"] == "delete" and native.calls[-1]["target"] == "1600"
    assert not fx.t.calls


def test_attachment_links_escape_spoilers_and_discard_private_urls(fx):
    secret = "https://cdn.discordapp.com/attachments/123/456/name?hm=secret"
    msg = fx.message(
        content="",
        attachments=[
            NS(id=501, filename="日本語 [写真](3).png", url=secret, proxy_url=secret),
            NS(id=502, filename="SPOILER_ここ||だけ.txt", url=secret),
            NS(id=503, filename="movie.mp4", is_spoiler=lambda: True),
            NS(id=504, filename=secret),
            NS(id=505, filename="x](injection) @everyone\nname.txt"),
            NS(id=501, filename="duplicate.png"),
        ],
    )
    result = native_text(msg, "100", "101", {}, [], "https://test.invalid/")
    assert result.splitlines() == [
        r"[日本語 \[写真\]\(3\).png](https://test.invalid/discord-media/600/501)",
        r"||[ここ\|\|だけ.txt](https://test.invalid/discord-media/600/502)||",
        "||[movie.mp4](https://test.invalid/discord-media/600/503)||",
        "[添付ファイル](https://test.invalid/discord-media/600/504)",
        r"[x\]\(injection\) ＠everyone name.txt](https://test.invalid/discord-media/600/505)",
    ]
    msg.content = secret
    result = native_text(msg, "100", "101", {}, [], "https://test.invalid")
    assert (
        "secret" not in result
        and "discordapp" not in result
        and "discord.com/channels" not in result
    )


def test_attachment_limit_preserves_all_ten_urls_and_spoilers(fx):
    files = [
        NS(id=1111111111111111111 + idx, filename="SPOILER_" + "🥐[]\\" * 200)
        for idx in range(10)
    ]
    msg = fx.message(
        1234567890123456789,
        content="🌏" * 2000,
        attachments=files,
        stickers=[NS(id=44)],
    )
    result = native_text(msg, "100", "101", {}, [], "https://test.invalid")
    assert len(result.encode("utf-16-le")) <= 4000
    assert result.splitlines()[0].endswith("…")
    assert "discord.com/channels" not in result
    assert len(result.splitlines()) == 11
    for line, attachment in zip(result.splitlines()[1:], files, strict=True):
        assert line.startswith("||[") and line.endswith(
            f"](https://test.invalid/discord-media/{msg.id}/{attachment.id})||"
        )


def test_attachment_invalid_ids_never_leak_or_fall_back_to_discord(fx):
    msg = fx.message(
        content="",
        attachments=[
            NS(id=v, url="private")
            for v in ["", 0, None, -1, "../999", "12?key=x", 2**64]
        ],
    )
    assert (
        native_text(msg, "100", "101", {}, [], "https://test.invalid")
        == "［添付を表示できません］"
    )
    msg.attachments.append(NS(id=567))
    assert (
        native_text(msg, "100", "101", {}, [], "https://test.invalid")
        == "[添付ファイル](https://test.invalid/discord-media/600/567)"
    )
    with pytest.raises(ValueError):
        native_text(msg, "100", "101", {}, [], "https://test.invalid/?secret")
    msg.attachments = []
    msg.stickers = [NS(id=999)]
    assert native_text(msg, "100", "101", {}, [], "https://test.invalid").endswith(
        "https://discord.com/channels/100/101/600"
    )


@pytest.mark.asyncio
async def test_native_delete_lost_response_by_source(fx, native):
    native.grant()
    await native.m.on_message(fx.message())
    native.transport.deliver.side_effect = ValueError("timeout")
    await native.m.sync()
    assert fx.db.execute("SELECT 1 FROM mirror_native_pending").fetchone()
    native.transport.deliver.side_effect = native.send
    fx.db.execute("UPDATE links SET relay=0 WHERE discord='300'")
    fx.db.execute("DELETE FROM native_grants")
    await native.restart().sync()
    assert native.calls[-1]["op"] == "delete" and native.calls[-1]["source"] == "600"
    assert "target" not in native.calls[-1] and not fx.t.calls
    assert not fx.db.execute("SELECT 1 FROM mirror_native_pending").fetchone()


@pytest.mark.asyncio
async def test_native_legacy_optout_without_grant(fx, native):
    await fx.m.on_message(fx.message())
    await fx.m.sync()
    fx.t.calls.clear()
    fx.db.execute("UPDATE links SET relay=0 WHERE discord='300'")
    await native.m.sync()
    assert not native.calls
    assert fx.t.calls[-1][0] == "DELETE"
    assert not native.m._record("600")


@pytest.mark.asyncio
async def test_twenty_legacy_copies_migrate_once_across_restarts(
    fx, native, monkeypatch
):
    monkeypatch.setattr("mirror.asyncio.sleep", AsyncMock())
    for source in range(600, 620):
        await fx.m.on_message(fx.message(source, reference=NS(message_id=source - 1)))
    await fx.m.sync()
    assert fx.t.posts == 20
    fx.t.calls.clear()
    fx.db.execute("UPDATE mirror_messages SET historical=1")
    await native.m.on_raw_message_edit(event(614))
    native.grant()
    # Re-authorizing new posts alone must not erase or migrate previous history.
    await native.m.sync()
    assert not native.calls and not fx.t.calls
    fx.db.execute("UPDATE links SET history=1 WHERE discord='300'")
    for total in [6, 12, 18, 20, 20]:
        await native.restart().sync()
        assert len(native.calls) == total
        assert len(fx.t.calls) == total
        assert fx.db.execute("SELECT count(*) FROM mirror_messages").fetchone()[0] == 20
        assert (
            fx.db.execute(
                "SELECT count(*) FROM mirror_messages WHERE hook='native:202'"
            ).fetchone()[0]
            == total
        )
    assert all(verb == "DELETE" for verb, _, _ in fx.t.calls)
    assert {url.split("/")[-1] for _, url, _ in fx.t.calls} == {
        str(t) for t in range(801, 821)
    }
    for offset, body in enumerate(native.calls):
        assert body["source"] == str(600 + offset) and body["historical"]
        if offset:
            assert body["reply"] == str(1599 + offset)


def allow_reactions(fx, native):
    native.grant("300")
    native.grant("400")
    fx.db.execute("INSERT INTO native_reaction_grants VALUES ('400','402')")


@pytest.mark.asyncio
async def test_native_cross_author_reactions_and_revocation(fx, native):
    allow_reactions(fx, native)
    native.grant("401")
    fx.db.execute("INSERT INTO native_reaction_grants VALUES ('401','403')")
    await native.m.on_message(fx.message(reactions=[Reaction()]))
    await native.m.sync()
    assert len(native.calls) == 2
    first, reaction = native.calls
    assert first["content"] == "こんにちは" and first["owner"] == "301"
    assert reaction == {
        "op": "react",
        "channel": "101",
        "destination": "202",
        "source": "600",
        "author": "400",
        "owner": "402",
        "historical": False,
        "emoji": "👍",
    }
    await native.restart().sync()
    assert len(native.calls) == 2
    # Revoke even with no connection to Discord. The posting member remains opted in.
    fx.db.execute("UPDATE links SET reactions=0 WHERE discord='400'")
    fx.source.fetch_message.side_effect = TimeoutError()
    await native.restart().sync()
    assert native.calls[-1] == {**reaction, "op": "unreact"}
    assert native.m._record("600")
    assert not fx.db.execute("SELECT 1 FROM mirror_reaction_state").fetchone()


@pytest.mark.asyncio
async def test_native_reaction_grants_only_then_rescan(fx, native):
    native.grant()
    await native.m.on_message(fx.message(reactions=[Reaction()]))
    await native.m.sync()
    fx.db.execute("INSERT INTO native_reaction_grants VALUES ('400','402')")
    await native.m.sync()
    assert len(native.calls) == 1
    native.grant("400")
    await native.restart().sync()
    assert native.calls[-1]["op"] == "react"
    fx.db.execute("DELETE FROM native_reaction_grants")
    await native.m.sync()
    assert native.calls[-1]["op"] == "unreact"
    fx.db.execute("INSERT INTO native_reaction_grants VALUES ('400','403')")
    await native.m.sync()
    assert len(native.calls) == 3
    fx.db.execute("UPDATE native_reaction_grants SET fluxer='402' WHERE discord='400'")
    await native.m.sync()
    assert native.calls[-1]["op"] == "react"
    fx.db.execute("DELETE FROM native_grants WHERE discord='400'")
    await native.m.sync()
    assert native.calls[-1]["op"] == "unreact"


@pytest.mark.asyncio
async def test_native_reaction_events_custom_map_clear_and_unicode(fx, native):
    allow_reactions(fx, native)
    native.m.install()
    first = fx.message()
    await native.m.on_message(first)
    await native.m.sync()
    custom = Reaction()
    custom.emoji = NS(name="original", id=700)
    first.reactions = [custom, Reaction()]
    await fx.handlers["on_raw_reaction_add"](event())
    await native.m.sync()
    assert [q.get("emoji") for q in native.calls] == [None, "👍"]
    fx.db.executescript("""
        CREATE TABLE emoji_links(discord TEXT PRIMARY KEY,fluxer TEXT,name TEXT,animated INTEGER);
        INSERT INTO emoji_links VALUES ('700','701','wave',1);
    """)
    await native.m.sync()
    assert native.calls[-1]["emoji"] == "wave:701"
    first.reactions = [custom]
    await fx.handlers["on_raw_reaction_remove"](event())
    await native.m.sync()
    assert native.calls[-1]["op"] == "unreact" and native.calls[-1]["emoji"] == "👍"
    first.reactions = []
    await fx.handlers["on_raw_reaction_clear_emoji"](event())
    await native.m.sync()
    assert (
        native.calls[-1]["op"] == "unreact" and native.calls[-1]["emoji"] == "wave:701"
    )
    first.reactions = [custom, Reaction()]
    await fx.handlers["on_raw_reaction_add"](event())
    await native.m.sync()
    first.reactions = []
    await fx.handlers["on_raw_reaction_clear"](event())
    await native.m.sync()
    assert [p["op"] for p in native.calls[-4:]] == [
        "react",
        "react",
        "unreact",
        "unreact",
    ]
    assert all(p["op"] != "edit" for p in native.calls)
    assert not fx.t.calls


@pytest.mark.asyncio
async def test_native_reactors_summary_migration(fx, native):
    native.grant()
    await native.m.on_message(fx.message(reactions=[Reaction()]))
    await native.m.sync()
    fx.db.execute("UPDATE mirror_messages SET digest='old-summary-digest',historical=1")
    fx.db.execute("UPDATE links SET history=1 WHERE discord='300'")
    fx.db.execute("INSERT INTO mirror_reactors VALUES ('600','400')")
    await native.restart().sync()
    assert [v["op"] for v in native.calls] == ["create", "edit"]
    assert native.calls[-1]["content"] == "こんにちは"
    assert not fx.db.execute("SELECT 1 FROM mirror_reactors").fetchone()
    await native.m.sync()
    assert len(native.calls) == 2
    # A newly approved reactor should repopulate the old summary first,
    # even with many more recent messages in the ordinary rescan queue.
    for mid in range(601, 610):
        await native.m.on_message(fx.message(mid))
    await native.m.sync()
    native.grant("400")
    fx.db.execute("INSERT INTO native_reaction_grants VALUES ('400','402')")
    await native.restart().sync()
    assert native.calls[-1]["op"] == "react" and native.calls[-1]["source"] == "600"
    await native.m.on_raw_message_delete(event())
    await native.m.sync()
    assert not fx.db.execute("SELECT 1 FROM mirror_reaction_hints").fetchone()


@pytest.mark.asyncio
async def test_native_reaction_ambiguous_grant_release_retries(fx, native):
    allow_reactions(fx, native)

    async def unavailable(http, config, payload):
        if payload["op"] == "react":
            raise ValueError("unknown outcome")
        return await native.send(http, config, payload)

    native.transport.deliver.side_effect = unavailable
    await native.m.on_message(fx.message(reactions=[Reaction()]))
    await native.m.sync()
    assert fx.db.execute("SELECT remote FROM mirror_reaction_state").fetchone()[0] == -1
    fx.db.execute("UPDATE links SET relay=0 WHERE discord='400'")
    await native.restart().sync()
    assert native.calls[-1]["op"] == "unreact"
    assert not fx.db.execute("SELECT 1 FROM mirror_reaction_state").fetchone()


@pytest.mark.asyncio
async def test_native_reaction_backfill_bounded_without_blocking_history(fx, native):
    native.grant()
    native.grant("400")
    for sid in range(600, 612):
        await native.m.on_message(fx.message(sid, reactions=[Reaction()]))
    await native.m.sync()
    fx.db.execute("INSERT INTO native_reaction_grants VALUES ('400','402')")
    fx.db.execute("UPDATE links SET history=1 WHERE discord='300'")
    await native.m.sync()
    assert fx.search.called
    assert 1 <= sum(p["op"] == "react" for p in native.calls) <= 2
    await native.m.on_message(fx.message(620))
    await native.m.sync()
    assert any(p["source"] == "620" and p["op"] == "create" for p in native.calls)
    for _ in range(12):
        await native.m.sync()
    assert sum(p["op"] == "react" for p in native.calls) == 12
    assert not fx.db.execute("SELECT 1 FROM mirror_reaction_scans").fetchone()
