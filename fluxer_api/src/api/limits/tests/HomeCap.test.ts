// SPDX-License-Identifier: AGPL-3.0-or-later

import {assertAttachmentFileSizesWithinLimit} from '@app/api/channel/services/message/MessageHelpers';
import {resolveAttachmentMaxFileSize} from '@app/api/limits/AttachmentFileSizeLimit';
import {capSelfHostedUploads} from '@app/api/limits/LimitConfigService';
import {expect, it, vi} from 'vitest';

it('caps each file independently at 30 decimal MB and preserves lower limits', () => {
	vi.stubEnv('FLUXER_UPLOAD_30MB', '1');
	try {
		const snapshot = {
			traitDefinitions: [],
			rules: [{id: 'default', limits: {max_attachment_file_size: 500000000, max_bot_attachment_file_size: 1000000}}],
		};
		const config = capSelfHostedUploads(snapshot);
		const cap = resolveAttachmentMaxFileSize(config, {user: null});
		expect(cap).toBe(30000000);
		expect(config.rules[0]?.limits.max_bot_attachment_file_size).toBe(1000000);
		expect(snapshot.rules[0]?.limits.max_attachment_file_size).toBe(500000000);
		expect(() => assertAttachmentFileSizesWithinLimit([30000000, 30000000], cap)).not.toThrow();
		expect(() => assertAttachmentFileSizesWithinLimit([30000001], cap)).toThrow();
	} finally {
		vi.unstubAllEnvs();
	}
});
