"""MMTube On-Demand Downloader — 2026.12 Absolute 100% Ceiling (YT/FB/TT) + Parallel V+A Max Speed."""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import quote, urlparse

import requests

logger = logging.getLogger("mmtube.downloader")

YTDLP_BIN = os.environ.get("YTDLP_BIN", "yt-dlp")
YT_PROXY = os.environ.get("MMTube_YT_PROXY", "").strip()
WARP_PROXY = os.environ.get("MMTube_WARP_PROXY", "").strip()
TT_PROXY = os.environ.get("MMTube_TT_PROXY", "").strip()
FB_PROXY = os.environ.get("MMTube_FB_PROXY", "").strip()
COOKIECLOUD_URL = os.environ.get("MMTube_COOKIECLOUD_URL", "").strip()
COOKIECLOUD_UUID = os.environ.get("MMTube_COOKIECLOUD_UUID", "").strip()
COOKIECLOUD_PASSWORD = os.environ.get("MMTube_COOKIECLOUD_PASSWORD", "").strip()
COBALT_API_URL = os.environ.get("MMTube_COBALT_API_URL", "").strip().rstrip("/")
COBALT_API_KEY = os.environ.get("MMTube_COBALT_API_KEY", "").strip()
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "").strip()
_ACTIVE_YT_PROXY_CACHE: str | None = None
NO_WATERMARK = os.environ.get("MMTube_NO_WATERMARK", "1") != "0"
WATERMARK_POLICY = os.environ.get("MMTube_WATERMARK_POLICY", "strict").lower()
TIKTOK_PROFILE = int(os.environ.get("MMTube_TIKTOK_PROFILE", "0") or 0)
USE_TIKWM_FALLBACK = os.environ.get("MMTube_USE_TIKWM", "1") != "0"
PARALLEL_STREAMS = os.environ.get("MMTube_PARALLEL_STREAMS", "1") != "0"
FRAGMENTS = max(1, int(os.environ.get("YTDLP_FRAGMENTS", "48") or 48))
CHUNK_MB = max(1, int(os.environ.get("YTDLP_CHUNK_MB", "10") or 10))
_RAW_DEV_PROFILE = os.environ.get("MMTube_DEVICE_PROFILE", "").strip().lower()
_DEV_PARTS = _RAW_DEV_PROFILE.split(":") if ":" in _RAW_DEV_PROFILE else [_RAW_DEV_PROFILE, ""]
PREFER_CODEC = _DEV_PARTS[0] if _DEV_PARTS[0] in ("max", "av1", "vp9", "hevc", "h264") else "max"
HDR_SUPPORTED = (_DEV_PARTS[1] != "0") if _DEV_PARTS[1] in ("0", "1") else (os.environ.get("MMTube_HDR", "1") != "0")
USE_ARIA2 = os.environ.get("MMTube_USE_ARIA2", "1") != "0"
POT_BASE_URL = os.environ.get("MMTube_POT_BASE_URL", "").strip()

_URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>\"']+", re.IGNORECASE)
_TRIM_CHARS = ".,;:!)]}\"'`"


def extract_url(text: str | None) -> str | None:
    if not text or not text.strip():
        return None
    match = _URL_RE.search(text.strip())
    return match.group(0).rstrip(_TRIM_CHARS) if match else None


def detect_platform(url: str) -> str | None:
    host = (urlparse(url).hostname or "").lower()
    if host in ("youtu.be", "youtube.com", "youtube-nocookie.com") or host.endswith((".youtube.com", ".youtube-nocookie.com")):
        return "YOUTUBE"
    if host in ("fb.watch", "fb.me", "fb.com", "facebook.com") or host.endswith((".fb.com", ".facebook.com")):
        return "FACEBOOK"
    if host == "tiktok.com" or host.endswith(".tiktok.com"):
        return "TIKTOK"
    return None


def normalize_url(raw: str | None) -> str | None:
    candidate = extract_url(raw) or (raw or "").strip()
    if not candidate:
        return None
    if candidate.lower().startswith("www."):
        candidate = "https://" + candidate
    elif not candidate.lower().startswith(("http://", "https://")):
        return None
    parsed = urlparse(candidate)
    host = (parsed.hostname or "").lower()
    if "." not in host or parsed.scheme.lower() not in ("http", "https"):
        return None
    return candidate if detect_platform(candidate) is not None else None


