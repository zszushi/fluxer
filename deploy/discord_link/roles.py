# SPDX-License-Identifier: AGPL-3.0-or-later
"""Discord to Fluxer membership roles. Only the verified links table drives writes.

Use await roles.preview() first. Review both servers' role/channel permissions,
then copy selected pairs into config["roles"]. A name match never grants a role.
"privileged_roles" lists separately approved Fluxer role IDs. This service
does not create roles or change permissions. Put the bot above the target roles.
"""

import asyncio
import logging
import re
import sqlite3
from collections import Counter
from urllib.parse import urlsplit

import aiohttp
import discord
from discord.ext import commands

log = logging.getLogger(__name__)

# ChannelConstants.ts. Treat every unknown bit as privileged. Even an ordinary
# role can unlock channels via overwrites, so all pairs require explicit IDs.
_ORDINARY = sum(
    1 << n for n in (6, 9, 10, 11, 12, 14, 15, 16, 18, 20, 21, 25, 26, 32, 37, 49)
)


def _id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch("[1-9][0-9]{0,19}", value):
        raise ValueError("expected a numeric ID string")
    return value


def _privileged(role: dict) -> bool:
    mask = role["permissions"]
    if not isinstance(mask, str) or not re.fullmatch("[0-9]+", mask):
        raise ValueError("invalid Fluxer permissions")
    return bool(int(mask) & ~_ORDINARY)


def _assignable(role: dict, guild: str) -> bool:
    return (
        _id(role["id"]) != guild
        and role["name"] != "@everyone"
        and not role.get("managed")
        and not role.get("tags")
    )


def propose_roles(
    source: list, target: list, discord_guild: str, fluxer_guild: str
) -> dict:
    """Read-only, case-sensitive proposals. No fuzzy or duplicate-name matches."""
    source_names = Counter(r.name for r in source)
    target_names = Counter(r["name"] for r in target)
    by_name = {
        r["name"]: r
        for r in target
        if target_names[r["name"]] == 1 and _assignable(r, fluxer_guild)
    }
    proposals = {}
    review = []
    unmatched = []
    for role in source:
        key = _id(str(role.id))
        if key == discord_guild or role.managed or role.name == "@everyone":
            continue
        dest = by_name.get(role.name)
        if dest is None or source_names[role.name] != 1:
            unmatched.append({"discord": key, "name": role.name})
            continue
        proposals[key] = dest["id"]
        if _privileged(dest):
            review.append(
                {
                    "name": role.name,
                    "fluxer": dest["id"],
                    "permissions": dest["permissions"],
                }
            )
    return {
        "proposed_roles": proposals,
        "requires_approval": review,
        "unmatched": unmatched,
    }


class RoleError(RuntimeError):
    """Safe to report; no tokens, response bodies or user IDs."""


class RoleDenied(RoleError):
    """A single role cannot be modified under the current role hierarchy."""


