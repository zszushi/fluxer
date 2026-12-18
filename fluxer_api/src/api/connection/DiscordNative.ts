// SPDX-License-Identifier: AGPL-3.0-or-later
import {createHash, createHmac, timingSafeEqual} from 'node:crypto';
import {readFileSync} from 'node:fs';
import {join} from 'node:path';
import {DatabaseSync} from 'node:sqlite';
import {createChannelID, createMessageID, createUserID} from '@app/api/BrandedTypes';
import {Config} from '@app/api/Config';
import type {MessageRequest, MessageUpdateRequest} from '@app/api/channel/MessageTypes';
import {assertGuildAvailableForRequest} from '@app/api/middleware/GuildAvailabilityMiddleware';
import type {HonoApp, HonoEnv} from '@app/api/types/HonoEnv';
import {assertAccountNotLimited} from '@app/api/user/AccountLimit';
import {assertTierAllows, NO_TIER_CONTEXT} from '@app/api/user/AccountTier';
import {TierGatedActions} from '@fluxer/constants/src/AccountTierConstants';
import {UserFlags} from '@fluxer/constants/src/UserConstants';
import {
	MessageRequestSchema,
	MessageUpdateRequestSchema,
} from '@fluxer/schema/src/domains/message/MessageRequestSchemas';
import type {Context} from 'hono';
import {z} from 'zod';

const id = z.string().regex(/^[1-9]\d{15,18}$/);
const request = z.strictObject({
	op: z.enum(['create', 'edit', 'delete']),
	source: id,
	channel: id,
	author: id,
	owner: id,
	destination: id,
	historical: z.boolean(),
	target: id.optional(),
	content: z.string().max(2000).optional(),
	sticker_ids: z.array(id).max(3).optional(),
	reply: id.optional(),
});
type ImportRequest = z.infer<typeof request>;
const scopeSchema = z.strictObject({guild: id, channels: z.record(id, id)});
const active = new Set<string>();

function openStore() {
	const dir = process.env.DISCORD_NATIVE_DIR;
	if (!dir) throw new Error('No native import directory');
	const scope = scopeSchema.parse(JSON.parse(readFileSync(join(dir, 'scope.json'), 'utf8')));
	const db = new DatabaseSync(join(dir, 'ledger.sqlite'));
	try {
		db.exec(`PRAGMA busy_timeout=3000;
 CREATE TABLE IF NOT EXISTS grants(owner TEXT PRIMARY KEY,author TEXT NOT NULL,history INTEGER NOT NULL,since INTEGER NOT NULL,scope TEXT NOT NULL);
 CREATE TABLE IF NOT EXISTS copies(source TEXT PRIMARY KEY, owner TEXT NOT NULL,author TEXT NOT NULL,channel TEXT NOT NULL,destination TEXT NOT NULL,state TEXT NOT NULL,fingerprint TEXT NOT NULL);
 `);
		return {db, scope, hash: createHash('sha256').update(JSON.stringify(scope)).digest('hex')};
	} catch (e) {
		db.close();
		throw e;
	}
}

// Only the logged-in account can grant forwarding. The worker cannot write this database.
export function setGrant(owner: string, author: string, history: boolean) {
	const {db, hash} = openStore();
	try {
		db.prepare(`INSERT INTO grants VALUES(?,?,?,?,?) ON CONFLICT(owner) DO UPDATE SET
 since=CASE WHEN author=excluded.author AND scope=excluded.scope THEN since ELSE excluded.since END,
 author=excluded.author,history=excluded.history,scope=excluded.scope`).run(
			owner,
			author,
			Number(history),
			Date.now(),
			hash,
		);
	} finally {
		db.close();
	}
}
export function revokeGrant(owner: string) {
	if (!process.env.DISCORD_NATIVE_DIR) return;
	const {db} = openStore();
	try {
		db.prepare('DELETE FROM grants WHERE owner=?').run(owner);
	} finally {
		db.close();
	}
}

function fingerprint(content: string | null | undefined, edited: string | null | undefined) {
	return createHash('sha256')
		.update(JSON.stringify([content ?? '', edited ?? '']))
		.digest('hex');
}

