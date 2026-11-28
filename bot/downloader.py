"""MMTube On-Demand Downloader — Absolute Ceiling Max Quality (YT/FB/TT) + Max Download Speed (2026)."""
from __future__ import annotations

import base64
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
FRAGMENTS = max(1, int(os.environ.get("YTDLP_FRAGMENTS", "48") or 48))
CHUNK_MB = max(1, int(os.environ.get("YTDLP_CHUNK_MB", "10") or 10))
_RAW_DEV_PROFILE = os.environ.get("MMTube_DEVICE_PROFILE", "").strip().lower()
_DEV_PARTS = _RAW_DEV_PROFILE.split(":") if ":" in _RAW_DEV_PROFILE else [_RAW_DEV_PROFILE, ""]
PREFER_CODEC = _DEV_PARTS[0] if _DEV_PARTS[0] in ("av1", "vp9", "hevc", "h264") else "vp9"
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
    """Load platform-specific cookies (supports optional Facebook cookies for 4K/HD DASH)."""
    if platform == "FACEBOOK":
        fb_ck = _decode_cookies_env(
            "MMTube_FB_COOKIES_FILE", "MMTube_FB_COOKIES_B64", "mmtube_fb_cookies.txt"
        )
        if fb_ck:
            return fb_ck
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
) -> list[str]:
    platform = detect_platform(url)
    if platform == "YOUTUBE":
        pot_args = ["--extractor-args", f"youtubepot-bgutilhttp:base_url={POT_BASE_URL}"] if POT_BASE_URL else []
        if has_cookies:
            # Expose ALL adaptive formats (8K/4K HDR, 1080p Premium 616/356, 256k Opus 774)
            return [
                "--remote-components", "ejs:github",
                "--extractor-args",
                "youtube:player_client=default,web_safari,mweb,web_embedded,-tv_downgraded;formats=duplicate",
            ] + pot_args
        return [
            "--remote-components", "ejs:github",
            "--extractor-args",
            "youtube:player_client=android_vr,web_safari,mweb,web;formats=duplicate",
        ] + pot_args
    if platform == "TIKTOK":
        if tiktok_profile == 1:
            return [
                "--extractor-args",
                "tiktok:api_hostname=api22-normal-c-alisg.tiktokv.com",
            ]
        if tiktok_profile == 2:
            return [
                "--extractor-args",
                "tiktok:app_name=trill;app_version=34.1.2;aid=1180",
            ]
    return []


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


