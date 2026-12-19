// SPDX-License-Identifier: AGPL-3.0-or-later

import {SettingsSection} from '@app/features/app/components/dialogs/shared/SettingsSection';
import {http} from '@app/features/platform/transport/RestTransport';
import {Button} from '@app/features/ui/button/Button';
import {getElectronAPI} from '@app/features/ui/utils/NativeUtils';
import * as UserCommands from '@app/features/user/commands/UserCommands';
import * as UserProfileCommands from '@app/features/user/commands/UserProfileCommands';
import {type CSSProperties, useCallback, useEffect, useRef, useState} from 'react';

const API = '/users/@me/discord-link';
const stack: CSSProperties = {display: 'grid', gap: '0.75rem', minWidth: 0, overflowWrap: 'anywhere', lineHeight: 1.55};
const row: CSSProperties = {display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: '0.625rem'};
const sub: CSSProperties = {color: 'var(--text-secondary)', fontSize: '0.875rem'};
const choice: CSSProperties = {display: 'flex', alignItems: 'baseline', gap: '0.5rem', cursor: 'pointer'};

interface Status {
	enabled: boolean;
	discord?: string;
	name?: string;
	active?: boolean;
	pending?: boolean;
	messages?: boolean;
	as_self?: boolean;
	history?: boolean;
	reactions?: boolean;
	native_reactions?: boolean;
	channels?: Array<string>;
}

// Permission to show aggregate counts never implies permission to publish the person's name.
function hasNamedReactions(status: Status): boolean {
	return status.reactions === true && status.native_reactions === true;
}

interface Profile {
	global_name: string;
	avatar?: string;
	banner?: string;
	accent_color?: number;
}

type Operation = 'refresh' | 'authorize' | 'confirm' | 'profile' | 'save' | 'remove';

const errors: Record<Operation, string> = {
	refresh: '連携状況を取得できませんでした。もう一度更新してください。',
	authorize: '認証を開始できませんでした。ポップアップを許可し、もう一度お試しください。',
	confirm: '連携設定を保存できませんでした。連携状況を更新してアカウントを確認してください。',
	profile: 'プロフィールを取得できませんでした。しばらくしてからもう一度お試しください。',
	save: 'プロフィールを変更できませんでした。選択する項目を減らしてもう一度お試しください。',
	remove: '解除できませんでした。連携状況を確認してもう一度お試しください。',
};

function ProfilePreview({
	profile,
	busy,
	cancel,
	save,
}: {
	profile: Profile;
	busy: boolean;
	cancel: () => void;
	save: (patch: Partial<Profile>) => void;
}) {
	const [name, setName] = useState(true);
	const [avatar, setAvatar] = useState(!!profile.avatar);
	const [banner, setBanner] = useState(!!profile.banner);
	const [accent, setAccent] = useState(profile.accent_color != null);
	const color = profile.accent_color == null ? '' : `#${profile.accent_color.toString(16).padStart(6, '0')}`;
	// Do not forward arbitrary OAuth response fields to the account update endpoint.
	const patch: Partial<Profile> = {};
	if (name) patch.global_name = profile.global_name;
	if (avatar && profile.avatar) patch.avatar = profile.avatar;
	if (banner && profile.banner) patch.banner = profile.banner;
	if (accent && profile.accent_color != null) patch.accent_color = profile.accent_color;
	return (
		<div style={stack}>
			<p>選んだ項目だけFluxerのプロフィールに上書きします。後で連携を解除しても、ここで変更した内容は残ります。</p>
			<label style={choice}>
				<input disabled={busy} type="checkbox" checked={name} onChange={(e) => setName(e.target.checked)} />
				<span>表示名　{profile.global_name}</span>
			</label>
			{profile.avatar && (
				<label style={row}>
					<input disabled={busy} type="checkbox" checked={avatar} onChange={(e) => setAvatar(e.target.checked)} />
					<span>アイコン</span>
					<img src={profile.avatar} alt="" width={52} height={52} style={{borderRadius: '50%'}} />
				</label>
			)}
			{profile.banner && (
				<label style={row}>
					<input disabled={busy} type="checkbox" checked={banner} onChange={(e) => setBanner(e.target.checked)} />
					<span>バナー</span>
					<img src={profile.banner} alt="" style={{width: 'min(100%, 14rem)', borderRadius: '0.5rem'}} />
				</label>
			)}
			{color && (
				<label style={row}>
					<input disabled={busy} type="checkbox" checked={accent} onChange={(e) => setAccent(e.target.checked)} />
					<span>アクセントカラー</span>
					<span style={{width: '1.25rem', height: '1.25rem', borderRadius: '50%', backgroundColor: color}} />
					<span>{color}</span>
				</label>
			)}
			<div style={row}>
				<Button disabled={busy || Object.keys(patch).length === 0} onClick={() => save(patch)}>
					選んだ項目を反映
				</Button>
				<Button variant="secondary" disabled={busy} onClick={cancel}>
					キャンセル
				</Button>
			</div>
		</div>
	);
}

