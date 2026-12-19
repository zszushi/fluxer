# SPDX-License-Identifier: AGPL-3.0-or-later
"""Private Discord identity broker. The only public entry point is the Fluxer API."""

from __future__ import annotations

import hashlib
import re
import secrets
import time
from base64 import b64encode
from urllib.parse import unquote, urlencode, urlsplit

from aiohttp import ClientTimeout, web

DISCORD = "https://discord.com/api/v10"
ID = re.compile(r"[1-9][0-9]{15,19}")
TTL = 600


def init_db(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS links(discord TEXT PRIMARY KEY, fluxer TEXT UNIQUE NOT NULL,
      active INTEGER NOT NULL, history INTEGER NOT NULL, reactions INTEGER NOT NULL, relay INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS consent(fluxer TEXT PRIMARY KEY, name TEXT NOT NULL, granted INTEGER NOT NULL,
      scope TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS emoji_links(discord TEXT PRIMARY KEY,fluxer TEXT NOT NULL,
      name TEXT NOT NULL,animated INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS panel(channel TEXT PRIMARY KEY, message TEXT, cursor TEXT);
    CREATE TABLE IF NOT EXISTS native_grants(discord TEXT PRIMARY KEY,fluxer TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS native_reaction_grants(discord TEXT PRIMARY KEY,fluxer TEXT NOT NULL);
    """)
    if "relay" not in {r[1] for r in db.execute("PRAGMA table_info(links)")}:
        with db:
            db.execute("ALTER TABLE links ADD COLUMN relay INTEGER NOT NULL DEFAULT 0")
            db.execute("UPDATE links SET history=0,reactions=0")
            db.execute("DROP TRIGGER IF EXISTS mirror_revoke")


class Link:
    def __init__(self, db, http, config, now=time.time):
        self.db, self.http, self.c, self.now = db, http, config, now
        self.states = {}
        self.pending = {}
        self.callback_url = self.c["fluxer_url"] + "/api/v1/discord-link/callback"
        init_db(db)

    def scope(self):
        # A new destination or channel pair needs fresh consent. Never include webhook credentials.
        pairs = sorted(
            (src, url.split("/webhooks/")[-1].split("/")[0])
            for src, url in self.c["channels"].items()
        )
        return hashlib.sha256(
            repr((self.c["discord_guild"], self.c["fluxer_guild"], pairs)).encode()
        ).hexdigest()

    def expire(self):
        for store in (self.states, self.pending):
            for key, value in list(store.items()):
                if value[0] <= self.now():
                    store.pop(key)

    def current(self, uid):
        return self.db.execute(
            """SELECT l.discord,c.name,l.history,l.reactions,l.relay,c.granted FROM links l
           JOIN consent c ON c.fluxer=l.fluxer WHERE l.fluxer=? AND active=1 AND scope=?""",
            (uid, self.scope()),
        ).fetchone()

    def status(self, uid, binding):
        self.expire()
        row = self.current(uid)
        pending = self.pending.get((uid, binding))
        result = {
            "enabled": True,
            "active": bool(row),
            "pending": bool(pending),
            # Status is available to accounts without access to private channels.
            "channels": [
                self.c.get("scope_label")
                or f"対象のテキストチャンネル {len(self.c['channels'])} 件"
            ]
            if self.c["channels"]
            else [],
        }
        if row:
            result.update(
                discord=row[0],
                name=row[1],
                history=bool(row[2]),
                reactions=bool(row[3]),
                native_reactions=bool(
                    row[3]
                    and row[4]
                    and self.db.execute(
                        "SELECT 1 FROM native_reaction_grants WHERE discord=? AND fluxer=?",
                        (row[0], uid),
                    ).fetchone()
                ),
                messages=bool(row[4]),
                as_self=bool(
                    row[4]
                    and self.db.execute(
                        "SELECT 1 FROM native_grants WHERE discord=? AND fluxer=?",
                        (row[0], uid),
                    ).fetchone()
                ),
            )
        if pending:
            result.update(discord=pending[1], name=pending[2])
        return result

    def cancel(self, uid):
        for key, (_, user, _) in list(self.states.items()):
            if user == uid:
                self.states.pop(key)
        for key in list(self.pending):
            if key[0] == uid:
                self.pending.pop(key)

    def authorize(self, uid, binding):
        self.expire()
        if self.current(uid):
            raise ValueError()
        self.cancel(uid)
        state = secrets.token_urlsafe(32)
        self.states[state] = (self.now() + TTL, uid, binding)
        return {
            "authorize_url": "https://discord.com/oauth2/authorize?"
            + urlencode(
                {
                    "client_id": self.c["client_id"],
                    "redirect_uri": self.callback_url,
                    "response_type": "code",
                    "state": state,
                    "scope": "identify",
                    "prompt": "consent",
                }
            )
        }

    async def json(self, method, url, **kwargs):
        async with self.http.request(
            method, url, allow_redirects=False, timeout=ClientTimeout(total=7), **kwargs
        ) as r:
            if r.status not in (200, 201):
                raise ValueError("request rejected")
            return await r.json()

    async def identify(self, code):
        res = await self.json(
            "POST",
            DISCORD + "/oauth2/token",
            data={
                "client_id": self.c["client_id"],
                "client_secret": self.c["client_secret"],
                "redirect_uri": self.callback_url,
                "grant_type": "authorization_code",
                "code": code,
            },
        )
        return await self.json(
            "GET",
            DISCORD + "/users/@me",
            headers={"Authorization": "Bearer " + res["access_token"]},
        )

    async def callback(self, state, code):
        self.expire()
        expires, uid, binding = self.states.pop(state)
        identity = await self.identify(code)
        did = identity["id"]
        if not ID.fullmatch(did) or identity.get("bot") or expires <= self.now():
            raise ValueError()
        if self.current(uid):
            raise ValueError()
        self.pending[uid, binding] = (expires, did, identity["username"])
        return {"ok": True}

    async def member(self, uid, did):
        for url, token, expected in [
            (
                DISCORD + "/guilds/" + self.c["discord_guild"] + "/members/" + did,
                self.c["discord_token"],
                did,
            ),
            (
                self.c["fluxer_url"]
                + "/api/v1/guilds/"
                + self.c["fluxer_guild"]
                + "/members/"
                + uid,
                self.c["fluxer_token"],
                uid,
            ),
        ]:
            m = await self.json("GET", url, headers={"Authorization": "Bot " + token})
            if m.get("pending") or m["user"]["id"] != expected or m["user"].get("bot"):
                raise ValueError()

    async def confirm(
        self,
        uid,
        binding,
        discord,
        history,
        reactions,
        messages,
        as_self,
        native_reactions=False,
    ):
        self.expire()
        pending = self.pending.get((uid, binding))
        current = self.current(uid)
        if pending:
            _, did, name = pending
        elif current:
            did, name = current[:2]
        else:
            raise ValueError()
        if did != discord or not all(
            type(x) is bool for x in (messages, history, reactions)
        ):
            raise ValueError()
        if messages is not as_self or (messages and not self.c.get("native_posts")):
            raise ValueError()
        if not messages:
            history = reactions = False
        if reactions is not native_reactions:
            raise ValueError()
        # An established user may always stop forwarding even when Discord is unavailable.
        reducing = (
            current
            and current[4]
            and not reactions
            and (not history or current[2])
            and self.db.execute(
                "SELECT 1 FROM native_grants WHERE discord=? AND fluxer=?", (did, uid)
            ).fetchone()
        )
        if (messages and not reducing) or not current or pending:
            await self.member(uid, did)
        self.expire()
        if pending != self.pending.get((uid, binding)) or current != self.current(uid):
            raise ValueError()
        with self.db:
            other = self.db.execute(
                "SELECT discord,fluxer FROM links WHERE discord=? OR fluxer=?",
                (did, uid),
            ).fetchall()
            if any(tuple(r) != (did, uid) for r in other):
                raise ValueError()
            previous = self.db.execute(
                "SELECT 1 FROM native_grants WHERE discord=? AND fluxer=?", (did, uid)
            ).fetchone()
            if as_self:
                self.db.execute(
                    "INSERT OR REPLACE INTO native_grants VALUES(?,?)", (did, uid)
                )
            else:
                self.db.execute("DELETE FROM native_grants WHERE fluxer=?", (uid,))
            if native_reactions:
                self.db.execute(
                    "INSERT OR IGNORE INTO native_reaction_grants VALUES(?,?)",
                    (did, uid),
                )
            else:
                self.db.execute(
                    "DELETE FROM native_reaction_grants WHERE fluxer=?", (uid,)
                )
            self.db.execute(
                """INSERT INTO links(discord,fluxer,active,history,reactions,relay) VALUES(?,?,1,?,?,?) ON CONFLICT(discord)
               DO UPDATE SET active=1,history=excluded.history,reactions=excluded.reactions,relay=excluded.relay""",
                (did, uid, int(history), int(reactions), int(messages)),
            )
            self.db.execute(
                "INSERT OR REPLACE INTO consent VALUES(?,?,?,?)",
                (
                    uid,
                    name,
                    current[5]
                    if current and current[4] and messages and previous
                    else int(self.now()),
                    self.scope(),
                ),
            )
        self.cancel(uid)
        return {"ok": True}

    def remove(self, uid):
        self.cancel(uid)
        with self.db:
            self.db.execute(
                "UPDATE links SET active=0,history=0,reactions=0,relay=0 WHERE fluxer=?",
                (uid,),
            )
            self.db.execute("DELETE FROM consent WHERE fluxer=?", (uid,))
            self.db.execute("DELETE FROM native_reaction_grants WHERE fluxer=?", (uid,))
            self.db.execute("DELETE FROM native_grants WHERE fluxer=?", (uid,))
        return {"ok": True}

    async def asset(self, did, kind, digest):
        if not re.fullmatch(r"(?:a_)?[0-9a-f]{32}", digest):
            raise ValueError()
        url = f"https://cdn.discordapp.com/{kind}/{did}/{digest}.png?size=512"
        async with self.http.get(
            url, allow_redirects=False, timeout=ClientTimeout(total=6)
        ) as r:
            if r.status != 200 or r.content_type != "image/png":
                raise ValueError()
            data = bytearray()
            async for block in r.content.iter_chunked(65536):
                data.extend(block)
                if len(data) > 2_000_000:
                    raise ValueError()
            if not data.startswith(b"\x89PNG\r\n\x1a\n"):
                raise ValueError()
            return "data:image/png;base64," + b64encode(data).decode()

    async def profile(self, uid):
        current = self.current(uid)
        if not current:
            raise ValueError()
        did = current[0]
        p = await self.json(
            "GET",
            DISCORD + "/users/" + did,
            headers={"Authorization": "Bot " + self.c["discord_token"]},
        )
        if p["id"] != did:
            raise ValueError()
        out = {"global_name": p.get("global_name") or p["username"]}
        if type(p.get("accent_color")) == int and 0 <= p["accent_color"] <= 0xFFFFFF:
            out["accent_color"] = p["accent_color"]
        for key in ("avatar", "banner"):
            if p.get(key):
                out[key] = await self.asset(did, key + "s", p[key])
        if self.current(uid) != current:
            raise ValueError()
        return out

    async def media(self, source, attachment, channel, destination, author, owner):
        """Resolve the current CDN link without retaining or proxying the bytes."""
        if not all(
            ID.fullmatch(x)
            for x in (source, attachment, channel, destination, author, owner)
        ):
            raise ValueError()
        if (
            not self.c.get("native_posts")
            or self.c["target_channels"].get(channel) != destination
            or channel not in self.c["channels"]
        ):
            raise ValueError()

        def check():
            row = self.db.execute(
                """
                SELECT m.historical FROM mirror_messages m
                JOIN native_grants g ON g.discord=m.author AND g.fluxer=m.owner
                WHERE m.source=? AND m.channel=? AND m.author=? AND m.owner=?
                AND m.target=m.source AND m.hook=? AND NOT EXISTS
                (SELECT 1 FROM mirror_work WHERE source=m.source AND op='delete')
            """,
                (source, channel, author, owner, "native:" + destination),
            ).fetchone()
            consent = self.current(owner)
            if (
                not row
                or not consent
                or consent[0] != author
                or not consent[4]
                or (row[0] and not consent[2])
            ):
                raise ValueError()

        check()
        message = await self.json(
            "GET",
            f"{DISCORD}/channels/{channel}/messages/{source}",
            headers={"Authorization": "Bot " + self.c["discord_token"]},
        )
        if (
            message["id"] != source
            or message["channel_id"] != channel
            or message.get("guild_id", self.c["discord_guild"])
            != self.c["discord_guild"]
            or message["author"]["id"] != author
            or message["author"].get("bot")
            or message.get("webhook_id")
        ):
            raise ValueError()
        (item,) = [
            a
            for a in message["attachments"]
            if a["id"] == attachment and not a.get("ephemeral")
        ]
        url = item["url"]
        parsed = urlsplit(url)
        path = f"/attachments/{channel}/{attachment}/"
        name = unquote(parsed.path[len(path) :])
        if (
            len(url) > 4096
            or parsed.scheme != "https"
            or parsed.netloc != "cdn.discordapp.com"
            or parsed.fragment
            or not parsed.path.startswith(path)
            or name in ("", ".", "..")
            or re.search(r"[/\\\x00-\x1f]", name)
            or re.search(r"[\x00-\x20\\]", url)
        ):
            raise ValueError()
        check()
        return {"url": url}

    async def dispatch(self, req):
        if not secrets.compare_digest(
            req.headers.get("Authorization", "").encode(),
            ("Bearer " + self.c["key"]).encode(),
        ):
            raise web.HTTPForbidden()
        try:
            self.expire()
            data = await req.json()
            action = req.match_info["action"]
            if action == "callback":
                result = await self.callback(data["state"], data["code"])
            elif action == "media":
                result = await self.media(**data)
            else:
                uid, binding = data["fluxer"], data["binding"]
                if not ID.fullmatch(uid) or not re.fullmatch("[0-9a-f]{64}", binding):
                    raise ValueError()
                if action == "status":
                    result = self.status(uid, binding)
                elif action == "authorize":
                    result = self.authorize(uid, binding)
                elif action == "confirm":
                    result = await self.confirm(
                        uid,
                        binding,
                        data["discord"],
                        data["history"],
                        data["reactions"],
                        data["messages"],
                        data["as_self"],
                        data["native_reactions"],
                    )
                elif action == "profile":
                    result = await self.profile(uid)
                elif action == "remove":
                    result = self.remove(uid)
                else:
                    raise ValueError()
            return web.json_response(result, headers={"Cache-Control": "no-store"})
        except Exception:  # noqa: BLE001 - redact all provider errors at the boundary
            # OAuth callbacks, provider responses and webhook URLs must not appear in logs.
            return web.json_response({"error": "not_available"})

    def app(self):
        app = web.Application(client_max_size=4096)
        app.router.add_post("/{action}", self.dispatch)
        return app