def _video_codec_rank(vcodec: str) -> int:
    """Dynamically rank codecs based on auto-detected phone hardware (never downgrading resolution)."""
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
        "av1":  {"av1": 4, "vp9": 3, "hevc": 2, "h264": 1},
        "vp9":  {"vp9": 4, "hevc": 3, "h264": 2, "av1": 1},
        "hevc": {"hevc": 4, "h264": 3, "vp9": 2, "av1": 1},
        "h264": {"h264": 4, "hevc": 3, "vp9": 2, "av1": 1},
    }
    return order_map.get(PREFER_CODEC, order_map["vp9"]).get(key, 0)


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
    """Absolute ceiling resolution ranking: No-WM > Exact Resolution > HDR/10bit > FPS > Premium/Source > Codec/Bitrate."""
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

    fid = (fmt.get("format_id") or "").lower()
    note = (fmt.get("format_note") or "").lower()
    premium_tag = 1 if (
        "premium" in note
        or "original" in note
        or "source" in note
        or "no_ratelimit" in fid
        or fid in ("616", "356", "721")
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
            round(br, 2),
            codec_rank,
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

    # Best audio-only stream (YouTube DASH Opus 774/251, AAC 141/140, Facebook DASH M4A/Opus)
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
    info_json_path: str | None = None
def probe_media(
    url: str,
    cookies_path: str | None = None,
    cache_dir: Path | None = None,
) -> ProbeInfo:
    platform = detect_platform(url) or "YOUTUBE"
    attempts: list[tuple[str, int, str | None, bool, int]] = []
    if platform == "TIKTOK":
        for p in dict.fromkeys([TIKTOK_PROFILE, 1, 2]):
            attempts.append((f"tiktok-p{p}", p, None, False, 40))
    elif platform == "YOUTUBE":
        if cookies_path:
            attempts.append(("yt-direct-cookies", 0, cookies_path, False, 60))
        if YT_PROXY:
            attempts.append(("yt-warp", 0, None, True, 25))
        if not cookies_path:
            attempts.append(("yt-direct", 0, None, False, 45))
    else:
        attempts.append(("direct", 0, cookies_path, False, 45))

    errors: list[str] = []
    best_result: tuple[dict, str, FormatChoice | None, bool, bool, int] | None = None

    for label, profile, ck, use_px, t_sec in attempts:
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
            + _extractor_args(url, profile, has_cookies=bool(ck))
            + [url]
        )
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=t_sec)
        except subprocess.TimeoutExpired:
            errors.append(f"{label}: timed out after {t_sec}s")
            continue
        if proc.returncode == 0 and proc.stdout.strip():
            raw_json_line = proc.stdout.splitlines()[0]
            info = json.loads(raw_json_line)
            duration = int(info.get("duration") or 0)
            choice = choose_best_formats(info.get("formats") or [], duration, platform=platform)

            # For TikTok, if a profile returns <1080p or watermarked, keep probing other API profiles
            # to guarantee true 1080p Source HD No Watermark whenever TikTok exposes it.
            if best_result is None:
                best_result = (info, raw_json_line, choice, bool(ck), use_px, profile)
            elif platform == "TIKTOK" and choice is not None:
                prev_c = best_result[2]
                cur_rank = (
                    0 if choice.watermark_only else 1,
                    choice.height,
                    choice.fps,
                    choice.video_bitrate_kbps,
                )
                prev_rank = (
                    (0 if prev_c.watermark_only else 1, prev_c.height, prev_c.fps, prev_c.video_bitrate_kbps)
                    if prev_c
                    else (0, 0, 0, 0)
                )
                if cur_rank > prev_rank:
                    best_result = (info, raw_json_line, choice, bool(ck), use_px, profile)

            if platform != "TIKTOK":
                break
            if choice is not None and not choice.watermark_only and choice.height >= 1080:
                break
            continue

        err_tail = (proc.stderr or "probe failed").strip().splitlines()
        err_line = err_tail[-1][:220] if err_tail else "probe failed"
        errors.append(f"{label}: {err_line}")

    if best_result is None:
        real_errs = [e for e in errors if "timed out" not in e]
        summary = real_errs[0] if real_errs else (errors[0] if errors else "unknown error")
        raise RuntimeError(f"Metadata error: {summary}")

    info, raw_json_line, choice, used_ck, used_px, used_tt_profile = best_result

    info_json_path: str | None = None
    if cache_dir is not None and raw_json_line:
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            jp = cache_dir / "probe_info.json"
            jp.write_text(raw_json_line, encoding="utf-8")
            info_json_path = str(jp)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not cache probe_info.json: %s", exc)

    duration = int(info.get("duration") or 0)
    title = (info.get("title") or "MMTube Media")[:120]
    uploader = (
        info.get("uploader") or info.get("channel") or info.get("uploader_id") or ""
    )[:60]

    return ProbeInfo(
        url=url,
        title=title,
        uploader=uploader,
        duration=duration,
        platform=platform,
        choice=choice,
        used_cookies=used_ck,
        used_proxy=used_px,
        used_tiktok_profile=used_tt_profile,
        info_json_path=info_json_path,
    )


def _safe_float(val: str) -> float:
    try:
        cleaned = val.strip().replace("%", "")
        if not cleaned or cleaned.upper() in ("NA", "NONE", "N/A"):
            return 0.0
        return float(cleaned)
    except ValueError:
        return 0.0


