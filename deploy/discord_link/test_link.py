# SPDX-License-Identifier: AGPL-3.0-or-later
import sqlite3
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import pytest
from aiohttp.test_utils import TestClient, TestServer

from link import Link
from main import Panel

UID = "123456789123456789"
DID = "222222222222222222"
B = "f" * 64


@pytest.fixture
def link():
    broker = Link(
        sqlite3.connect(":memory:"),
        None,
        {
            "client_id": "333333333333333333",
            "fluxer_url": "https://f.test",
            "key": "k" * 64,
            "fluxer_guild": "4" * 18,
            "discord_guild": "5" * 18,
            "panel_channel": "6" * 18,
            "channels": {},
            "native_posts": True,
        },
    )
    broker.identify = AsyncMock(return_value={"id": DID, "username": "test"})
    broker.member = AsyncMock()
    return broker


async def begin(link, uid=UID):
    url = urlparse(link.authorize(uid, B)["authorize_url"])
    args = parse_qs(url.query)
    assert url.hostname == "discord.com" and args["scope"] == ["identify"]
    assert args["redirect_uri"] == ["https://f.test/api/v1/discord-link/callback"]
    state = args["state"][0]
    assert len(state) == 43
    await link.callback(state, "local-test")
    return state


@pytest.mark.asyncio
async def test_consent_session_and_replay(link):
    state = await begin(link)
    assert not link.status(UID, B)["active"]
    assert link.status(UID, B)["pending"] and not link.status(UID, "x")["pending"]
    with pytest.raises(KeyError):
        await link.callback(state, "x")
    with pytest.raises(ValueError):
        await link.confirm(UID, "x", DID, True, False, True, True)
    with pytest.raises(ValueError):
        await link.confirm(UID, B, "9" * 18, True, False, True, True)
    await link.confirm(UID, B, DID, True, False, True, True)
    assert tuple(link.db.execute("select * from links").fetchone()) == (
        DID,
        UID,
        1,
        1,
        0,
        1,
    )
    with pytest.raises(ValueError):
        await begin(link, "7" * 18)
        await link.confirm("7" * 18, B, DID, True, True, True, True, True)
    link.remove(UID)
    assert not link.status(UID, B)["active"]
    assert link.db.execute("select active from links").fetchone() == (0,)
    assert not link.db.execute("select * from consent").fetchone()
    with pytest.raises(ValueError):
        await link.profile(UID)


@pytest.mark.asyncio
async def test_hidden_channel_names_and_no_second_link(link):
    link.c["channels"] = {"1234": "https://f.test/api/webhooks/999/secret"}
    link.c["channel_names"] = {"1234": "private-staff"}
    assert link.status(UID, B)["channels"] == ["対象のテキストチャンネル 1 件"]
    await begin(link)
    await link.confirm(UID, B, DID, False, False, False, False)
    with pytest.raises(ValueError):
        link.authorize(UID, B)


@pytest.mark.asyncio
async def test_expiry(link):
    link.now = lambda: 1
    await begin(link)
    link.now = lambda: 620
    with pytest.raises(ValueError):
        await link.confirm(UID, B, DID, True, True, True, True, True)


@pytest.mark.asyncio
async def test_native_author_requires_fresh_approval(link):
    await begin(link)
    with pytest.raises(ValueError):
        await link.confirm(UID, B, DID, True, True, True, False)
    await link.confirm(UID, B, DID, True, True, True, True, True)
    link.db.execute("DELETE FROM native_grants")
    old = link.status(UID, B)
    assert old["messages"] and not old["as_self"]
    await link.confirm(UID, B, DID, True, True, True, True, True)
    assert link.status(UID, B)["as_self"]
    await link.confirm(UID, B, DID, False, False, False, False)
    assert not link.db.execute("SELECT 1 FROM native_grants").fetchone()
    assert link.status(UID, B)["active"]


@pytest.mark.asyncio
async def test_aggregate_opt_in_does_not_authorize_personal_reactions(link):
    await begin(link)
    await link.confirm(UID, B, DID, True, False, True, True)
    link.db.execute("UPDATE links SET reactions=1")
    old = link.status(UID, B)
    assert old["reactions"] and not old["native_reactions"]
    with pytest.raises(ValueError):
        await link.confirm(UID, B, DID, True, True, True, True, False)
    await link.confirm(UID, B, DID, True, True, True, True, True)
    assert link.status(UID, B)["native_reactions"]
    link.member.side_effect = TimeoutError()
    await link.confirm(UID, B, DID, True, False, True, True, False)
    info = link.status(UID, B)
    assert info["messages"] and info["history"] and not info["native_reactions"]
    link.member.side_effect = None
    await link.confirm(UID, B, DID, True, True, True, True, True)
    link.remove(UID)
    assert not link.db.execute("SELECT 1 FROM native_reaction_grants").fetchone()


