"""MMTube On-Demand Downloader — Absolute Theoretical Ceiling (YT/FB/TT) + Max Download Speed (2026)."""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

logger = logging.getLogger("mmtube.downloader")

YTDLP_BIN = os.environ.get("YTDLP_BIN", "yt-dlp")
YT_PROXY = os.environ.get("MMTube_YT_PROXY", "").strip()
TT_PROXY = os.environ.get("MMTube_TT_PROXY", "").strip()
FB_PROXY = os.environ.get("MMTube_FB_PROXY", "").strip()
NO_WATERMARK = os.environ.get("MMTube_NO_WATERMARK", "1") != "0"
WATERMARK_POLICY = os.environ.get("MMTube_WATERMARK_POLICY", "strict").lower()
TIKTOK_PROFILE = int(os.environ.get("MMTube_TIKTOK_PROFILE", "0") or 0)
FRAGMENTS = max(1, int(os.environ.get("YTDLP_FRAGMENTS", "32") or 32))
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
    if not match:
        return None
    return match.group(0).rstrip(_TRIM_CHARS)


def detect_platform(url: str) -> str | None:
    host = (urlparse(url).hostname or "").lower()
    if (
        host == "youtu.be"
        or host == "youtube.com"
        or host.endswith(".youtube.com")
        or host == "youtube-nocookie.com"
        or host.endswith(".youtube-nocookie.com")
    ):
        return "YOUTUBE"
    if (
        host == "fb.watch"
        or host == "fb.me"
        or host == "fb.com"
        or host.endswith(".fb.com")
        or host == "facebook.com"
        or host.endswith(".facebook.com")
    ):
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
    if detect_platform(candidate) is None:
        return None
    return candidate


def _decode_cookies_env(env_file: str, env_b64: str, tmp_name: str) -> str | None:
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
        return str(tmp)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to load %s: %s", env_b64, exc)
        return None


def prepare_cookies_file(platform: str | None = None) -> str | None:
    """Load strictly platform-isolated cookies (never leaks YT cookies to FB or TikTok)."""
    if platform == "FACEBOOK":
        return _decode_cookies_env(
            "MMTube_FB_COOKIES_FILE", "MMTube_FB_COOKIES_B64", "mmtube_fb_cookies.txt"
        )
    if platform == "TIKTOK":
        return _decode_cookies_env(
            "MMTube_TT_COOKIES_FILE", "MMTube_TT_COOKIES_B64", "mmtube_tt_cookies.txt"
        )
    return _decode_cookies_env(
        "MMTube_COOKIES_FILE", "MMTube_COOKIES_B64", "mmtube_cookies.txt"
    )


def _proxy_options(url: str) -> list[str]:
    plat = detect_platform(url)
    proxy_map = {"YOUTUBE": YT_PROXY, "TIKTOK": TT_PROXY, "FACEBOOK": FB_PROXY}
    px = proxy_map.get(plat or "", "")
    return ["--proxy", px] if px else []


def _cookie_options(cookies_path: str | None) -> list[str]:
    if cookies_path and os.path.isfile(cookies_path):
        return ["--cookies", cookies_path]
    return []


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
        if has_cookies:
            # Expose ALL adaptive formats: 8K/4K HDR, 1080p Premium (356/616/712/721),
            # web_creator Premium streams, and YT Music Premium 256kbps Opus (774) / AAC (141)
            return ejs_args + [
                "--extractor-args",
                "youtube:player_client=default,web_safari,web_music,web_creator,mweb,web_embedded,-tv_downgraded;formats=duplicate",
            ] + pot_args
        return ejs_args + [
            "--extractor-args",
            "youtube:player_client=android_vr,web_safari,mweb,web;formats=duplicate",
        ] + pot_args
    if platform == "FACEBOOK":
        return ["--impersonate", "chrome"] if impersonate else []
    if platform == "TIKTOK":
        imp = ["--impersonate", "chrome"] if impersonate else []
        if tiktok_profile == 1:
            return imp + [
                "--extractor-args",
                "tiktok:api_hostname=api22-normal-c-alisg.tiktokv.com",
            ]
        if tiktok_profile == 2:
            return imp + [
                "--extractor-args",
                "tiktok:app_name=trill;app_version=34.1.2;aid=1180",
            ]
        if tiktok_profile == 3:
            return imp + [
                "--extractor-args",
                "tiktok:app_name=musical_ly;app_version=35.1.3;aid=1233",
            ]
        return imp
    return []


