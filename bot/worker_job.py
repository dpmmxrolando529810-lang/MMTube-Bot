"""MMTube On-Demand Worker — Video/Audio + Live Progress + /speedtest (#78) + /cookies (#83)."""
from __future__ import annotations

import asyncio
import datetime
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
    """Status updater with Feature #97 Smart FloodWait (429) Auto-Backoff."""

    def __init__(self, bot_token: str, chat_id: int, message_id: int) -> None:
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.message_id = message_id
        self._last_text = ""
        self._backoff_until = 0.0

    def update(self, text: str, important: bool = False) -> None:
        if text == self._last_text:
            return
        now = time.monotonic()
        if not important and now < self._backoff_until:
            return
        if important and now < self._backoff_until:
            time.sleep(min(30.0, self._backoff_until - now))
        self._last_text = text

        endpoint = "editMessageText" if self.message_id else "sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": text,
            "disable_web_page_preview": True,
        }
        if self.message_id:
            payload["message_id"] = self.message_id

        for attempt in range(3):
            try:
                resp = requests.post(
                    f"https://api.telegram.org/bot{self.bot_token}/{endpoint}",
                    json=payload,
                    timeout=15,
                )
                if resp.status_code == 429:
                    retry_after = int(
                        (resp.json().get("parameters") or {}).get("retry_after") or 3
                    )
                    self._backoff_until = time.monotonic() + retry_after + 1
                    if important:
                        time.sleep(min(30, retry_after + 1))
                        continue
                    return
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning("%s failed: %s", endpoint, exc)
                if not important or attempt == 2:
                    return
                time.sleep(1.5 * (attempt + 1))


def run_speedtest(status: _StatusUpdater) -> None:
    """Feature #78: Fast Runner download & upload Mbps benchmark (never hangs)."""
    status.update("⚡ Runner Download & Upload Speedtest စမ်းနေပါတယ်…")
    hdrs = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"}

    t_ping = time.monotonic()
    requests.get("https://speed.cloudflare.com/__down?bytes=0", headers=hdrs, timeout=(8, 10))
    ping_ms = int((time.monotonic() - t_ping) * 1000)

    dl_bytes = 25 * 1024 * 1024  # 25 MB
    t0 = time.monotonic()
    got = 0
    with requests.get(
        f"https://speed.cloudflare.com/__down?bytes={dl_bytes}",
        headers=hdrs,
        stream=True,
        timeout=(10, 15),
    ) as r_dl:
        r_dl.raise_for_status()
        for chunk in r_dl.iter_content(chunk_size=512 * 1024):
            got += len(chunk)
            if time.monotonic() - t0 > 20:
                break
    dl_sec = max(0.05, time.monotonic() - t0)
    dl_mbps = (got * 8) / dl_sec / 1_000_000

    up_bytes = 10 * 1024 * 1024  # 10 MB
    t1 = time.monotonic()
    r_up = requests.post(
        "https://speed.cloudflare.com/__up",
        headers=hdrs,
        data=b"\x00" * up_bytes,
        timeout=(10, 20),
    )
    r_up.raise_for_status()
    up_sec = max(0.05, time.monotonic() - t1)
    up_mbps = (up_bytes * 8) / up_sec / 1_000_000

    status.update(
        "⚡ GitHub Runner Speedtest ရလဒ်\n\n"
        f"⬇️ Download: {dl_mbps:.1f} Mbps ({dl_mbps / 8:.1f} MB/s)\n"
        f"⬆️ Upload: {up_mbps:.1f} Mbps ({up_mbps / 8:.1f} MB/s)\n"
        f"🏓 Latency: {ping_ms} ms"
    )


