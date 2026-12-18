# SPDX-License-Identifier: AGPL-3.0-or-later
"""Submit a narrowly scoped import to the private Fluxer service."""

import hmac
import json
import logging
import re
import time

import aiohttp

log = logging.getLogger(__name__)


async def deliver(http, config, payload):
    if (
        not config.get("native_posts")
        or config["target_channels"].get(payload["channel"]) != payload["destination"]
    ):
        raise ValueError("Invalid destination")
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    stamp = str(int(time.time()))
    digest = hmac.digest(config["key"].encode(), stamp.encode() + b"." + raw, "sha256")
    async with http.post(
        "http://fluxer:8080/api/v1/discord-link/import",
        data=raw,
        headers={
            "Content-Type": "application/json",
            "X-Link-Time": stamp,
            "X-Link-Signature": digest.hex(),
        },
        allow_redirects=False,
        timeout=aiohttp.ClientTimeout(total=30),
    ) as r:
        if r.status != 200:
            issue = ""
            if r.content_type == "application/json":
                reason = (await r.json()).get("kind", "")
                if re.fullmatch("[a-zA-Z]{1,64}", reason):
                    issue = reason
            log.warning(
                "Native import %s deferred (HTTP %s %s)", payload["op"], r.status, issue
            )
            raise ValueError("Native import rejected")
        result = await r.json()
        if result.get("id") != payload["source"]:
            raise ValueError("Invalid import receipt")
        return result
