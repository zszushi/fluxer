// SPDX-License-Identifier: AGPL-3.0-or-later

import {randomUUID} from 'node:crypto';
import {statfs} from 'node:fs/promises';
import {AttachmentDecayRepository} from '@app/api/attachment/AttachmentDecayRepository';
import type {AttachmentDecayPayload} from '@app/api/attachment/AttachmentDecayService';
import {HIGH, HOME_VOLUME, LOW, MIN_PROTECTED, planEviction} from '@app/api/attachment/CapacityPolicy';
import type {AttachmentID, ChannelID, MessageID} from '@app/api/BrandedTypes';
import {Config} from '@app/api/Config';
import {
	isCrosspostCopy,
	makeAttachmentCdnKey,
	makeAttachmentCdnUrl,
} from '@app/api/channel/services/message/MessageHelpers';
import {Logger} from '@app/api/Logger';
import {getExpiryBucket} from '@app/api/utils/AttachmentDecay';
import {getWorkerDependencies} from '@app/api/worker/WorkerContext';
import {snowflakeToDate} from '@fluxer/snowflake/src/Snowflake';

const LOCK = 'capacity:lock';
const PENDING = 'capacity:pending';
const keyFor = (a: AttachmentDecayPayload) => makeAttachmentCdnKey(a.channelId, a.attachmentId, a.filename);

async function usedBytes() {
	const fs = await statfs('/var/lib/fluxer', {bigint: true});
	const total = fs.blocks * fs.bsize;
	if (HOME_VOLUME) {
		if (total < 15_000_000_000n || total > 18_000_000_000n)
			throw new Error('Expected dedicated 16 GiB home filesystem');
	} else if (total < 130_000_000_000n || total > 165_000_000_000n)
		throw new Error('Expected dedicated 150 GB data filesystem');
	return (fs.blocks - fs.bfree) * fs.bsize;
}

async function scan(repo: AttachmentDecayRepository) {
	const {channelRepository} = getWorkerDependencies();
	const seen = new Set<ChannelID>();
	const files = new Map<AttachmentID, AttachmentDecayPayload>();
	const protectedIds = new Set<AttachmentID>();
	let state: string | null = null;
	do {
		const page = await repo.scanChannelsWithMessagesPage(500, state);
		state = page.pageState;
		for (const channelId of page.channelIds) {
			if (seen.has(channelId)) continue;
			seen.add(channelId);
			let cursor: MessageID | undefined;
			while (true) {
				const messages = await channelRepository.messages.listMessages(channelId, cursor, 250);
				if (!messages.length) break;
				for (const message of messages) {
					for (const item of message.attachments) {
						if (item.size <= MIN_PROTECTED) continue;
						if (message.pinnedTimestamp) protectedIds.add(item.id);
						if (isCrosspostCopy(message)) continue;
						files.set(item.id, {
							attachmentId: item.id,
							channelId,
							messageId: message.id,
							filename: item.filename,
							sizeBytes: item.size,
							uploadedAt: snowflakeToDate(message.id),
						});
					}
				}
				const last = messages[messages.length - 1]!.id;
				if (cursor !== undefined && last >= cursor) throw new Error('Non-advancing message cursor');
				cursor = last;
			}
		}
	} while (state !== null);
	for (const id of protectedIds) files.delete(id);
	return files.values();
}

async function stillEligible(a: AttachmentDecayPayload) {
	const {storageService, channelRepository} = getWorkerDependencies();
	const message = await channelRepository.messages.getMessage(a.channelId, a.messageId);
	if (
		!message ||
		message.pinnedTimestamp ||
		isCrosspostCopy(message) ||
		!message.attachments.some(
			(item) => item.id === a.attachmentId && item.size === a.sizeBytes && item.filename === a.filename,
		)
	)
		return false;
	const object = await storageService.getObjectMetadata(Config.s3.buckets.cdn, keyFor(a));
	return object !== null && BigInt(object.contentLength) === a.sizeBytes;
}

export async function enforceCapacity(mode: 'dry-run' | 'apply', now: Date, measure = usedBytes) {
	const {kvClient, storageService, assetDeletionQueue} = getWorkerDependencies();
	const token = randomUUID();
	if (!(await kvClient.acquireLock(LOCK, token, 3600))) return;
	try {
		const used = await measure();
		if (used < HIGH) return;
		const pending = await kvClient.get(PENDING);
		if (pending) {
			for (const key of JSON.parse(pending) as Array<string>) {
				if (await storageService.getObjectMetadata(Config.s3.buckets.cdn, key)) {
					Logger.warn('Previous capacity batch still pending; no new evictions');
					return;
				}
			}
		}
		const repo = new AttachmentDecayRepository();
		const files = await scan(repo);
		const current = await measure();
		const {selected, bytes} = await planEviction(current, files, stillEligible);
		Logger.warn(
			{mode, used: current.toString(), bytes: bytes.toString(), count: selected.length},
			'Attachment capacity plan',
		);
		if (mode !== 'apply' || !selected.length || !(await kvClient.extendLock(LOCK, token, 3600))) return;
		const start = await measure();
		if (start < HIGH) return;
		let remaining = start - LOW;
		const batch: Array<AttachmentDecayPayload> = [];
		for (const a of selected) {
			if (remaining <= 0n) break;
			batch.push(a);
			remaining -= a.sizeBytes;
		}
		// Persist the full pending set before scheduling anything. A partial failure stops further batches.
		await kvClient.set(PENDING, JSON.stringify(batch.map(keyFor)));
		const queued: Array<string> = [];
		for (const a of batch) {
			if (!(await stillEligible(a))) continue;
			if (!(await kvClient.extendLock(LOCK, token, 3600))) throw new Error('Capacity lock lost');
			const expiry = {attachment_id: a.attachmentId, expires_at: now, expiry_bucket: getExpiryBucket(now)};
			await repo.upsert({
				...expiry,
				channel_id: a.channelId,
				message_id: a.messageId,
				filename: a.filename,
				size_bytes: a.sizeBytes,
				uploaded_at: a.uploadedAt,
				last_accessed_at: a.uploadedAt,
				cost: 0,
				lifetime_days: Math.max(0, Math.floor((now.getTime() - a.uploadedAt.getTime()) / 86400000)),
				status: 'capacity',
			});
			await assetDeletionQueue.queueDeletion({
				s3Key: keyFor(a),
				cdnUrl: makeAttachmentCdnUrl(a.channelId, a.attachmentId, a.filename),
				reason: 'attachment-decay-expired',
			});
			await repo.deleteExpiryRecord(expiry);
			queued.push(keyFor(a));
		}
		await kvClient.set(PENDING, JSON.stringify(queued));
		Logger.info({count: queued.length}, 'Queued capacity evictions');
	} finally {
		await kvClient.releaseLock(LOCK, token);
	}
}