def _record_yt_cookie_hash(ck_path: Path) -> None:
    """Record initial YouTube cookies SHA-256 so #3 cookie_writeback.py detects yt-dlp refreshes."""
    try:
        h = hashlib.sha256(ck_path.read_bytes()).hexdigest()
        (Path(tempfile.gettempdir()) / "mmtube_cookies.sha256").write_text(h, encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _json_cookies_to_netscape(items: list[dict]) -> str:
    lines = ["# Netscape HTTP Cookie File"]
    for c in items:
        if not isinstance(c, dict):
            continue
        domain = str(c.get("domain") or "").strip()
        name = str(c.get("name") or "").strip()
        value = str(c.get("value") or "")
        if not domain or not name:
            continue
        if "youtube" not in domain.lower() and "google" not in domain.lower():
            continue
        inc_sub = "TRUE" if domain.startswith(".") else "FALSE"
        path = str(c.get("path") or "/")
        secure = "TRUE" if c.get("secure") else "FALSE"
        exp = int(float(c.get("expirationDate") or c.get("expires") or 0))
        lines.append(f"{domain}\t{inc_sub}\t{path}\t{secure}\t{exp}\t{name}\t{value}")
    return "\n".join(lines) + "\n"


def _fetch_cookiecloud_yt_cookies(tmp: Path) -> str | None:
    """#8 Live Cookie Sync: fetch fresh YouTube cookies from CookieCloud or Cloudflare Worker KV."""
    if not COOKIECLOUD_URL:
        return None
    try:
        url = COOKIECLOUD_URL.rstrip("/")
        headers = {"User-Agent": "MMTube-Bot/2026"}
        if WEBHOOK_SECRET:
            headers["X-Webhook-Secret"] = WEBHOOK_SECRET
        if COOKIECLOUD_UUID and "/get/" not in url:
            url = f"{url}/get/{COOKIECLOUD_UUID}"
        resp = requests.get(url, headers=headers, timeout=8)
        resp.raise_for_status()
        body = resp.text.strip()
        if not body:
            return None
        # Case A: Plain Netscape cookies.txt or Base64 cookies from Worker KV /cookies
        if "\t" in body or body.startswith("#"):
            tmp.write_text(body + "\n", encoding="utf-8")
            tmp.chmod(0o600)
            _record_yt_cookie_hash(tmp)
            logger.info("Loaded live YouTube cookies via #8 sync endpoint (Netscape)")
            return str(tmp)
        # Case B: JSON payload (CookieCloud unencrypted cookie_data or list of cookie dicts)
        if body.startswith(("{", "[")):
            data = resp.json()
            cookies_list: list[dict] = []
            if isinstance(data, list):
                cookies_list = data
            elif isinstance(data, dict):
                if isinstance(data.get("cookies_b64"), str) and data["cookies_b64"].strip():
                    tmp.write_bytes(base64.b64decode(data["cookies_b64"].strip()))
                    tmp.chmod(0o600)
                    _record_yt_cookie_hash(tmp)
                    logger.info("Loaded live YouTube cookies via #8 sync endpoint (Base64 JSON)")
                    return str(tmp)
                cd = data.get("cookie_data")
                if isinstance(cd, dict):
                    for dom_list in cd.values():
                        if isinstance(dom_list, list):
                            cookies_list.extend(dom_list)
                elif isinstance(data.get("cookies"), list):
                    cookies_list = data["cookies"]
            if cookies_list:
                netscape = _json_cookies_to_netscape(cookies_list)
                if netscape.count("\n") > 1:
                    tmp.write_text(netscape, encoding="utf-8")
                    tmp.chmod(0o600)
                    _record_yt_cookie_hash(tmp)
                    logger.info("Loaded live YouTube cookies via #8 CookieCloud JSON (%d entries)", len(cookies_list))
                    return str(tmp)
        else:
            # Raw Base64 string from Worker KV
            decoded = base64.b64decode(body)
            if b"youtube" in decoded.lower() or b"google" in decoded.lower():
                tmp.write_bytes(decoded)
                tmp.chmod(0o600)
                _record_yt_cookie_hash(tmp)
                logger.info("Loaded live YouTube cookies via #8 sync endpoint (raw Base64)")
                return str(tmp)
    except Exception as exc:  # noqa: BLE001
        logger.warning("#8 CookieCloud/Live sync skipped (falling back to Secret): %s", exc)
    return None


def _decode_cookies_env(env_file: str, env_b64: str, tmp_name: str, track_hash: bool = False) -> str | None:
    direct = os.environ.get(env_file, "").strip()
    if direct and os.path.isfile(direct):
        return direct
    val = os.environ.get(env_b64, "").strip()
    if not val:
        return None
    tmp = Path(tempfile.gettempdir()) / tmp_name
    try:
        if "\t" in val or val.startswith("#"):
            tmp.write_text(val + "\n", encoding="utf-8")
        else:
            tmp.write_bytes(base64.b64decode(val))
        tmp.chmod(0o600)
        if track_hash:
            _record_yt_cookie_hash(tmp)
        return str(tmp)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to load %s: %s", env_b64, exc)
        return None


def prepare_cookies_file(platform: str | None = None) -> str | None:
    """Load strictly platform-isolated cookies (#8 live sync -> #1 Secret fallback)."""
    if platform == "FACEBOOK":
        return _decode_cookies_env("MMTube_FB_COOKIES_FILE", "MMTube_FB_COOKIES_B64", "mmtube_fb_cookies.txt")
    if platform == "TIKTOK":
        return _decode_cookies_env("MMTube_TT_COOKIES_FILE", "MMTube_TT_COOKIES_B64", "mmtube_tt_cookies.txt")
    tmp = Path(tempfile.gettempdir()) / "mmtube_cookies.txt"
    synced = _fetch_cookiecloud_yt_cookies(tmp)
    if synced:
        return synced
    return _decode_cookies_env("MMTube_COOKIES_FILE", "MMTube_COOKIES_B64", "mmtube_cookies.txt", track_hash=True)


def _is_proxy_reachable(proxy_url: str, timeout: float = 1.5) -> bool:
    try:
        parsed = urlparse(proxy_url)
        host = parsed.hostname
        port = parsed.port or (1080 if "socks" in (parsed.scheme or "") else 8080)
        if not host:
            return False
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _get_active_yt_proxy() -> str:
    """#4 Resolve active YouTube proxy (custom MMTube_YT_PROXY or live WARP SOCKS5 sidecar)."""
    global _ACTIVE_YT_PROXY_CACHE
    if _ACTIVE_YT_PROXY_CACHE is not None:
        return _ACTIVE_YT_PROXY_CACHE
    if YT_PROXY:
        _ACTIVE_YT_PROXY_CACHE = YT_PROXY
        return _ACTIVE_YT_PROXY_CACHE
    if WARP_PROXY and _is_proxy_reachable(WARP_PROXY):
        logger.info("#4 Cloudflare WARP SOCKS5 proxy is LIVE: %s", WARP_PROXY)
        _ACTIVE_YT_PROXY_CACHE = WARP_PROXY
        return _ACTIVE_YT_PROXY_CACHE
    if WARP_PROXY:
        logger.warning("#4 WARP proxy %s unreachable; falling back to direct connection", WARP_PROXY)
    _ACTIVE_YT_PROXY_CACHE = ""
    return ""


def _proxy_options(url: str) -> list[str]:
    platform = detect_platform(url) or ""
    px = _get_active_yt_proxy() if platform == "YOUTUBE" else {"TIKTOK": TT_PROXY, "FACEBOOK": FB_PROXY}.get(platform, "")
    return ["--proxy", px] if px else []


def _cookie_options(cookies_path: str | None) -> list[str]:
    return ["--cookies", cookies_path] if (cookies_path and os.path.isfile(cookies_path)) else []


def _extractor_args(
    url: str,
    tiktok_profile: int = TIKTOK_PROFILE,
    has_cookies: bool = False,
    remote_ejs: bool = False,
    impersonate: bool = False,
) -> list[str]:
    platform = detect_platform(url)
    if platform == "YOUTUBE":
        pot_args = ["--extractor-args", f"youtubepot-bgutilhttp:base_url={POT_BASE_URL}"] if POT_BASE_URL else []
        ejs_args = ["--remote-components", "ejs:github"] if remote_ejs else []
        pot_flag = ";fetch_pot=always" if POT_BASE_URL else ""
        if has_cookies:
            # 2026.12: default + tv_samsung + ios_producer + web_safari + web_music + web_creator + mweb
            clients = "default,tv_samsung,ios_producer,web_safari,web_music,web_creator,mweb,-tv_downgraded"
        else:
            # 2026.12.12 (#17): tv_simply + android_vr + tv_samsung cookie-less clients
            clients = "default,tv_samsung,tv_simply,android_vr,ios_producer,web_safari,mweb"
        return ejs_args + ["--extractor-args", f"youtube:player_client={clients};formats=duplicate{pot_flag}"] + pot_args
    if platform == "FACEBOOK":
        base = ["--add-header", "Accept-Language:en-US,en;q=0.9"]
        return base + (["--impersonate", "chrome"] if impersonate else [])
    if platform == "TIKTOK":
        imp = ["--impersonate", "chrome"] if impersonate else []
        if tiktok_profile == 1:
            return imp + ["--extractor-args", "tiktok:api_hostname=api22-normal-c-alisg.tiktokv.com"]
        if tiktok_profile == 2:
            return imp + ["--extractor-args", "tiktok:app_name=trill;app_version=39.1.4;aid=1180"]
        if tiktok_profile == 3:
            return imp + ["--extractor-args", "tiktok:app_name=musical_ly;app_version=39.1.4;aid=1233"]
        return imp
    return []


def _dynamic_sort_spec() -> str:
    vcodec_map = {
        "max": "av01:vp9.2:vp9:h265:h264",
        "av1": "av01:vp9.2:vp9:h265:h264",
        "vp9": "vp9.2:vp9:h265:h264:av01",
        "hevc": "h265:h264:vp9.2:vp9:av01",
        "h264": "h264:h265:vp9.2:vp9:av01",
    }
    vc_order = vcodec_map.get(PREFER_CODEC, vcodec_map["max"])
    hdr_key = "hdr" if HDR_SUPPORTED else "+hdr"
    return f"res,fps,{hdr_key},vcodec:{vc_order},acodec:opus:ec-3:ac-3:aac"
def _is_watermarked(fmt: dict) -> bool:
    note = (fmt.get("format_note") or "").lower()
    fid = (fmt.get("format_id") or "").lower()
    return "watermark" in note or "wmk" in fid or "download_addr" in fid


def _is_drc_audio(fmt: dict) -> bool:
    fid = (fmt.get("format_id") or "").lower()
    note = (fmt.get("format_note") or "").lower()
    return "-drc" in fid or "drc" in note


def _is_dubbed_audio(fmt: dict) -> bool:
    note = (fmt.get("format_note") or "").lower()
    return any(tag in note for tag in ("dubbed", "auto-dubbed", "descriptive", "audio description"))


def _is_original_audio(fmt: dict) -> bool:
    note = (fmt.get("format_note") or "").lower()
    lang_pref = fmt.get("language_preference")
    if isinstance(lang_pref, (int, float)) and lang_pref >= 10:
        return True
    return "original" in note or "default" in note


def _is_hdr(fmt: dict) -> bool:
    dr = (fmt.get("dynamic_range") or "").upper()
    if dr and dr != "SDR":
        return True
    note = (fmt.get("format_note") or "").upper()
    return "HDR" in note or "HLG" in note or "PQ" in note


def _bit_depth(fmt: dict) -> int:
    vcodec = (fmt.get("vcodec") or "").lower()
    note = (fmt.get("format_note") or "").lower()
    return 10 if ("vp9.2" in vcodec or ".10." in vcodec or "10bit" in note) else 8


def _is_progressive(fmt: dict) -> bool:
    return (fmt.get("vcodec") or "none") != "none" and (fmt.get("acodec") or "none") != "none"


def _is_fragmented(fmt: dict) -> bool:
    proto = str(fmt.get("protocol") or "").lower()
    return any(k in proto for k in ("m3u8", "dash", "f4m", "ism")) or bool(fmt.get("fragments"))


def _effective_bitrate(fmt: dict, duration: int) -> float:
    br = float(fmt.get("vbr") or fmt.get("tbr") or 0.0)
    if br <= 0:
        size = fmt.get("filesize") or fmt.get("filesize_approx") or 0
        if size:
            br = (float(size) * 8.0 / max(1, duration) / 1000.0) if duration > 0 else (float(size) / 120_000.0)
    return br


def _audio_codec_weight(acodec: str) -> float:
    ac = acodec.lower()
    if any(k in ac for k in ("flac", "alac", "wav", "pcm")):
        return 2.50
    if "opus" in ac:
        return 1.35
    if "ec-3" in ac or "eac3" in ac or "ac-3" in ac:
        return 1.25
    if "mp4a" in ac or "aac" in ac:
        return 1.00
    if "vorbis" in ac:
        return 1.05
    if "mp3" in ac:
        return 0.85
    return 0.95


def _video_codec_efficiency(vcodec: str) -> float:
    vc = vcodec.lower()
    if vc.startswith("av01"):
        return 1.25
    if vc.startswith(("vp9", "vp09", "hev1", "hvc1", "hevc", "h265", "bytevc1")):
        return 1.10
    if vc.startswith(("avc", "h264")):
        return 1.00
    return 0.90


def _video_codec_rank(vcodec: str) -> int:
    vc = vcodec.lower()
    if vc.startswith("av01"):
        key = "av1"
    elif vc.startswith(("vp9", "vp09")):
        key = "vp9"
    elif vc.startswith(("hev1", "hvc1", "hevc", "h265", "bytevc1")):
        key = "hevc"
    elif vc.startswith(("avc", "h264")):
        key = "h264"
    else:
        return 0
    order_map = {
        "max":  {"av1": 4, "vp9": 3, "hevc": 2, "h264": 1},
        "av1":  {"av1": 4, "vp9": 3, "hevc": 2, "h264": 1},
        "vp9":  {"vp9": 4, "hevc": 3, "h264": 2, "av1": 1},
        "hevc": {"hevc": 4, "h264": 3, "vp9": 2, "av1": 1},
        "h264": {"h264": 4, "hevc": 3, "vp9": 2, "av1": 1},
    }
    return order_map.get(PREFER_CODEC, order_map["max"]).get(key, 0)


def _audio_sort_key(fmt: dict) -> tuple:
    acodec = str(fmt.get("acodec") or "")
    abr = float(fmt.get("abr") or fmt.get("tbr") or 0.0)
    asr = int(fmt.get("asr") or 0)
    channels = int(fmt.get("audio_channels") or 2)
    is_orig = 1 if _is_original_audio(fmt) else 0
    not_dub = 0 if _is_dubbed_audio(fmt) else 1
    not_drc = 0 if _is_drc_audio(fmt) else 1
    weighted_br = abr * _audio_codec_weight(acodec)
    return (not_dub, is_orig, not_drc, round(weighted_br, 2), channels, asr, abr)


def _video_sort_key(fmt: dict, duration: int, platform: str) -> tuple:
    height = int(fmt.get("height") or 0)
    width = int(fmt.get("width") or 0)
    short_side = min(width, height) if (width > 0 and height > 0) else height
    pixels = width * height if (width > 0 and height > 0) else int(height * height * 1.78)
    not_wm = 0 if _is_watermarked(fmt) else 1
    hdr_val = (1 if HDR_SUPPORTED else -1) if _is_hdr(fmt) else 0
    ten_bit = 1 if _bit_depth(fmt) >= 10 else 0
    fps = float(fmt.get("fps") or 0.0)
    fps_tier = 2 if fps >= 50 else (1 if fps >= 29 else 0)
    vcodec = str(fmt.get("vcodec") or "")
    codec_rank = _video_codec_rank(vcodec)
    br = _effective_bitrate(fmt, duration)
    perceptual_br = round(br * _video_codec_efficiency(vcodec), 2)
    fid = (fmt.get("format_id") or "").lower()
    note = (fmt.get("format_note") or "").lower()
    premium_tag = 1 if (
        "premium" in note or "original" in note or "source" in note
        or "no_ratelimit" in fid or fid in ("616", "356", "712", "721")
    ) else 0
    hd_tag = 1 if ("hd" in fid or "hd" in note) else 0

    if platform == "TIKTOK":
        return (not_wm, short_side, pixels, fps_tier, premium_tag, hd_tag, perceptual_br, round(br, 2), codec_rank)
    if PREFER_CODEC == "max":
        return (not_wm, short_side, pixels, hdr_val, ten_bit, fps_tier, premium_tag, hd_tag, perceptual_br, codec_rank, round(br, 2))
    return (not_wm, short_side, pixels, hdr_val, ten_bit, fps_tier, premium_tag, hd_tag, codec_rank, perceptual_br, round(br, 2))


@dataclass
class FormatChoice:
    format_spec: str
    height: int
    fps: int
    complete: bool
    watermark_only: bool
    audio_id: str
    audio_spec: str
    vcodec: str
    acodec: str
    is_hdr: bool
    is_fragmented: bool
    audio_bitrate_kbps: int
    video_bitrate_kbps: int = 0
    video_id: str = ""
    tiktok_fallback_h264_id: str = ""


def choose_best_formats(formats: list[dict], duration: int, platform: str = "YOUTUBE") -> FormatChoice | None:
    all_v = [f for f in formats if (f.get("vcodec") or "none") != "none" and int(f.get("height") or 0) > 0]
    if not all_v:
        return None
    clean_v = [f for f in all_v if not _is_watermarked(f)]
    pool = all_v if (not NO_WATERMARK or WATERMARK_POLICY == "quality" or not clean_v) else clean_v
    primary = sorted(pool, key=lambda f: _video_sort_key(f, duration, platform), reverse=True)[0]
    chosen_wm = _is_watermarked(primary)

    audios = [
        f for f in formats
        if (f.get("acodec") or "none") != "none"
        and (f.get("vcodec") or "none") == "none"
        and (not NO_WATERMARK or not _is_watermarked(f))
    ]
    best_a = max(audios, key=_audio_sort_key, default=None)

    if best_a and best_a.get("format_id"):
        audio_id = str(best_a["format_id"])
        audio_spec = f"{audio_id}/bestaudio/best"
        acodec = str(best_a.get("acodec") or "")
        a_br = int(round(float(best_a.get("abr") or best_a.get("tbr") or 0)))
    else:
        prog_with_audio = [
            f for f in pool
            if _is_progressive(f) and not (platform == "TIKTOK" and "bytevc1" in str(f.get("vcodec") or "").lower())
        ] or [f for f in pool if _is_progressive(f)]
        best_prog_a = max(prog_with_audio, key=lambda f: (_audio_sort_key(f), _effective_bitrate(f, duration)), default=None)
        if best_prog_a and best_prog_a.get("format_id"):
            audio_id = str(best_prog_a["format_id"])
            audio_spec = f"{audio_id}/bestaudio/best"
            acodec = str(best_prog_a.get("acodec") or "")
            a_br = int(round(float(best_prog_a.get("abr") or best_prog_a.get("tbr") or 0)))
        else:
            audio_id, audio_spec = "bestaudio", "bestaudio/best"
            acodec = str(primary.get("acodec") or "")
            a_br = int(round(float(primary.get("abr") or 0)))

    tt_h264_fallback = ""
    if platform == "TIKTOK":
        h264_cands = [f for f in pool if _is_progressive(f) and str(f.get("vcodec") or "").lower().startswith(("avc", "h264"))]
        if h264_cands:
            tt_h264_fallback = str(max(h264_cands, key=lambda f: _video_sort_key(f, duration, platform)).get("format_id") or "")

    pid = str(primary.get("format_id"))
    p_h, p_w = int(primary.get("height") or 0), int(primary.get("width") or 0)
    display_h = min(p_w, p_h) if (p_w > 0 and p_h > 0) else p_h
    p_vc, p_hdr = str(primary.get("vcodec") or ""), _is_hdr(primary)
    v_br = int(round(_effective_bitrate(primary, duration)))

    if _is_progressive(primary):
        spec, complete, frag = pid, True, _is_fragmented(primary)
        final_ac = str(primary.get("acodec") or acodec)
    else:
        spec = f"{pid}+{audio_id}/bestvideo+bestaudio/best"
        complete = False
        frag = _is_fragmented(primary) or (bool(best_a) and _is_fragmented(best_a))
        final_ac = acodec

    return FormatChoice(
        format_spec=spec, height=display_h, fps=int(round(float(primary.get("fps") or 0))),
        complete=complete, watermark_only=chosen_wm, audio_id=audio_id, audio_spec=audio_spec,
        vcodec=p_vc, acodec=final_ac, is_hdr=p_hdr, is_fragmented=frag,
        audio_bitrate_kbps=a_br, video_bitrate_kbps=v_br, video_id=pid,
        tiktok_fallback_h264_id=tt_h264_fallback,
    )


@dataclass
class ProbeInfo:
    url: str
    title: str
    uploader: str
    duration: int
    platform: str
    choice: FormatChoice | None
    used_cookies: bool = False
    used_proxy: bool = False
    used_tiktok_profile: int = 0
    used_remote_ejs: bool = False
    used_impersonate: bool = False
    info_json_path: str | None = None
    used_cobalt_fallback: bool = False


def _run_single_probe(
    url: str, platform: str, label: str, profile: int, ck: str | None,
    use_px: bool, t_sec: int, remote_ejs: bool = False, impersonate: bool = False,
) -> tuple[str, dict | None, str, FormatChoice | None, bool, bool, int, bool, bool, str]:
    px_args = _proxy_options(url) if use_px else []
    cmd = (
        [
            YTDLP_BIN, "--dump-json", "--no-playlist", "--no-warnings", "--no-update",
            "--no-check-formats", "--socket-timeout", "15", "--retries", "2", "--extractor-retries", "2",
        ]
        + px_args
        + _cookie_options(ck)
        + _extractor_args(url, profile, has_cookies=bool(ck), remote_ejs=remote_ejs, impersonate=impersonate)
        + [url]
    )
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=t_sec)
    except subprocess.TimeoutExpired:
        return (label, None, "", None, bool(ck), use_px, profile, remote_ejs, impersonate, f"{label}: timed out after {t_sec}s")
    if proc.returncode == 0 and proc.stdout.strip():
        raw_line = proc.stdout.splitlines()[0]
        try:
            info = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            return (label, None, "", None, bool(ck), use_px, profile, remote_ejs, impersonate, f"{label}: invalid JSON ({exc})")
        choice = choose_best_formats(info.get("formats") or [], int(info.get("duration") or 0), platform=platform)
        return (label, info, raw_line, choice, bool(ck), use_px, profile, remote_ejs, impersonate, "")
    err_tail = (proc.stderr or "probe failed").strip().splitlines()
    err_line = err_tail[-1][:220] if err_tail else "probe failed"
    return (label, None, "", None, bool(ck), use_px, profile, remote_ejs, impersonate, f"{label}: {err_line}")


