// SPDX-License-Identifier: AGPL-3.0-or-later
import {createHmac, randomBytes} from 'node:crypto';
import {mkdtemp, rm, writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {createAuthHarness} from '@app/api/auth/tests/AuthTestUtils';
import {getConfig} from '@app/api/Config';
import {createPermissionOverwrite, setupTestGuildWithMembers} from '@app/api/channel/tests/ChannelTestUtils';
import {revokeGrant, setGrant} from '@app/api/connection/DiscordNative';
import type {ApiTestHarness} from '@app/api/test/ApiTestHarness';
import {createBuilder, createBuilderWithoutAuth} from '@app/api/test/TestRequestBuilder';
import {Permissions} from '@fluxer/constants/src/ChannelConstants';
import type {MessageResponse} from '@fluxer/schema/src/domains/message/MessageResponseSchemas';
import {createSnowflake} from '@fluxer/snowflake/src/Snowflake';
import {afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi} from 'vitest';

// Exercise the actual registered Hono route with synthetic credentials and isolated storage.
describe('Discord native import', () => {
	const route = '/discord-link/import';
	const key = randomBytes(48).toString('hex');
	const author = '1212345678901234567';
	const channel = '1312345678901234567';
	const createdAt = Date.UTC(2024, 0, 15, 5, 12, 34, 567);
	const source = createSnowflake({timestamp: createdAt, workerId: 17, sequence: 2}).toString();
	const content = '元の本文です。\n改行と絵文字も残す 🌱';
	let harness: ApiTestHarness;
	let fixture: Awaited<ReturnType<typeof setupTestGuildWithMembers>>;
	let originalSelfHosted: boolean;
	let directory: string;
	let owner: string;
	let senderToken: string;
	let destination: string;
	let messages: string;

	beforeAll(async () => {
		harness = await createAuthHarness();
		originalSelfHosted = getConfig().instance.selfHosted;
	});
	beforeEach(async () => {
		await harness.reset();
		// setupTestGuildWithMembers registers real test accounts via /auth/register.
		fixture = await setupTestGuildWithMembers(harness, 1);
		owner = fixture.members[0]!.userId;
		senderToken = fixture.members[0]!.token;
		destination = fixture.systemChannel.id;
		messages = `/channels/${destination}/messages`;
		directory = await mkdtemp(join(tmpdir(), 'discord-native-test-'));
		vi.stubEnv('DISCORD_LINK_KEY', key);
		vi.stubEnv('DISCORD_NATIVE_DIR', directory);
		await writeFile(
			join(directory, 'scope.json'),
			JSON.stringify({guild: fixture.guild.id, channels: {[channel]: destination}}),
		);
		getConfig().instance.selfHosted = true;
	});
	afterEach(async () => {
		vi.restoreAllMocks();
		getConfig().instance.selfHosted = originalSelfHosted;
		vi.unstubAllEnvs();
		if (directory) await rm(directory, {recursive: true, force: true});
	});
	afterAll(async () => {
		await harness?.shutdown();
	});

	function post(changes: Record<string, unknown> = {}, age = 0, signingKey = key) {
		const body = {op: 'create', source, channel, author, owner, destination, historical: true, content, ...changes};
		const timestamp = String(Math.floor(Date.now() / 1000) - age);
		const signature = createHmac('sha256', signingKey)
			.update(`${timestamp}.${JSON.stringify(body)}`)
			.digest('hex');
		return createBuilderWithoutAuth<{id: string}>(harness)
			.post(route)
			.header('x-link-time', timestamp)
			.header('x-link-signature', signature)
			.body(body);
	}

	async function rejected(request: ReturnType<typeof post>) {
		const {response} = await request.executeRaw();
		expect(response.status).toBeGreaterThanOrEqual(400);
		expect(response.status).toBeLessThan(500);
		expect(response.status).not.toBe(429);
	}

	function read(id = source) {
		return createBuilder<MessageResponse>(harness, fixture.owner.token).get(`${messages}/${id}`);
	}

	const reactionPath = () => `${messages}/${source}/reactions/${encodeURIComponent('👍')}`;
	it('resolves only linked files for current readers, with fresh short-lived URLs and no cache', async () => {
		const aid = '1512345678901234567';
		const path = `/users/@me/discord-link/media/${source}/${aid}`;
		const url = `https://cdn.discordapp.com/attachments/${channel}/${aid}/image.png?ex=1&hm=test`;
		const get = (token = fixture.owner.token, route = path) => createBuilder<{url: string}>(harness, token).get(route);
		setGrant(owner, author, true);
		await post({content: `[image.png](https://chat.test/discord-media/${source}/${aid})`}).execute();
		const original = globalThis.fetch;
		let calls = 0;
		const replies = [
			url,
			url.replace('ex=1', 'ex=2'),
			url.replace(channel, source),
			url.replace('cdn.discordapp.com', 'evil.test'),
		];
		vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, options) => {
			if (String(input) !== 'http://discord-link:8091/media') return original(input, options);
			++calls;
			expect(JSON.parse(String(options?.body))).toEqual({source, attachment: aid, owner, author, destination, channel});
			return Response.json({url: replies.shift()});
		});
		await get(senderToken, path.replace(aid, author)).expect(404).execute();
		expect(calls).toBe(0);
		const {response} = await get().executeRaw();
		expect(response.status).toBe(200);
		expect(response.headers.get('cache-control')).toContain('no-store');
		expect((await get().execute()).url).toBe(url.replace('ex=1', 'ex=2'));
		await get().expect(404).execute();
		await get().expect(404).execute();
		await createPermissionOverwrite(harness, fixture.owner.token, destination, owner, {
			type: 1,
			allow: '0',
			deny: Permissions.VIEW_CHANNEL.toString(),
		});
		await get(senderToken).expect(404).execute();
		revokeGrant(owner);
		await get().expect(404).execute();
		expect(calls).toBe(4);
	});
	async function people() {
		const result = await createBuilder<Array<{id: string}>>(harness, fixture.owner.token).get(reactionPath()).execute();
		return result.map((r) => r.id);
	}
	it('requires the reactor’s own permission and displays the linked member on another person’s post', async () => {
		setGrant(owner, author, true);
		await post().execute();
		const reactor = fixture.owner.userId;
		const discord = '1212345678901234568';
		const action = {op: 'react', emoji: '👍', owner: reactor, author: discord, content: undefined};
		setGrant(reactor, discord, false);
		await rejected(post(action));
		setGrant(reactor, discord, false, true);
		await rejected(post({...action, author}));
		await rejected(post({...action, channel: '1512345678901234567'}));
		await post(action).execute();
		await post(action).execute();
		expect(await people()).toEqual([reactor]);
		expect((await read().execute()).content).toBe(content);
		revokeGrant(reactor);
		await rejected(post(action));
		await post({...action, op: 'unreact'}).execute();
		expect(await people()).toEqual([]);
	});
	it('preserves local reactions including manually re-added ones after withdrawal', async () => {
		setGrant(owner, author, true, true);
		await post().execute();
		const add = {op: 'react', emoji: '👍', content: undefined};
		const remove = {...add, op: 'unreact'};
		const local = () => createBuilder(harness, senderToken).put(`${reactionPath()}/@me`).expect(204).execute();
		const clear = () => createBuilder(harness, senderToken).delete(`${reactionPath()}/@me`).expect(204).execute();
		await local();
		await post(add).execute();
		await post(remove).execute();
		expect(await people()).toEqual([owner]);
		await clear();
		await post(add).execute();
		await clear();
		await post(add).execute();
		expect(await people()).toEqual([]);
		await local();
		await post(remove).execute();
		expect(await people()).toEqual([owner]);
	});

	it('stores one message with the linked author, source ID and timestamp and no webhook or embed', async () => {
		setGrant(owner, author, true);
		const first = await post().execute();
		expect(first.id).toBe(source);
		expect((await post().execute()).id).toBe(source);
		const message = await read().execute();
		expect(message.id).toBe(source);
		expect(message.channel_id).toBe(destination);
		expect(message.author.id).toBe(owner);
		expect(message.content).toBe(content);
		expect(Date.parse(message.timestamp)).toBe(createdAt);
		expect(message.webhook_id == null).toBe(true);
		expect(message.embeds ?? []).toEqual([]);
		const list = await createBuilder<Array<MessageResponse>>(harness, senderToken).get(messages).execute();
		expect(list.filter((item) => item.id === source)).toHaveLength(1);
		const local = await createBuilder<MessageResponse>(harness, senderToken)
			.post(messages)
			.body({content: 'fresh local post'})
			.execute();
		const older = await createBuilder<Array<MessageResponse>>(harness, senderToken)
			.get(`${messages}?before=${local.id}`)
			.execute();
		expect(older.filter((item) => item.id === source)).toHaveLength(1);
	});

	it('requires a fresh signature, exact source identity, channel mapping and history permission', async () => {
		await rejected(post());
		setGrant(owner, author, false);
		await rejected(post());
		await rejected(post({historical: false}));
		setGrant(owner, author, true);
		await rejected(post({}, 0, 'wrong-key'));
		await rejected(post({}, 3600));
		await rejected(post({author: '1412345678901234567'}));
		await rejected(post({owner: fixture.owner.userId}));
		await rejected(post({channel: '1512345678901234567'}));
		await rejected(post({destination: '1612345678901234567'}));
		revokeGrant(owner);
		await rejected(post());
		await read().expect(404).execute();
	});

	it('allows new messages after opt-in and removes copies after revocation', async () => {
		setGrant(owner, author, false);
		const current = createSnowflake({timestamp: Date.now(), workerId: 22, sequence: 12}).toString();
		const live = {source: current, historical: false};
		expect((await post(live).execute()).id).toBe(current);
		expect((await read(current).execute()).author.id).toBe(owner);
		revokeGrant(owner);
		await rejected(post({...live, op: 'edit', target: current, content: 'after revocation'}));
		await post({...live, op: 'delete', target: current, content: undefined}).execute();
		await read(current).expect(404).execute();
	});

	it('maintains reply references between older imports and cannot replace a regular local post', async () => {
		setGrant(owner, author, true);
		const local = await createBuilder<MessageResponse>(harness, senderToken)
			.post(messages)
			.body({content: 'local before import'})
			.execute();
		await rejected(post({source: local.id}));
		await rejected(post({op: 'delete', source: local.id, target: local.id, content: undefined}));
		expect((await read(local.id).execute()).content).toBe('local before import');
		await post().execute();
		const child = createSnowflake({timestamp: createdAt + 1, workerId: 17}).toString();
		await post({source: child, reply: source, content: 'reply'}).execute();
		const message = await read(child).execute();
		expect(message.message_reference?.message_id).toBe(source);
		const page = await createBuilder<Array<MessageResponse>>(harness, senderToken).get(messages).execute();
		expect(page.filter(({id}) => [local.id, source, child].includes(id)).map(({id}) => id)).toEqual([
			local.id,
			child,
			source,
		]);
	});

	it('honors the linked member’s channel restrictions even with a signed request', async () => {
		setGrant(owner, author, true);
		await createPermissionOverwrite(harness, fixture.owner.token, destination, owner, {
			type: 1,
			allow: '0',
			deny: (Permissions.VIEW_CHANNEL | Permissions.SEND_MESSAGES).toString(),
		});
		await rejected(post());
		await read().expect(404).execute();
	});

	it('updates untouched copies, preserves manual edits, and removes even an edited copy on source deletion', async () => {
		setGrant(owner, author, true);
		await post().execute();
		const edit = {op: 'edit', target: source, content: 'Discord edit'};
		await post(edit).execute();
		expect((await read().execute()).content).toBe(edit.content);
		await createBuilder(harness, senderToken).patch(`${messages}/${source}`).body({content: 'local change'}).execute();
		await post({...edit, content: 'later source change'}).execute();
		expect((await read().execute()).content).toBe('local change');
		await post({op: 'delete', target: source, content: undefined}).execute();
		await read().expect(404).execute();
	});

	it('does not revive a manually deleted copy or edit unrelated local messages', async () => {
		setGrant(owner, author, true);
		await post().execute();
		const local = await createBuilder<MessageResponse>(harness, senderToken)
			.post(messages)
			.body({content: 'ordinary post'})
			.execute();
		await rejected(post({op: 'edit', target: local.id, content: 'unrelated'}));
		expect((await read(local.id).execute()).content).toBe('ordinary post');
		await createBuilder(harness, senderToken).delete(`${messages}/${source}`).expect(204).execute();
		await post({op: 'edit', target: source, content: 'late edit'}).execute();
		await read().expect(404).execute();
	});
});
