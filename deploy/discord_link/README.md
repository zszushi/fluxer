# Discord Link

One-way relay for a single Discord guild and a single self-hosted Fluxer community. The fork's Web client and API must be built together. Official clients can follow a link to the Web version. Discord is read only. A human must link both accounts and explicitly opt in before any of their messages are eligible. Identity verification and roles work with forwarding off. History and reactions are separate opt-ins that require forwarding. Turning off forwarding queues existing copies for deletion but preserves identity and roles.

## Configure the service

1. Build the image with `docker build -t localhost/fluxer-discord-link:6 deploy/discord_link`. Copy compose.link.yaml next to the main compose.yaml. The service called fluxer must be on the same private network as discord-link. The worker sends signed import requests to fluxer on port 8080. The internal port 8091 must never be published.
2. Create a private link-secrets directory on the host. Generate a random 48-byte hex DISCORD_LINK_KEY in link-secrets/link.env. Create link-state owned by uid 65532 with mode 0700. Keep the database persistent, including during migration. Mount link-secrets/config.json readable by uid 65532 and inaccessible to other users. Store all secrets outside the repository. Do not print the resolved Compose configuration.
   The official all-in-one image filters child process environments. In link-secrets/link-api.env, store the same value under `FLUXER_NATIVE_API__DISCORD_LINK_KEY`. For a standalone Node API use `DISCORD_LINK_KEY` instead. Keep both files mode 0600.
3. Create a private Discord application with Message Content enabled. The bot needs View Channel and Read Message History on selected channels. Register exactly `https://YOUR-HOST/api/v1/discord-link/callback`. OAuth requests only identify. Use a separate Fluxer bot account. Give it only the permissions required by the enabled operations. Place its role above any roles it manages. The panel needs view, history, send and pin permissions. Emoji and sticker creation needs Create Expressions. Role sync needs Manage Roles. Keep each destination webhook separate.
4. Minimal configuration for a read-only preview follows. All IDs are decimal strings. The three token/secret fields are required and must be set privately.

~~~json
{
  "fluxer_url": "https://YOUR-HOST",
  "discord_guild": "SOURCE_GUILD_ID",
  "fluxer_guild": "DESTINATION_GUILD_ID",
  "panel_channel": "DESTINATION_CHANNEL_ID",
  "client_id": "DISCORD_APP_ID",
  "discord_token": "",
  "client_secret": "",
  "fluxer_token": "",
  "channels": {},
  "target_channels": {},
  "scope_label": "Reviewed channels, including private rooms",
  "roles": {},
  "privileged_roles": [],
  "static_bots": [],
  "native_posts": true,
  "sticker_ids": [],
  "sync_emojis": false
}
~~~

5. Run `docker compose -f compose.yaml -f compose.link.yaml run --rm --no-deps discord-link --preview` with persistent sync stopped. It reads guild channel/role metadata only. Compare exact category paths, names, permission overwrites and membership. A proposal is not proof of equal visibility. Leave restricted or ambiguous sources unmapped. The preview never creates channels or roles. Do not relay the authentication channel into itself.
6. Set channels to a map from source channel ID to secret Fluxer webhook URL. Set target_channels to a map from the same IDs to reviewed destination IDs. Set scope_label to a description safe for all signed-in accounts. Do not expose private room names. Set roles to an explicit source-to-target ID map. High-impact targets require their IDs in privileged_roles as well. Place the bot role above the roles it must grant. A rejected grant is retried without blocking other grants. Integration and everyone roles are excluded. Existing manual grants are preserved. Enable sync_emojis only for authorized guild assets. Optionally restrict with emoji_ids. Bot snapshots are disabled in native mode.
7. Create the API-only link-ledger directory owned by uid 65532 and mode 0700. Place scope.json inside with exactly two keys. Set guild to the approved Fluxer community ID and channels to the reviewed target_channels map. Protect the file with mode 0400 and uid 65532. Native posting requires Node's SQLite module, the matching Web/API build and native_posts enabled. Keep static_bots empty. The API independently records consent and posting receipts in ledger.sqlite. Back up link-state and link-ledger together with the instance. Keep the original webhook credentials for the channel mapping and cleanup of old copies.
8. Start the stack with both compose files after reviewing destinations. A community owner can send `!init` or literal `/init` in the configured channel to create the permanent pinned link. Clients may intercept slash commands. Alternatively run the one-shot `--init` with the periodic service stopped. A saved panel is repaired on restart. The link opens `/discord-link` in the Web client. Profile import previews the display name, static avatar and banner, and accent color where available. Applying fields uses the user's normal profile endpoint.
9. To stop, stop the discord-link container. Keep the same database and webhook URLs for resumption. Before changing channel mappings, unlink accounts and let prior cleanup finish with the old destinations available. Review unresolved rows before retiring a webhook or a service. Never log webhook URLs, OAuth callback queries, or tokens.