def _rank_probe_choice(choice: FormatChoice | None) -> tuple:
    if choice is None:
        return (0, 0, 0, 0, 0)
    return (0 if choice.watermark_only else 1, choice.height, 1 if choice.is_hdr else 0, choice.fps, choice.video_bitrate_kbps)
def probe_media(url: str, cookies_path: str | None = None, cache_dir: Path | None = None) -> ProbeInfo:
    platform = detect_platform(url) or "YOUTUBE"
    errors: list[str] = []
    best_result: tuple[dict, str, FormatChoice | None, bool, bool, int, bool, bool] | None = None

    if platform == "TIKTOK":
        tt_profiles = list(dict.fromkeys([TIKTOK_PROFILE, 1, 2, 3]))
        tasks = [(f"tiktok-p{p}", p, cookies_path if p == 0 else None, bool(TT_PROXY), 35, False, True) for p in tt_profiles]
        with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
            for fut in as_completed([pool.submit(_run_single_probe, url, platform, *t) for t in tasks]):
                _, info, raw_line, choice, u_ck, u_px, prof, u_ejs, u_imp, err = fut.result()
                if info is None:
                    if err:
                        errors.append(err)
                    continue
                if best_result is None or _rank_probe_choice(choice) > _rank_probe_choice(best_result[2]):
                    best_result = (info, raw_line, choice, u_ck, u_px, prof, u_ejs, u_imp)
    elif platform == "FACEBOOK":
        for t in [
            ("fb-chrome-cookies", 0, cookies_path, bool(FB_PROXY), 45, False, True),
            ("fb-direct", 0, cookies_path, bool(FB_PROXY), 40, False, False),
        ]:
            _, info, raw_line, choice, u_ck, u_px, prof, u_ejs, u_imp, err = _run_single_probe(url, platform, *t)
            if info is not None:
                best_result = (info, raw_line, choice, u_ck, u_px, prof, u_ejs, u_imp)
                break
            if err:
                errors.append(err)
    else:
        active_yt_px = bool(_get_active_yt_proxy())
        yt_attempts: list[tuple[str, int, str | None, bool, int, bool, bool]] = []
        # #4 + #1 Single-account protection: try WARP cookie-less FIRST so the single account isn't worn out
        if active_yt_px:
            yt_attempts.append(("yt-warp-nocookie", 0, None, True, 40, False, False))
        if cookies_path and active_yt_px:
            yt_attempts.append(("yt-cookies-warp", 0, cookies_path, True, 55, False, False))
        if cookies_path:
            yt_attempts.append(("yt-cookies-direct", 0, cookies_path, False, 55, False, False))
            yt_attempts.append(("yt-cookies-ejs", 0, cookies_path, active_yt_px, 60, True, False))
        yt_attempts.append(("yt-direct-nocookie", 0, None, False, 45, False, False))
        yt_attempts.append(("yt-direct-ejs", 0, None, False, 55, True, False))
        for t in yt_attempts:
            _, info, raw_line, choice, u_ck, u_px, prof, u_ejs, u_imp, err = _run_single_probe(url, platform, *t)
            if info is not None:
                best_result = (info, raw_line, choice, u_ck, u_px, prof, u_ejs, u_imp)
                break
            if err:
                errors.append(err)

    if best_result is None:
        # #12 + #17 Last-resort Cobalt API fallback with free oEmbed metadata
        if platform == "YOUTUBE" and COBALT_API_URL:
            oembed = _fetch_youtube_oembed(url)
            logger.warning("All yt-dlp probes failed; activating #12 Cobalt API fallback")
            return ProbeInfo(
                url=url,
                title=oembed[0],
                uploader=oembed[1],
                duration=0,
                platform=platform,
                choice=None,
                used_cobalt_fallback=True,
            )
        real_errs = [e for e in errors if "timed out" not in e]
        summary = real_errs[0] if real_errs else (errors[0] if errors else "unknown error")
        raise RuntimeError(f"Metadata error: {summary}")

    info, raw_json_line, choice, used_ck, used_px, used_tt_profile, used_ejs, used_imp = best_result
    info_json_path: str | None = None
    if cache_dir is not None and raw_json_line:
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            jp = cache_dir / "probe_info.json"
            jp.write_text(raw_json_line, encoding="utf-8")
            info_json_path = str(jp)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not cache probe_info.json: %s", exc)

    return ProbeInfo(
        url=url,
        title=(info.get("title") or "MMTube Media")[:120],
        uploader=(info.get("uploader") or info.get("channel") or info.get("uploader_id") or "")[:60],
        duration=int(info.get("duration") or 0),
        platform=platform,
        choice=choice,
        used_cookies=used_ck,
        used_proxy=used_px,
        used_tiktok_profile=used_tt_profile,
        used_remote_ejs=used_ejs,
        used_impersonate=used_imp,
        info_json_path=info_json_path,
    )


