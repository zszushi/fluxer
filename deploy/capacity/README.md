# Capacity-based attachment retention

This branch targets a **fresh**, single-host install of Fluxer 2026.1217.200741 with a dedicated 150 GB filesystem. It changes the API and embedded worker. Use the matching release as the base, with the Git history back to that tag available. Run on the target architecture.

## Start in preview mode

1. Mount a dedicated filesystem persistently at /srv/fluxer. Check the mount after a reboot. Keep an off-host backup of the data directory. The script never formats a disk.
2. Set a DNS-only A record to the host. Restrict SSH to the admin address. Allow TCP 80 and 443. This configuration disables LiveKit, so calls are unavailable.
3. With Docker, Compose, Git and Make installed, run the following from the repository root as a user with Docker access and write access to the mount.

~~~sh
export FLUXER_DOMAIN=chat.example.org
bash deploy/capacity/start.sh
docker compose -f deploy/capacity/compose.yaml exec fluxer fluxerd setup-token
~~~

Keep the setup token private. Finish initial setup over verified HTTPS. Check that registration is closed, anonymous registration fails, and an admin-issued registration URL works. The invite flag changes the default only. Previously saved settings take priority. Keep the upstream attachment decay switch on. Check the API process receives FLUXER_CAPACITY_MODE and FLUXER_INVITE_ONLY via the native API overrides in compose.yaml. Offer the exact running source revision to users under AGPL.

## Policy and operation

- The worker checks used filesystem blocks at /var/lib/fluxer every 15 minutes. These include the database and other services. The guard rejects filesystems outside 130–165 decimal GB.
- At 120 GB used, scan message pages and select ordinary direct attachments strictly larger than 10 MiB (10,485,760 bytes). Sort by original message timestamp then attachment ID. This approximates upload order for edited messages. Skip pinned messages and crosspost copies. Forwarded references may lose access when the original expires. This does not archive files, preserve thumbnails, or protect individual uploads based on their content.
- The target is 100 GB used. Plans are capped at 2,000 files per pass. If eligible files run out, small files stay protected. Monitor disk usage separately. There is no upload cutoff.
- The default dry-run logs counts and bytes without expiring files. This mode replaces the scheduled time-based expiry pass, including favorite-copy expiry. It does not migrate old expiration records. Existing queued work can still run.
- After reviewing a preview and backups, setting CAPACITY_MODE=apply and rerunning the script **enables irreversible automatic deletion**. This writes expired metadata, queues CDN asset removal and keeps message text. A KV lock serializes passes. Pending objects block another batch until gone. If interrupted, investigate the logged batch, queue and capacity:pending key before manual recovery. A KV reset loses this safeguard.
- Return to dry-run and recreate the container to stop new evictions. The default upstream image does not contain this policy. Rebase and retest before upgrading.

## Temporary home host

The tunnel install uses a dedicated 16 GiB loop filesystem on SSD with a bind mount at /var/lib/fluxer. Set FLUXER_NATIVE_API__FLUXER_HOME_VOLUME=1 for 12 GB high and 10 GB low water marks. Omit this override for the 150 GB target. FLUXER_NATIVE_API__FLUXER_UPLOAD_30MB=1 caps each attachment at 30,000,000 bytes, including bot uploads. Lower configured limits still apply.

For a matching monolithic release, the home instance mounts the contents of fluxer_api/dist read-only on /opt/fluxer/current/api/dist. Run node scripts/build.mjs from fluxer_api with locked workspace dependencies to reproduce it. Enable FLUXER_EDGE_MODE=tunnel, bind 8080 only to loopback and route the public hostname there. Keep the data mount separate from other services. Keep the registration and capacity flags shown in compose.yaml. Install the same release and source when moving hosts. Stop writes and verify a full backup and restore before switching traffic. Never run both hosts against divergent writable copies.