async function apply(c: Context<HonoEnv>, p: ImportRequest) {
	const {db, scope, hash} = openStore();
	try {
		if (scope.channels[p.channel] !== p.destination || (p.target !== undefined && p.target !== p.source)) return null;
		const prior = db.prepare('SELECT * FROM copies WHERE source=?').get(p.source);
		if (
			prior &&
			(prior.owner !== p.owner ||
				prior.author !== p.author ||
				prior.channel !== p.channel ||
				prior.destination !== p.destination)
		)
			return null;
		const messageId = createMessageID(BigInt(p.source));
		const channelId = createChannelID(BigInt(p.destination));
		const userId = createUserID(BigInt(p.owner));
		const viewer = {kind: 'user', userId, bot: false, capable: false} as const;
		const requestCache = c.get('requestCache');
		const repo = c.get('channelRepository');
		const channel = await repo.channelData.findUnique(channelId);
		if (channel?.type !== 0 || !channel.guildId || channel.guildId.toString() !== scope.guild) return null;
		const existing = await repo.messages.getMessage(channelId, messageId);
		// Reject collisions, even with the same user's pre-existing messages.
		if (existing && (!prior || existing.authorId !== userId || existing.webhookId != null)) return null;
		const done = {id: p.source};
		const mark = (state: string, value = '') =>
			db.prepare('UPDATE copies SET state=?,fingerprint=? WHERE source=?').run(state, value, p.source);
		const currentHash = existing ? fingerprint(existing.content, existing.editedTimestamp?.toISOString()) : '';
		if (p.op === 'delete') {
			if (!prior || prior.state === 'removed') return done;
			if (existing) {
				if (prior.state === 'sending' && currentHash !== prior.fingerprint) return null;
				await c.get('channelService').messages.deletion.deleteMessage({
					viewer,
					userId,
					channelId,
					messageId,
					requestCache,
					auditLogReason: 'Discord import withdrawal',
				});
			}
			mark('removed');
			return done;
		}
		const user = await c.get('userRepository').findUnique(userId);
		if (
			!user ||
			user.isBot ||
			user.isSystem ||
			user.flags & (UserFlags.DELETED | UserFlags.SELF_DELETED | UserFlags.DISABLED) ||
			(user.tempBannedUntil && user.tempBannedUntil.getTime() > Date.now())
		)
			return null;
		await assertGuildAvailableForRequest(c, channel.guildId, user);
		assertAccountNotLimited(user);
		assertTierAllows(user, TierGatedActions.MESSAGE, NO_TIER_CONTEXT);
		const grant = db
			.prepare('SELECT * FROM grants WHERE owner=? AND author=? AND scope=?')
			.get(p.owner, p.author, hash);
		// Discord and Fluxer both use a 2015 epoch with 22 low-order bits.
		const when = Number(BigInt(p.source) >> 22n) + 1420070400000;
		if (!grant || when > Date.now() + 30000 || (!grant.history && (p.historical || when < Number(grant.since))))
			return null;
		if (prior?.state === 'removed') return p.op === 'edit' ? done : null;
		if (prior?.state === 'sent' && !existing) {
			mark('removed');
			return p.op === 'edit' ? done : null;
		}
		const allowed_mentions = {parse: [], replied_user: false};
		const service = c.get('messageRequestService');
		if (p.op === 'edit') {
			if (!existing || !prior || !p.target || prior.state !== 'sent') return null;
			// An edit in Fluxer wins permanently over subsequent edits on Discord.
			if (currentHash !== prior.fingerprint || existing.content === (p.content ?? '')) return done;
			const data = MessageUpdateRequestSchema.parse({
				content: p.content ?? '',
				flags: 4,
				allowed_mentions,
			}) as MessageUpdateRequest;
			const changed = await service.editMessage({viewer, userId, channelId, messageId, data, requestCache});
			mark('sent', fingerprint(changed.content, changed.edited_timestamp));
			return done;
		}
		if (existing) {
			if (prior?.state === 'sending') {
				if (currentHash !== prior.fingerprint) return null;
				mark('sent', currentHash);
			}
			return done;
		}
		if (
			p.reply &&
			!db.prepare("SELECT 1 FROM copies WHERE source=? AND destination=? AND state='sent'").get(p.reply, p.destination)
		)
			return null;
		if (!p.content?.trim() && !p.sticker_ids?.length) return null;
		const data = MessageRequestSchema.parse({
			content: p.content ?? '',
			flags: 4 | 4096,
			allowed_mentions,
			sticker_ids: p.sticker_ids,
			message_reference: p.reply ? {message_id: p.reply} : undefined,
		}) as MessageRequest;
		const expected = fingerprint(p.content, null);
		if (prior && prior.fingerprint !== expected) return null;
		if (!prior)
			db.prepare("INSERT INTO copies VALUES(?,?,?,?,?,'sending',?)").run(
				p.source,
				p.owner,
				p.author,
				p.channel,
				p.destination,
				expected,
			);
		const sent = await service.sendMessage({
			viewer,
			user,
			channelId,
			data,
			requestCache,
			discordImportId: messageId,
			discordImportLive: !p.historical && Date.now() - when < 120000,
		});
		if (
			String(sent.id) !== p.source ||
			String(sent.author.id) !== p.owner ||
			String(sent.channel_id) !== p.destination ||
			sent.webhook_id ||
			sent.embeds?.length
		)
			return null;
		mark('sent', fingerprint(sent.content, sent.edited_timestamp));
		return done;
	} finally {
		db.close();
	}
}

export function DiscordNativeController(app: HonoApp) {
	app.post('/discord-link/import', async (c) => {
		const key = process.env.DISCORD_LINK_KEY;
		const stamp = c.req.header('x-link-time') ?? '';
		const sign = c.req.header('x-link-signature') ?? '';
		c.header('Cache-Control', 'no-store');
		if (
			!Config.instance.selfHosted ||
			!key ||
			key.length < 48 ||
			!process.env.DISCORD_NATIVE_DIR ||
			!/^\d{10}$/.test(stamp) ||
			Math.abs(Date.now() / 1000 - Number(stamp)) > 60 ||
			!/^[a-f0-9]{64}$/.test(sign)
		)
			return c.json({error: 'disabled'}, 403);
		const raw = await c.req.text();
		if (
			raw.length > 20000 ||
			!timingSafeEqual(createHmac('sha256', key).update(`${stamp}.${raw}`).digest(), Buffer.from(sign, 'hex'))
		)
			return c.json({error: 'denied'}, 403);
		try {
			const p = request.parse(JSON.parse(raw));
			if (active.has(p.source)) return c.json({error: 'busy'}, 409);
			active.add(p.source);
			try {
				const result = await apply(c, p);
				return result ? c.json(result) : c.json({error: 'unavailable'}, 409);
			} finally {
				active.delete(p.source);
			}
		} catch (e) {
			return c.json(
				{error: 'rejected', kind: e instanceof Error && /^[a-zA-Z]+$/.test(e.name) ? e.name : 'Error'},
				409,
			);
		}
	});
}
