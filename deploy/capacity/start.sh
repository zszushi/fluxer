#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
set -euo pipefail
cd "$(dirname "$0")/../.."
: "${FLUXER_DOMAIN:?Set the DNS hostname first}"
case "${CAPACITY_MODE:-dry-run}" in
  dry-run|apply) ;;
  *) echo "Invalid CAPACITY_MODE" >&2; exit 1;;
esac
mountpoint -q /srv/fluxer || { echo "Missing dedicated /srv/fluxer mount" >&2; exit 1; }
size=$(df -B1 --output=size /srv/fluxer | tail -1)
(( size >= 130000000000 && size <= 165000000000 )) || { echo "Expected a 150 GB filesystem" >&2; exit 1; }
mkdir -p /srv/fluxer/data
version=2026.1217.200741
make image BASE="ghcr.io/fluxerapp/fluxer:$version" ONLY=api,app IMAGE="localhost/fluxer:$version-capacity"
docker compose -f deploy/capacity/compose.yaml config --quiet
docker compose -f deploy/capacity/compose.yaml up -d --wait --wait-timeout 420
