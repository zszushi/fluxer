# SPDX-License-Identifier: AGPL-3.0-or-later
"""Offline role reconciliation tests. All Discord and Fluxer responses are fixtures."""

import asyncio
import sqlite3
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from roles import RoleError, Roles


def src(id_, name, managed=False):
    return SimpleNamespace(id=id_, name=name, managed=managed)


def dst(id_, name, permissions=0):
    return {"id": str(id_), "name": name, "permissions": str(permissions)}


class FakeFluxer:
    base = "https://fluxer.invalid/api/v1/guilds/2"

    def __init__(self):
        self.roles = [
            dst(2, "@everyone"),
            dst(21, "Friend", 1 << 11),
            dst(22, "Mod", 8),
            dst(23, "Service"),
            dst(24, "Visitor"),
        ]
        self.current = {"24"}
        self.changes = []
        self.requests = []
        self.fail = {}
        self.on_granted = None
        self.joined_at = "2026-01-01T00:00:00Z"

    @asynccontextmanager
    async def request(self, method, url, **kwargs):
        assert kwargs["headers"]["Authorization"] == "Bot test-token"
        assert not kwargs["allow_redirects"]
        assert url.startswith(self.base)
        path = url.removeprefix(self.base)
        self.requests.append((method, path))
        status, data = 200, None
        if method in self.fail:
            status, data = self.fail[method]
        elif path == "/roles":
            assert method == "GET"
            data = self.roles
        elif path == "/members/6":
            assert method == "GET"
            data = {
                "user": {"id": "6"},
                "roles": sorted(self.current),
                "joined_at": self.joined_at,
            }
        else:
            assert path.startswith("/members/6/roles/")
            role_id = path.rsplit("/", 1)[1]
            self.changes.append((method, role_id))
            status = 204
            if method == "PUT":
                self.current.add(role_id)
                if self.on_granted:
                    self.on_granted()
            else:
                assert method == "DELETE"
                self.current.remove(role_id)
        yield SimpleNamespace(status=status, json=AsyncMock(return_value=data))


@pytest.fixture
def setup():
    source = [
        src(1, "@everyone"),
        src(11, "Friend"),
        src(12, "Mod"),
        src(13, "Service", True),
        src(14, "Visitor"),
    ]
    guild = SimpleNamespace(
        unavailable=False,
        fetch_roles=AsyncMock(return_value=source),
        fetch_member=AsyncMock(
            return_value=SimpleNamespace(id=5, roles=source, bot=False, pending=False)
        ),
    )
    bot = SimpleNamespace(get_guild=Mock(return_value=guild))
    cfg = {
        "discord_guild": "1",
        "fluxer_guild": "2",
        "fluxer_url": "https://fluxer.invalid/",
        "fluxer_token": "test-token",
        "roles": {"11": "21", "12": "22", "13": "23", "14": "24"},
    }
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute(
        "CREATE TABLE links(discord TEXT PRIMARY KEY, fluxer TEXT UNIQUE, active INTEGER, history INTEGER, reactions INTEGER)"
    )
    db.execute("INSERT INTO links VALUES ('5','6',1,0,0),('7','8',0,1,1)")
    db.commit()
    web = FakeFluxer()
    yield SimpleNamespace(
        config=cfg,
        guild=guild,
        bot=bot,
        db=db,
        web=web,
        service=lambda: Roles(bot, db, web, cfg),
    )
    db.close()


@pytest.mark.asyncio
async def test_preview_is_exact_unique_and_read_only(setup):
    setup.guild.fetch_roles.return_value.extend([src(15, "Visitor"), src(16, "friend")])
    setup.web.roles.append(dst(25, "Friend"))
    data = await setup.service().preview()
    assert data["proposed_roles"] == {"12": "22"}
    assert data["requires_approval"] == [
        {"name": "Mod", "fluxer": "22", "permissions": "8"}
    ]
    assert {r["discord"] for r in data["unmatched"]} == {"11", "14", "15", "16"}
    assert setup.web.requests == [("GET", "/roles")]
    assert setup.db.row_factory is sqlite3.Row


@pytest.mark.asyncio
async def test_empty_config_never_connects(setup):
    setup.config["roles"] = {}
    del setup.config["fluxer_token"]
    await setup.service().sync()
    assert not setup.web.requests
    setup.guild.fetch_member.assert_not_awaited()


