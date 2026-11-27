"""MMTube On-Demand GitHub Actions Worker.

Triggered by Cloudflare Worker via workflow_dispatch whenever a user taps
Video or Audio in Telegram. Downloads at max quality & speed, uploads up to
2 GB via parallel MTProto (Telethon + cryptg), and updates the status message.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

import requests

from downloader import download_media, normalize_url, prepare_cookies_file, probe_media
from fast_upload import (
    MAX_BOT_API_BYTES,
    MAX_MTPROTO_BYTES,
    upload_via_bot_api,
    upload_via_mtproto,
)

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("mmtube.worker")


def _fmt_bytes(size: int) -> str:
    if size >= 1024**3:
        return f"{size / 1024**3:.2f} GB"
    if size >= 1024**2:
        return f"{size / 1024**2:.1f} MB"
    return f"{max(1, size // 1024)} KB"


def _tg_edit(bot_token: str, chat_id: int, message_id: int, text: str) -> None:
    if not message_id:
        _tg_send(bot_token, chat_id, text)
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{bot_token}/editMessageText",
            json={
                "chat_id": chat_id,
                "message_id": message_id,
                "text": text,
                "disable_web_page_preview": True,
            },
            timeout=20,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("editMessageText failed: %s", exc)


def _tg_send(bot_token: str, chat_id: int, text: str) -> None:
    try:
        requests.post(
            f"https://api.telegram.org/bot{bot_token}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": text,
                "disable_web_page_preview": True,
            },
            timeout=20,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("sendMessage failed: %s", exc)


def main() -> int:
    bot_token = os.environ.get("BOT_TOKEN", "").strip()
    api_id_raw = os.environ.get("TELEGRAM_API_ID", "").strip()
    api_hash = os.environ.get("TELEGRAM_API_HASH", "").strip()
    chat_id_raw = os.environ.get("JOB_CHAT_ID", "").strip()
    message_id_raw = os.environ.get("JOB_MESSAGE_ID", "0").strip()
    raw_url = os.environ.get("JOB_URL", "").strip()
    mode = os.environ.get("JOB_MODE", "video").strip().lower()

    if not bot_token or not chat_id_raw or not raw_url:
        logger.error("Missing required inputs (BOT_TOKEN / JOB_CHAT_ID / JOB_URL).")
        return 1

    chat_id = int(chat_id_raw)
    message_id = int(message_id_raw or 0)
    mode = "audio" if mode in ("audio", "mp3") else "video"

    url = normalize_url(raw_url)
    if not url:
        _tg_edit(bot_token, chat_id, message_id, "❌ Link မမှန်ပါ။ YouTube / TikTok / Facebook link ပြန်ပို့ပေးပါ။")
        return 0

    cookies_path = prepare_cookies_file()
    work_dir = Path(tempfile.mkdtemp(prefix="mmtube_job_"))
    t0 = time.monotonic()

    try:
        _tg_edit(bot_token, chat_id, message_id, "🔍 အမြင့်ဆုံး Quality စစ်ဆေးနေပါတယ်…")
        info = probe_media(url, cookies_path=cookies_path)

        quality_label = (
            "MP3 (Max Audio)"
            if mode == "audio"
            else (f"{info.choice.height}p" + (f" {info.choice.fps}fps" if info.choice.fps >= 50 else "") if info.choice else "Max Quality")
        )
        wm_note = "\n⚠️ ဒီဗီဒီယိုမှာ watermark မပါတဲ့ source မရှိလို့ ရှိတဲ့အမြင့်ဆုံးကို ယူထားပါတယ်။" if (mode == "video" and info.choice