def _file_has_audio(path: Path) -> bool:
    try:
        out = subprocess.check_output(
            [
                "ffprobe",
                "-v", "error",
                "-select_streams", "a",
                "-show_entries", "stream=codec_type",
                "-of", "csv=p=0",
                str(path),
            ],
            text=True,
            timeout=20,
        )
        return "audio" in out.lower()
    except Exception:  # noqa: BLE001
        return True


def _run_ytdlp_download(
    cmd: list[str],
    out_dir: Path,
    stem: str = "mmtube_media",
    on_progress: Callable[[float, int, int, float, int], None] | None = None,
) -> Path:
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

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
        err_msg = "\n".join(tail_lines[-6:]) or "Download failed"
        raise RuntimeError(err_msg[-400:])

    skip_ext = (".jpg", ".jpeg", ".png", ".webp", ".part", ".ytdl", ".json")
    files = [
        p for p in out_dir.glob(f"{stem}.*")
        if p.is_file() and p.suffix.lower() not in skip_ext
    ]
    files.sort(key=lambda p: p.stat().st_size, reverse=True)
    if not files:
        raise RuntimeError("No output file produced.")
    if files[0].stat().st_size == 0:
        raise RuntimeError("Downloaded file is empty.")
    return files[0]


def _build_download_cmd(
    probe: ProbeInfo,
    mode: str,
    out_template: str,
    cookies_path: str | None,
    use_info_json: bool = True,
    override_fmt: str | None = None,
) -> list[str]:
    ck = cookies_path if probe.used_cookies else None
    px_args = _proxy_options(probe.url) if probe.used_proxy else []

    prog_tpl = (
        "download:PROG|"
        "%(progress._percent_str)s|"
        "%(progress.downloaded_bytes)s|"
        "%(progress.total_bytes)s|"
        "%(progress.total_bytes_estimate)s|"
        "%(progress.speed)s|"
        "%(progress.eta)s"
    )

    cmd = [
        YTDLP_BIN,
        "--no-playlist",
        "--no-warnings",
        "--no-update",
        "--no-part",
        "--newline",
        "--progress",
        "--progress-template", prog_tpl,
        "--concurrent-fragments", str(FRAGMENTS),
        "--http-chunk-size", f"{CHUNK_MB}M",
        "--buffer-size", "1M",
        "--socket-timeout", "25",
        "--fragment-retries", "30",
        "--retries", "10",
    ]

    # Use aria2c 16-connection acceleration ONLY for non-fragmented direct HTTP streams
    # (safe against GHSA-vx4q-3cr2-7cg2 manifest bug & saturates TikTok/FB/HTTP bandwidth)
    is_frag = probe.choice.is_fragmented if probe.choice else True
    if USE_ARIA2 and not is_frag and not px_args and shutil.which("aria2c"):
        cmd += [
            "--downloader", "aria2c",
            "--downloader-args",
            "aria2c:-x 16 -s 16 -k 1M --min-split-size=1M --file-allocation=none --max-connection-per-server=16 --disable-ipv6=true --max-tries=5 --retry-wait=1",
        ]

    cmd += (
        px_args
        + _cookie_options(ck)
        + _extractor_args(
            probe.url,
            tiktok_profile=probe.used_tiktok_profile,
            has_cookies=bool(ck),
        )
        + ["-o", out_template]
    )

    if mode == "audio":
        aspec = override_fmt or (probe.choice.audio_spec if probe.choice else "bestaudio/best")
        cmd += [
            "-f", aspec,
            "-x",
            "--audio-format", "best",
            "--embed-thumbnail",
            "--convert-thumbnails", "jpg",
            "--add-metadata",
        ]
    else:
        fmt = override_fmt or (probe.choice.format_spec if probe.choice else "bestvideo+bestaudio/best")
        vc_low = (probe.choice.vcodec if probe.choice else "").lower()
        ac_low = (probe.choice.acodec if probe.choice else "").lower()
        # Smart lossless container: MKV for VP9+HDR (#7541) or vorbis/flac, MP4+faststart otherwise
        need_mkv = bool(
            (probe.choice and probe.choice.is_hdr and vc_low.startswith(("vp9", "vp09")))
            or any(k in ac_low for k in ("vorbis", "flac"))
        )
        container = "mkv" if need_mkv else "mp4"
        cmd += [
            "-f", fmt,
            "-S", "res,fps,hdr,vcodec:vp9.2:vp9:h265:h264:av01,acodec:opus:aac",
            "--merge-output-format", container,
        ]
        if container == "mp4":
            cmd += ["--postprocessor-args", "Merger:-movflags +faststart"]

    if use_info_json and probe.info_json_path and os.path.isfile(probe.info_json_path):
        cmd += ["--load-info-json", probe.info_json_path]
    else:
        cmd.append(probe.url)
    return cmd