export function DiscordLinkPanel() {
	const [status, setStatus] = useState<Status | null>(null);
	const [busy, setBusy] = useState(false);
	const lock = useRef(false);
	const [notice, setNotice] = useState('');
	const [error, setError] = useState('');
	const [messages, setMessages] = useState(false);
	const [history, setHistory] = useState(false);
	const [reactions, setReactions] = useState(false);
	const [agreed, setAgreed] = useState(false);
	const [removing, setRemoving] = useState(false);
	const [preview, setPreview] = useState<Profile | null>(null);
	const [waiting, setWaiting] = useState(false);
	const run = useCallback(async (op: Operation, work: () => Promise<void>) => {
		if (lock.current) return;
		lock.current = true;
		setBusy(true);
		setError('');
		setNotice('');
		try {
			await work();
		} catch {
			setError(errors[op]);
		} finally {
			lock.current = false;
			setBusy(false);
		}
	}, []);
	const load = useCallback(async () => {
		const {body} = await http.get<Status>(API);
		if (typeof body?.enabled !== 'boolean') throw new Error('Invalid Discord Link status');
		setStatus(body);
		const enabled = !!body.active && !body.pending && body.messages === true;
		setMessages(enabled);
		setHistory(enabled && body.history === true);
		setReactions(enabled && hasNamedReactions(body));
		setAgreed(false);
		setRemoving(false);
		setPreview(null);
		if (body.pending || body.active) setWaiting(false);
	}, []);
	const refresh = useCallback(() => void run('refresh', load), [run, load]);
	useEffect(() => {
		refresh();
	}, [refresh]);
	useEffect(() => {
		if (!waiting) return;
		window.addEventListener('focus', refresh);
		return () => window.removeEventListener('focus', refresh);
	}, [waiting, refresh]);
	if (!status && error) {
		return (
			<SettingsSection id="discord-link" title="Discord連携" linkable={false}>
				<div style={stack}>
					<p role="alert">{error}</p>
					<div style={row}>
						<Button variant="secondary" disabled={busy} onClick={refresh}>
							再試行
						</Button>
					</div>
				</div>
			</SettingsSection>
		);
	}
	if (!status?.enabled) return null;
	const authorize = () =>
		void run('authorize', async () => {
			const pending = getElectronAPI() ? null : window.open('about:blank', '_blank');
			if (pending) pending.opener = null;
			try {
				const {body} = await http.post<{authorize_url: string}>(`${API}/authorize`);
				const url = new URL(body.authorize_url);
				if (
					url.origin !== 'https://discord.com' ||
					!['/oauth2/authorize', '/api/oauth2/authorize'].includes(url.pathname)
				) {
					throw new Error('Unexpected Discord authorization URL');
				}
				if (pending) pending.location.replace(url.href);
				else window.open(url.href, '_blank', 'noopener,noreferrer');
				setWaiting(true);
			} catch (err) {
				pending?.close();
				throw err;
			}
		});
	const linked = status.active || status.pending;
	const conflict = status.active && status.pending;
	const stopping = status.active && status.messages && !messages;
	const needsConsent = status.active && status.messages && !status.as_self;
	const changed =
		!status.active ||
		needsConsent ||
		messages !== !!status.messages ||
		history !== !!status.history ||
		reactions !== hasNamedReactions(status);
	const canConfirm =
		linked && !conflict && status.discord && changed && agreed && (!messages || status.channels?.length);
	const activate = () =>
		void run('confirm', async () => {
			if (!canConfirm) return;
			await http.post(`${API}/confirm`, {
				body: {
					discord: status.discord,
					messages,
					as_self: messages && agreed,
					history: messages && history,
					reactions: messages && reactions,
					native_reactions: messages && reactions,
				},
			});
			await load();
			setNotice(
				stopping
					? '投稿の転送を停止し、コピーの削除を依頼しました。本人確認とロール連携は続きます。'
					: '連携設定を保存しました。',
			);
		});
	const remove = () =>
		void run('remove', async () => {
			await http.post(`${API}/remove`);
			await load();
			setNotice('連携を解除しました。取り込み済みの投稿などは順次削除されます。');
		});
	const getProfile = () =>
		void run('profile', async () => {
			const {body} = await http.post<Profile>(`${API}/profile`);
			setPreview(body);
		});
	const save = (patch: Partial<Profile>) =>
		void run('save', async () => {
			await UserCommands.update(patch);
			UserProfileCommands.clearCurrentUserProfiles();
			setPreview(null);
			setNotice('プロフィールを更新しました。');
		});
	let consentText = '上記のアカウントで本人確認とロール連携を行うことに同意します';
	if (messages && reactions) {
		consentText =
			'自分のFluxer名義で投稿を公開し、他の人の投稿を含む同期対象のリアクションに自分の名前を表示することに同意します';
	} else if (messages) {
		consentText = '選択したDiscordの投稿を、自分のFluxerアカウント名義で転送先のメンバーに公開することに同意します';
	} else if (stopping) {
		consentText = '本人確認とロール連携を維持したまま、投稿の転送停止とコピーの削除を依頼します';
	}
	return (
		<SettingsSection id="discord-link" title="Discord連携" linkable={false}>
			<div style={stack} aria-busy={busy}>
				{conflict && (
					<p role="alert">
						別の認証が確認待ちです。アカウントの取り違えを防ぐため、しばらくしてから連携状況を更新してください。
					</p>
				)}
				{linked && !conflict && (
					<p>
						<strong>{status.name ?? 'Discord'}</strong>
						<span>
							　{status.discord}　{status.active ? '連携中' : '確認待ち'}
						</span>
					</p>
				)}
				{!linked && (
					<p>
						元のDiscordサーバーに参加しているアカウントで本人確認をしてください。投稿の転送は任意です。Discordには投稿しません。
					</p>
				)}
				{status.channels?.length ? <p style={sub}>対象チャンネル　{status.channels.join('、')}</p> : null}
				{!linked && (
					<>
						<div style={row}>
							<Button disabled={busy} onClick={authorize}>
								Discordで本人確認
							</Button>
						</div>
						{waiting && <p style={sub}>Discordの認証が終わったら、この画面に戻って連携状況を更新してください。</p>}
					</>
				)}
				{linked && !conflict && !removing && (
					<>
						<p>
							元のDiscordサーバーへの参加を確認し、対応するロールをFluxerに反映します。本人確認とロール連携だけでも利用できます。
						</p>
						{needsConsent && messages && (
							<p role="status">
								自分の名義で投稿を取り込むには、改めて同意して保存してください。すでに転送した投稿は、新しい投稿の取り込みに成功してから置き換えます。
							</p>
						)}
						<label style={choice}>
							<input
								disabled={busy || (!status.channels?.length && !messages)}
								type="checkbox"
								checked={messages}
								onChange={(e) => {
									setMessages(e.target.checked);
									if (!e.target.checked) {
										setHistory(false);
										setReactions(false);
									}
									setAgreed(false);
								}}
							/>
							<span>対象チャンネルでの自分の今後の投稿をFluxerに取り込む</span>
						</label>
						{messages && (
							<>
								<p style={sub}>
									転送先を閲覧できるメンバー全員に、自分のFluxer名義の投稿として表示されます。添付ファイルはFluxerにログインしてリンクを開くと、閲覧権限の確認後にDiscordから取得します。未対応のスタンプや省略した長文には元の投稿へのリンクが付きます。
								</p>
								<p style={sub}>
									Fluxerで編集・削除してもDiscordには反映されません。Fluxerで編集した投稿はDiscordで編集しても上書きされませんが、Discordで元の投稿を削除した場合や転送停止・連携解除時には、編集済みのコピーも削除されます。
								</p>
							</>
						)}
						{stopping && (
							<p role="status">
								保存すると今後の転送を停止し、取り込み済みの投稿とリアクションの削除を依頼します。本人確認とロール連携は続きます。
							</p>
						)}
						<label style={choice}>
							<input
								disabled={busy || !messages}
								type="checkbox"
								checked={history}
								onChange={(e) => {
									setHistory(e.target.checked);
									setAgreed(false);
								}}
							/>
							<span>自分の過去の投稿も取り込む</span>
						</label>
						<label style={choice}>
							<input
								disabled={busy || !messages}
								type="checkbox"
								checked={reactions}
								onChange={(e) => {
									setReactions(e.target.checked);
									setAgreed(false);
								}}
							/>
							<span>Discordで付けたリアクションも自分のFluxer名義で同期する</span>
						</label>
						{status.active && status.reactions && !status.native_reactions && (
							<p role="status">
								投稿の本文に件数を表示する方式は終了しました。これまで集計を許可していた場合も、改めて同意するまで名前付きのリアクションは同期されません。
							</p>
						)}
						{messages && (
							<p style={sub}>
								オンにすると、他の人の投稿を含む同期対象の投稿で、リアクションした人の一覧に自分のFluxer名が表示されます。Discordで取り消すか、この設定をオフにして保存すると、連携で追加した分だけが外れます。
							</p>
						)}
						{changed && (
							<label style={choice}>
								<input disabled={busy} type="checkbox" checked={agreed} onChange={(e) => setAgreed(e.target.checked)} />
								<span>{consentText}</span>
							</label>
						)}
						{changed && (
							<div style={row}>
								<Button disabled={busy || !canConfirm} onClick={activate}>
									{status.active ? '連携設定を保存' : '本人確認を完了'}
								</Button>
							</div>
						)}
					</>
				)}
				{status.active && !conflict && !removing && (
					<>
						{!needsConsent && (
							<p style={sub}>
								{status.messages
									? '現在、自分の名義で投稿を取り込んでいます。'
									: '現在、本人確認とロール連携だけが有効です。'}
							</p>
						)}
						{preview ? (
							<ProfilePreview profile={preview} busy={busy} cancel={() => setPreview(null)} save={save} />
						) : (
							<div style={row}>
								<Button variant="secondary" disabled={busy} onClick={getProfile}>
									プロフィールをプレビュー
								</Button>
							</div>
						)}
					</>
				)}
				{removing ? (
					<>
						<p>
							本人確認とロール連携も解除し、取り込んだ投稿とリアクションの削除を依頼します。Discordの原本とコピーしたプロフィールは残ります。
						</p>
						<div style={row}>
							<Button variant="danger" disabled={busy} onClick={remove}>
								解除して削除を依頼
							</Button>
							<Button variant="secondary" disabled={busy} onClick={() => setRemoving(false)}>
								キャンセル
							</Button>
						</div>
					</>
				) : (
					<div style={row}>
						<Button variant="secondary" small disabled={busy} onClick={refresh}>
							連携状況を更新
						</Button>
						{linked && !conflict && (
							<Button variant="ghost" small disabled={busy} onClick={() => setRemoving(true)}>
								連携を解除
							</Button>
						)}
					</div>
				)}
				{error && <p role="alert">{error}</p>}
				{notice && <p role="status">{notice}</p>}
			</div>
		</SettingsSection>
	);
}
