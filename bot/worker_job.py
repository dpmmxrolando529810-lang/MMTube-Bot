"""MMTube On-Demand GitHub Actions Worker with Live Download & Upload Progress."""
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


def _fmt_speed(bps: float) -> str:
    if bps <= 0:
        return "…"
    if bps >= 1024**2:
        return f"{bps / 1024**2:.1f} MB/s"
    return f"{bps / 1024:.0f} KB/s"


def _fmt_eta(seconds: int) -> str:
    if seconds <= 0:
        return "…"
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def _progress_bar(pct: float, width: int = 10) -> str:
    clamped = max(0.0, min(100.0, pct))
    filled = int(round(clamped / 100.0 * width))
    return "█" * filled + "░" * (width - filled)


class _StatusUpdater:
    def __init__(self, bot_token: str, chat_id: int, message_id: int) -> None:
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.message_id = message_id
        self._last_text = ""

    def update(self, text: str) -> None:
        if text == self._last_text:
            return
        self._last_text = text
        if not self.message_id:
            try:
                requests.post(
                    f"https://api.telegram.org/bot{self.bot_token}/sendMessage",
                    json={
                        "chat_id": self.chat_id,
                        "text": text,
                        "disable_web_page_preview": True,
                    },
                    timeout=15,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("sendMessage failed: %s", exc)
            return
        try:
            requests.post(
                f"https://api.telegram.org/bot{self.bot_token}/editMessageText",
                json={
                    "chat_id": self.chat_id,
                    "message_id": self.message_id,
                    "text": text,
                    "disable_web_page_preview": True,
                },
                timeout=15,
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
    status = _StatusUpdater(bot_token, chat_id, message_id)

    url = normalize_url(raw_url)
    if not url:
        status.update(
            "❌ Link မမှန်ပါ။ YouTube / TikTok / Facebook link ပြန်ပို့ပေးပါ။"
        )
        return 0

    cookies_path = prepare_cookies_file()
    work_dir = Path(tempfile.mkdtemp(prefix="mmtube_job_"))
    t0 = time.monotonic()

    try:
        status.update("🔍 အမြင့်ဆုံး Quality စစ်ဆေးနေပါတယ်…")
        info = probe_media(url, cookies_path=cookies_path)
        quality_label = _quality_label(info, mode)

        wm_note = ""
        if mode == "video" and info.choice and info.choice.watermark_only:
            wm_note = "\n⚠️ Watermark မပါတဲ့ source မရှိလို့ ရှိတဲ့အမြင့်ဆုံးကို ယူထားပါတယ်။"

        header = (
            f"📌 {info.title}\n"
            f"🌐 {info.platform} · 📺 {quality_label}{wm_note}"
        )
        status.update(f"📥 ဒေါင်းလုဒ်စတင်နေပါတယ်…\n\n{header}")

        def on_dl_progress(
            pct: float, done_b: int, tot_b: int, spd: float, eta: int
        ) -> None:
            bar = _progress_bar(pct)
            size_txt = (
                f"{_fmt_bytes(done_b)} / {_fmt_bytes(tot_b)}"
                if tot_b > 0
                else _fmt_bytes(done_b)
            )
            status.update(
                f"📥 ဒေါင်းလုဒ်ဆွဲနေပါတယ်…\n\n"
                f"{header}\n\n"
                f"[{bar}] {pct:.1f}%\n"
                f"📦 {size_txt}\n"
                f"⚡ Download Speed: {_fmt_speed(spd)}\n"
                f"⏱ ခန့်မှန်းကျန်ချိန်: {_fmt_eta(eta)}"
            )

        media_path = download_media(
            info,
            mode,
            work_dir,
            cookies_path=cookies_path,
            on_progress=on_dl_progress,
        )
        size = media_path.stat().st_size
        dl_sec = max(1, int(time.monotonic() - t0))

        has_mtproto = bool(api_id_raw and api_hash)
        max_allowed = MAX_MTPROTO_BYTES if has_mtproto else MAX_BOT_API_BYTES
        if size > max_allowed:
            status.update(
                f"⚠️ ဖိုင်အရွယ်အစား ({_fmt_bytes(size)}) က "
                f"{_fmt_bytes(max_allowed)} ကန့်သတ်ချက်ထက် ကျော်နေပါတယ်။"
            )
            return 0

        status.update(
            f"📤 Telegram ထဲ Upload စတင်နေပါတယ်… ({_fmt_bytes(size)})\n\n"
            f"{header}"
        )

        if mode == "audio":
            caption = f"🎵 {info.title}\n🌐 {info.platform} · {_fmt_bytes(size)}"
        else:
            caption = (
                f"🎬 {info.title}\n"
                f"🌐 {info.platform} · 📺 {quality_label} · {_fmt_bytes(size)}"
            )

        def on_up_progress(
            pct: float, done_b: int, tot_b: int, spd: float, eta: int
        ) -> None:
            bar = _progress_bar(pct)
            status.update(
                f"📤 Telegram ထဲ Upload ပို့နေပါတယ်…\n\n"
                f"{header}\n\n"
                f"[{bar}] {pct:.1f}%\n"
                f"📦 {_fmt_bytes(done_b)} / {_fmt_bytes(tot_b)}\n"
                f"⚡ Upload Speed: {_fmt_speed(spd)}\n"
                f"⏱ ခန့်မှန်းကျန်ချိန်: {_fmt_eta(eta)}"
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
                    on_progress=on_up_progress,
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
        avg_dl = size / max(1, dl_sec)
        avg_up = size / max(1, up_sec)
        status.update(
            f"✅ ပြီးပါပြီ ({_fmt_bytes(size)})\n"
            f"📺 {quality_label} · 🌐 {info.platform}\n"
            f"⬇️ Download: {_fmt_eta(dl_sec)} ({_fmt_speed(avg_dl)})\n"
            f"⬆️ Upload: {_fmt_eta(up_sec)} ({_fmt_speed(avg_up)})"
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
        status.update(f"❌ မအောင်မြင်ပါ:\n{err_short}{hint}")
        return 0
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        if cookies_path and cookies_path.startswith(tempfile.gettempdir()):
            Path(cookies_path).unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