def _safe_float(val: str) -> float:
    try:
        cleaned = val.strip().replace("%", "")
        return 0.0 if (not cleaned or cleaned.upper() in ("NA", "NONE", "N/A")) else float(cleaned)
    except ValueError:
        return 0.0


def _file_has_audio(path: Path) -> bool:
    try:
        out = subprocess.check_output(
            ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path)],
            text=True, timeout=20,
        )
        return "audio" in out.lower()
    except Exception:  # noqa: BLE001
        return True


def _probe_video_stats(path: Path) -> tuple[int, int]:
    try:
        out = subprocess.check_output(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height,bit_rate:format=bit_rate", "-of", "json", str(path)],
            text=True, timeout=20,
        )
        data = json.loads(out)
        s0 = (data.get("streams") or [{}])[0]
        w, h = int(s0.get("width") or 0), int(s0.get("height") or 0)
        short_h = min(w, h) if (w > 0 and h > 0) else h
        br_raw = s0.get("bit_rate") or (data.get("format") or {}).get("bit_rate") or 0
        return short_h, (int(int(br_raw) / 1000) if br_raw else 0)
    except Exception:  # noqa: BLE001
        return 0, 0


def _probe_audio_bitrate(path: Path) -> int:
    try:
        out = subprocess.check_output(
            ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=bit_rate:format=bit_rate", "-of", "json", str(path)],
            text=True, timeout=20,
        )
        data = json.loads(out)
        s0 = (data.get("streams") or [{}])[0]
        br_raw = s0.get("bit_rate") or (data.get("format") or {}).get("bit_rate") or 0
        return int(int(br_raw) / 1000) if br_raw else 0
    except Exception:  # noqa: BLE001
        return 0