## Behavior and limitations

* For a one-time import, set sticker_ids to an explicit list of approved Discord server sticker IDs, stop the periodic worker and run `docker compose -f compose.yaml -f compose.link.yaml run --rm --no-deps discord-link --import-stickers`. Review unmapped items before retrying. Up to five assets are attempted per run. Restart the worker afterwards. The worker never adds new stickers automatically. Mapped stickers appear on new relays, including historical imports. Unsupported stickers still have the original Discord jump link.

* Each account must explicitly authorize publishing under its Fluxer identity. Existing webhook copies wait for renewed consent including history and are retired individually after a successful native import. Manual edits take precedence over Discord edits. Source deletion or withdrawal deletes even an edited copy. Manual deletion suppresses re-creation. Relay does not propagate Fluxer edits or deletions back to Discord.
* The original Discord snowflake preserves the timestamp and order. Imports use normal user permissions, suppress previews and mentions, and skip backfill announcements. Older posts can require reopening a channel. Search depends on the local index. Replies link to an already mapped parent. Each attachment gets a filename link at /discord-media/{source}/{attachment}. Unsupported stickers and shortened messages retain the Discord jump link only when there are no files.
* Opening a file requires a signed-in Fluxer browser with current access to the synchronized post and an active sharing grant from the author. The bot fetches the original message for each request. The browser opens a fresh Discord CDN URL directly. Files are not archived and cannot be retrieved after source deletion or loss of bot access. Anyone given the temporary CDN URL can use it until it expires. Deploy the web client and API before the worker. Existing copies refresh through the audit queue, preserving manually edited text. Custom emoji copy skips existing names and unsupported or restricted assets.
* Named reactions require an independent opt-in by each reactor. Previous aggregate preferences do not grant this permission. The worker revisits imported messages on consent, prioritizing former summaries. Unicode and mapped guild emoji use the regular Fluxer reaction API. Normal and burst reactions merge. Revocation and source removal withdraw only importer-owned reactions using their creation receipts. Direct reactions, manual replacements, and manually edited message text are preserved. Changes stay one-way.
* Source edits, removals and withdrawals use a persistent queue. Unlinking requests deletion of mirrored posts, reaction attribution and service-granted roles. The user's explicitly saved Fluxer profile edits remain. Missing webhook credentials or revoked permissions can block cleanup. Preserve the database and investigate retries. Unexpected restarts between remote creation and local commit can require manual reconciliation.
* Use the Discord API only for approved app functions and user-directed sharing. Restrict the application to the intended guild. Review channel access again after changes in either guild. Historical retrieval uses author-filtered Discord guild search and depends on the API, indexing and permissions. No user token or screen scraping is used.

## Inline previews

The self-hosted web client previews images and videos on the original mirrored message when inline attachment media is enabled. Keep the two CSP additions in compose.link.yaml, merging any existing extra sources. The browser contacts Discord's CDN directly when the attachment becomes visible. Hidden spoilers wait until revealed. The message retains the signed-in file link for unsupported formats, external clients and failed previews.

## Tests

Run pytest from this directory with Python 3.13, discord.py 2.7.1, aiohttp 3.14.5, pytest and pytest-asyncio. The fixtures use in-memory state and fake services. The API tests are in fluxer_api/src/api/connection/DiscordLinkController.test.ts.
