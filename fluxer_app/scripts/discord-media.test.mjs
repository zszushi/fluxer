// SPDX-License-Identifier: AGPL-3.0-or-later
// Run with node --test fluxer_app/scripts/discord-media.test.mjs
import assert from 'node:assert/strict';
import {test} from 'node:test';
import {discordFiles, isAttachmentUrl, mediaKind} from '../src/features/messaging/utils/DiscordMedia.ts';

const base = 'https://chat.test';
const source = '1111111111111111111';
const image = '2222222222222222222';
const video = '3333333333333333333';
const prefix = `${base}/discord-media/${source}/`;
const photo = `[test\\_image.PNG](${prefix}${image})`;
const clip = `||[clip.mp4](${prefix}${video})||`;

test('shows a preview once per file and preserves spoiler markers and escaped labels', () => {
	assert.deepEqual(discordFiles(['caption', photo, clip, photo].join('\n'), source, `${base}/`), [
		{attachment: image, filename: 'test_image.PNG', href: `${prefix}${image}`, spoiler: false},
		{attachment: video, filename: 'clip.mp4', href: `${prefix}${video}`, spoiler: true},
	]);
	assert.equal(mediaKind('photo.JPEG'), 'image');
	assert.equal(mediaKind('movie.webm'), 'video');
});
test('does not load links to other messages, servers or unsupported files', () => {
	for (const line of [
		photo.replace(base, 'https://other.test'),
		photo.replace(source, video),
		photo.replace(image, '0'),
		photo.replace('.PNG', '.html'),
		photo.replace('.PNG', '.svg'),
		`copied ${photo}`,
		`${photo} text`,
		clip.slice(2),
	]) {
		assert.deepEqual(discordFiles(line, source, base), []);
	}
});
test('only accepts a matching Discord CDN attachment, preserving its signed query', () => {
	const url = `https://cdn.discordapp.com/attachments/${source}/${image}/file.png?ex=123&hm=test`;
	assert.equal(isAttachmentUrl(url, image), true);
	for (const unsafe of [
		url.replace('https:', 'http:'),
		url.replace(image, video),
		url.replace('app.com', 'app.com.test'),
		url.replace('file.png', '%2e%2e'),
		url.replace('file.png', '%2funsafe'),
		url.replace('file.png', 'a/b.png'),
		`${url}#other`,
	]) {
		assert.equal(isAttachmentUrl(unsafe, image), false);
	}
});