def _lossless_mux_video_audio(video_path: Path, audio_src_path: Path, out_path: Path) -> Path:
    """Losslessly combine max-res video stream + clean original audio stream (zero re-encode)."""
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-i", str(video_path),
            "-i", str(audio_src_path),
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-c", "copy",
            "-movflags", "+faststart",
            str(out_path),
        ],
        capture_output=True,
        timeout=180,
        check=True,
    )
    return out_path


def download_media(
    probe: ProbeInfo,
    mode: str,
    out_dir: Path,
    cookies_path: str | None = None,
    on_progress: Callable[[float, int, int, float, int], None] | None = None,
) -> Path:
    """Download 100% real max quality media with zero re-extraction & lossless TikTok audio repair."""
    out_dir.mkdir(parents=True, exist_ok=True)
    out_template = str(out_dir / "mmtube_media.%(ext)s")

    use_cached_json = bool(probe.info_json_path and os.path.isfile(probe.info_json_path))
    cmd = _build_download_cmd(
        probe, mode, out_template, cookies_path, use_info_json=use_cached_json
    )
    try:
        result = _run_ytdlp_download(cmd, out_dir, on_progress=on_progress)
    except Exception:
        if not use_cached_json:
            raise
        for p in out_dir.glob("mmtube_media.*"):
            p.unlink(missing_ok=True)
        cmd_live = _build_download_cmd(
            probe, mode, out_template, cookies_path, use_info_json=False
        )
        result = _run_ytdlp_download(cmd_live, out_dir, on_progress=on_progress)

    # 2026 TikTok bytevc1 (HEVC) silent-video repair (#16950):
    # Keep the 100% max-res bytevc1 video AND losslessly mux clean H.264 audio into it!
    if (
        mode == "video"
        and probe.platform == "TIKTOK"
        and probe.choice
        and probe.choice.tiktok_fallback_h264_id
        and not _file_has_audio(result)
    ):
        logger.warning(
            "TikTok bytevc1 has no audio; muxing lossless audio from %s",
            probe.choice.tiktok_fallback_h264_id,
        )
        audio_tpl = str(out_dir / "mmtube_tt_audio.%(ext)s")
        cmd_aud = _build_download_cmd(
            probe,
            "video",
            audio_tpl,
            cookies_path,
            use_info_json=use_cached_json,
            override_fmt=probe.choice.tiktok_fallback_h264_id,
        )
        aud_src = _run_ytdlp_download(cmd_aud, out_dir, stem="mmtube_tt_audio")
        muxed = out_dir / "mmtube_media_muxed.mp4"
        try:
            _lossless_mux_video_audio(result, aud_src, muxed)
            if muxed.is_file() and muxed.stat().st_size > 0 and _file_has_audio(muxed):
                result.unlink(missing_ok=True)
                aud_src.unlink(missing_ok=True)
                return muxed
        except Exception as exc:  # noqa: BLE001
            logger.warning("Lossless mux failed (%s); returning clean H.264 file", exc)
        result.unlink(missing_ok=True)
        return aud_src

    return result