@pytest.mark.asyncio
async def test_only_verified_humans_and_approved_ids(setup):
    roles = setup.service()
    first = await roles.sync()
    setup.guild.fetch_member.assert_awaited_once_with(5)
    assert first == {"added": 1, "blocked": 1, "removed": 0, "failed": 0}
    assert setup.web.changes == [("PUT", "21")]
    await asyncio.gather(roles.sync(), roles.sync())
    assert setup.web.changes == [("PUT", "21")]
    setup.config["privileged_roles"] = ["22"]
    await setup.service().sync()
    assert setup.web.current == {"21", "22", "24"}
    setup.db.execute("UPDATE links SET active=0")
    setup.bot.get_guild.return_value = None
    result = await setup.service().sync()
    assert result["removed"] == 2
    assert setup.web.current == {"24"}  # The service never owned this grant.
    assert not setup.db.execute("SELECT 1 FROM discord_role_grants").fetchall()


@pytest.mark.asyncio
async def test_ordinary_role_becoming_privileged_is_withdrawn(setup):
    roles = setup.service()
    await roles.sync()
    setup.web.roles[1]["permissions"] = str(1 << 60)  # Unknown new privilege
    assert (await roles.sync())["removed"] == 1
    assert setup.web.current == {"24"}


@pytest.mark.asyncio
async def test_rejoined_member_keeps_new_manual_role(setup):
    roles = setup.service()
    await roles.sync()
    setup.web.joined_at = "2026-12-01T00:00:00Z"
    setup.db.execute("UPDATE links SET active=0")
    assert (await roles.sync())["removed"] == 0
    assert setup.web.current == {"21", "24"}


@pytest.mark.asyncio
async def test_hierarchy_denial_does_not_block_other_roles(setup):
    setup.config["privileged_roles"] = ["22"]
    service = setup.service()
    api = service._api

    async def restricted(method, path):
        if path.endswith("/roles/21"):
            from roles import RoleDenied

            raise RoleDenied()
        return await api(method, path)

    service._api = restricted
    stats = await service.sync()
    assert stats["failed"] == stats["added"] == 1
    assert setup.web.changes == [("PUT", "22")]


@pytest.mark.asyncio
async def test_discord_screening_pending(setup):
    setup.guild.fetch_member.return_value.pending = True
    await setup.service().sync()
    assert not setup.web.changes


@pytest.mark.asyncio
async def test_unlink_while_grant_running(setup):
    setup.web.on_granted = lambda: setup.db.execute("UPDATE links SET active=0")
    await setup.service().sync()
    assert setup.web.changes == [("PUT", "21"), ("DELETE", "21")]


@pytest.mark.asyncio
async def test_discord_outage_is_not_departure(setup):
    roles = setup.service()
    await roles.sync()
    setup.guild.fetch_member.side_effect = TimeoutError()
    assert (await roles.sync())["failed"] == 1
    assert setup.web.current == {"21", "24"}
    setup.guild.fetch_member.side_effect = discord.NotFound(
        SimpleNamespace(status=404, reason="Not Found"),
        {"code": 10007, "message": "Unknown Member"},
    )
    assert (await roles.sync())["removed"] == 1
    assert setup.web.current == {"24"}


@pytest.mark.asyncio
async def test_failed_change_retries_and_cleanup_survives_deleted_link(setup):
    roles = setup.service()
    setup.web.fail["PUT"] = (403, {})
    assert (await roles.sync())["failed"] == 1
    assert not setup.db.execute("SELECT 1 FROM discord_role_grants").fetchall()
    setup.web.fail.clear()
    assert (await roles.sync())["added"] == 1
    setup.db.execute("DELETE FROM links")
    setup.config["roles"] = {}
    setup.web.fail["DELETE"] = (503, {})
    assert (await setup.service().sync())["failed"] == 1
    setup.web.fail.clear()
    assert (await setup.service().sync())["removed"] == 1


@pytest.mark.asyncio
async def test_invalid_fluxer_roles_fail_closed(setup):
    setup.web.roles.pop(0)
    with pytest.raises(RoleError):
        await setup.service().sync()
    assert setup.web.changes == []


@pytest.mark.parametrize(
    "bad",
    [
        {"roles": {"1": "21"}},
        {"roles": {"11": "2"}},
        {"roles": {"11": "21", "12": "21"}},
        {"roles": {"11": "../22"}},
        {"fluxer_url": "http://fluxer.invalid"},
        {"fluxer_url": "https://user@fluxer.invalid"},
        {"privileged_roles": "22"},
    ],
)
def test_reject_unsafe_config(setup, bad):
    setup.config.update(bad)
    with pytest.raises((TypeError, ValueError)):
        setup.service()
