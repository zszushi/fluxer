// SPDX-License-Identifier: AGPL-3.0-or-later
import {
	createAuthHarness,
	createUniqueEmail,
	createUniqueUsername,
	registerUser,
} from '@app/api/auth/tests/AuthTestUtils';
import {createBuilder, createBuilderWithoutAuth} from '@app/api/test/TestRequestBuilder';
import {WebhookMessageRequest} from '@fluxer/schema/src/domains/webhook/WebhookRequestSchemas';
import {expect, it, vi} from 'vitest';

it('accepts attributed mirror posts and reply IDs without recipient notifications', () => {
	const message = {
		username: '投稿者 · Discord',
		content: '本文',
		nonce: 'dc-1234567890123456789',
		embeds: [
			{
				title: 'Discordで開く',
				url: 'https://discord.com/channels/111111111111111111/222222222222222222/333333333333333333',
				timestamp: '2025-01-05T13:04:22.000Z',
				color: 0x5865f2,
				footer: {text: 'Discord · Fluxer ID 222222222222222222'},
				description: '<@222222222222222222>',
			},
		],
		allowed_mentions: {parse: [], replied_user: false},
		message_reference: {message_id: '1234567890123456788'},
	};
	expect(WebhookMessageRequest.parse(message).allowed_mentions?.parse).toEqual([]);
});
it('does not accept anonymous or forged account links; disabled without a service key', async () => {
	vi.stubEnv('DISCORD_LINK_KEY', '');
	const harness = await createAuthHarness();
	try {
		const route = '/users/@me/discord-link';
		await createBuilderWithoutAuth(harness).get(route).expect(401).execute();
		const account = await registerUser(harness, {
			email: createUniqueEmail('discordlink'),
			username: createUniqueUsername('discordlink'),
			global_name: 'Link Test',
			date_of_birth: '2000-01-01',
			consent: true,
		});
		const result = await createBuilder(harness, account.token).get(route).expect(200).executeRaw();
		expect(result.json).toEqual({enabled: false});
		await createBuilder(harness, account.token)
			.post(`${route}/confirm`)
			.body({fluxer: '123', discord: '1234567890123456789', history: false, reactions: false})
			.expect(400)
			.execute();
		await createBuilder(harness, account.token).post(`${route}/authorize`).expect(404).execute();
	} finally {
		vi.unstubAllEnvs();
		await harness.shutdown();
	}
});
