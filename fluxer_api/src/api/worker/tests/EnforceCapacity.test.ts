// SPDX-License-Identifier: AGPL-3.0-or-later

import {AttachmentDecayRepository} from '@app/api/attachment/AttachmentDecayRepository';
import {HIGH, MIN_PROTECTED} from '@app/api/attachment/CapacityPolicy';
import {createAttachmentID, createChannelID, createMessageID} from '@app/api/BrandedTypes';
import {AssetDeletionQueue} from '@app/api/infrastructure/AssetDeletionQueue';
import {InstanceConfigRepository} from '@app/api/instance/InstanceConfigRepository';
import {enforceCapacity} from '@app/api/worker/tasks/EnforceCapacity';
import {clearWorkerDependencies, setWorkerDependenciesForTest} from '@app/api/worker/WorkerContext';
import type {WorkerDependencies} from '@app/api/worker/WorkerDependencies';
import {MockKVProvider} from '@pkgs/kv_client/src/testing/MockKVProvider';
import {afterEach, expect, it, vi} from 'vitest';

afterEach(() => {
	clearWorkerDependencies();
	vi.restoreAllMocks();
});
const channelId = createChannelID(991n);
const now = new Date('2026-12-15T00:00Z');
const measure = async () => HIGH;
function setup() {
	const kvClient = new MockKVProvider();
	const assetDeletionQueue = new AssetDeletionQueue(kvClient);
	const make = (id: bigint, size: bigint, pinned = false) => ({
		id: createMessageID(id),
		channelId,
		flags: 0,
		pinnedTimestamp: pinned ? now : null,
		attachments: [{id: createAttachmentID(id), filename: 'example', size}],
	});
	const messages = [
		make(404n, MIN_PROTECTED + 1n),
		make(403n, MIN_PROTECTED + 1n, true),
		make(402n, MIN_PROTECTED),
		make(401n, MIN_PROTECTED + 1n),
	];
	const listMessages = vi.fn(async (_id: bigint, before?: bigint) => (before ? [] : messages));
	const getMessage = vi.fn(async (_id: bigint, id: bigint) => messages.find((m) => m.id === id));
	const getObjectMetadata = vi.fn(async () => ({contentLength: Number(MIN_PROTECTED + 1n)}));
	setWorkerDependenciesForTest({
		kvClient,
		assetDeletionQueue,
		channelRepository: {messages: {listMessages, getMessage}},
		storageService: {getObjectMetadata},
	} as unknown as Partial<WorkerDependencies>);
	vi.spyOn(AttachmentDecayRepository.prototype, 'scanChannelsWithMessagesPage').mockResolvedValue({
		channelIds: [channelId],
		pageState: null,
	});
	return {assetDeletionQueue, listMessages, getObjectMetadata, kvClient};
}
it('leaves expiration records and queue untouched in dry run', async () => {
	const {assetDeletionQueue, getObjectMetadata} = setup();
	const write = vi.spyOn(AttachmentDecayRepository.prototype, 'upsert');
	await enforceCapacity('dry-run', now, measure);
	expect(getObjectMetadata).toHaveBeenCalledTimes(2);
	expect(write).not.toHaveBeenCalled();
	expect(await assetDeletionQueue.getBatch(10)).toEqual([]);
});
it('keeps pins and small attachments, expires in order and waits for physical deletion', async () => {
	const {assetDeletionQueue, listMessages} = setup();
	await enforceCapacity('apply', now, measure);
	expect((await assetDeletionQueue.getBatch(10)).map((item) => item.s3Key)).toEqual([
		'attachments/991/401/example',
		'attachments/991/404/example',
	]);
	const repo = new AttachmentDecayRepository();
	expect((await repo.fetchById(createAttachmentID(401n)))?.expires_at).toEqual(now);
	listMessages.mockClear();
	await enforceCapacity('apply', now, measure);
	expect(listMessages).not.toHaveBeenCalled();
});
it('does not scan under low pressure or while locked', async () => {
	const {listMessages, kvClient} = setup();
	await enforceCapacity('apply', now, async () => HIGH - 1n);
	await kvClient.acquireLock('capacity:lock', 'other', 60);
	await enforceCapacity('apply', now, measure);
	expect(listMessages).not.toHaveBeenCalled();
});
it('uses closed registration with admin links only when configured', async () => {
	expect(await new InstanceConfigRepository().getRegistrationConfig()).toMatchObject({
		mode: process.env.FLUXER_INVITE_ONLY === '1' ? 'closed' : 'open',
		admin_registration_urls_enabled: true,
	});
});