def _dynamic_sort_spec() -> str:
    """Build yt-dlp -S fallback sort spec matching PREFER_CODEC."""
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
    return any(
        tag in note
        for tag in ("dubbed", "auto-dubbed", "descriptive", "audio description")
    )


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
    if "vp9.2" in vcodec or ".10." in vcodec or "10bit" in note:
        return 10
    return 8


def _is_progressive(fmt: dict) -> bool:
    return (
        (fmt.get("vcodec") or "none") != "none"
        and (fmt.get("acodec") or "none") != "none"
    )


def _is_fragmented(fmt: dict) -> bool:
    proto = str(fmt.get("protocol") or "").lower()
    if "m3u8" in proto or "dash" in proto or "f4m" in proto or "ism" in proto:
        return True
    return bool(fmt.get("fragments"))


def _effective_bitrate(fmt: dict, duration: int) -> float:
    br = float(fmt.get("vbr") or fmt.get("tbr") or 0.0)
    if br <= 0:
        size = fmt.get("filesize") or fmt.get("filesize_approx") or 0
        if size:
            if duration > 0:
                br = float(size) * 8.0 / max(1, duration) / 1000.0
            else:
                br = float(size) / 120_000.0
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
    """Perceptual compression efficiency multiplier for true max-fidelity ('max') mode."""
    vc = vcodec.lower()
    if vc.startswith("av01"):
        return 1.25
    if vc.startswith(("vp9", "vp09", "hev1", "hvc1", "hevc", "h265", "bytevc1")):
        return 1.10
    if vc.startswith(("avc", "h264")):
        return 1.00
    return 0.90


def _video_codec_rank(vcodec: str) -> int:
    """Rank codecs when a specific device profile is requested (never downgrading resolution)."""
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
    """Absolute ceiling audio ranking: Original > Non-DRC > Codec-Weighted Bitrate > Channels > Sample Rate."""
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
    """Absolute ceiling resolution ranking: No-WM > Exact Resolution > HDR/10bit > FPS > Premium > True Fidelity."""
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
    # Includes all 2026 YouTube Premium Enhanced Bitrate video IDs: 356, 616, 712, 721
    premium_tag = 1 if (
        "premium" in note
        or "original" in note
        or "source" in note
        or "no_ratelimit" in fid
        or fid in ("616", "356", "712", "721")
    ) else 0
    hd_tag = 1 if ("hd" in fid or "hd" in note) else 0

    if platform == "TIKTOK":
        return (
            not_wm,
            short_side,
            pixels,
            fps_tier,
            premium_tag,
            hd_tag,
            perceptual_br,
            round(br, 2),
            codec_rank,
        )

    if PREFER_CODEC == "max":
        # Pure maximum visual fidelity: never let a fixed codec preference beat a much higher-bitrate stream
        return (
            not_wm,
            short_side,
            pixels,
            hdr_val,
            ten_bit,
            fps_tier,
            premium_tag,
            hd_tag,
            perceptual_br,
            codec_rank,
            round(br, 2),
        )

    return (
        not_wm,
        short_side,
        pixels,
        hdr_val,
        ten_bit,
        fps_tier,
        premium_tag,
        hd_tag,
        codec_rank,
        perceptual_br,
        round(br, 2),
    )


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
    tiktok_fallback_h264_id: str = ""