@pytest.mark.asyncio
async def test_server_proof_and_profile(link):
    await begin(link)
    link.member.side_effect = ValueError()
    with pytest.raises(ValueError):
        await link.confirm(UID, B, DID, False, True, True, True, True)
    assert not link.current(UID)
    link.member.side_effect = None
    await link.confirm(UID, B, DID, False, True, True, True, True)
    link.c["discord_token"] = "sample"
    link.json = AsyncMock(
        return_value={
            "id": DID,
            "global_name": "名前",
            "accent_color": 0,
            "email": "not copied",
            "permissions": 7,
        }
    )
    assert await link.profile(UID) == {"global_name": "名前", "accent_color": 0}
    link.json.return_value["avatar"] = "../x"
    with pytest.raises(ValueError):
        await link.profile(UID)


@pytest.mark.asyncio
async def test_control_auth(link):
    async with TestClient(TestServer(link.app())) as client:
        data = {"binding": B, "fluxer": UID}
        assert (await client.post("/status", json=data)).status == 403
        good = await client.post(
            "/status", json=data, headers={"Authorization": "Bearer " + link.c["key"]}
        )
        assert (await good.json())["enabled"]


@pytest.mark.asyncio
async def test_panel_owner_idempotent(link):
    p = Panel(link.db, None, link.c)
    created = []

    async def api(method, path, **kw):
        if path == p.route:
            return {"type": 0, "guild_id": p.c["fluxer_guild"]}
        if path.startswith("/guilds/"):
            return {"owner_id": UID}
        if method == "POST":
            created.append(kw)
            return {"id": "30"}
        if method == "PUT":
            return
        if path.endswith("/30"):
            return {**p.message, "pinned": True}
        return [{"id": "20", "author": {"id": UID}, "content": "!init"}]

    p.api = api
    await p.sync()
    await p.sync()
    assert len(created) == 1
    assert created[0]["json"]["allowed_mentions"] == {"parse": []}


@pytest.mark.asyncio
async def test_membership_without_messages_and_offline_optout(link):
    await begin(link)
    await link.confirm(UID, B, DID, True, True, False, False)
    info = link.status(UID, B)
    assert info["active"] and not any(
        info[k] for k in ("messages", "history", "reactions")
    )
    link.member.assert_awaited_once()
    await link.confirm(UID, B, DID, False, True, True, True, True)
    assert link.status(UID, B)["messages"]
    link.member.side_effect = TimeoutError()
    await link.confirm(UID, B, DID, False, False, False, False)
    assert link.current(UID) and not link.status(UID, B)["messages"]
    with pytest.raises(TimeoutError):
        await link.confirm(UID, B, DID, False, False, True, True)


@pytest.mark.asyncio
async def test_attachment_requires_active_import_and_fresh_exact_file(link):
    source, attachment, ch, dest = (str(n) * 18 for n in (6, 7, 8, 9))
    link.c.update(
        channels={ch: "https://f.test/api/webhooks/999/secret"},
        target_channels={ch: dest},
        discord_token="test",
    )
    await begin(link)
    await link.confirm(UID, B, DID, True, False, True, True)
    link.db.executescript("""
        CREATE TABLE mirror_messages(source,channel,author,owner,target,hook,historical);
        CREATE TABLE mirror_work(source,op);
    """)
    link.db.execute(
        "INSERT INTO mirror_messages VALUES(?,?,?,?,?,?,1)",
        (source, ch, DID, UID, source, "native:" + dest),
    )
    url = f"https://cdn.discordapp.com/attachments/{ch}/{attachment}/name.png?ex=ff&hm=dummy"
    file = {"id": attachment, "url": url}
    message = {
        "id": source,
        "channel_id": ch,
        "author": {"id": DID},
        "attachments": [file],
    }
    link.json = AsyncMock(return_value=message)
    args = {
        "source": source,
        "attachment": attachment,
        "channel": ch,
        "destination": dest,
        "author": DID,
        "owner": UID,
    }
    async with TestClient(TestServer(link.app())) as client:

        async def get():
            resp = await client.post(
                "/media",
                headers={"Authorization": "Bearer " + link.c["key"]},
                json=args,
            )
            return await resp.json()

        assert (await client.post("/media", json=args)).status == 403
        assert await get() == {"url": url}
        file["url"] = url + "&fresh=1"
        assert await get() == {"url": file["url"]}
        assert link.json.await_count == 2
        for invalid in (
            url.replace(ch, DID),
            url.replace(attachment, UID),
            url.replace("cdn.discordapp.com", "evil.test"),
            url.replace("name.png", "%2e%2e"),
            url.replace("https:", "http:"),
            url.replace("name.png", "a%2fb"),
        ):
            file["url"] = invalid
            assert "error" in await get()
        file["url"] = url
        message["attachments"] = []
        assert "error" in await get()
        message["attachments"] = [file]
        message["author"]["id"] = UID
        assert "error" in await get()
        message["author"]["id"] = DID
        calls = link.json.await_count
        link.db.execute("INSERT INTO mirror_work VALUES(?,'delete')", (source,))
        assert "error" in await get()
        link.db.execute("DELETE FROM mirror_work")
        link.remove(UID)
        assert "error" in await get()
        assert link.json.await_count == calls
