// SPDX-License-Identifier: AGPL-3.0-or-later

import type {AttachmentDecayPayload} from '@app/api/attachment/AttachmentDecayService';

export const MIN_PROTECTED = 10n * 1024n * 1024n;
export const HOME_VOLUME = process.env.FLUXER_HOME_VOLUME === '1';
export const HIGH = HOME_VOLUME ? 12_000_000_000n : 120_000_000_000n;
export const LOW = HOME_VOLUME ? 10_000_000_000n : 100_000_000_000n;

export function capacityMode() {
	const mode = process.env.FLUXER_CAPACITY_MODE;
	if (!mode || mode === 'off') return null;
	if (mode === 'dry-run' || mode === 'apply') return mode;
	throw new Error('Invalid FLUXER_CAPACITY_MODE');
}

export function oldestFirst(files: Iterable<AttachmentDecayPayload>) {
	return Array.from(files)
		.filter((file) => file.sizeBytes > MIN_PROTECTED)
		.sort((a, b) => a.uploadedAt.getTime() - b.uploadedAt.getTime() || Number(a.attachmentId - b.attachmentId));
}

export async function planEviction(
	used: bigint,
	candidates: Iterable<AttachmentDecayPayload>,
	verify: (file: AttachmentDecayPayload) => Promise<boolean>,
) {
	const selected: Array<AttachmentDecayPayload> = [];
	let bytes = 0n;
	if (used >= HIGH) {
		for (const file of oldestFirst(candidates)) {
			if (used - bytes <= LOW || selected.length >= 2000) break;
			if (!(await verify(file))) continue;
			selected.push(file);
			bytes += file.sizeBytes;
		}
	}
	return {selected, bytes};
}
