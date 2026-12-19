// SPDX-License-Identifier: AGPL-3.0-or-later
import {createHmac} from 'node:crypto';
import {Config} from '@app/api/Config';
import {DiscordNativeController, mediaAccess, revokeGrant, setGrant} from '@app/api/connection/DiscordNative';
import {DefaultUserOnly, LoginRequired} from '@app/api/middleware/AuthMiddleware';
import {RateLimitMiddleware} from '@app/api/middleware/RateLimitMiddleware';
import {ConnectionRateLimitConfigs as rates} from '@app/api/rate_limit_configs/ConnectionRateLimitConfig';
import type {HonoApp, HonoEnv} from '@app/api/types/HonoEnv';
import {assertAccountNotLimited} from '@app/api/user/AccountLimit';
import {Validator} from '@app/api/Validator';
import {UnauthorizedError} from '@fluxer/errors/src/domains/core/UnauthorizedError';
import type {Context} from 'hono';
import {z} from 'zod';

const choice = z.strictObject({
	discord: z.string().regex(/^\d{16,20}$/),
	messages: z.boolean(),
	as_self: z.boolean(),
	history: z.boolean(),
	reactions: z.boolean(),
	native_reactions: z.boolean(),
});
const root = '/users/@me/discord-link';
const options = () =>
	Config.instance.selfHosted && process.env.DISCORD_LINK_KEY && process.env.DISCORD_LINK_KEY.length >= 48
		? process.env.DISCORD_LINK_KEY
		: null;

// Only a local service on the private compose network is trusted. Never forward session credentials.
async function relay(key: string, action: string, payload: Record<string, unknown>) {
	const res = await fetch(`http://discord-link:8091/${action}`, {
		method: 'POST',
		redirect: 'error',
		signal: AbortSignal.timeout(25000),
		headers: {'Content-Type': 'application/json', Authorization: `Bearer ${key}`},
		body: JSON.stringify(payload),
	});
	if (!res.ok) throw new Error('Bridge request rejected');
	return (await res.json()) as Record<string, unknown>;
}

export function DiscordLinkController(app: HonoApp) {
	DiscordNativeController(app);
	async function invoke(c: Context<HonoEnv>, action: string, body: Record<string, unknown> = {}) {
		const key = options();
		if (!key) return action === 'status' ? c.json({enabled: false}) : c.json({error: 'disabled'}, 404);
		const user = c.get('user');
		const session = c.get('authSession');
		if (!session) throw new UnauthorizedError();
		if (action !== 'remove' && action !== 'status') assertAccountNotLimited(user);
		const binding = createHmac('sha256', key).update(session.sessionIdHash).digest('hex');
		c.header('Cache-Control', 'no-store');
		try {
			if (
				action === 'confirm' &&
				(body.messages !== body.as_self ||
					body.native_reactions !== body.reactions ||
					(body.reactions && !body.messages) ||
					(body.messages && !process.env.DISCORD_NATIVE_DIR))
			)
				return c.json({error: 'invalid_consent'}, 409);
			if (action === 'remove' || (action === 'confirm' && !body.messages)) revokeGrant(user.id.toString());
			const result = await relay(key, action, {...body, fluxer: user.id.toString(), binding});
			if (result.error) return c.json({error: 'not_available'}, 409);
			if (action === 'confirm' && body.messages && result.ok === true)
				setGrant(user.id.toString(), String(body.discord), body.history === true, body.native_reactions === true);
			return c.json(result);
		} catch {
			return c.json({error: 'bridge_unavailable'}, 503);
		}
	}
	app.get(root, RateLimitMiddleware(rates.CONNECTION_LIST), LoginRequired, DefaultUserOnly, (c) => invoke(c, 'status'));
	app.get(
		`${root}/media/:source/:attachment`,
		RateLimitMiddleware(rates.CONNECTION_LIST),
		LoginRequired,
		DefaultUserOnly,
		async (c) => {
			c.header('Cache-Control', 'private, no-store');
			c.header('Referrer-Policy', 'no-referrer');
			const reject = () => c.json({error: 'not_available'}, 404);
			const key = options();
			if (!key || !c.get('authSession')) return reject();
			const {source, attachment} = c.req.param();
			try {
				const access = await mediaAccess(c, source, attachment);
				if (!access) return reject();
				const {url} = await relay(key, 'media', access);
				if (typeof url !== 'string' || url.length > 4096 || !url.startsWith('https://cdn.discordapp.com/'))
					return reject();
				const parsed = new URL(url);
				const prefix = `/attachments/${access.channel}/${attachment}/`;
				if (
					parsed.origin !== 'https://cdn.discordapp.com' ||
					parsed.hash ||
					!parsed.pathname.startsWith(prefix) ||
					!/^([^/\\]+)$/.test(decodeURIComponent(parsed.pathname.slice(prefix.length)))
				)
					return reject();
				return c.json({url});
			} catch {
				return reject();
			}
		},
	);
	app.post(`${root}/authorize`, RateLimitMiddleware(rates.OAUTH_AUTHORIZE), LoginRequired, DefaultUserOnly, (c) =>
		invoke(c, 'authorize'),
	);
	app.post(
		`${root}/confirm`,
		RateLimitMiddleware(rates.CONNECTION_CREATE),
		LoginRequired,
		DefaultUserOnly,
		Validator('json', choice),
		(c) => invoke(c, 'confirm', c.req.valid('json')),
	);
	app.post(`${root}/remove`, RateLimitMiddleware(rates.CONNECTION_UPDATE), LoginRequired, DefaultUserOnly, (c) =>
		invoke(c, 'remove'),
	);
	app.post(`${root}/profile`, RateLimitMiddleware(rates.CONNECTION_CREATE), LoginRequired, DefaultUserOnly, (c) =>
		invoke(c, 'profile'),
	);
	app.get('/discord-link/callback', RateLimitMiddleware(rates.OAUTH_CALLBACK), async (c) => {
		c.header('Referrer-Policy', 'no-referrer');
		c.header('Cache-Control', 'no-store');
		const state = c.req.query('state');
		const code = c.req.query('code');
		const key = options();
		let ok = false;
		if (key && state && /^[a-zA-Z0-9_-]{43}$/.test(state) && code && code.length <= 512) {
			try {
				ok = (await relay(key, 'callback', {state, code})).ok === true;
			} catch {
				ok = false;
			}
		}
		return c.text(
			ok
				? 'Discordの本人確認ができました。このウィンドウを閉じ、元のFluxer画面でアカウントを確認して連携を確定してください。'
				: '認証を完了できませんでした。対象のDiscordサーバーに参加し、Fluxerからやり直してください。',
		);
	});
}
