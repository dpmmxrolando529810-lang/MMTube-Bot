"""MMTube On-Demand GitHub Actions Worker."""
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

from downloader import (
    download_media,
    normalize_url,
    prepare_cookies_file,
    probe_media,
)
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


def _quality_label(info, mode: str) -> str:
    if mode == "audio":
        return "MP3 (Max Audio)"
    if not info.choice:
        return "Max Quality"
    fps_txt = f" {info.choice.fps}fps" if info.choice.fps >= 50 else ""
    return f"{info.choice.height}p{fps_txt}"


def main() -> int:
    bot_token = os.environ.get("BOT_TOKEN", "").strip()
    api_id_raw = os.environ.get("TELEGRAM_API_ID", "").strip()
    api_hash = os.environ.get("TELEGRAM_API_HASH", "").strip()
    chat_id_raw = os.environ.get("JOB_CHAT_ID", "").strip()
    message_id_raw = os.environ.get("JOB_MESSAGE_ID", "0").strip()
    raw_url = os.environ.get("JOB_URL", "").strip()
    mode = os.environ.get("JOB_MODE", "video").strip().lower()

    if not bot_token or not chat_id_raw or not raw_url:
        logger.error("Missing required inputs.")
        return 1

    chat_id = int(chat_id_raw)
    message_id = int(message_id_raw or 0)
    mode = "audio" if mode in ("audio", "mp3") else "video"

    url = normalize_url(raw_url)
    if not url:
        _tg_edit(
            bot_token,
            chat_id,
            message_id,
            "❌ Link မမှန်ပါ။ YouTube / TikTok / Facebook link ပြန်ပို့ပေးပါ။",
        )
        return 0

    cookies_path = prepare_cookies_file()
    work_dir = Path(tempfile.mkdtemp(prefix="mmtube_job_"))
    t0 = time.monotonic()

    try:
        _tg_edit(
            bot_token,
            chat_id,
            message_id,
            "🔍 အမြင့်ဆုံး Quality စစ်ဆေးနေပါတယ်…",
        )
        info = probe_media(url, cookies_path=cookies_path)
        quality_label = _quality_label(info, mode)

        wm_note = ""
        if mode == "video" and info.choice and info.choice.watermark_only:
            wm_note = "\n⚠️ Watermark မပါတဲ့ source မရှိလို့ ရှိတဲ့အမြင့်ဆုံးကို ယူထားပါတယ်။"

        _tg_edit(
            bot_token,
            chat_id,
            message_id,
            f"📥 ဒေါင်းလုဒ်ဆွဲနေပါတယ်…\n\n"
            f"📌 {info.title}\n"
            f"🌐 {info.platform} · 📺 {quality_label}{wm_note}",
        )

        media_path = download_media(
            info, mode, work_dir, cookies_path=cookies_path
        )
        size = media_path.stat().st_size
        dl_sec = max(1, int(time.monotonic() - t0))

        has_mtproto = bool(api_id_raw and api_hash)
        max_allowed = MAX_MTPROTO_BYTES if has_mtproto else MAX_BOT_API_BYTES
        if size > max_allowed:
            _tg_edit(
                bot_token,
                chat_id,
                message_id,
                f"⚠️ ဖိုင်အရွယ်အစား ({_fmt_bytes(size)}) က "
                f"{_fmt_bytes(max_allowed)} ကန့်သတ်ချက်ထက် ကျော်နေပါတယ်။",
            )
            return 0

        _tg_edit(
            bot_token,
            chat_id,
            message_id,
            f"📤 Telegram ထဲ Upload ပို့နေပါတယ်… ({_fmt_bytes(size)})\n"
            f"📌 {info.title}",
        )

        if mode == "audio":
            caption = f"🎵 {info.title}\n🌐 {info.platform} · {_fmt_bytes(size)}"
        else:
            caption = (
                f"🎬 {info.title}\n"
                f"🌐 {info.platform} · 📺 {quality_label} · {_fmt_bytes(size)}"
            )

        t_up = time.monotonic()
        if has_mtproto:
            asyncio.run(
                upload_via_mtproto(
                    bot_token=bot_token,
                    api_id=int(api_id_raw),
                    api_hash=api_hash,
                    chat_id=chat_id,
                    path=media_path,
                    mode=mode,
                    title=info.title,
                    uploader=info.uploader,
                    duration=info.duration,
                    caption=caption,
                )
            )
        else:
            upload_via_bot_api(
                bot_token=bot_token,
                chat_id=chat_id,
                path=media_path,
                mode=mode,
                title=info.title,
                uploader=info.uploader,
                caption=caption,
            )

        up_sec = max(1, int(time.monotonic() - t_up))
        _tg_edit(
            bot_token,
            chat_id,
            message_id,
            f"✅ ပြီးပါပြီ ({_fmt_bytes(size)})\n"
            f"⚡ Download: {dl_sec}s · Upload: {up_sec}s",
        )
        return 0

    except Exception as exc:  # noqa: BLE001
        logger.exception("Job failed")
        lines = str(exc).strip().splitlines()
        err_short = lines[-1][:220] if lines else "Unknown error"
        hint = ""
        low = err_short.lower()
        if "sign in to confirm" in low or "bot" in low:
            hint = "\n\n💡 YouTube bot-check မိနေပါတယ်။ GitHub Secrets ထဲမှာ MMTube_COOKIES_B64 ထည့်ပေးပါ။"
        _tg_edit(
            bot_token,
            chat_id,
            message_id,
            f"❌ မအောင်မြင်ပါ:\n{err_short}{hint}",
        )
        return 0
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        if cookies_path and cookies_path.startswith(tempfile.gettempdir()):
            Path(cookies_path).unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
