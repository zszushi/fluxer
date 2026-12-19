// SPDX-License-Identifier: AGPL-3.0-or-later

import {SpoilerOverlay} from '@app/features/app/components/shared/SpoilerOverlay';
import RuntimeConfig from '@app/features/app/state/RuntimeConfig';
import styles from '@app/features/channel/components/DiscordMediaPreviews.module.css';
import {type DiscordFile, discordFiles, isAttachmentUrl, mediaKind} from '@app/features/messaging/utils/DiscordMedia';
import {useAttachmentMediaDimensions} from '@app/features/messaging/utils/MediaDimensionConfig';
import {useSpoilerState} from '@app/features/messaging/utils/SpoilerUtils';
import {http} from '@app/features/platform/transport/RestTransport';
import {openMediaViewer} from '@app/features/ui/commands/MediaViewerCommands';
import UserSettings from '@app/features/user/state/UserSettings';
import Users from '@app/features/user/state/Users';
import {observer} from 'mobx-react-lite';
import {useEffect, useRef, useState} from 'react';

interface Props {
	source: string;
	channelId: string;
	file: DiscordFile;
}

const Preview = observer(({source, channelId, file}: Props) => {
	const {attachment, href, filename} = file;
	const {hidden, reveal} = useSpoilerState(file.spoiler, channelId, [href]);
	const {maxWidth, maxHeight} = useAttachmentMediaDimensions();
	const box = useRef<HTMLDivElement>(null);
	const [visible, setVisible] = useState(false);
	const [url, setUrl] = useState('');
	const [failed, setFailed] = useState(false);
	const [attempt, setAttempt] = useState(0);
	useEffect(() => {
		const el = box.current;
		if (!el || hidden || visible) return;
		if (typeof IntersectionObserver === 'undefined') {
			setVisible(true);
			return;
		}
		const observer = new IntersectionObserver((entries) => {
			if (entries.some((entry) => entry.isIntersecting)) setVisible(true);
		});
		observer.observe(el);
		return () => observer.disconnect();
	}, [visible, hidden]);

	useEffect(() => {
		if (!visible || hidden) return;
		const controller = new AbortController();
		const {signal} = controller;
		async function resolve() {
			const {body} = await http.get<{url: string}>(`/users/@me/discord-link/media/${source}/${attachment}`, {signal});
			if (signal.aborted) return;
			if (!isAttachmentUrl(body.url, attachment) || !mediaKind(decodeURIComponent(new URL(body.url).pathname))) {
				setFailed(true);
				return;
			}
			setUrl(body.url);
		}
		resolve().catch(() => {
			if (!signal.aborted) setFailed(true);
		});
		return () => controller.abort();
	}, [source, attachment, visible, hidden, attempt]);

	// One fresh URL on a media error. Never loop on unsupported formats or missing files.
	function onMediaError() {
		setUrl('');
		if (attempt === 0) setAttempt(1);
		else setFailed(true);
	}
	const kind = url && mediaKind(decodeURIComponent(new URL(url).pathname));
	return (
		<SpoilerOverlay hidden={hidden} onReveal={reveal}>
			<div ref={box} className={styles.box} style={{maxWidth}}>
				{(hidden || (!url && !failed)) && <div className={styles.placeholder} aria-hidden="true" />}
				{!hidden && failed && (
					<button
						type="button"
						className={styles.retry}
						onClick={() => {
							setFailed(false);
							setAttempt((n) => n + 1);
						}}
					>
						プレビューを再読み込み
					</button>
				)}
				{!hidden && !failed && kind === 'video' && (
					// biome-ignore lint/a11y/useMediaCaption: User attachments do not provide caption tracks.
					<video
						className={styles.media}
						style={{maxHeight}}
						src={`${url}#t=0.001`}
						controls
						playsInline
						preload="metadata"
						aria-label={filename}
						onError={onMediaError}
					/>
				)}
				{!hidden && !failed && kind === 'image' && (
					<button
						type="button"
						className={styles.zoom}
						onClick={(e) => {
							e.stopPropagation();
							const image = e.currentTarget.querySelector('img');
							if (!image?.naturalWidth) return;
							openMediaViewer(
								[
									{
										src: url,
										originalSrc: href,
										type: 'image',
										naturalWidth: image.naturalWidth,
										naturalHeight: image.naturalHeight,
										filename,
									},
								],
								0,
							);
						}}
					>
						<img
							className={styles.media}
							style={{maxHeight}}
							referrerPolicy="no-referrer"
							src={url}
							alt={filename}
							onError={onMediaError}
						/>
					</button>
				)}
			</div>
		</SpoilerOverlay>
	);
});

export const DiscordMediaPreviews = observer(
	({content, source, channelId}: {content: string; source: string; channelId: string}) => {
		if (!UserSettings.inlineAttachmentMedia || !RuntimeConfig.isSelfHosted() || !Users.currentUserId) return null;
		const files = discordFiles(content, source, RuntimeConfig.webAppEndpoint);
		if (!files.length) return null;
		return (
			<div className={styles.list}>
				{files.map((file) => (
					<Preview
						key={`${Users.currentUserId}:${file.href}:${file.spoiler}`}
						source={source}
						channelId={channelId}
						file={file}
					/>
				))}
			</div>
		);
	},
);
