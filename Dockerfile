FROM python:3.12-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update -qq \
    && apt-get install -y -qq --no-install-recommends \
       ffmpeg aria2 curl ca-certificates unzip \
    && rm -rf /var/lib/apt/lists/*

# Pre-install latest Deno JS runtime for 2026 YouTube EJS challenges
RUN curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh

COPY bot/requirements.txt /tmp/requirements.txt
RUN pip install --upgrade pip \
    && pip install -r /tmp/requirements.txt \
    && pip install --upgrade --pre "yt-dlp[default,curl-cffi]" bgutil-ytdlp-pot-provider \
    && rm -f /tmp/requirements.txt
