"""MMTube Health Monitor — Feature #90 (Webhook Health) & #91 (Cookies Expiry Alert).

Runs daily via GitHub Actions cron (or manual dispatch). Checks:
  1. Telegram getWebhookInfo (URL set, no webhook errors, no stuck queue)
  2. Cloudflare Worker live HTTP 200 check (derived from webhook URL)
  3. YouTube cookies validity probe (alerts if expired or bot-checked)
Sends a Telegram alert to OWNER_CHAT_ID whenever an issue is detected
(or sends an OK report when triggered manually).
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
from urllib.parse import urlparse

import requests

from downloader import prepare_cookies_file

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("mmtube.health")

TEST_YT_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"


def send_alert(bot_token: str, owner_id: str, text: str) -> None:
    if not owner_id:
        logger.warning("OWNER_CHAT_ID not set; cannot send Telegram alert.")
        return
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{bot_token}/sendMessage",
            json={
                "chat_id": int(owner_id),
                "text": text,
                "disable_web_page_preview": True,
            },
            timeout=20,
        )
        resp.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to send Telegram alert: %s", exc)


def check_webhook(bot_token: str) -> tuple[bool, str]:
    """Feature #90: Verify Telegram webhook & Cloudflare Worker health."""
    try:
        resp = requests.get(
            f"https://api.telegram.org/bot{bot_token}/getWebhookInfo",
            timeout=20,
        )
        data = resp.json()
    except Exception as exc:  # noqa: BLE001
        return False, f"Telegram API ချိတ်မရပါ: {exc}"

    if not data.get("ok"):
        return False, f"getWebhookInfo မအောင်မြင်ပါ: {data}"

    info = data.get("result") or {}
    wh_url = (info.get("url") or "").strip()
    if not wh_url:
        return False, "Webhook URL မချိတ်ထားပါ (Cloudflare /setup ပြန်ဖွင့်ပါ)။"

    last_err = (info.get("last_error_message") or "").strip()
    pending = int(info.get("pending_update_count") or 0)

    # Ping Cloudflare Worker root URL (GET /)
    parsed = urlparse(wh_url)
    worker_root = f"{parsed.scheme}://{parsed.netloc}/"
    try:
        w_resp = requests.get(worker_root, timeout=15)
        if w_resp.status_code != 200:
            return (
                False,
                f"Cloudflare Worker ({worker_root}) HTTP {w_resp.status_code} ပြနေပါတယ်။",
            )
    except Exception as exc:  # noqa: BLE001
        return False, f"Cloudflare Worker ချိတ်မရပါ: {exc}"

    if last_err:
        return False, f"Webhook Error ရှိနေပါတယ်: {last_err} (pending={pending})"
    if pending >= 20:
        return False, f"Webhook pending updates များနေပါတယ် ({pending})။"

    return True, f"Webhook OK ({worker_root})"


def check_youtube_cookies() -> tuple[bool, str]:
    """Feature #91: Verify YouTube cookies are valid and not expired."""
    cookies_path = prepare_cookies_file()
    if not cookies_path:
        return False, "MMTube_COOKIES_B64 Secret မထည့်ရသေးပါ။"

    cmd = [
        "yt-dlp",
        "--dump-json",
        "--skip-download",
        "--no-playlist",
        "--no-warnings",
        "--no-update",
        "--no-check-formats",
        "--socket-timeout", "15",
        "--cookies", cookies_path,
        "--remote-components", "ejs:github",
        "--extractor-args",
        "youtube:player_client=default,tv_samsung,ios_producer,web_safari,-tv_downgraded",
        TEST_YT_URL,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=50)
    except subprocess.TimeoutExpired:
        return False, "YouTube Cookies စစ်ဆေးမှု Timeout ဖြစ်သွားပါတယ်။"

    if proc.returncode == 0 and proc.stdout.strip():
        return True, "YouTube Cookies OK"

    err_lines = (proc.stderr or "unknown error").strip().splitlines()
    err_tail = err_lines[-1][:220] if err_lines else "unknown error"
    low = err_tail.lower()
    if any(k in low for k in ("sign in", "bot", "login", "cookie", "reloaded")):
        return (
            False,
            "YouTube Cookies သက်တမ်းကုန်နေပါပြီ! "
            "Incognito Tab ကနေ အသစ်ထုတ်ပြီး GitHub Secret (MMTube_COOKIES_B64) မှာ ပြန်ထည့်ပေးပါ။\n"
            f"Detail: {err_tail}",
        )
    return False, f"YouTube စစ်ဆေးမှု Error: {err_tail}"


def main() -> int:
    bot_token = os.environ.get("BOT_TOKEN", "").strip()
    owner_id = os.environ.get("OWNER_CHAT_ID", "").strip()
    event_name = os.environ.get("GITHUB_EVENT_NAME", "").strip()

    if not bot_token:
        logger.error("BOT_TOKEN is missing.")
        return 1

    wh_ok, wh_msg = check_webhook(bot_token)
    ck_ok, ck_msg = check_youtube_cookies()

    logger.info("Webhook check: %s (%s)", wh_ok, wh_msg)
    logger.info("Cookies check: %s (%s)", ck_ok, ck_msg)

    problems: list[str] = []
    if not wh_ok:
        problems.append(f"🔴 Webhook Alert (#90):\n{wh_msg}")
    if not ck_ok:
        problems.append(f"🍪 Cookies Alert (#91):\n{ck_msg}")

    if problems:
        alert_text = "⚠️ MMTube Bot Health Alert\n\n" + "\n\n".join(problems)
        send_alert(bot_token, owner_id, alert_text)
    elif event_name == "workflow_dispatch":
        ok_text = (
            "✅ MMTube Bot Health Check — အားလုံးကောင်းမွန်ပါတယ်\n\n"
            f"🌐 {wh_msg}\n"
            f"🍪 {ck_msg}"
        )
        send_alert(bot_token, owner_id, ok_text)

    return 0


if __name__ == "__main__":
    sys.exit(main())