class Roles:
    def __init__(
        self,
        bot: commands.Bot,
        db: sqlite3.Connection,
        http: aiohttp.ClientSession,
        config: dict,
    ):
        self.bot, self.db, self.http = bot, db, http
        self.source = _id(config["discord_guild"])
        self.target = _id(config["fluxer_guild"])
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
        self.base = f"{origin}/api/v1/guilds/{self.target}"
        self.token = config.get("fluxer_token")
        self.pairs = {_id(k): _id(v) for k, v in config.get("roles", {}).items()}
        privileged = config.get("privileged_roles", [])
        if not isinstance(privileged, list):
            raise TypeError("privileged_roles must be a list of Fluxer IDs")
        self.approved = {_id(v) for v in privileged}
        if self.source in self.pairs or self.target in self.pairs.values():
            raise ValueError("cannot map @everyone")
        if len(set(self.pairs.values())) != len(self.pairs):
            raise ValueError("each destination role must map to just one source")
        self.lock = asyncio.Lock()
        self.db.execute("""CREATE TABLE IF NOT EXISTS discord_role_grants(
            guild TEXT, member TEXT, role TEXT, joined_at TEXT,
            PRIMARY KEY(guild, member, role))""")

    async def _api(self, method: str, path: str):
        if not self.token:
            raise RoleError("Fluxer bot token is required for roles")
        headers = {"Authorization": f"Bot {self.token}"}
        for attempt in range(2):
            async with self.http.request(
                method,
                self.base + path,
                headers=headers,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as response:
                if method == "GET" and response.status == 200:
                    return await response.json()
                if method != "GET" and response.status == 204:
                    return None
                if (
                    method == "GET"
                    and path.startswith("/members/")
                    and response.status == 404
                    and (await response.json()).get("code") == "UNKNOWN_MEMBER"
                ):
                    return None
                if response.status == 403 and method in ("PUT", "DELETE"):
                    raise RoleDenied()
                if response.status != 429 or attempt:
                    raise RoleError(
                        f"Fluxer role request failed (HTTP {response.status})"
                    )
                wait = float(response.headers.get("Retry-After", "2"))
                if not 0 <= wait <= 30:
                    raise RoleError("Fluxer role rate limit, retry next cycle")
            await asyncio.sleep(wait)

    async def preview(self) -> dict:
        guild = self.bot.get_guild(int(self.source))
        if guild is None or guild.unavailable:
            raise RoleError("Discord guild unavailable")
        return propose_roles(
            await guild.fetch_roles(),
            await self._api("GET", "/roles"),
            self.source,
            self.target,
        )

    def _linked(self, uid: str) -> str | None:
        row = self.db.execute(
            "SELECT discord FROM links WHERE fluxer=? AND active=1", (uid,)
        ).fetchone()
        return _id(row[0]) if row else None

    async def _desired(self, account: str | None, approved: set[str]) -> set[str]:
        if not account or not approved:
            return set()
        guild = self.bot.get_guild(int(self.source))
        if guild is None or guild.unavailable:
            raise RoleError("Discord guild unavailable")
        try:
            member = await guild.fetch_member(int(account))
        except discord.NotFound as exc:
            if exc.code == 10007:  # Unknown Member, not e.g. a missing guild
                return set()
            raise
        if member.bot or member.pending or str(member.id) != account:
            return set()
        return {
            self.pairs[str(role.id)]
            for role in member.roles
            if not role.managed
            and role.name != "@everyone"
            and self.pairs.get(str(role.id)) in approved
        }

    def _record(self, uid: str, role: str, joined_at: str | None = None) -> None:
        # Do not commit unrelated work on the shared connection.
        self.db.execute("SAVEPOINT role_change")
        try:
            if joined_at is not None:
                self.db.execute(
                    "INSERT OR IGNORE INTO discord_role_grants VALUES (?,?,?,?)",
                    (self.target, uid, role, joined_at),
                )
            else:
                self.db.execute(
                    "DELETE FROM discord_role_grants WHERE guild=? AND member=? AND role=?",
                    (self.target, uid, role),
                )
        except Exception:
            self.db.execute("ROLLBACK TO role_change")
            raise
        finally:
            self.db.execute("RELEASE role_change")

    async def _reconcile(self, uid: str, approved: set[str], counts: Counter) -> None:
        _id(uid)
        owned = {
            r[0]: r[1]
            for r in self.db.execute(
                "SELECT role,joined_at FROM discord_role_grants WHERE guild=? AND member=?",
                (self.target, uid),
            )
        }
        source = self._linked(uid)
        desired = await self._desired(source, approved)
        if not owned and not desired:
            return
        path = f"/members/{uid}"
        member = await self._api("GET", path)
        if member is None:
            for role in owned:
                self._record(uid, role)
            return
        if (
            member["user"]["id"] != uid
            or member["user"].get("bot")
            or not isinstance(member["roles"], list)
            or not isinstance(member["joined_at"], str)
        ):
            raise RoleError("unexpected Fluxer member")
        current = {_id(r) for r in member["roles"]}
        for role in sorted(owned):
            # A rejoin creates a new membership. Roles manually added after it
            # must not be removed using a receipt from an old membership.
            if role not in current or member["joined_at"] != owned[role]:
                self._record(uid, role)
            elif role not in desired:
                try:
                    await self._api("DELETE", f"{path}/roles/{_id(role)}")
                except RoleDenied:
                    counts["failed"] += 1
                    log.warning("Role removal denied, keeping receipt for retry")
                    continue
                self._record(uid, role)
                counts["removed"] += 1
        for role in sorted(desired - current):
            if self._linked(uid) != source:
                return
            try:
                await self._api("PUT", f"{path}/roles/{role}")
            except RoleDenied:
                counts["failed"] += 1
                log.warning("Role grant denied, check role hierarchy")
                continue
            self._record(uid, role, member["joined_at"])
            counts["added"] += 1
            if self._linked(uid) != source:  # Link revoked while the request ran.
                await self._api("DELETE", f"{path}/roles/{role}")
                self._record(uid, role)
                counts["removed"] += 1
                return

    async def sync(self) -> dict[str, int]:
        """Reconcile approved mappings. Never claim or revoke a preexisting grant."""
        async with self.lock:
            counts = Counter(added=0, removed=0, blocked=0, failed=0)
            users = {
                r[0]
                for r in self.db.execute(
                    "SELECT DISTINCT member FROM discord_role_grants WHERE guild=?",
                    (self.target,),
                )
            }
            approved = set()
            if self.pairs:
                users.update(
                    r[0]
                    for r in self.db.execute("SELECT fluxer FROM links WHERE active=1")
                )
                if users:
                    roles = await self._api("GET", "/roles")
                    if not isinstance(roles, list) or not any(
                        r["id"] == self.target for r in roles
                    ):
                        raise RoleError("unexpected Fluxer role list")
                    for role in roles:
                        if (
                            role["id"] in self.pairs.values()
                            and _assignable(role, self.target)
                            and (not _privileged(role) or role["id"] in self.approved)
                        ):
                            approved.add(role["id"])
                    counts["blocked"] = len(self.pairs) - len(approved)
            for uid in sorted(users):
                try:
                    await self._reconcile(uid, approved, counts)
                except (
                    RoleError,
                    discord.HTTPException,
                    aiohttp.ClientError,
                    TimeoutError,
                    ValueError,
                    KeyError,
                ) as exc:
                    counts["failed"] += 1
                    log.warning("Role reconciliation deferred (%s)", type(exc).__name__)
            return dict(counts)
