// SPDX-License-Identifier: AGPL-3.0-or-later

import {Routes} from '@app/app/Routes';
import styles from '@app/features/app/components/pages/NotFoundPage.module.css';
import RuntimeConfig from '@app/features/app/state/RuntimeConfig';
import * as RouterUtils from '@app/features/navigation/utils/RouterUtils';
import {useParams} from '@app/features/platform/components/router/RouterReact';
import {http} from '@app/features/platform/transport/RestTransport';
import {Button} from '@app/features/ui/button/Button';
import {useEffect, useState} from 'react';

const ID = /^\d{16,19}$/;
const CDN_ATTACHMENT = /^https:\/\/cdn\.discordapp\.com\/attachments\/\d+\/(\d{16,19})\/([^/\\?#]+)(?:\?[^#\\]*)?$/u;

// Validate the raw path before browser normalization can remove dot segments.
function isAttachmentUrl(value: unknown, attachment: string): value is string {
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

export function DiscordMediaPage() {
	const {source, attachment} = useParams() as {source: string; attachment: string};
	const [attempt, setAttempt] = useState(0);
	const [failed, setFailed] = useState(false);
	useEffect(() => {
		setFailed(false);
		const controller = new AbortController();
		const {signal} = controller;
		async function openAttachment() {
			if (!RuntimeConfig.isSelfHosted() || !ID.test(source) || !ID.test(attachment)) {
				setFailed(true);
				return;
			}
			const {body} = await http.get<{url: string}>(`/users/@me/discord-link/media/${source}/${attachment}`, {signal});
			if (signal.aborted) return;
			if (!isAttachmentUrl(body.url, attachment)) {
				setFailed(true);
				return;
			}
			// Keep the short-lived URL out of the page, application router and logs.
			window.location.replace(body.url);
		}
		openAttachment().catch(() => {
			if (!signal.aborted) setFailed(true);
		});
		return () => controller.abort();
	}, [source, attachment, attempt]);

	return (
		<div className={styles.container} data-flx="app.discord-media.container">
			<div className={styles.content} data-flx="app.discord-media.content">
				<h1 className={styles.title} data-flx="app.discord-media.title">
					Discordの添付ファイル
				</h1>
				{failed ? (
					<p role="alert" className={styles.description} data-flx="app.discord-media.error">
						添付ファイルを開けませんでした。元の投稿が削除されたか、閲覧権限がない可能性があります。
					</p>
				) : (
					<p role="status" className={styles.description} data-flx="app.discord-media.opening">
						ファイルを開いています…
					</p>
				)}
			</div>
			{failed && (
				<div className={styles.actions} data-flx="app.discord-media.actions">
					<Button
						onClick={() => {
							setAttempt((n) => n + 1);
						}}
						data-flx="app.discord-media.retry"
					>
						再試行
					</Button>
					<Button
						variant="secondary"
						onClick={() => RouterUtils.replaceWith(Routes.ME)}
						data-flx="app.discord-media.home"
					>
						Fluxerを開く
					</Button>
				</div>
			)}
		</div>
	);
}
