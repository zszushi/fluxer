# SPDX-License-Identifier: AGPL-3.0-or-later
"""Offline channel preview. A suggestion never authorizes relaying messages.

A template often already contains the destination channels. Only compare exact
(category name, channel name, type) tuples. IDs and permissions of members and
roles are local to each server; matching overwrites cannot prove equal access.
"""

import re
from collections import Counter, defaultdict

_TEXT = 0
_CATEGORY = 4
_READ = (1 << 10) | (1 << 16)  # VIEW_CHANNEL, READ_MESSAGE_HISTORY


def _snowflake(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,19}", value) is not None


def _index(channels, side, skipped):
    rows = defaultdict(list)
    for c in channels:
        if not isinstance(c, dict) or not _snowflake(c.get("id")):
            raise ValueError(f"{side}: expected a channel with a string ID")
        rows[c["id"]].append(c)
    counts = Counter(
        c["name"] for c in channels
        if c.get("type") == _CATEGORY and isinstance(c.get("name"), str)
    )
    index = defaultdict(list)
    for c in channels:
        key = c["id"]

        def skip(reason, key=key):
            skipped.append({side: key, "reason": reason})

        if len(rows[key]) != 1:
            skip("duplicate_id")
            continue
        if c.get("type") == _CATEGORY:
            continue
        if type(c.get("type")) is not int or c["type"] != _TEXT:
            skip("not_text")
            continue
        if not isinstance(c.get("name"), str) or not c["name"].strip():
            skip("invalid_name")
            continue
        parent = None
        parent_id = c.get("parent_id")
        if parent_id is not None:
            parents = rows.get(parent_id, []) if _snowflake(parent_id) else []
            if len(parents) != 1:
                skip("unknown_parent")
                continue
            parent = parents[0]
            if (
                parent.get("type") != _CATEGORY
                or parent.get("parent_id") is not None
                or not isinstance(parent.get("name"), str)
                or not parent["name"].strip()
                or (c.get("guild_id") and parent.get("guild_id") and c["guild_id"] != parent["guild_id"])
            ):
                skip("invalid_parent")
                continue
        category = parent["name"] if parent else None
        index[category, c["name"], c["type"]].append((c, parent, counts[category] > 1))
    return index


def _permissions(channel, guild, side, level, warnings):
    raw = channel.get("permission_overwrites")
    if not isinstance(raw, list):
        warnings.append(f"{side}_{level}_permissions_unknown")
        return None
    masks = {}
    for entry in raw:
        if not isinstance(entry, dict):
            warnings.append(f"{side}_{level}_permissions_invalid")
            return None
        kind, target = entry.get("type"), entry.get("id")
        allow, deny = entry.get("allow"), entry.get("deny")
        if (
            type(kind) is not int or kind not in (0, 1)
            or not _snowflake(target)
            or not all(isinstance(v, str) and re.fullmatch(r"[0-9]{1,40}", v) for v in (allow, deny))
        ):
            warnings.append(f"{side}_{level}_permissions_invalid")
            return None
        # @everyone's ID equals its guild's ID. Do not equate other IDs across servers.
        subject = "everyone" if kind == 0 and target == guild else (side, kind, target)
        if subject in masks or int(allow) & int(deny):
            warnings.append(f"{side}_{level}_permissions_invalid")
            return None
        masks[subject] = int(allow), int(deny)
    if any((a | d) & _READ for a, d in masks.values()):
        warnings.append(f"{side}_{level}_private_access_review")
    if any(k != "everyone" for k in masks):
        warnings.append(f"{side}_{level}_custom_overwrites")
    return masks


def _warnings(source, target):
    warnings = []
    for pos, level in enumerate(("channel", "category")):
        if source[pos] is None:
            continue
        a, b = source[pos], target[pos]
        da = _permissions(a, source[0].get("guild_id"), "discord", level, warnings)
        fb = _permissions(b, target[0].get("guild_id"), "fluxer", level, warnings)
        if da != fb:
            warnings.append(f"{level}_permissions_differ")
        if a.get("nsfw") or a.get("nsfw_override") or b.get("nsfw") or b.get("nsfw_override"):
            warnings.append(f"{level}_age_restriction_review")
    return warnings


def propose_channels(discord_channels: list[dict], fluxer_channels: list[dict]) -> dict:
    """Return suggestions and diagnostics without modifying channels or mappings."""
    skipped, suggestions, missing, ambiguous = [], [], [], []
    source = _index(discord_channels, "discord", skipped)
    target = _index(fluxer_channels, "fluxer", skipped)
    matched = set()

    def summary(path):
        category, name, kind = path
        return {"path": f"{category} / {name}" if category else name, "type": kind}

    for path, peers in source.items():
        dest = target.get(path, [])
        for item in peers:
            row = {"discord": item[0]["id"], **summary(path)}
            if len(peers) != 1 or len(dest) > 1 or item[2] or any(d[2] for d in dest):
                ambiguous.append({**row, "candidates": [d[0]["id"] for d in dest]})
            elif not dest:
                missing.append(row)
            else:
                candidate = dest[0]
                fid = candidate[0]["id"]
                matched.add(fid)
                suggestions.append({**row, "fluxer": fid, "warnings": _warnings(item, candidate)})
    unused = [
        {"fluxer": item[0]["id"], **summary(path)}
        for path, items in target.items() for item in items if item[0]["id"] not in matched
    ]
    return {"suggestions": suggestions, "missing": missing, "ambiguous": ambiguous,
                "skipped": skipped, "unmatched_fluxer": unused}