def parse_cookies_expiry(cookies_path: str | None) -> str:
    """Feature #83: Parse Netscape cookies.txt expiry dates without exposing secrets."""
    if not cookies_path or not os.path.isfile(cookies_path):
        return "⚠️ MMTube_COOKIES_B64 Secret မထည့်ရသေးပါ။"

    key_names = {"SAPISID", "SID", "__Secure-3PSID", "__Secure-1PSID", "LOGIN_INFO"}
    now_ts = int(time.time())
    found: list[tuple[str, int]] = []
    total_yt = 0

    for line in Path(cookies_path).read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, _, _, _, exp_raw, name = parts[0], parts[1], parts[2], parts[3], parts[4], parts[5]
        if "youtube" not in domain.lower() and "google" not in domain.lower():
            continue
        total_yt += 1
        try:
            exp_ts = int(float(exp_raw))
        except ValueError:
            exp_ts = 0
        if name in key_names and exp_ts > 0:
            found.append((name, exp_ts))

    if total_yt == 0:
        return "❌ Cookies ဖိုင်ထဲမှာ YouTube/Google cookies မတွေ့ပါ (Format ပြန်စစ်ပါ)။"

    if not found:
        return (
            f"🍪 YouTube Cookies တွေ့ရှိ ({total_yt} ခု)\n"
            "⚠️ Auth cookie (SAPISID/SID) မပါသေးပါ — Login ဝင်ပြီးမှ Export ပြန်ယူပါ။"
        )

    found.sort(key=lambda x: x[1])
    earliest_name, earliest_ts = found[0]
    latest_name, latest_ts = found[-1]
    days_left = (earliest_ts - now_ts) // 86400
    exp_date = datetime.datetime.fromtimestamp(earliest_ts, datetime.timezone.utc).strftime("%Y-%m-%d")
    max_date = datetime.datetime.fromtimestamp(latest_ts, datetime.timezone.utc).strftime("%Y-%m-%d")
    state = "❌ သက်တမ်းကုန်နေပြီ!" if days_left <= 0 else (f"⚠️ {days_left} ရက်ပဲ ကျန်တော့တယ်" if days_left <= 14 else f"✅ {days_left} ရက် ကျန်သေးတယ်")

    return (
        "🍪 YouTube Cookies Expiry စစ်ဆေးချက်\n\n"
        f"• အခြေအနေ: {state}\n"
        f"• အစောဆုံးကုန်မည့်ရက် ({earliest_name}): {exp_date}\n"
        f"• အနောက်ဆုံးကုန်မည့်ရက် ({latest_name}): {max_date}\n"
        f"• စုစုပေါင်း YT/Google Cookies: {total_yt} ခု"
    )


