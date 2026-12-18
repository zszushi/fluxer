# Discord Link

One-way relay for a single Discord guild and a single self-hosted Fluxer community. The fork's Web client and API must be built together. Official clients can follow a link to the Web version. Discord is read only. A human must link both accounts and explicitly opt in before any of their messages are eligible. Identity verification and roles work with forwarding off. History and reactions are separate opt-ins that require forwarding. Turning off forwarding queues existing copies for deletion but preserves identity and roles.

## Configure the service

1. Build the image with `docker build -t localhost/fluxer-discord-link:3 deploy/discord_link`. Copy compose.link.yaml next to the main compose.yaml. The service called fluxer must be on the same private network as discord-link. The internal port 8091 must never be published.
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
  "sticker_ids": [],
  "sync_emojis": false
}
~~~

5. Run `docker compose -f compose.yaml -f compose.link.yaml run --rm --no-deps discord-link --preview` with persistent sync stopped. It reads guild channel/role metadata only. Compare exact category paths, names, permission overwrites and membership. A proposal is not proof of equal visibility. Leave restricted or ambiguous sources unmapped. The preview never creates channels or roles. Do not relay the authentication channel into itself.
6. Set channels to a map from source channel ID to secret Fluxer webhook URL. Set target_channels to a map from the same IDs to reviewed destination IDs. Set scope_label to a description safe for all signed-in accounts. Do not expose private room names. Set roles to an explicit source-to-target ID map. High-impact targets require their IDs in privileged_roles as well. Place the bot role above the roles it must grant. A rejected grant is retried without blocking other grants. Integration and everyone roles are excluded. Existing manual grants are preserved. Enable sync_emojis only for authorized guild assets. Optionally restrict with emoji_ids. Static bot snapshots require specifically approved IDs in static_bots. Dynamic controls and challenge data are excluded.
7. Start the stack with both compose files after reviewing destinations. A community owner can send `!init` or literal `/init` in the configured channel to create the permanent pinned link. Clients may intercept slash commands. Alternatively run the one-shot `--init` with the periodic service stopped. A saved panel is repaired on restart. The link opens `/discord-link` in the Web client. Profile import previews the display name, static avatar and banner, and accent color where available. Applying fields uses the user's normal profile endpoint.
8. To stop, stop the discord-link container. Keep the same database and webhook URLs for resumption. Before changing channel mappings, unlink accounts and let prior cleanup finish with the old destinations available. Review unresolved rows before retiring a webhook or a service. Never log webhook URLs, OAuth callback queries, or tokens.

## Behavior and limitations

* For a one-time import, set sticker_ids to an explicit list of approved Discord server sticker IDs, stop the periodic worker and run `docker compose -f compose.yaml -f compose.link.yaml run --rm --no-deps discord-link --import-stickers`. Review unmapped items before retrying. Up to five assets are attempted per run. Restart the worker afterwards. The worker never adds new stickers automatically. Mapped stickers appear on new relays, including historical imports. Unsupported stickers still have the original Discord jump link.

* Imported posts are attributed webhook messages with an original timestamp, reference to the linked Fluxer identity, and a Discord jump link. They do not change Fluxer's native message timestamps or forge user actions. Reply relationships are native when the parent is already mapped. Older messages arriving after a later opt-in may appear out of order.
* Discord attachment URLs expire. Jump links rely on the viewer's current Discord access and availability of the original message. Attachments are not archived. Reaction summaries include only linked participants who opted in. Custom emoji copy skips existing names and unsupported or restricted assets.
* Source edits, removals and withdrawals use a persistent queue. Unlinking requests deletion of mirrored posts, reaction attribution and service-granted roles. The user's explicitly saved Fluxer profile edits remain. Missing webhook credentials or revoked permissions can block cleanup. Preserve the database and investigate retries. Unexpected restarts between remote creation and local commit can require manual reconciliation.
* Use the Discord API only for approved app functions and user-directed sharing. Restrict the application to the intended guild. Review channel access again after changes in either guild. Historical retrieval uses author-filtered Discord guild search and depends on the API, indexing and permissions. No user token or screen scraping is used.

## Tests

Run pytest from this directory with Python 3.13, discord.py 2.7.1, aiohttp 3.14.5, pytest and pytest-asyncio. The fixtures use in-memory state and fake services. The API tests are in fluxer_api/src/api/connection/DiscordLinkController.test.ts.
