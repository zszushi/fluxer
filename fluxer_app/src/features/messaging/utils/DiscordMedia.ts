// SPDX-License-Identifier: AGPL-3.0-or-later

export const discordID = /^[1-9]\d{15,18}$/;
const CDN_ATTACHMENT = /^https:\/\/cdn\.discordapp\.com\/attachments\/\d+\/(\d{16,19})\/([^/\\?#]+)(?:\?[^#\\]*)?$/u;

// Validate the raw path before browser normalization can remove dot segments.
export function isAttachmentUrl(value: unknown, attachment: string): value is string {
	if (typeof value !== 'string' || /[\s\p{Cc}]/u.test(value)) return false;
	const match = CDN_ATTACHMENT.exec(value);
	if (!match?.[2] || match[1] !== attachment) return false;
	try {
		const filename = decodeURIComponent(match[2]);
		return filename !== '.' && filename !== '..' && !/[/\\\p{Cc}]/u.test(filename);
	} catch {
		return false;
	}
}

export function mediaKind(filename: string) {
	if (/\.(?:jpe?g|png|apng|gif|webp|avif)$/i.test(filename)) return 'image';
	if (/\.(?:mp4|m4v|mov|webm)$/i.test(filename)) return 'video';
	return null;
}

export interface DiscordFile {
	attachment: string;
	filename: string;
	href: string;
	spoiler: boolean;
}

// Only recognize standalone lines written by the bridge for this exact message.
// Never request an arbitrary URL or trust a filename to supply the download location.
export function discordFiles(content: string, source: string, base: string): Array<DiscordFile> {
	if (!discordID.test(source) || !content.includes('/discord-media/')) return [];
	const prefix = `${base.replace(/\/$/, '')}/discord-media/${source}/`;
	const files: Array<DiscordFile> = [];
	const seen = new Set<string>();
	for (const line of content.split('\n')) {
		const spoiler = line.startsWith('||[') && line.endsWith(')||');
		const link = spoiler ? line.slice(2, -2) : line;
		const split = link.lastIndexOf(`](${prefix}`);
		if (split < 2 || !link.startsWith('[') || !link.endsWith(')')) continue;
		const href = link.slice(split + 2, -1);
		const attachment = href.slice(prefix.length);
		const label = link.slice(1, split);
		if (!discordID.test(attachment) || seen.has(attachment) || !/^(?:\\.|[^[\]\\|])+$/.test(label)) continue;
		const filename = label.replace(/\\(.)/g, '$1');
		if (!mediaKind(filename) && !filename.endsWith('…')) continue;
		seen.add(attachment);
		files.push({attachment, filename, href, spoiler});
		if (files.length === 10) break;
	}
	return files;
}
