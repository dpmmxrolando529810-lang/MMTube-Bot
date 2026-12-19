"""MMTube On-Demand Worker — RAM-Disk (/dev/shm) + Non-Blocking Progress + uvloop + Absolute Max (2026)."""
from __future__ import annotations

import asyncio
import datetime
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

import requests

# Activate uvloop on Linux for maximum asyncio/MTProto socket throughput
try:
    import uvloop  # type: ignore[import-not-found]
    uvloop.install()
except Exception:  # noqa: BLE001
    pass

from downloader import (
    detect_platform,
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


def _allocate_fast_workdir() -> Path:
    """Use Linux RAM disk (/dev/shm) when >= 2.5 GB free to eliminate 100% of SSD/disk I/O overhead."""
    shm = Path("/dev/shm")
    if shm.is_dir() and os.access(shm, os.W_OK):
        try:
            free_bytes = shutil.disk_usage(shm).free
            if free_bytes >= int(2.5 * 1024**3):
                return Path(tempfile.mkdtemp(prefix="mmtube_job_", dir=str(shm)))
        except Exception:  # noqa: BLE001
            pass
    return Path(tempfile.mkdtemp(prefix="mmtube_job_"))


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
    """Non-blocking background-thread Telegram status updater (never freezes download/upload)."""

    def __init__(self, bot_token: str, chat_id: int, message_id: int) -> None:
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.message_id = message_id
        self._last_text = ""
        self._backoff_until = 0.0
        self._session = requests.Session()
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._pending: tuple[str, bool] | None = None
        self._stop = False
        self._thread = threading.Thread(target=self._worker, daemon=True)
        self._thread.start()

    def _send_now(self, text: str, important: bool) -> None:
        now = time.monotonic()
        if not important and now < self._backoff_until:
            return
        if important and now < self._backoff_until:
            time.sleep(min(30.0, self._backoff_until - now))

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
                resp = self._session.post(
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
                if resp.status_code != 200:
                    logger.error("Telegram %s HTTP %s: %s", endpoint, resp.status_code, resp.text[:250])
                    if endpoint == "editMessageText" and important:
                        self._session.post(
                            f"https://api.telegram.org/bot{self.bot_token}/sendMessage",
                            json={"chat_id": self.chat_id, "text": text, "disable_web_page_preview": True},
                            timeout=15,
                        )
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning("%s failed: %s", endpoint, exc)
                if not important or attempt == 2:
                    return
                time.sleep(1.5 * (attempt + 1))

    def _worker(self) -> None:
        while True:
            self._event.wait(timeout=0.5)
            with self._lock:
                item = self._pending
                self._pending = None
                self._event.clear()
                stopping = self._stop
            if item is not None:
                self._send_now(item[0], item[1])
            elif stopping:
                break

    def update(self, text: str, important: bool = False) -> None:
        """Enqueue status update without ever blocking the caller/event loop."""
        with self._lock:
            if text == self._last_text:
                return
            self._last_text = text
            self._pending = (text, important)
            self._event.set()

    def flush(self, timeout: float = 20.0) -> None:
        """Wait for any final important status edit to finish before process exit."""
        with self._lock:
            self._stop = True
            self._event.set()
        self._thread.join(timeout=timeout)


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
        f"🏓 Latency: {ping_ms} ms",
        important=True,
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


def parse_fb_cookies_expiry(cookies_path: str | None) -> str:
    """Parse Facebook Netscape cookies.txt (c_user & xs) validity and expiry dates."""
    if not cookies_path or not os.path.isfile(cookies_path):
        return "ℹ️ MMTube_FB_COOKIES_B64 Secret မထည့်ရသေးပါ (Optional)။"

    key_names = {"c_user", "xs", "datr", "sb"}
    auth_required = {"c_user", "xs"}
    now_ts = int(time.time())
    found: list[tuple[str, int]] = []
    present_names: set[str] = set()
    total_fb = 0

    for line in Path(cookies_path).read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, _, _, _, exp_raw, name = parts[0], parts[1], parts[2], parts[3], parts[4], parts[5]
        if "facebook.com" not in domain.lower() and "fb.com" not in domain.lower():
            continue
        total_fb += 1
        present_names.add(name)
        try:
            exp_ts = int(float(exp_raw))
        except ValueError:
            exp_ts = 0
        if name in key_names and exp_ts > 0:
            found.append((name, exp_ts))

    if total_fb == 0:
        return "❌ Facebook Cookies ဖိုင်ထဲမှာ facebook.com cookies မတွေ့ပါ (Format ပြန်စစ်ပါ)။"

    missing_auth = sorted(auth_required - present_names)
    if missing_auth:
        return (
            f"📘 Facebook Cookies တွေ့ရှိ ({total_fb} ခု)\n"
            f"⚠️ Auth cookie ({', '.join(missing_auth)}) မပါသေးပါ — Facebook Login ဝင်ပြီးမှ Export ပြန်ယူပါ။"
        )

    auth_exp = [(n, ts) for n, ts in found if n in auth_required]
    target = auth_exp if auth_exp else found
    if not target:
        return (
            f"📘 Facebook Cookies စစ်ဆေးချက်\n\n"
            f"• အခြေအနေ: ✅ c_user & xs တွေ့ရှိ (Session cookie)\n"
            f"• စုစုပေါင်း FB Cookies: {total_fb} ခု"
        )

    target.sort(key=lambda x: x[1])
    earliest_name, earliest_ts = target[0]
    latest_name, latest_ts = target[-1]
    days_left = (earliest_ts - now_ts) // 86400
    exp_date = datetime.datetime.fromtimestamp(earliest_ts, datetime.timezone.utc).strftime("%Y-%m-%d")
    max_date = datetime.datetime.fromtimestamp(latest_ts, datetime.timezone.utc).strftime("%Y-%m-%d")
    state = (
        "❌ သက်တမ်းကုန်နေပြီ!"
        if days_left <= 0
        else (f"⚠️ {days_left} ရက်ပဲ ကျန်တော့တယ်" if days_left <= 14 else f"✅ {days_left} ရက် ကျန်သေးတယ်")
    )

    return (
        "📘 Facebook Cookies Expiry စစ်ဆေးချက်\n\n"
        f"• အခြေအနေ: {state}\n"
        f"• အစောဆုံးကုန်မည့်ရက် ({earliest_name}): {exp_date}\n"
        f"• အနောက်ဆုံးကုန်မည့်ရက် ({latest_name}): {max_date}\n"
        f"• စုစုပေါင်း FB Cookies: {total_fb} ခု"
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
            json={"url": url, "mode": mode, "file_id": file_id, "caption": caption, "device_profile": os.environ.get("MMTube_DEVICE_PROFILE", "max:1")},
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

    ck_path = prepare_cookies_file("YOUTUBE")
    try:
        ck_raw = parse_cookies_expiry(ck_path)
        ck_lines = [l.strip() for l in ck_raw.splitlines() if l.strip()]
        ck_summary = " | ".join(ck_lines[1:3]) if len(ck_lines) >= 3 else ck_lines[-1]
    finally:
        if ck_path and ck_path.startswith(tempfile.gettempdir()):
            Path(ck_path).unlink(missing_ok=True)

    fb_ck_path = prepare_cookies_file("FACEBOOK") if os.environ.get("MMTube_FB_COOKIES_B64", "").strip() or os.environ.get("MMTube_FB_COOKIES_FILE", "").strip() else None
    try:
        fb_raw = parse_fb_cookies_expiry(fb_ck_path)
        fb_lines = [l.strip() for l in fb_raw.splitlines() if l.strip()]
        fb_summary = " | ".join(fb_lines[1:3]) if len(fb_lines) >= 3 else fb_lines[-1]
    finally:
        if fb_ck_path and fb_ck_path.startswith(tempfile.gettempdir()):
            Path(fb_ck_path).unlink(missing_ok=True)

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
        f"🍪 YT Cookies: {ck_summary}\n"
        f"📘 FB Cookies: {fb_summary}\n"
        f"🚀 Speed: {spd_line}\n"
        f"📊 GitHub: {usage_txt}",
        important=True,
    )


def _short_codec(codec: str) -> str:
    c = codec.lower()
    if c.startswith("av01"):
        return "AV1"
    if c.startswith(("vp9", "vp09")):
        return "VP9"
    if c.startswith(("hev1", "hvc1", "hevc", "h265", "bytevc1")):
        return "HEVC"
    if c.startswith(("avc", "h264")):
        return "H.264"
    if "opus" in c:
        return "OPUS"
    if "mp4a" in c or "aac" in c:
        return "AAC"
    if "flac" in c:
        return "FLAC"
    return codec.upper()[:8] if codec and codec != "none" else ""


def _quality_label(info, mode: str) -> str:
    if mode == "audio":
        if info.choice:
            ac = _short_codec(info.choice.acodec)
            br = f" {info.choice.audio_bitrate_kbps}kbps" if info.choice.audio_bitrate_kbps > 0 else ""
            if ac or br:
                return f"Max Audio ({ac}{br})".strip()
        return "Original Max Audio"
    if not info.choice:
        return "Max Quality"
    fps_txt = f" {info.choice.fps}fps" if info.choice.fps >= 50 else ""
    hdr_txt = " HDR" if info.choice.is_hdr else ""
    vc_txt = _short_codec(info.choice.vcodec)
    codec_part = f" · {vc_txt}" if vc_txt else ""
    return f"{info.choice.height}p{fps_txt}{hdr_txt}{codec_part}"


def _split_lossless_parts(path: Path, max_bytes: int, duration: int) -> list[Path]:
    """Losslessly split >2 GB 8K/4K60 HDR files into <=1.90 GB segments (zero re-encode)."""
    import math
    import subprocess

    size = path.stat().st_size
    if size <= max_bytes:
        return [path]
    safe_target = int(max_bytes * 0.94)
    n_parts = max(2, math.ceil(size / safe_target))
    seg_sec = max(30, int(duration / n_parts)) if duration > 0 else 600
    ext = path.suffix or ".mp4"
    out_pat = str(path.parent / f"mmtube_part_%02d{ext}")
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-i", str(path),
            "-c", "copy",
            "-map", "0",
            "-f", "segment",
            "-segment_time", str(seg_sec),
            "-reset_timestamps", "1",
            out_pat,
        ],
        capture_output=True,
        timeout=300,
        check=True,
    )
    parts = sorted(path.parent.glob(f"mmtube_part_*{ext}"))
    valid = [p for p in parts if p.is_file() and p.stat().st_size > 0 and p.stat().st_size <= max_bytes]
    if valid:
        path.unlink(missing_ok=True)
        return valid
    return [path]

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

    try:
        if mode == "diag":
            try:
                run_all_in_one_diag(bot_token, raw_url, status)
            except Exception as exc:  # noqa: BLE001
                status.update(f"❌ All-in-One Test မအောင်မြင်ပါ: {exc}", important=True)
            return 0

        if mode == "speedtest":
            try:
                run_speedtest(status)
            except Exception as exc:  # noqa: BLE001
                status.update(f"❌ Speedtest မအောင်မြင်ပါ: {exc}", important=True)
            return 0

        if mode == "cookies":
            ck_path = prepare_cookies_file("YOUTUBE")
            has_fb_env = bool(
                os.environ.get("MMTube_FB_COOKIES_B64", "").strip()
                or os.environ.get("MMTube_FB_COOKIES_FILE", "").strip()
            )
            fb_ck_path = prepare_cookies_file("FACEBOOK") if has_fb_env else None
            try:
                yt_report = parse_cookies_expiry(ck_path)
                fb_report = parse_fb_cookies_expiry(fb_ck_path)
                status.update(f"{yt_report}\n\n{fb_report}", important=True)
            finally:
                for p_str in (ck_path, fb_ck_path):
                    if p_str and p_str.startswith(tempfile.gettempdir()):
                        Path(p_str).unlink(missing_ok=True)
            return 0

        mode = "audio" if mode in ("audio", "mp3") else "video"
        url = normalize_url(raw_url)
        if not url:
            status.update(
                "❌ Link မမှန်ပါ။ YouTube / TikTok / Facebook link ပြန်ပို့ပေးပါ။",
                important=True,
            )
            return 0

        platform = detect_platform(url)
        cookies_path = prepare_cookies_file(platform)
        work_dir = _allocate_fast_workdir()
        t0 = time.monotonic()

        try:
            status.update("🔍 အမြင့်ဆုံး 100% Real Quality စစ်ဆေးနေပါတယ်…")
            info = probe_media(url, cookies_path=cookies_path, cache_dir=work_dir)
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
            upload_parts = [media_path]
            if size > max_allowed:
                status.update(
                    f"✂️ ဖိုင်အရွယ်အစား ({_fmt_bytes(size)}) > 2 GB ဖြစ်၍ Lossless အပိုင်းခွဲနေပါတယ်…\n\n{header}"
                )
                try:
                    upload_parts = _split_lossless_parts(media_path, max_allowed, info.duration)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Lossless split failed: %s", exc)
                if any(p.stat().st_size > max_allowed for p in upload_parts):
                    status.update(
                        f"⚠️ ဖိုင်အရွယ်အစား ({_fmt_bytes(size)}) က "
                        f"{_fmt_bytes(max_allowed)} ကန့်သတ်ချက်ထက် ကျော်နေပါတယ်။",
                        important=True,
                    )
                    return 0

            total_parts_n = len(upload_parts)
            t_up = time.monotonic()
            file_id = None
            caption = ""
            for idx, part_path in enumerate(upload_parts, start=1):
                p_size = part_path.stat().st_size
                part_tag = f" [Part {idx}/{total_parts_n}]" if total_parts_n > 1 else ""
                status.update(
                    f"📤 Telegram ထဲ Upload စတင်နေပါတယ်…{part_tag} ({_fmt_bytes(p_size)})\n\n"
                    f"{header}"
                )
                if mode == "audio":
                    caption = f"🎵 {info.title}{part_tag}\n🌐 {info.platform} · 🎧 {quality_label} · {_fmt_bytes(p_size)}"
                else:
                    caption = (
                        f"🎬 {info.title}{part_tag}\n"
                        f"🌐 {info.platform} · 📺 {quality_label} · {_fmt_bytes(p_size)}"
                    )

                def on_up_progress(
                    pct: float, done_b: int, tot_b: int, spd: float, eta: int, _pt: str = part_tag
                ) -> None:
                    bar = _progress_bar(pct)
                    status.update(
                        f"📤 Telegram ထဲ Upload ပို့နေပါတယ်…{_pt}\n\n"
                        f"{header}\n\n"
                        f"[{bar}] {pct:.1f}%\n"
                        f"📦 {_fmt_bytes(done_b)} / {_fmt_bytes(tot_b)}\n"
                        f"⚡ Upload Speed: {_fmt_speed(spd)}\n"
                        f"⏱ ခန့်မှန်းကျန်ချိန်: {_fmt_eta(eta)}"
                    )

                has_wz_sess = bool(os.environ.get("WZGRAM_SESSION_STRING", "").strip())
                use_instant_bot_api = (p_size <= 15 * 1024 * 1024) and not has_wz_sess
                part_fid = None
                if use_instant_bot_api or not has_mtproto:
                    try:
                        part_fid = upload_via_bot_api(
                            bot_token=bot_token,
                            chat_id=chat_id,
                            path=part_path,
                            mode=mode,
                            title=info.title,
                            uploader=info.uploader,
                            caption=caption,
                        )
                    except Exception as exc:  # noqa: BLE001
                        if not has_mtproto:
                            raise
                        logger.warning("Instant Bot API upload failed (%s); falling back to MTProto", exc)
                if part_fid is None and has_mtproto:
                    part_fid = asyncio.run(
                        upload_via_mtproto(
                            bot_token=bot_token,
                            api_id=int(api_id_raw),
                            api_hash=api_hash,
                            chat_id=chat_id,
                            path=part_path,
                            mode=mode,
                            title=info.title,
                            uploader=info.uploader,
                            duration=info.duration if total_parts_n == 1 else 0,
                            caption=caption,
                            on_progress=on_up_progress,
                        )
                    )
                if total_parts_n == 1:
                    file_id = part_fid

            up_sec = max(1, int(time.monotonic() - t_up))
            if total_parts_n == 1:
                save_to_cache(bot_token, url, mode, file_id, caption)
            avg_dl = size / max(1, dl_sec)
            avg_up = size / max(1, up_sec)
            status.update(
                f"✅ ပြီးပါပြီ ({_fmt_bytes(size)})\n"
                f"📺 {quality_label} · 🌐 {info.platform}\n"
                f"⬇️ Download: {_fmt_eta(dl_sec)} ({_fmt_speed(avg_dl)})\n"
                f"⬆️ Upload: {_fmt_eta(up_sec)} ({_fmt_speed(avg_up)})",
                important=True,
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
            status.update(f"❌ မအောင်မြင်ပါ:\n{err_short}{hint}", important=True)
            return 0
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
            if cookies_path and cookies_path.startswith(tempfile.gettempdir()):
                Path(cookies_path).unlink(missing_ok=True)
    finally:
        status.flush()


if __name__ == "__main__":
    sys.exit(main())