def save_to_cache(bot_token: str, url: str, mode: str, file_id: str | None, caption: str) -> None:
    """Save Telegram file_id to Cloudflare Worker KV cache (0.5s instant resend for next users)."""
    secret = os.environ.get("WEBHOOK_SECRET", "").strip()
    if not file_id or not secret:
        return
    try:
        from urllib.parse import urlparse
        wh = requests.get(f"https://api.telegram.org/bot{bot_token}/getWebhookInfo", timeout=10).json()
        wh_url = (wh.get("result") or {}).get("url") or ""
        if not wh_url:
            return
        parsed = urlparse(wh_url)
        cache_url = f"{parsed.scheme}://{parsed.netloc}/cache"
        requests.post(
            cache_url,
            headers={"X-Cache-Secret": secret},
            json={"url": url, "mode": mode, "file_id": file_id, "caption": caption},
            timeout=10,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Cache save skipped: %s", exc)


def run_all_in_one_diag(bot_token: str, raw_meta: str, status: _StatusUpdater) -> None:
    """Feature #99: One-Click All-in-One Diagnostic (Ping + Webhook + Cookies + Speedtest + Usage)."""
    parts = raw_meta.split("|") if raw_meta.startswith("diag|") else []
    bot_user = parts[1] if len(parts) > 1 else "MMTubeBot"
    ping_ms = parts[2] if len(parts) > 2 else "?"
    usage_txt = parts[3] if len(parts) > 3 else "Public Unlimited"

    status.update("🩺 All-in-One Test — Webhook, Cookies နဲ့ Speedtest စစ်နေပါတယ်…")

    # 1. Webhook Check
    wh_line = "❌ Webhook မသိရ"
    try:
        r = requests.get(f"https://api.telegram.org/bot{bot_token}/getWebhookInfo", timeout=15).json()
        info = r.get("result") or {}
        if info.get("url") and not info.get("last_error_message"):
            wh_line = f"✅ Online (pending: {info.get('pending_update_count', 0)})"
        elif info.get("last_error_message"):
            wh_line = f"⚠️ {info['last_error_message'][:80]}"
        else:
            wh_line = "❌ Webhook မချိတ်ထားပါ"
    except Exception as exc:  # noqa: BLE001
        wh_line = f"❌ {exc}"

    # 2. Cookies Expiry Check
    ck_path = prepare_cookies_file()
    try:
        ck_raw = parse_cookies_expiry(ck_path)
        ck_lines = [l.strip() for l in ck_raw.splitlines() if l.strip()]
        ck_summary = " | ".join(ck_lines[1:3]) if len(ck_lines) >= 3 else ck_lines[-1]
    finally:
        if ck_path and ck_path.startswith(tempfile.gettempdir()):
            Path(ck_path).unlink(missing_ok=True)

    # 3. Runner Speedtest
    spd_line = "❌ Speedtest မအောင်မြင်ပါ"
    try:
        hdrs = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"}
        dl_bytes = 25 * 1024 * 1024
        t0 = time.monotonic()
        got = 0
        with requests.get(
            f"https://speed.cloudflare.com/__down?bytes={dl_bytes}",
            headers=hdrs,
            stream=True,
            timeout=(10, 15),
        ) as r_dl:
            r_dl.raise_for_status()
            for chunk in r_dl.iter_content(chunk_size=512 * 1024):
                got += len(chunk)
                if time.monotonic() - t0 > 18:
                    break
        dl_mbps = (got * 8) / max(0.05, time.monotonic() - t0) / 1_000_000

        up_bytes = 10 * 1024 * 1024
        t1 = time.monotonic()
        r_up = requests.post(
            "https://speed.cloudflare.com/__up",
            headers=hdrs,
            data=b"\x00" * up_bytes,
            timeout=(10, 20),
        )
        r_up.raise_for_status()
        up_mbps = (up_bytes * 8) / max(0.05, time.monotonic() - t1) / 1_000_000
        spd_line = f"⬇️ {dl_mbps:.0f} Mbps ({dl_mbps/8:.1f} MB/s) · ⬆️ {up_mbps:.0f} Mbps ({up_mbps/8:.1f} MB/s)"
    except Exception as exc:  # noqa: BLE001
        spd_line = f"❌ {str(exc)[:80]}"

    status.update(
        f"🩺 All-in-One Test ရလဒ် ({bot_user})\n\n"
        f"⚡ Ping: {ping_ms} ms\n"
        f"🌐 Webhook: {wh_line}\n"
        f"🍪 Cookies: {ck_summary}\n"
        f"🚀 Speed: {spd_line}\n"
        f"📊 GitHub: {usage_txt}",
        important=True,
    )


def _quality_label(info, mode: str) -> str:
    if mode == "audio":
        return "Original Max Audio"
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

    if not bot_token or not chat_id_raw:
        logger.error("Missing required inputs.")
        return 1

    chat_id = int(chat_id_raw)
    message_id = int(message_id_raw or 0)
    status = _StatusUpdater(bot_token, chat_id, message_id)

    # Feature #99: All-in-One Diagnostic
    if mode == "diag":
        try:
            run_all_in_one_diag(bot_token, raw_url, status)
        except Exception as exc:  # noqa: BLE001
            status.update(f"❌ All-in-One Test မအောင်မြင်ပါ: {exc}", important=True)
        return 0

    # Feature #78: Speedtest
    if mode == "speedtest":
        try:
            run_speedtest(status)
        except Exception as exc:  # noqa: BLE001
            status.update(f"❌ Speedtest မအောင်မြင်ပါ: {exc}")
        return 0

    # Feature #83: Cookies Expiry Parser
    if mode == "cookies":
        ck_path = prepare_cookies_file()
        try:
            status.update(parse_cookies_expiry(ck_path))
        finally:
            if ck_path and ck_path.startswith(tempfile.gettempdir()):
                Path(ck_path).unlink(missing_ok=True)
        return 0

    mode = "audio" if mode in ("audio", "mp3") else "video"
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
        file_id = None
        if has_mtproto:
            file_id = asyncio.run(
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
            file_id = upload_via_bot_api(
                bot_token=bot_token,
                chat_id=chat_id,
                path=media_path,
                mode=mode,
                title=info.title,
                uploader=info.uploader,
                caption=caption,
            )

        up_sec = max(1, int(time.monotonic() - t_up))
        save_to_cache(bot_token, url, mode, file_id, caption)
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