def _fetch_tikwm_meta(url: str) -> dict | None:
    """Fetch TikWM HD metadata with 1.2s rate-limit retry (1 req/sec free tier)."""
    if not USE_TIKWM_FALLBACK:
        return None
    for attempt in range(2):
        try:
            resp = requests.post(
                "https://www.tikwm.com/api/",
                data={"url": url, "hd": "1"},
                headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"},
                timeout=12,
            )
            resp.raise_for_status()
            payload = resp.json() or {}
            data = payload.get("data")
            if isinstance(data, dict) and data:
                return data
            if attempt == 0 and "limit" in str(payload.get("msg") or "").lower():
                time.sleep(1.2)
                continue
            return None
        except Exception as exc:  # noqa: BLE001
            logger.debug("TikWM meta attempt %d skipped: %s", attempt + 1, exc)
            if attempt == 0:
                time.sleep(1.2)
    return None


def _download_http_fast(url: str, dest: Path) -> Path | None:
    if not url or not str(url).startswith(("http://", "https://")):
        return None
    if USE_ARIA2 and shutil.which("aria2c"):
        try:
            subprocess.run(
                [
                    "aria2c", "-x", "16", "-s", "16", "-k", "1M", "--min-split-size=1M",
                    "--file-allocation=none", "--max-connection-per-server=16", "--disable-ipv6=true",
                    "--async-dns=false", "--max-tries=4", "--retry-wait=1",
                    "-d", str(dest.parent), "-o", dest.name, str(url),
                ],
                capture_output=True, timeout=120, check=True,
            )
            if dest.is_file() and dest.stat().st_size > 10_000:
                return dest
        except Exception:  # noqa: BLE001
            dest.unlink(missing_ok=True)
    try:
        with requests.get(url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"}, stream=True, timeout=(10, 120)) as r:
            r.raise_for_status()
            with dest.open("wb") as fh:
                for chunk in r.iter_content(chunk_size=512 * 1024):
                    if chunk:
                        fh.write(chunk)
        if dest.is_file() and dest.stat().st_size > 10_000:
            return dest
    except Exception:  # noqa: BLE001
        pass
    dest.unlink(missing_ok=True)
    return None


def _try_tikwm_hd_upgrade(url: str, out_dir: Path, current_height: int, current_br: int, current_wm: bool) -> Path | None:
    data = _fetch_tikwm_meta(url)
    if not data:
        return None
    hd_url = data.get("hdplay") or data.get("play")
    dest = _download_http_fast(str(hd_url or ""), out_dir / "mmtube_tikwm_hd.mp4")
    if dest is None:
        return None
    new_h, new_br = _probe_video_stats(dest)
    better = (
        (current_wm and new_h > 0)
        or (new_h > current_height)
        or (new_h == current_height and new_br > int(current_br * 1.15) and new_br > 0)
    )
    if better and _file_has_audio(dest):
        logger.info("TikWM HD upgrade won: %dp/%dk -> %dp/%dk", current_height, current_br, new_h, new_br)
        return dest
    dest.unlink(missing_ok=True)
    return None


def _try_tikwm_audio_upgrade(url: str, out_dir: Path, ytdlp_audio: Path) -> Path:
    data = _fetch_tikwm_meta(url)
    if not data:
        return ytdlp_audio
    music_url = data.get("music")
    if not music_url or not str(music_url).startswith(("http://", "https://")):
        return ytdlp_audio
    ext = ".m4a" if ".m4a" in str(music_url).lower() else ".mp3"
    cand = _download_http_fast(str(music_url), out_dir / f"mmtube_tikwm_music{ext}")
    if cand is None:
        return ytdlp_audio
    orig_br, cand_br = _probe_audio_bitrate(ytdlp_audio), _probe_audio_bitrate(cand)
    if cand_br > orig_br + 16:
        logger.info("TikWM original music won: %dk -> %dk", orig_br, cand_br)
        ytdlp_audio.unlink(missing_ok=True)
        return cand
    cand.unlink(missing_ok=True)
    return ytdlp_audio


def _run_ytdlp_download(
    cmd: list[str], out_dir: Path, stem: str = "mmtube_media",
    on_progress: Callable[[float, int, int, float, int], None] | None = None,
) -> Path:
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    tail_lines: list[str] = []
    last_emit = 0.0
    assert proc.stdout is not None
    for raw_line in proc.stdout:
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("PROG|"):
            if on_progress:
                now = time.monotonic()
                if now - last_emit >= 2.0:
                    parts = line.split("|")
                    if len(parts) >= 7:
                        pct = _safe_float(parts[1])
                        done_b = int(_safe_float(parts[2]))
                        tot_b = int(_safe_float(parts[3]) or _safe_float(parts[4]))
                        spd = _safe_float(parts[5])
                        eta = int(_safe_float(parts[6]))
                        if done_b > 0 or pct > 0:
                            last_emit = now
                            on_progress(pct, done_b, tot_b, spd, eta)
        else:
            tail_lines.append(line)
            if len(tail_lines) > 25:
                tail_lines.pop(0)

    ret = proc.wait(timeout=3600)
    if ret != 0:
        raise RuntimeError(("\n".join(tail_lines[-6:]) or "Download failed")[-400:])

    skip_ext = (".jpg", ".jpeg", ".png", ".webp", ".part", ".ytdl", ".json")
    files = sorted(
        [p for p in out_dir.glob(f"{stem}.*") if p.is_file() and p.suffix.lower() not in skip_ext],
        key=lambda p: p.stat().st_size, reverse=True,
    )
    if not files:
        raise RuntimeError("No output file produced.")
    if files[0].stat().st_size == 0:
        raise RuntimeError("Downloaded file is empty.")
    return files[0]


def _need_mkv_container(choice: FormatChoice | None) -> bool:
    if not choice:
        return False
    vc_low, ac_low = (choice.vcodec or "").lower(), (choice.acodec or "").lower()
    return bool(
        (choice.is_hdr and vc_low.startswith(("vp9", "vp09", "av01")))
        or any(k in ac_low for k in ("vorbis", "flac", "ec-3", "eac3", "ac-3"))
    )
def _build_download_cmd(
    probe: ProbeInfo, mode: str, out_template: str, cookies_path: str | None,
    use_info_json: bool = True, override_fmt: str | None = None,
    raw_stream: bool = False, use_aria2: bool = True,
) -> list[str]:
    ck = cookies_path if probe.used_cookies else None
    px_args = _proxy_options(probe.url) if probe.used_proxy else []
    prog_tpl = (
        "download:PROG|%(progress._percent_str)s|%(progress.downloaded_bytes)s|"
        "%(progress.total_bytes)s|%(progress.total_bytes_estimate)s|%(progress.speed)s|%(progress.eta)s"
    )
    cmd = [
        YTDLP_BIN, "--no-playlist", "--no-warnings", "--no-update", "--no-part",
        "--newline", "--progress", "--progress-template", prog_tpl,
        "--concurrent-fragments", str(FRAGMENTS), "--http-chunk-size", f"{CHUNK_MB}M",
        "--buffer-size", "1M", "--socket-timeout", "25", "--fragment-retries", "30", "--retries", "10",
    ]
    is_frag = probe.choice.is_fragmented if probe.choice else True
    if use_aria2 and USE_ARIA2 and not is_frag and not px_args and shutil.which("aria2c"):
        cmd += [
            "--downloader", "aria2c",
            "--downloader-args",
            "aria2c:-x 16 -s 16 -k 1M --min-split-size=1M --file-allocation=none --max-connection-per-server=16 --disable-ipv6=true --async-dns=false --max-tries=5 --retry-wait=1",
        ]
    cmd += (
        px_args
        + _cookie_options(ck)
        + _extractor_args(
            probe.url, tiktok_profile=probe.used_tiktok_profile, has_cookies=bool(ck),
            remote_ejs=probe.used_remote_ejs, impersonate=probe.used_impersonate,
        )
        + ["-o", out_template]
    )

    if raw_stream and override_fmt:
        cmd += ["-f", override_fmt]
    elif mode == "audio":
        aspec = override_fmt or (probe.choice.audio_spec if probe.choice else "bestaudio/best")
        ac_low = (probe.choice.acodec if probe.choice else "").lower()
        target_audio_fmt = "opus" if "opus" in ac_low else "best"
        cmd += ["-f", aspec, "-x", "--audio-format", target_audio_fmt, "--audio-quality", "0", "--add-metadata"]
        # Only embed thumbnail on formats supported by mutagen/ffmpeg (skip raw ec-3/ac-3/iamf)
        if target_audio_fmt == "opus" or any(k in ac_low for k in ("mp4a", "aac", "mp3", "m4a", "flac")):
            cmd += ["--embed-thumbnail", "--convert-thumbnails", "jpg"]
    else:
        fmt = override_fmt or (probe.choice.format_spec if probe.choice else "bestvideo+bestaudio/best")
        container = "mkv" if _need_mkv_container(probe.choice) else "mp4"
        cmd += ["-f", fmt, "-S", _dynamic_sort_spec(), "--merge-output-format", container]
        if container == "mp4":
            cmd += ["--postprocessor-args", "Merger:-movflags +faststart"]

    if use_info_json and probe.info_json_path and os.path.isfile(probe.info_json_path):
        cmd += ["--load-info-json", probe.info_json_path]
    else:
        cmd.append(probe.url)
    return cmd


def _lossless_mux_video_audio(video_path: Path, audio_src_path: Path, out_path: Path) -> Path:
    cmd = ["ffmpeg", "-y", "-i", str(video_path), "-i", str(audio_src_path), "-map", "0:v:0", "-map", "1:a:0", "-c", "copy"]
    if out_path.suffix.lower() == ".mp4":
        cmd += ["-movflags", "+faststart"]
    cmd.append(str(out_path))
    subprocess.run(cmd, capture_output=True, timeout=240, check=True)
    return out_path


def _parallel_download_and_mux(
    probe: ProbeInfo, out_dir: Path, cookies_path: str | None, use_cached_json: bool,
    on_progress: Callable[[float, int, int, float, int], None] | None = None,
    use_aria2: bool = True,
) -> Path:
    """Download video-only + audio-only streams simultaneously, then lossless ffmpeg -c copy mux."""
    assert probe.choice is not None
    v_tpl, a_tpl = str(out_dir / "mmtube_v.%(ext)s"), str(out_dir / "mmtube_a.%(ext)s")
    cmd_v = _build_download_cmd(
        probe, "video", v_tpl, cookies_path, use_info_json=use_cached_json,
        override_fmt=probe.choice.video_id, raw_stream=True, use_aria2=use_aria2,
    )
    cmd_a = _build_download_cmd(
        probe, "audio", a_tpl, cookies_path, use_info_json=use_cached_json,
        override_fmt=probe.choice.audio_id, raw_stream=True, use_aria2=use_aria2,
    )

    lock = threading.Lock()
    prog = {"v": (0, 0, 0.0), "a": (0, 0, 0.0), "last": 0.0}

    def _make_cb(key: str):
        def _cb(pct: float, done_b: int, tot_b: int, spd: float, eta: int) -> None:
            if not on_progress:
                return
            with lock:
                prog[key] = (done_b, tot_b, spd)
                now = time.monotonic()
                if now - prog["last"] < 2.0:
                    return
                prog["last"] = now
                done_sum = prog["v"][0] + prog["a"][0]
                tot_sum = prog["v"][1] + prog["a"][1]
                spd_sum = prog["v"][2] + prog["a"][2]
                comb_pct = min(99.5, done_sum * 100.0 / tot_sum) if tot_sum > 0 else pct
                comb_eta = int(max(0, tot_sum - done_sum) / spd_sum) if (tot_sum > 0 and spd_sum > 0) else eta
            on_progress(comb_pct, done_sum, tot_sum, spd_sum, comb_eta)
        return _cb

    v_path: Path | None = None
    a_path: Path | None = None
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_v = pool.submit(_run_ytdlp_download, cmd_v, out_dir, "mmtube_v", _make_cb("v"))
            fut_a = pool.submit(_run_ytdlp_download, cmd_a, out_dir, "mmtube_a", _make_cb("a"))
            v_path, a_path = fut_v.result(), fut_a.result()

        ext = ".mkv" if _need_mkv_container(probe.choice) else ".mp4"
        out_path = out_dir / f"mmtube_media{ext}"
        try:
            _lossless_mux_video_audio(v_path, a_path, out_path)
        except subprocess.CalledProcessError:
            out_path = out_dir / "mmtube_media.mkv"
            _lossless_mux_video_audio(v_path, a_path, out_path)
        if not out_path.is_file() or out_path.stat().st_size == 0:
            raise RuntimeError("Parallel lossless mux produced empty file.")
        return out_path
    finally:
        for p in (v_path, a_path):
            if p and p.is_file():
                p.unlink(missing_ok=True)
        for leftover in list(out_dir.glob("mmtube_v.*")) + list(out_dir.glob("mmtube_a.*")):
            leftover.unlink(missing_ok=True)


def _fix_tiktok_silent_video(probe: ProbeInfo, video_path: Path, out_dir: Path, cookies_path: str | None) -> Path:
    """Fix yt-dlp #16950: mux clean audio into silent TikTok bytevc1/HEVC video losslessly."""
    if _file_has_audio(video_path):
        return video_path
    logger.warning("TikTok video has no audio stream; fetching clean audio fallback for lossless mux")
    audio_fmt = (
        (probe.choice.tiktok_fallback_h264_id if probe.choice else "")
        or (probe.choice.audio_spec if probe.choice else "bestaudio/best")
    )
    a_tpl = str(out_dir / "mmtube_tt_aud.%(ext)s")
    cmd = _build_download_cmd(
        probe, "audio", a_tpl, cookies_path, use_info_json=bool(probe.info_json_path),
        override_fmt=audio_fmt, raw_stream=True, use_aria2=False,
    )
    aud_src: Path | None = None
    try:
        aud_src = _run_ytdlp_download(cmd, out_dir, "mmtube_tt_aud")
        fixed = out_dir / "mmtube_tt_fixed.mp4"
        _lossless_mux_video_audio(video_path, aud_src, fixed)
        if fixed.is_file() and fixed.stat().st_size > 0 and _file_has_audio(fixed):
            video_path.unlink(missing_ok=True)
            return fixed
    except Exception as exc:  # noqa: BLE001
        logger.warning("TikTok silent-audio mux fallback skipped: %s", exc)
    finally:
        if aud_src and aud_src.is_file():
            aud_src.unlink(missing_ok=True)
    return video_path


def _fetch_youtube_oembed(url: str) -> tuple[str, str]:
    """#17 Fetch YouTube title & channel via free, unlimited oEmbed API (zero yt-dlp/cookie load)."""
    try:
        resp = requests.get(
            f"https://www.youtube.com/oembed?url={quote(url, safe='')}&format=json",
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=8,
        )
        if resp.ok:
            data = resp.json() or {}
            title = str(data.get("title") or "YouTube Media")[:120]
            author = str(data.get("author_name") or "")[:60]
            return title, author
    except Exception:  # noqa: BLE001
        pass
    return "YouTube Media", ""


def _download_youtube_cobalt_fallback(url: str, mode: str, out_dir: Path) -> Path | None:
    """#12 Last-resort Cobalt v10+ API download when all yt-dlp (WARP + Cookies) attempts fail."""
    if not COBALT_API_URL:
        return None
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "MMTube-Bot/2026",
    }
    if COBALT_API_KEY:
        headers["Authorization"] = f"Api-Key {COBALT_API_KEY}"
    payload = {
        "url": url,
        "videoQuality": "max",
        "downloadMode": "audio" if mode == "audio" else "auto",
        "audioFormat": "best",
    }
    try:
        resp = requests.post(COBALT_API_URL, headers=headers, json=payload, timeout=25)
        resp.raise_for_status()
        data = resp.json() or {}
        dl_url = data.get("url")
        if not dl_url and isinstance(data.get("picker"), list) and data["picker"]:
            dl_url = data["picker"][0].get("url")
        if not dl_url:
            logger.warning("#12 Cobalt API returned no download URL: %s", str(data)[:180])
            return None
        ext = "m4a" if mode == "audio" else "mp4"
        dest = out_dir / f"mmtube_cobalt.{ext}"
        got = _download_http_fast(dl_url, dest)
        if got is not None:
            logger.info("#12 Cobalt fallback download succeeded: %s", got.name)
            return got
    except Exception as exc:  # noqa: BLE001
        logger.warning("#12 Cobalt fallback failed: %s", exc)
    return None


