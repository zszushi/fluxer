// SPDX-License-Identifier: AGPL-3.0-or-later

import {createAttachmentID, createChannelID, createMessageID} from '@app/api/BrandedTypes';
import {afterEach, expect, it, vi} from 'vitest';
import {capacityMode, HIGH, MIN_PROTECTED, planEviction} from './CapacityPolicy';

const file = (id: number, sizeBytes: bigint, day = id) => ({
	attachmentId: createAttachmentID(BigInt(id)),
	channelId: createChannelID(1n),
	messageId: createMessageID(BigInt(id)),
	filename: 'a',
	sizeBytes,
	uploadedAt: new Date(day * 86400000),
});
const yes = async () => true;
afterEach(() => vi.unstubAllEnvs());
it('does not inspect objects until high water', async () => {
	const check = vi.fn(yes);
	expect((await planEviction(HIGH - 1n, [file(1, MIN_PROTECTED + 1n)], check)).selected).toHaveLength(0);
	expect(check).not.toHaveBeenCalled();
});
it('protects the exact binary threshold and smaller files', async () => {
	const a = file(3, MIN_PROTECTED + 1n);
	expect((await planEviction(HIGH, [file(1, 1n), file(2, MIN_PROTECTED), a], yes)).selected).toEqual([a]);
});
it('sorts by upload date across channels and stops at low water', async () => {
	const a = file(10, 1_000_000_000n, 1);
	const b = {...file(2, 19_000_000_000n), channelId: createChannelID(2n)};
	expect((await planEviction(HIGH, [file(3, 30_000_000_000n), b, a], yes)).selected).toEqual([a, b]);
});
it('skips missing objects and resolves ties by ID', async () => {
	const a = file(1, 50_000_000n);
	const b = file(2, 30_000_000n, 1);
	expect((await planEviction(HIGH, [b, a, file(3, 99_000_000n)], async (f) => f !== b)).bytes).toBe(149_000_000n);
	expect((await planEviction(HIGH, [b, a], yes)).selected).toEqual([a, b]);
});
it('rejects an invalid mode', () => {
	vi.stubEnv('FLUXER_CAPACITY_MODE', 'true');
	expect(() => capacityMode()).toThrow();
});
