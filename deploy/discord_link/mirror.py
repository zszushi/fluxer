# SPDX-License-Identifier: AGPL-3.0-or-later
"""Opt-in Discord archive and one-way relay. Never reads a whole guild or saves message bodies."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sqlite3
import time
from collections import Counter
from datetime import UTC, datetime
from urllib.parse import urlsplit

import aiohttp
import discord
from discord.http import Route

log = logging.getLogger(__name__)
SUPPRESS_NOTIFICATIONS = 1 << 12
HISTORY_BATCH = 6
SNOWFLAKE = re.compile(r"[1-9][0-9]{0,19}")
WEBHOOK = re.compile(r"/api(?:/v[0-9]+)?/webhooks/([1-9][0-9]{0,19})/[A-Za-z0-9._~-]+")
# Never dereference user-supplied media, signed URLs, interaction URLs or webhook tokens.
PRIVATE_LINK = re.compile(
    r"https?://(?:cdn\.discordapp\.com|media\.discordapp\.net)/"
    r"(?:ephemeral-)?attachments/\S+|https?://[^\s/]+/(?:api/(?:v\d+/)?)?webhooks/\S+",
    re.IGNORECASE,
)
IDENTIFIER = re.compile(r"<(?:@!?|@&|#)\d+>")
CUSTOM_EMOJI = re.compile(r"<a?:([A-Za-z0-9_]{2,32}):([1-9][0-9]{0,19})>")
UNSAFE_BOT = re.compile(
    r"https?://\S+|www\.\S+|\b[a-zA-Z0-9_-]{16,}(?:\.[a-zA-Z0-9_-]+)*\b|\b\d{4,}\b|"
    r"(?:token|password|pin|passcode|secret|captcha|認証コード|パスワード)\s*[:=：]?\s*\S+",
    re.IGNORECASE,
)


class MirrorError(Exception):
    """Safe, non-secret failure reason."""


def snowflake(value):
    result = str(value)
    if not SNOWFLAKE.fullmatch(result):
        raise ValueError("Invalid Discord or Fluxer ID")
    return result


def clip(text, limit):
    # Fluxer enforces UTF-16 lengths on some fields.
    raw = text.encode("utf-16-le")
    if len(raw) <= 2 * limit:
        return text
    return raw[: 2 * (limit - 1)].decode("utf-16-le", errors="ignore") + "…"


def render(message, guild, channel, owner, reactions, parent=None, emojis=None):
    """Build an attributed webhook. No native author impersonation or outgoing pings."""
    bot = message.author.bot
    author_name = getattr(message.author, "display_name", None) or message.author.name
    name = re.sub(r"[\x00-\x1f\x7f@<>\u202a-\u202e\u2066-\u2069]", "", author_name)
    text = PRIVATE_LINK.sub("［元の投稿を参照］", message.content or "")
    if bot:
        # Static snapshots only. No embeds, URLs, attachment data, controls or component payloads.
        text = CUSTOM_EMOJI.sub(r":\1:", text)
        text = UNSAFE_BOT.sub("［省略］", text)
        if not text.strip():
            text = "［Botの埋め込み・操作はDiscordで確認］"
    else:
        text = CUSTOM_EMOJI.sub(lambda m: (emojis or {}).get(m[2], f":{m[1]}:"), text)
    text = IDENTIFIER.sub("［Discordメンション］", text)
    text = re.sub(r"@(everyone|here)\b", r"＠\1", text)
    jump = f"https://discord.com/channels/{guild}/{channel}/{snowflake(message.id)}"
    extra = []
    if message.attachments:
        extra.append(f"添付 {len(message.attachments)}件")
    if getattr(message, "stickers", None):
        extra.append("スタンプ")
    if getattr(message, "edited_at", None):
        extra.append("編集済み")
    if bot:
        extra.append("Botの記録・操作不可")
    card = {
        "title": "Discordで開く" + (" · " + " · ".join(extra) if extra else ""),
        "url": jump,
        "timestamp": message.created_at.astimezone(UTC)
        .isoformat()
        .replace("+00:00", "Z"),
        "color": 0x5865F2,
        "footer": {
            "text": "Discord · " + ("Bot" if bot else f"Fluxer ID {snowflake(owner)}")
        },
    }
    # Use the linked identity as a non-notifying profile reference, separate from source text.
    if not bot:
        card["description"] = f"<@{owner}>"
    if reactions:
        summary = "   ".join(
            f"{emoji} ×{count}" for emoji, count in sorted(reactions.items())
        )
        # Embed footers render as plain text. Custom emoji need Markdown in the description.
        if CUSTOM_EMOJI.search(summary):
            card["description"] = (
                card.get("description", "") + "\n" + clip(summary, 850)
            ).strip()
        else:
            card["footer"]["text"] += "   " + clip(summary, 850)
    payload = {
        "username": clip(
            (name or "Discord") + (" · Discord Bot" if bot else " · Discord"), 80
        ),
        "content": text if text.strip() else None,
        "embeds": [card],
        "allowed_mentions": {"parse": [], "replied_user": False},
        "nonce": "dc-" + snowflake(message.id),
    }
    # Discord Nitro messages can exceed Fluxer's default text length.
    if len(text.encode("utf-16-le")) > 4000:
        payload["content"] = None
        # Splitting prevents custom replacements or UTF-16 surrogates exceeding field limits.
        remainder = clip(text, 4800)
        while remainder:
            chunk = remainder[:2000]
            if (
                len(remainder) > len(chunk)
                and chunk.rfind("<") > chunk.rfind(">")
                and chunk.rfind("<") > 1900
            ):
                chunk = chunk[: chunk.rfind("<")]
            payload["embeds"].append({"description": chunk})
            remainder = remainder[len(chunk) :]
    if parent:
        payload["message_reference"] = {"message_id": snowflake(parent)}
    return payload


def _attachment_lines(message, base_url):
    """Only generate links to the local access-controlled endpoint. Never use attachment URLs."""
    origin = base_url.rstrip("/")
    if not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?", origin):
        raise ValueError("Invalid attachment origin")
    msg_id = snowflake(message.id)
    entries = []
    seen = set()
    # Reserve a minimum label and the full URL for each file before clipping any text.
    budget = 1900
    for item in message.attachments:
        uid = str(getattr(item, "id", ""))
        if not SNOWFLAKE.fullmatch(uid) or int(uid) >= 1 << 64 or uid in seen:
            continue
        seen.add(uid)
        name = str(getattr(item, "filename", None) or "添付ファイル")
        check = getattr(item, "is_spoiler", False)
        spoiler = name.startswith("SPOILER_") or (check() if callable(check) else check)
        marker = "||" if spoiler else ""
        name = name.removeprefix("SPOILER_") if spoiler else name
        name = re.sub(
            r"[\x00-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069]", " ", name
        ).strip()
        if not name or re.search(
            r"://|www\.|(?:cdn|media)\.discordapp\.", name, re.IGNORECASE
        ):
            name = "添付ファイル"
        name = name.replace("@", "＠").replace("<", "＜").replace(">", "＞")
        url = f"{origin}/discord-media/{msg_id}/{uid}"
        # One newline, markdown brackets, optional spoiler delimiters and the ASCII URL.
        overhead = 5 + len(url) + 2 * len(marker)
        if budget - overhead < 8 * (len(entries) + 1):
            break
        budget -= overhead
        entries.append((name, marker, url))
    if not entries:
        return "［添付を表示できません］"
    label_limit = min(255, budget // len(entries))
    lines = []
    for name, marker, url in entries:
        label = re.sub(r"([\\[\]()*_~|\x60])", r"\\\1", name)
        label = clip(label, label_limit)
        lines.append(f"{marker}[{label}]({url}){marker}")
    return "\n".join(lines)


def native_text(message, guild, channel, emojis, stickers, base_url):
    """The original text only. Reactions use separate per-member operations."""
    text = PRIVATE_LINK.sub("［元の投稿を参照］", message.content or "")
    text = CUSTOM_EMOJI.sub(lambda m: emojis.get(m[2], f":{m[1]}:"), text)
    text = IDENTIFIER.sub("［Discordメンション］", text)
    text = re.sub(r"@(everyone|here)\b", r"＠\1", text)
    suffix = ""
    if message.attachments:
        links = _attachment_lines(message, base_url)
        if not text.strip():
            return links
        suffix = "\n" + links
    elif (
        len(getattr(message, "stickers", [])) > len(stickers)
        or clip(text + suffix, 2000) != text + suffix
    ):
        suffix += (
            f"\nhttps://discord.com/channels/{guild}/{channel}/{snowflake(message.id)}"
        )
    limit = 2000 - len(suffix.encode("utf-16-le")) // 2
    result = clip(text, limit) + suffix
    return result if result.strip() or stickers else "［本文なし］"


class Mirror:
    """All calls use a single event loop. The only source of consent is the owner's links table."""

    def __init__(
        self, bot, db: sqlite3.Connection, http: aiohttp.ClientSession, config: dict
    ):
        self.bot, self.db, self.http = bot, db, http
        self.native_config = config
        self.native = config.get("native_posts") is True
        self.guild = snowflake(config["discord_guild"])
        self.target = snowflake(config["fluxer_guild"])
        if not isinstance(config.get("static_bots", []), list):
            raise TypeError(
                "static_bots must be a list of explicitly approved Discord bot IDs"
            )
        self.static = {snowflake(uid) for uid in config.get("static_bots", [])}
        if self.native:
            self.static.clear()
        self.destinations = {
            snowflake(src): snowflake(dst)
            for src, dst in config.get("target_channels", {}).items()
        }
        self.channels = {}
        self.lock = asyncio.Lock()
        self.retry_at = 0
        self.has_consent = bool(
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='consent'"
            ).fetchone()
        )
        self.online = True
        self.recover = True
        origin = urlsplit(config["fluxer_url"])
        if (
            origin.scheme != "https"
            or not origin.hostname
            or origin.username is not None
            or origin.path.rstrip("/")
            or origin.query
            or origin.fragment
        ):
            raise ValueError("Fluxer must be an HTTPS origin")
        for channel, hook in config["channels"].items():
            url = urlsplit(hook)
            match = WEBHOOK.fullmatch(url.path)
            if (
                not match
                or (url.scheme, url.netloc) != (origin.scheme, origin.netloc)
                or url.query
                or url.fragment
                or any(c.isspace() for c in hook)
            ):
                raise ValueError("Invalid Fluxer webhook destination")
            self.channels[snowflake(channel)] = (hook, match[1])
        if len({hook for _, hook in self.channels.values()}) != len(self.channels):
            raise ValueError("Use a separate webhook per channel")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS mirror_messages(
                source TEXT PRIMARY KEY, channel TEXT NOT NULL, author TEXT NOT NULL,
                owner TEXT NOT NULL, target TEXT NOT NULL, hook TEXT NOT NULL,
                digest TEXT NOT NULL, historical INTEGER NOT NULL, checked INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS mirror_author ON mirror_messages(author);
            CREATE INDEX IF NOT EXISTS mirror_checked ON mirror_messages(checked);
            CREATE TABLE IF NOT EXISTS mirror_work(
                source TEXT PRIMARY KEY, channel TEXT NOT NULL, author TEXT,
                op TEXT NOT NULL, due REAL NOT NULL DEFAULT 0, revision INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS mirror_cursor(
                author TEXT, owner TEXT, channel TEXT, last TEXT, due REAL,
                PRIMARY KEY(author,owner,channel)
            );
            CREATE TABLE IF NOT EXISTS mirror_heartbeat(
                id INTEGER PRIMARY KEY, last INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS mirror_reactors(
                source TEXT, actor TEXT, PRIMARY KEY(source,actor)
            );
            CREATE TABLE IF NOT EXISTS mirror_emoji_refs(
                source TEXT, emoji TEXT, rendered TEXT NOT NULL, PRIMARY KEY(source,emoji)
            );
            CREATE TABLE IF NOT EXISTS mirror_destinations(
                hook TEXT PRIMARY KEY, destination TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS native_grants(discord TEXT PRIMARY KEY,fluxer TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS native_reaction_grants(discord TEXT PRIMARY KEY,fluxer TEXT NOT NULL);
            CREATE TEMP VIEW IF NOT EXISTS mirror_allowed_reactors AS
                SELECT l.discord,l.fluxer FROM links l
                JOIN native_grants g ON g.discord=l.discord AND g.fluxer=l.fluxer
                JOIN native_reaction_grants r ON r.discord=l.discord AND r.fluxer=l.fluxer
                WHERE l.active=1 AND l.relay=1 AND l.reactions=1;
            CREATE TABLE IF NOT EXISTS mirror_reaction_scans(
                source TEXT PRIMARY KEY, priority INTEGER, due REAL DEFAULT 0, revision INTEGER DEFAULT 0
            );
            -- remote = -1 denotes a request with uncertain outcome. Retry using the same key.
            CREATE TABLE IF NOT EXISTS mirror_reaction_state(
                source TEXT, actor TEXT, owner TEXT, emoji TEXT, desired INTEGER, remote INTEGER DEFAULT 0,
                due REAL DEFAULT 0, PRIMARY KEY(source,actor,owner,emoji)
            );
            CREATE TABLE IF NOT EXISTS mirror_reaction_seen(discord TEXT PRIMARY KEY, fluxer TEXT);
            CREATE TABLE IF NOT EXISTS mirror_reaction_hints(source TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS mirror_reaction_sweep(id INTEGER PRIMARY KEY,cursor INTEGER,emoji_hash TEXT);
            CREATE TRIGGER IF NOT EXISTS mirror_reaction_regrant AFTER DELETE ON native_reaction_grants BEGIN
                DELETE FROM mirror_reaction_seen WHERE discord=OLD.discord;
            END;
            CREATE TABLE IF NOT EXISTS mirror_native_pending(
                source TEXT PRIMARY KEY, channel TEXT, author TEXT, owner TEXT, destination TEXT, historical INTEGER
            );
            CREATE TABLE IF NOT EXISTS mirror_old_targets(
                source TEXT PRIMARY KEY, channel TEXT, hook TEXT, target TEXT, due REAL DEFAULT 0
            );
            -- Paused jobs cannot block unrelated work or be consumed until consent is renewed.
            CREATE TEMP VIEW IF NOT EXISTS mirror_authorized AS
            SELECT w.* FROM mirror_work w
            LEFT JOIN mirror_messages m ON m.source=w.source
            LEFT JOIN links l ON l.discord=COALESCE(m.author,w.author)
            LEFT JOIN native_grants g ON g.discord=l.discord AND g.fluxer=l.fluxer
            WHERE w.op='delete' OR (g.discord IS NOT NULL AND l.active=1 AND l.relay=1
                AND (m.hook IS NULL OR m.hook LIKE 'native:%' OR l.history=1));
            -- A quick re-link must not cancel the previous withdrawal or replay pending work.
            CREATE TRIGGER IF NOT EXISTS mirror_revoke AFTER UPDATE OF active,relay ON links
            WHEN (OLD.active=1 AND NEW.active=0) OR (OLD.relay=1 AND NEW.relay=0)
            BEGIN
                UPDATE mirror_work SET op='delete',revision=revision+1,due=0 WHERE author=OLD.discord;
                INSERT INTO mirror_work(source,channel,op)
                SELECT source,channel,'delete' FROM mirror_messages WHERE author=OLD.discord
                ON CONFLICT(source) DO UPDATE SET op='delete',revision=revision+1,due=0;
                DELETE FROM mirror_cursor WHERE author=OLD.discord;
            END;
        """)

    def install(self):
        for event in (
            "ready",
            "resumed",
            "disconnect",
            "message",
            "raw_message_edit",
            "raw_message_delete",
            "raw_bulk_message_delete",
            "raw_reaction_add",
            "raw_reaction_remove",
            "raw_reaction_clear",
            "raw_reaction_clear_emoji",
        ):
            callback = getattr(self, "on_" + event, self._reaction)
            self.bot.add_listener(callback, "on_" + event)

    async def on_disconnect(self):
        self.online = False

    async def on_ready(self):
        self.online = self.recover = True

    async def on_resumed(self):
        # Discord replays gateway events when a session resumes.
        self.online = True

    def _grant_floor(self, owner):
        if not self.has_consent:
            return None
        row = self.db.execute(
            "SELECT granted FROM consent WHERE fluxer=?", (owner,)
        ).fetchone()
        if not row:
            return None
        # Consent timestamps have second granularity. Start after that second.
        return (
            discord.utils.time_snowflake(datetime.fromtimestamp(int(row[0]) + 1, UTC))
            - 1
        )

    def _linked(self, author, *, history=False):
        row = self.db.execute(
            "SELECT fluxer,history FROM links WHERE discord=? AND active=1 AND relay=1",
            (author,),
        ).fetchone()
        return snowflake(row[0]) if row and (not history or row[1]) else None

    def _granted(self, author, owner):
        return not self.native or bool(
            self.db.execute(
                "SELECT 1 FROM native_grants WHERE discord=? AND fluxer=?",
                (author, owner),
            ).fetchone()
        )

    def _destination(self, channel):
        hook = self.channels[channel][1]
        pinned = self.db.execute(
            "SELECT destination FROM mirror_destinations WHERE hook=?", (hook,)
        ).fetchone()
        destination = self.destinations.get(channel) or (pinned[0] if pinned else None)
        if not destination or (pinned and pinned[0] != destination):
            raise MirrorError("missing or changed native destination")
        return snowflake(destination)

    def _record(self, source):
        return self.db.execute(
            "SELECT channel,author,owner,target,hook,digest,historical FROM mirror_messages WHERE source=?",
            (source,),
        ).fetchone()

    def _queue(self, source, channel, op, author=None):
        with self.db:
            self.db.execute(
                """
                INSERT INTO mirror_work(source,channel,op,author) VALUES (?,?,?,?)
                ON CONFLICT(source) DO UPDATE SET revision=revision+1,due=0,op=CASE
                    WHEN excluded.op='delete' THEN 'delete' ELSE op END
            """,
                (source, channel, op, author),
            )

    def _scope(self, guild, channel):
        return str(guild) == self.guild and str(channel) in self.channels

    async def on_message(self, message):
        if (
            not message.guild
            or not self._scope(message.guild.id, message.channel.id)
            or message.webhook_id
            or message.is_system()
        ):
            return
        author = str(message.author.id)
        permitted = (
            author in self.static if message.author.bot else self._linked(author)
        )
        if permitted and self._granted(author, permitted):
            self._queue(str(message.id), str(message.channel.id), "send", author)

    async def _event(self, payload, source, op="refresh"):
        if not self._scope(payload.guild_id, payload.channel_id):
            return
        source = str(source)
        if (
            self._record(source)
            or self.db.execute(
                "SELECT 1 FROM mirror_work WHERE source=?", (source,)
            ).fetchone()
        ):
            self._queue(source, str(payload.channel_id), op)

    async def on_raw_message_edit(self, payload):
        await self._event(payload, payload.message_id)

    async def on_raw_message_delete(self, payload):
        await self._event(payload, payload.message_id, "delete")

    async def on_raw_bulk_message_delete(self, payload):
        for source in payload.message_ids:
            await self._event(payload, source, "delete")

    async def _reaction(self, payload):
        if self.native:
            if self._scope(payload.guild_id, payload.channel_id):
                source = str(payload.message_id)
                row = self._record(source)
                if (
                    row
                    and row[0] == str(payload.channel_id)
                    and row[4].startswith("native:")
                ) or (
                    not row
                    and self.db.execute(
                        "SELECT 1 FROM mirror_work WHERE source=? AND channel=?",
                        (source, str(payload.channel_id)),
                    ).fetchone()
                ):
                    with self.db:
                        self._schedule_reactions(source, 0)
            return
        await self._event(payload, payload.message_id)

    def _schedule_reactions(self, source, priority):
        self.db.execute(
            """
            INSERT INTO mirror_reaction_scans(source,priority) VALUES(?,?)
            ON CONFLICT(source) DO UPDATE SET priority=min(priority,excluded.priority),
                due=0, revision=revision+1
        """,
            (source, priority),
        )

    def _reaction_grants(self):
        return dict(
            self.db.execute("SELECT discord,fluxer FROM mirror_allowed_reactors")
        )

    def _prepare_reactions(self, emojis):
        """Rescan native receipts on new consents and emoji mapping changes, separately from history."""
        with self.db:
            allowed = self._reaction_grants()
            seen = dict(
                self.db.execute("SELECT discord,fluxer FROM mirror_reaction_seen")
            )
            state = self.db.execute(
                "SELECT cursor,emoji_hash FROM mirror_reaction_sweep WHERE id=1"
            ).fetchone()
            fingerprint = hashlib.sha256(
                json.dumps(emojis, sort_keys=True).encode()
            ).hexdigest()
            if allowed != seen:
                self.db.execute("DELETE FROM mirror_reaction_seen")
                self.db.executemany(
                    "INSERT INTO mirror_reaction_seen VALUES (?,?)", allowed.items()
                )
            cursor = state[0] if state else 0
            if allowed and (
                not state or state[1] != fingerprint or allowed.items() - seen.items()
            ):
                cursor = self.db.execute(
                    "SELECT COALESCE(MAX(rowid),0) FROM mirror_messages"
                ).fetchone()[0]
                # Old text summaries are gone; retain only their source IDs to visit before general history.
                self.db.execute("""
                    INSERT INTO mirror_reaction_scans(source,priority)
                    SELECT source,1 FROM mirror_reaction_hints WHERE 1
                    ON CONFLICT(source) DO UPDATE SET priority=min(priority,1),due=0
                """)
            if not allowed:
                cursor = 0
                self.db.execute("DELETE FROM mirror_reaction_scans")
            if (
                cursor
                and not self.db.execute(
                    "SELECT 1 FROM mirror_reaction_scans WHERE priority=2 LIMIT 1 OFFSET 7"
                ).fetchone()
            ):
                rows = self.db.execute(
                    """
                    SELECT rowid,source FROM mirror_messages WHERE rowid<=? AND hook LIKE 'native:%'
                    AND source NOT IN (SELECT source FROM mirror_reaction_hints)
                    ORDER BY rowid DESC LIMIT 2
                """,
                    (cursor,),
                ).fetchall()
                for _, source in rows:
                    self.db.execute(
                        "INSERT OR IGNORE INTO mirror_reaction_scans(source,priority) VALUES (?,2)",
                        (source,),
                    )
                cursor = rows[-1][0] - 1 if rows else 0
            self.db.execute(
                "INSERT OR REPLACE INTO mirror_reaction_sweep VALUES(1,?,?)",
                (cursor, fingerprint),
            )
            # Withdrawals do not depend on a Discord read, or on the source author's own consent.
            self.db.execute("""
                UPDATE mirror_reaction_state SET desired=0,due=0 WHERE desired=1 AND NOT EXISTS (
                    SELECT 1 FROM mirror_allowed_reactors a WHERE a.discord=actor AND a.fluxer=owner)
            """)
            self.db.execute(
                "DELETE FROM mirror_reaction_state WHERE remote=0 AND desired=0"
            )

    async def _scan_reactions(self, source, revision, emojis):
        row = self._record(source)
        allowed = self._reaction_grants()
        wanted = set()
        if row and allowed:
            channel = self.bot.get_channel(int(row[0]))
            if (
                not channel
                or not self._scope(channel.guild.id, row[0])
                or str(channel.id) != row[0]
            ):
                raise MirrorError("reaction channel unavailable")
            try:
                message = await channel.fetch_message(int(source))
            except discord.NotFound as exc:
                if exc.code != 10008:
                    raise
                self._queue(source, row[0], "delete")
                return
            if (
                str(message.author.id) != row[1]
                or str(message.id) != source
                or message.webhook_id
            ):
                raise MirrorError("reaction source changed")
            for reaction in message.reactions:
                if isinstance(reaction.emoji, str):
                    label = reaction.emoji
                    if not label or label.isascii() or ":" in label or len(label) > 64:
                        continue
                else:
                    mapped = CUSTOM_EMOJI.fullmatch(
                        emojis.get(str(reaction.emoji.id), "")
                    )
                    if not mapped:
                        continue
                    label = f"{mapped[1]}:{mapped[2]}"
                for kind in (discord.ReactionType.normal, discord.ReactionType.burst):
                    if kind == discord.ReactionType.burst and not reaction.burst_count:
                        continue
                    async for user in reaction.users(limit=None, type=kind):
                        actor = str(user.id)
                        if not user.bot and actor in allowed:
                            wanted.add((actor, allowed[actor], label))
        with self.db:
            # A concurrent add/remove supersedes this snapshot. A failed scan changes nothing.
            if not self.db.execute(
                "DELETE FROM mirror_reaction_scans WHERE source=? AND revision=?",
                (source, revision),
            ).rowcount:
                return
            allowed = self._reaction_grants()
            wanted = {item for item in wanted if allowed.get(item[0]) == item[1]}
            previous = {
                tuple(r)
                for r in self.db.execute(
                    "SELECT actor,owner,emoji FROM mirror_reaction_state WHERE source=? AND desired=1",
                    (source,),
                )
            }
            self.db.executemany(
                """
                INSERT INTO mirror_reaction_state(source,actor,owner,emoji,desired) VALUES(?,?,?,?,1)
                ON CONFLICT(source,actor,owner,emoji) DO UPDATE SET desired=1,due=0
            """,
                [(source, *item) for item in wanted - previous],
            )
            self.db.executemany(
                """
                UPDATE mirror_reaction_state SET desired=0,due=0 WHERE source=? AND actor=? AND owner=? AND emoji=?
            """,
                [(source, *item) for item in previous - wanted],
            )
            self.db.execute(
                "DELETE FROM mirror_reaction_state WHERE source=? AND desired=0 AND remote=0",
                (source,),
            )

    async def _push_reactions(self):
        changes = self.db.execute(
            """
            SELECT r.rowid,r.source,r.actor,r.owner,r.emoji,r.desired,m.channel,m.hook,m.historical
            FROM mirror_reaction_state r JOIN mirror_messages m ON m.source=r.source
            WHERE r.desired!=r.remote AND r.due<=? AND m.hook LIKE 'native:%'
            AND NOT EXISTS(SELECT 1 FROM mirror_work w WHERE w.source=r.source AND w.op='delete')
            ORDER BY r.desired,r.due,r.rowid LIMIT 5
        """,
            (time.time(),),
        ).fetchall()
        for key, source, actor, owner, emoji, add, channel, hook, history in changes:
            if add and (
                self._reaction_grants().get(actor) != owner
                or self.db.execute(
                    "SELECT 1 FROM mirror_reaction_scans WHERE source=? AND priority=0",
                    (source,),
                ).fetchone()
            ):
                continue
            # Ambiguous writes stay pending across restarts; consent withdrawal reverses them.
            with self.db:
                self.db.execute(
                    "UPDATE mirror_reaction_state SET remote=-1,due=? WHERE rowid=?",
                    (time.time() + 30, key),
                )
            try:
                result = await self._native_call(
                    {
                        "op": "react" if add else "unreact",
                        "source": source,
                        "author": actor,
                        "owner": owner,
                        "channel": channel,
                        "destination": hook[7:],
                        "historical": bool(history),
                        "emoji": emoji,
                    }
                )
                if result != source:
                    raise MirrorError("reaction receipt mismatch")
            except (
                MirrorError,
                aiohttp.ClientError,
                TimeoutError,
                ValueError,
                KeyError,
                TypeError,
            ) as exc:
                self._error("reaction delivery", exc)
                continue
            with self.db:
                if add:
                    self.db.execute(
                        "UPDATE mirror_reaction_state SET remote=1,due=0 WHERE rowid=?",
                        (key,),
                    )
                else:
                    self.db.execute(
                        "DELETE FROM mirror_reaction_state WHERE rowid=?", (key,)
                    )

    async def _sync_reactions(self):
        emojis = self._emoji_map()
        self._prepare_reactions(emojis)
        scans = self.db.execute(
            """
            SELECT source,revision FROM mirror_reaction_scans WHERE due<=? ORDER BY priority,rowid LIMIT 2
        """,
            (time.time(),),
        ).fetchall()
        for source, revision in scans:
            try:
                async with asyncio.timeout(4):
                    await self._scan_reactions(source, revision, emojis)
            except (
                discord.DiscordException,
                MirrorError,
                aiohttp.ClientError,
                TimeoutError,
                KeyError,
                ValueError,
                TypeError,
            ) as exc:
                self._error("reaction scan", exc)
                with self.db:
                    self.db.execute(
                        "UPDATE mirror_reaction_scans SET due=? WHERE source=? AND revision=?",
                        (time.time() + 30, source, revision),
                    )
        try:
            async with asyncio.timeout(5):
                await self._push_reactions()
        except TimeoutError:
            self._error("reaction delivery", MirrorError("time budget exhausted"))

    async def _api(self, channel, method, message_id=None, payload=None):
        hook, _ = self.channels[channel]
        endpoint = hook + ("/messages/" + snowflake(message_id) if message_id else "")
        if method == "POST":
            endpoint += "?wait=true"
        if time.monotonic() < self.retry_at:
            raise MirrorError("rate limited")
        try:
            async with self.http.request(
                method,
                endpoint,
                json=payload,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=25),
            ) as result:
                if result.status == 429:
                    delay = float(result.headers.get("Retry-After") or 5)
                    self.retry_at = time.monotonic() + max(1, delay)
                    raise MirrorError("rate limited")
                if result.status == 404 and message_id:
                    reason = await result.json()
                    # A removed webhook cannot delete the old posts. Retain the mapping for manual recovery.
                    if str(reason.get("code")) in ("UNKNOWN_MESSAGE", "10008"):
                        return None
                if not 200 <= result.status < 300:
                    raise MirrorError(f"Fluxer HTTP {result.status}")
                if result.status == 204:
                    return None
                return await result.json()
        except (aiohttp.ClientError, TimeoutError, ValueError):
            raise MirrorError("Fluxer unavailable") from None

    async def _verify(self, channel):
        value = await self._api(channel, "GET")
        if (
            str(value.get("guild_id")) != self.target
            or str(value.get("id")) != self.channels[channel][1]
        ):
            raise MirrorError("webhook is outside the configured community")
        # Fluxer webhooks can move without a token change. Never follow one elsewhere.
        hook = self.channels[channel][1]
        destination = snowflake(value["channel_id"])
        if self.destinations.get(channel, destination) != destination:
            raise MirrorError("webhook is outside the configured channel")
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO mirror_destinations VALUES (?,?)",
                (hook, destination),
            )
            pinned = self.db.execute(
                "SELECT destination FROM mirror_destinations WHERE hook=?", (hook,)
            ).fetchone()
            if pinned[0] != destination:
                raise MirrorError("webhook channel changed")

    async def _cleanup_old(self):
        # A confirmed native receipt and this work item commit in the same transaction.
        for source, channel, hook, target in self.db.execute(
            "SELECT source,channel,hook,target FROM mirror_old_targets WHERE due<=? LIMIT 6",
            (time.time(),),
        ).fetchall():
            try:
                if channel not in self.channels or self.channels[channel][1] != hook:
                    raise MirrorError("original webhook required for cleanup")
                await self._api(channel, "DELETE", target)
            except MirrorError as error:
                self._error("cleanup", error)
                with self.db:
                    self.db.execute(
                        "UPDATE mirror_old_targets SET due=? WHERE source=?",
                        (time.time() + 30, source),
                    )
            else:
                with self.db:
                    self.db.execute(
                        "DELETE FROM mirror_old_targets WHERE source=?", (source,)
                    )

    async def _native_call(self, payload):
        from native_transport import deliver

        response = await deliver(self.http, self.native_config, payload)
        target = snowflake(response["id"])
        if payload.get("target", target) != target:
            raise MirrorError("mismatched native receipt")
        return target

    async def _delete(self, source, row):
        pending = self.db.execute(
            "SELECT channel,author,owner,destination,historical FROM mirror_native_pending WHERE source=?",
            (source,),
        ).fetchone()
        if pending:
            channel, author, owner, dest, history = pending
            await self._native_call(
                {
                    "op": "delete",
                    "source": source,
                    "channel": channel,
                    "author": author,
                    "owner": owner,
                    "destination": dest,
                    "historical": bool(history),
                }
            )
        if row and row[4].startswith("native:"):
            channel, author, owner, target, hook, _, history = row
            await self._native_call(
                {
                    "op": "delete",
                    "source": source,
                    "channel": channel,
                    "author": author,
                    "owner": owner,
                    "destination": hook[7:],
                    "target": target,
                    "historical": bool(history),
                }
            )
            row = None
        if row:
            channel, _, _, target, hook, _, _ = row
            if channel not in self.channels or self.channels[channel][1] != hook:
                raise MirrorError("original webhook required for cleanup")
            await self._api(channel, "DELETE", target)
        with self.db:
            self.db.execute("DELETE FROM mirror_messages WHERE source=?", (source,))
            self.db.execute(
                "DELETE FROM mirror_reaction_hints WHERE source=?", (source,)
            )
            self.db.execute(
                "DELETE FROM mirror_reaction_scans WHERE source=?", (source,)
            )
            self.db.execute(
                "DELETE FROM mirror_reaction_state WHERE source=?", (source,)
            )
            self.db.execute(
                "DELETE FROM mirror_native_pending WHERE source=?", (source,)
            )
            self.db.execute("DELETE FROM mirror_reactors WHERE source=?", (source,))
            self.db.execute("DELETE FROM mirror_emoji_refs WHERE source=?", (source,))

    def _emoji_map(self):
        if not self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='emoji_links'"
        ).fetchone():
            return {}
        return {
            str(source): f"<{'a' if animated else ''}:{name}:{snowflake(target)}>"
            for source, target, name, animated in self.db.execute(
                "SELECT discord,fluxer,name,animated FROM emoji_links"
            )
            if re.fullmatch(r"[a-zA-Z0-9_]{2,32}", name)
        }

    def _sticker_ids(self, message):
        stickers = getattr(message, "stickers", None)
        if (
            not stickers
            or message.author.bot
            or not self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sticker_links'"
            ).fetchone()
        ):
            return []
        result = []
        for item in stickers:
            row = self.db.execute(
                "SELECT fluxer FROM sticker_links WHERE discord=?", (str(item.id),)
            ).fetchone()
            if row and row[0] not in result:
                result.append(snowflake(row[0]))
                if len(result) == 3:
                    break
        return result

    async def _counts(self, message, emojis, refs):
        allowed = {
            str(row[0])
            for row in self.db.execute(
                "SELECT discord,fluxer FROM links WHERE active=1 AND relay=1 AND reactions=1"
            )
            if self._granted(row[0], row[1])
        }
        actors, counts = set(), Counter()
        if not allowed:
            return counts, actors
        for reaction in message.reactions:
            label = (
                reaction.emoji
                if isinstance(reaction.emoji, str)
                else emojis.get(str(reaction.emoji.id), f":{reaction.emoji.name}:")
            )
            seen = set()
            for kind in (discord.ReactionType.normal, discord.ReactionType.burst):
                if kind == discord.ReactionType.burst and not reaction.burst_count:
                    continue
                async for user in reaction.users(limit=None, type=kind):
                    actor = str(user.id)
                    if not user.bot and actor in allowed:
                        seen.add(actor)
            if seen:
                if not isinstance(reaction.emoji, str):
                    refs.add(str(reaction.emoji.id))
                counts[label] += len(seen)
                actors.update(seen)
        return counts, actors

    async def _refresh(self, source, channel, author=None, *, history=False):
        """Re-fetch from Discord for every update. Never trust stale event/search content."""
        row = self._record(source)
        destination = self._destination(channel) if self.native else None
        hook = "native:" + destination if destination else self.channels[channel][1]
        migrating = bool(row and self.native and not row[4].startswith("native:"))
        if row:
            if row[0] != channel or row[4] != (
                self.channels[channel][1] if migrating else hook
            ):
                raise MirrorError("destination changed")
            author, history = row[1], bool(row[6]) or migrating
        if not author:
            return
        if self.native and (
            not self._granted(author, self._linked(author))
            or (migrating and not self._linked(author, history=True))
        ):
            raise MirrorError("awaiting native posting consent")
        owner = (
            "bot" if author in self.static else self._linked(author, history=history)
        )
        if not owner or (row and owner != row[2]):
            return await self._delete(source, row)
        if not row and not history and owner != "bot" and self.has_consent:
            floor = self._grant_floor(owner)
            if floor is None or (
                int(source) <= floor and not self._linked(author, history=True)
            ):
                return
        origin = self.bot.get_channel(int(channel))
        if not origin or str(origin.guild.id) != self.guild:
            raise MirrorError("source channel unavailable")
        try:
            message = await origin.fetch_message(int(source))
        except discord.NotFound as error:
            if error.code == 10008:  # Unknown Message, not a missing channel
                return await self._delete(source, row)
            raise
        if (
            message.webhook_id
            or message.is_system()
            or not message.guild
            or not self._scope(message.guild.id, message.channel.id)
            or str(message.channel.id) != channel
            or str(message.id) != source
            or str(message.author.id) != author
            or message.author.bot != (owner == "bot")
        ):
            return
        ref = getattr(message.reference, "message_id", None)
        parent = self._record(str(ref)) if ref else None
        if parent and (parent[0] != channel or parent[4] != hook):
            parent = None
        emojis = self._emoji_map()
        refs = (
            {match[2] for match in CUSTOM_EMOJI.finditer(message.content or "")}
            if owner != "bot"
            else set()
        )
        if self.native:
            actors = set()
            stickers = self._sticker_ids(message)
            editable = {
                "content": native_text(
                    message,
                    self.guild,
                    channel,
                    emojis,
                    stickers,
                    self.native_config["fluxer_url"],
                )
            }
        else:
            counts, actors = await self._counts(message, emojis, refs)
            data = render(
                message,
                self.guild,
                channel,
                owner,
                counts,
                parent[3] if parent else None,
                emojis,
            )
            editable = {
                key: data[key] for key in ("content", "embeds", "allowed_mentions")
            }
        digest = hashlib.sha256(
            json.dumps(editable, sort_keys=True).encode()
        ).hexdigest()
        if not self.native and (not row or digest != row[5]):
            await self._verify(channel)
        if self.db.execute(
            "SELECT 1 FROM mirror_work WHERE source=? AND op='delete'", (source,)
        ).fetchone():
            return
        if owner != "bot" and self._linked(author, history=history) != owner:
            return await self._delete(source, row)
        if not self._granted(author, owner):
            raise MirrorError("native posting consent changed")
        if any(
            not self._granted(actor, self._linked(actor))
            or not self.db.execute(
                "SELECT 1 FROM links WHERE discord=? AND active=1 AND relay=1 AND reactions=1",
                (actor,),
            ).fetchone()
            for actor in actors
        ):
            raise MirrorError("reaction consent changed")
        if self.native:
            payload = {
                "op": "create",
                "source": source,
                "channel": channel,
                "author": author,
                "owner": owner,
                "destination": destination,
                "historical": history,
                **editable,
            }
            if row and not migrating:
                target = row[3]
                if digest != row[5]:
                    await self._native_call({**payload, "op": "edit", "target": target})
            else:
                if stickers:
                    payload["sticker_ids"] = stickers
                if parent:
                    payload["reply"] = parent[3]
                # Persist identity before sending. On timeout the server can resolve or
                # remove the uncertain post by its immutable Discord source key alone.
                with self.db:
                    self.db.execute(
                        "INSERT OR IGNORE INTO mirror_native_pending VALUES(?,?,?,?,?,?)",
                        (source, channel, author, owner, destination, int(history)),
                    )
                    receipt = self.db.execute(
                        "SELECT channel,author,owner,destination,historical FROM mirror_native_pending WHERE source=?",
                        (source,),
                    ).fetchone()
                    if tuple(receipt) != (
                        channel,
                        author,
                        owner,
                        destination,
                        int(history),
                    ):
                        raise MirrorError("pending native identity changed")
                target = await self._native_call(payload)
                if migrating and target == row[3]:
                    raise MirrorError("native receipt references legacy post")
        elif row:
            target = row[3]
            if digest != row[5]:
                result = await self._api(channel, "PATCH", target, editable)
                if result is None:
                    # Respect Fluxer moderation. Keep the mapping to suppress backfill.
                    digest = row[5]
        else:
            # History is silent. Also silence older live events replayed after an outage.
            if history or message.created_at.timestamp() < time.time() - 120:
                data["flags"] = SUPPRESS_NOTIFICATIONS
            stickers = self._sticker_ids(message)
            if stickers:
                data["sticker_ids"] = stickers
            # References and stickers may have been deleted on Fluxer. Only
            # retry definite rejections, never ambiguous network failures.
            while True:
                try:
                    result = await self._api(channel, "POST", payload=data)
                    break
                except MirrorError as error:
                    if str(error) not in ("Fluxer HTTP 400", "Fluxer HTTP 404"):
                        raise
                    if "message_reference" in data:
                        data.pop("message_reference")
                    elif "sticker_ids" in data:
                        data.pop("sticker_ids")
                    else:
                        raise
            target = snowflake(result["id"])
        with self.db:
            if migrating:
                self.db.execute(
                    "INSERT INTO mirror_old_targets(source,channel,hook,target) VALUES(?,?,?,?)",
                    (source, channel, row[4], row[3]),
                )
            if self.native:
                self.db.execute(
                    "DELETE FROM mirror_native_pending WHERE source=?", (source,)
                )
            self.db.execute(
                "INSERT OR REPLACE INTO mirror_messages VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    source,
                    channel,
                    author,
                    owner,
                    target,
                    hook,
                    digest,
                    int(history),
                    time.time_ns(),
                ),
            )
            self.db.execute("DELETE FROM mirror_reactors WHERE source=?", (source,))
            self.db.executemany(
                "INSERT INTO mirror_reactors VALUES (?,?)",
                [(source, actor) for actor in actors],
            )
            if self.native and (
                message.reactions
                or self.db.execute(
                    "SELECT 1 FROM mirror_reaction_state WHERE source=?", (source,)
                ).fetchone()
            ):
                self._schedule_reactions(source, 1)
            self.db.execute("DELETE FROM mirror_emoji_refs WHERE source=?", (source,))
            self.db.executemany(
                "INSERT INTO mirror_emoji_refs VALUES (?,?,?)",
                [(source, uid, emojis.get(uid, "")) for uid in refs],
            )

    async def _history(self, author, owner, channel, cursor):
        """One author, one exact channel, one page. A cursor advances only on durable enqueue."""
        if not self._granted(author, owner):
            return 60
        live_only = owner != "bot" and self._linked(author, history=True) != owner
        if live_only:
            floor = self._grant_floor(owner)
            if (
                self._linked(author) != owner
                or floor is None
                or not cursor
                or int(cursor) < floor
            ):
                return 300
        params = {
            "author_id": author,
            "channel_id": channel,
            "sort_by": "timestamp",
            "sort_order": "asc",
            "limit": 25,
        }
        if cursor:
            params["min_id"] = cursor
        response = await self.bot.http.request(
            Route(
                "GET", "/guilds/{guild_id}/messages/search", guild_id=int(self.guild)
            ),
            params=params,
        )
        if response.get("code") == 110000 or response.get(
            "doing_deep_historical_index"
        ):
            return max(10, float(response.get("retry_after", 0)))
        if not self._granted(author, owner) or (
            owner != "bot" and self._linked(author, history=not live_only) != owner
        ):
            return 60
        if not self.db.execute(
            "SELECT 1 FROM mirror_cursor WHERE author=? AND owner=? AND channel=? AND last IS ?",
            (author, owner, channel, cursor),
        ).fetchone():
            return 60
        hits = []
        for group in response["messages"]:
            for item in group:
                if (
                    str(item.get("channel_id")) != channel
                    or str(item.get("guild_id", self.guild)) != self.guild
                    or item.get("webhook_id")
                    or str(item["author"]["id"]) != author
                    or bool(item["author"].get("bot")) != (owner == "bot")
                ):
                    continue
                source = snowflake(item["id"])
                if int(source) > int(cursor or 0):
                    hits.append(source)
        if not hits:
            if live_only:
                # A live-only account gets one gap recovery, not a permanent search task.
                with self.db:
                    self.db.execute(
                        "DELETE FROM mirror_cursor WHERE author=? AND owner=? AND channel=?",
                        (author, owner, channel),
                    )
            return 300
        with self.db:
            for source in sorted(set(hits), key=int):
                if not self._record(source):
                    self.db.execute(
                        "INSERT OR IGNORE INTO mirror_work(source,channel,op,author) VALUES (?,?,?,?)",
                        (source, channel, "send" if live_only else "history", author),
                    )
            self.db.execute(
                "UPDATE mirror_cursor SET last=? WHERE author=? AND owner=? AND channel=?",
                (max(hits, key=int), author, owner, channel),
            )
        return 0

    def _reconcile(self):
        """Drop revoked work and prioritize cleanup before sending more messages."""
        authors = {
            (str(d), str(f))
            for d, f in self.db.execute(
                "SELECT discord, fluxer FROM links WHERE active=1 AND relay=1 AND history=1"
            )
        }
        authors.update((uid, "bot") for uid in self.static)
        eligible = {(d, f, c) for d, f in authors for c in self.channels}
        with self.db:
            if self.has_consent:
                previous = self.db.execute(
                    "SELECT last FROM mirror_heartbeat WHERE id=1"
                ).fetchone()
                if self.online:
                    self.db.execute(
                        "INSERT OR REPLACE INTO mirror_heartbeat VALUES(1,?)",
                        (int(time.time()),),
                    )
                if self.recover and previous and self.online:
                    start = discord.utils.time_snowflake(
                        datetime.fromtimestamp(previous[0] - 30, UTC)
                    )
                    for author, owner in self.db.execute(
                        "SELECT discord,fluxer FROM links WHERE active=1 AND relay=1 AND history=0"
                    ):
                        floor = self._grant_floor(owner)
                        if floor is not None:
                            self.db.executemany(
                                "INSERT OR IGNORE INTO mirror_cursor VALUES(?,?,?,?,0)",
                                [
                                    (author, owner, c, str(max(start, floor)))
                                    for c in self.channels
                                ],
                            )
                if self.online:
                    self.recover = False
            # A history page may precede the emoji upload. Re-render just the affected posts.
            if self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='emoji_links'"
            ).fetchone():
                self.db.execute("""
                    INSERT OR IGNORE INTO mirror_work(source,channel,op)
                    SELECT DISTINCT m.source,m.channel,'audit' FROM mirror_messages m
                    JOIN mirror_emoji_refs r ON m.source=r.source
                    LEFT JOIN emoji_links e ON r.emoji=e.discord
                    WHERE r.rendered!=COALESCE(
                        CASE WHEN e.animated=1 THEN '<a:' ELSE '<:' END || e.name || ':' || e.fluxer || '>', '')
                    LIMIT 25
                """)
            cursors = {
                tuple(row)
                for row in self.db.execute(
                    "SELECT author,owner,channel FROM mirror_cursor"
                )
            }
            # Keep an unfinished post-consent gap scan until it returns an empty page.
            for d, f, c in cursors - eligible:
                if (
                    (self.has_consent or (self.native and not self._granted(d, f)))
                    and c in self.channels
                    and self._linked(d) == f
                ):
                    eligible.add((d, f, c))
            self.db.executemany(
                "DELETE FROM mirror_cursor WHERE author=? AND owner=? AND channel=?",
                cursors - eligible,
            )
            self.db.executemany(
                "INSERT INTO mirror_cursor VALUES (?,?,?,NULL,0)", eligible - cursors
            )
            if not self.native:
                self.db.execute("""
                INSERT OR IGNORE INTO mirror_work(source, channel, op)
                SELECT DISTINCT m.source, m.channel, 'refresh' FROM mirror_messages m
                JOIN mirror_reactors r ON m.source=r.source
                LEFT JOIN links l ON r.actor=l.discord AND l.active=1 AND l.relay=1 AND l.reactions=1
                WHERE l.discord IS NULL
            """)
            if self.native:
                # Retire pre-upgrade reaction summaries via normal, manual-edit-safe edits.
                self.db.execute("""
                    INSERT OR IGNORE INTO mirror_reaction_hints(source)
                    SELECT DISTINCT m.source FROM mirror_reactors r JOIN mirror_messages m ON m.source=r.source
                    WHERE m.hook LIKE 'native:%'
                """)
                self.db.execute("""
                    INSERT OR IGNORE INTO mirror_work(source,channel,op)
                    SELECT DISTINCT m.source,m.channel,'audit' FROM mirror_messages m
                    JOIN mirror_reactors r ON r.source=m.source
                    JOIN native_grants g ON g.discord=m.author AND g.fluxer=m.owner
                    LEFT JOIN mirror_work w ON w.source=m.source
                    WHERE m.hook LIKE 'native:%' AND w.source IS NULL LIMIT 2
                """)
                self.db.execute("""
                    INSERT INTO mirror_work(source,channel,author,op)
                    SELECT m.source,m.channel,m.author,'migration' FROM mirror_messages m
                    JOIN links l ON l.discord=m.author AND l.fluxer=m.owner
                    JOIN native_grants g ON g.discord=l.discord AND g.fluxer=l.fluxer
                    WHERE m.hook NOT LIKE 'native:%' AND l.active=1 AND l.relay=1 AND l.history=1
                    ON CONFLICT(source) DO UPDATE SET op='migration' WHERE op NOT IN ('migration','delete')
                """)
            self.db.execute(
                """
                INSERT INTO mirror_work(source, channel, op)
                SELECT m.source, m.channel, 'delete' FROM mirror_messages m
                LEFT JOIN links l ON m.author=l.discord AND m.owner=l.fluxer AND l.active=1 AND l.relay=1
                LEFT JOIN native_grants g ON g.discord=l.discord AND g.fluxer=l.fluxer
                WHERE m.owner!='bot' AND (l.discord IS NULL OR
                    (m.historical=1 AND l.history!=1 AND
                     (?=0 OR (m.hook LIKE 'native:%' AND g.discord IS NOT NULL))))
                ON CONFLICT(source) DO UPDATE SET op='delete'
            """,
                (self.native,),
            )
            for (author,) in self.db.execute(
                "SELECT DISTINCT author FROM mirror_messages WHERE owner='bot'"
            ):
                if not self.native and author not in self.static:
                    self.db.execute(
                        """
                        INSERT INTO mirror_work(source,channel,op)
                        SELECT source,channel,'delete' FROM mirror_messages WHERE author=?
                        ON CONFLICT(source) DO UPDATE SET op='delete'
                    """,
                        (author,),
                    )
            self.db.execute(
                """
                INSERT OR IGNORE INTO mirror_work(source,channel,op)
                SELECT source,channel,'audit' FROM mirror_messages WHERE checked<?
                ORDER BY checked LIMIT 2
            """,
                (time.time_ns() - 24 * 3600 * 10**9,),
            )

    @staticmethod
    def _error(label, error):
        # aiohttp exceptions contain webhook tokens. No payloads, URLs or raw exceptions in logs.
        reason = str(error) if isinstance(error, MirrorError) else type(error).__name__
        log.warning("Discord mirror %s deferred (%s)", label, reason)

    async def sync(self):
        if self.lock.locked() or time.monotonic() < self.retry_at:
            return
        async with self.lock:
            self._reconcile()
            pending = self.db.execute(
                "SELECT count(*) FROM mirror_authorized WHERE op!='audit'"
                if self.native
                else "SELECT count(*) FROM mirror_work"
            ).fetchone()[0]
            if (
                pending < HISTORY_BATCH * 2
                and not self.db.execute(
                    "SELECT 1 FROM mirror_work WHERE op='delete' AND due<=?",
                    (time.time(),),
                ).fetchone()
            ):
                searches = self.db.execute(
                    """
                    SELECT author,owner,channel,last FROM mirror_cursor WHERE due<=?
                    AND (?=0 OR EXISTS(SELECT 1 FROM native_grants g WHERE g.discord=author AND g.fluxer=owner))
                    ORDER BY due,rowid LIMIT 1
                """,
                    (time.time(), self.native),
                ).fetchall()
                for author, owner, channel, cursor in searches:
                    try:
                        delay = await self._history(author, owner, channel, cursor)
                    except (
                        discord.DiscordException,
                        MirrorError,
                        aiohttp.ClientError,
                        TimeoutError,
                        KeyError,
                        ValueError,
                        TypeError,
                    ) as error:
                        self._error("search", error)
                        delay = 120
                    with self.db:
                        self.db.execute(
                            "UPDATE mirror_cursor SET due=? WHERE author=? AND owner=? AND channel=?",
                            (time.time() + delay, author, owner, channel),
                        )
            work = self.db.execute(
                """
                SELECT source,channel,author,op,revision FROM mirror_work WHERE due<=?
                AND (?=0 OR source IN (SELECT source FROM mirror_authorized))
                ORDER BY CASE op WHEN 'delete' THEN 0 WHEN 'refresh' THEN 1
                    WHEN 'history' THEN 3 WHEN 'migration' THEN 3 WHEN 'audit' THEN 4 ELSE 2 END, length(source),source LIMIT 25
            """,
                (time.time(), self.native),
            ).fetchall()
            budget = HISTORY_BATCH
            for source, channel, author, op, revision in work:
                if time.monotonic() < self.retry_at:
                    break
                if op in ("history", "migration"):
                    if not budget:
                        continue
                    if budget < HISTORY_BATCH:
                        await asyncio.sleep(0.3)
                    budget -= 1
                if not self.db.execute(
                    "SELECT 1 FROM mirror_work WHERE source=? AND revision=?",
                    (source, revision),
                ).fetchone():
                    continue
                try:
                    if op == "delete":
                        await self._delete(source, self._record(source))
                    elif channel in self.channels:
                        await self._refresh(
                            source, channel, author, history=op == "history"
                        )
                except (
                    discord.DiscordException,
                    MirrorError,
                    aiohttp.ClientError,
                    TimeoutError,
                    KeyError,
                    ValueError,
                    TypeError,
                ) as error:
                    self._error(op, error)
                    with self.db:
                        self.db.execute(
                            "UPDATE mirror_work SET due=? WHERE source=? AND revision=?",
                            (time.time() + 30, source, revision),
                        )
                else:
                    with self.db:
                        self.db.execute(
                            "DELETE FROM mirror_work WHERE source=? AND revision=?",
                            (source, revision),
                        )
            await self._cleanup_old()
            if self.native:
                await self._sync_reactions()