def download_media(
    probe: ProbeInfo,
    mode: str,
    out_dir: Path,
    cookies_path: str | None = None,
    on_progress: Callable[[float, int, int, float, int], None] | None = None,
) -> Path:
    """Download 100% max-quality media with Parallel V+A, aria2c->native, & #12 Cobalt fallback."""
    out_dir.mkdir(parents=True, exist_ok=True)
    out_tpl = str(out_dir / "mmtube_media.%(ext)s")
    result: Path | None = None
    last_err: Exception | None = None

    # #12 Direct Cobalt fallback when probe already fell back to oEmbed + Cobalt
    if probe.used_cobalt_fallback:
        cobalt_file = _download_youtube_cobalt_fallback(probe.url, mode, out_dir)
        if cobalt_file is not None:
            return cobalt_file
        raise RuntimeError("Download failed: #12 Cobalt fallback returned no file")

    # 1) Fast path: simultaneous Video + Audio download + lossless ffmpeg mux
    if (
        mode == "video"
        and PARALLEL_STREAMS
        and probe.choice is not None
        and not probe.choice.complete
        and probe.choice.video_id
        and probe.choice.audio_id
        and probe.choice.audio_id != "bestaudio"
    ):
        for use_cache, use_a2 in ((True, True), (True, False), (False, False)):
            try:
                result = _parallel_download_and_mux(
                    probe, out_dir, cookies_path, use_cached_json=use_cache,
                    on_progress=on_progress, use_aria2=use_a2,
                )
                break
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                logger.warning("Parallel V+A attempt (cache=%s, aria2=%s) failed: %s", use_cache, use_a2, exc)

    # 2) Standard yt-dlp path (audio mode, progressive video, or parallel fallback) with aria2c -> native retry
    if result is None:
        attempts = [(True, True), (True, False), (False, False)] if probe.info_json_path else [(False, True), (False, False)]
        for use_cache, use_a2 in attempts:
            cmd = _build_download_cmd(
                probe, mode, out_tpl, cookies_path,
                use_info_json=use_cache, use_aria2=use_a2,
            )
            try:
                result = _run_ytdlp_download(cmd, out_dir, "mmtube_media", on_progress=on_progress)
                break
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                logger.warning("yt-dlp attempt (cache=%s, aria2=%s) failed: %s", use_cache, use_a2, exc)

    if result is None and probe.platform == "YOUTUBE" and COBALT_API_URL:
        result = _download_youtube_cobalt_fallback(probe.url, mode, out_dir)

    if result is None:
        raise RuntimeError(f"Download failed: {last_err}")

    # 3) TikTok post-download quality upgrades (silent-audio fix + TikWM HD/Original Music)
    if probe.platform == "TIKTOK":
        if mode == "audio":
            result = _try_tikwm_audio_upgrade(probe.url, out_dir, result)
        else:
            result = _fix_tiktok_silent_video(probe, result, out_dir, cookies_path)
            if USE_TIKWM_FALLBACK:
                cur_h, cur_br = _probe_video_stats(result)
                cur_wm = probe.choice.watermark_only if probe.choice else False
                hd_path = _try_tikwm_hd_upgrade(probe.url, out_dir, cur_h, cur_br, cur_wm)
                if hd_path is not None:
                    result.unlink(missing_ok=True)
                    result = hd_path

    return result