def choose_best_formats(
    formats: list[dict],
    duration: int,
    platform: str = "YOUTUBE",
) -> FormatChoice | None:
    all_v = [
        f for f in formats
        if (f.get("vcodec") or "none") != "none" and int(f.get("height") or 0) > 0
    ]
    if not all_v:
        return None

    clean_v = [f for f in all_v if not _is_watermarked(f)]
    if not NO_WATERMARK or WATERMARK_POLICY == "quality" or not clean_v:
        pool = all_v
    else:
        pool = clean_v

    ranked = sorted(
        pool,
        key=lambda f: _video_sort_key(f, duration, platform),
        reverse=True,
    )
    primary = ranked[0]
    chosen_wm = _is_watermarked(primary)

    # Best audio-only stream (YouTube DASH Opus 774/251, AAC 141/140, 5.1 328/380, Facebook DASH M4A/Opus)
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
        # Progressive-only platforms (e.g., TikTok No-Watermark audio extraction)
        prog_with_audio = [
            f for f in pool
            if _is_progressive(f)
            and not (
                platform == "TIKTOK"
                and "bytevc1" in str(f.get("vcodec") or "").lower()
            )
        ]
        if not prog_with_audio:
            prog_with_audio = [f for f in pool if _is_progressive(f)]
        best_prog_a = max(
            prog_with_audio,
            key=lambda f: (
                _audio_sort_key(f),
                _effective_bitrate(f, duration),
            ),
            default=None,
        )
        if best_prog_a and best_prog_a.get("format_id"):
            audio_id = str(best_prog_a["format_id"])
            audio_spec = f"{audio_id}/bestaudio/best"
            acodec = str(best_prog_a.get("acodec") or "")
            a_br = int(round(float(best_prog_a.get("abr") or best_prog_a.get("tbr") or 0)))
        else:
            audio_id = "bestaudio"
            audio_spec = "bestaudio/best"
            acodec = str(primary.get("acodec") or "")
            a_br = int(round(float(primary.get("abr") or 0)))

    # TikTok 2026 bytevc1 silent-video lossless audio-mux source (best clean H.264 with audio)
    tt_h264_fallback = ""
    if platform == "TIKTOK":
        h264_candidates = [
            f for f in pool
            if _is_progressive(f)
            and str(f.get("vcodec") or "").lower().startswith(("avc", "h264"))
        ]
        if h264_candidates:
            best_h264 = max(
                h264_candidates,
                key=lambda f: _video_sort_key(f, duration, platform),
            )
            tt_h264_fallback = str(best_h264.get("format_id") or "")

    pid = str(primary.get("format_id"))
    p_h = int(primary.get("height") or 0)
    p_w = int(primary.get("width") or 0)
    display_h = min(p_w, p_h) if (p_w > 0 and p_h > 0) else p_h
    p_vc = str(primary.get("vcodec") or "")
    p_hdr = _is_hdr(primary)
    v_br = int(round(_effective_bitrate(primary, duration)))

    if _is_progressive(primary):
        spec = pid
        complete = True
        frag = _is_fragmented(primary)
        final_ac = str(primary.get("acodec") or acodec)
    else:
        spec = f"{pid}+{audio_id}/bestvideo+bestaudio/best"
        complete = False
        frag = _is_fragmented(primary) or (bool(best_a) and _is_fragmented(best_a))
        final_ac = acodec

    return FormatChoice(
        format_spec=spec,
        height=display_h,
        fps=int(round(float(primary.get("fps") or 0))),
        complete=complete,
        watermark_only=chosen_wm,
        audio_id=audio_id,
        audio_spec=audio_spec,
        vcodec=p_vc,
        acodec=final_ac,
        is_hdr=p_hdr,
        is_fragmented=frag,
        audio_bitrate_kbps=a_br,
        video_bitrate_kbps=v_br,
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


def _run_single_probe(
    url: str,
    platform: str,
    label: str,
    profile: int,
    ck: str | None,
    use_px: bool,
    t_sec: int,
    remote_ejs: bool = False,
    impersonate: bool = False,
) -> tuple[str, dict | None, str, FormatChoice | None, bool, bool, int, bool, bool, str]:
    px_args = _proxy_options(url) if use_px else []
    cmd = (
        [
            YTDLP_BIN,
            "--dump-json",
            "--no-playlist",
            "--no-warnings",
            "--no-update",
            "--no-check-formats",
            "--socket-timeout", "15",
            "--retries", "2",
            "--extractor-retries", "2",
        ]
        + px_args
        + _cookie_options(ck)
        + _extractor_args(
            url,
            profile,
            has_cookies=bool(ck),
            remote_ejs=remote_ejs,
            impersonate=impersonate,
        )
        + [url]
    )
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=t_sec)
    except subprocess.TimeoutExpired:
        return (label, None, "", None, bool(ck), use_px, profile, remote_ejs, impersonate, f"{label}: timed out after {t_sec}s")
    if proc.returncode == 0 and proc.stdout.strip
