# SPDX-License-Identifier: AGPL-3.0-or-later
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
WORKDIR /bridge
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN python -m pip install --disable-pip-version-check --no-cache-dir --only-binary=:all: discord.py==2.7.1 aiohttp==3.14.5
COPY link.py mapping.py roles.py mirror.py native_transport.py emoji_sync.py sticker_sync.py main.py ./
USER 65532:65532
ENTRYPOINT ["python","main.py"]
