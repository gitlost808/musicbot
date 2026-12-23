FROM python:3.13-alpine

# ffmpeg decodes files/streams, libopus encodes for Mumble, openssl makes the
# bot's client certificate, git fetches the pinned pymumble commit.
# binutils + opus-dev: on musl, ctypes.util.find_library (used by opuslib) can
# only find libraries via `ld` and the unversioned libopus.so in LD_LIBRARY_PATH.
RUN apk add --no-cache ffmpeg opus opus-dev binutils openssl ca-certificates

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
# yt-dlp is installed unpinned on purpose: sites change and old versions stop working.
# Rebuild the image to update it.
RUN apk add --no-cache --virtual .build git \
 && pip install --no-cache-dir . yt-dlp \
 && apk del .build

RUN adduser -D -u 1000 musicbot \
 && mkdir -p /data /music && chown musicbot /data
USER musicbot

ENV LD_LIBRARY_PATH=/usr/lib \
    MUSICBOT_DATA_DIR=/data \
    MUSICBOT_LIBRARY=/music \
    PYTHONUNBUFFERED=1
VOLUME ["/data"]

ENTRYPOINT ["musicbot-server"]
