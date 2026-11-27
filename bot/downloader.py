"""MMTube On-Demand Downloader — 100% port of Android FormatPicker.kt, ExtractorArgs.kt & UrlUtils.kt.

Supports YouTube, TikTok (No Watermark), and Facebook at real maximum quality
with multi-fragment maximum download speed and stream-copy merging.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

logger = logging.getLogger("mmtube.downloader")

YTDLP_BIN = os.environ.get("YTDLP_BIN", "yt-dlp")
NO_WATERMARK = os.environ.get("MMTube_NO_WATERMARK", "1") != "0"
WATERMARK_POLICY = os.environ.get("MMTube_WATERMARK_POLICY", "strict").lower()
TIKTOK_PROFILE = int(os.environ.get("MMTube_TIKTOK_PROFILE", "0") or 0)
FRAGMENTS = max(1, int(os.environ.get("YTDLP_FRAGMENTS", "24") or 24))
CHUNK_MB = max(1, int(os.environ.get("YTDLP_CHUNK_MB", "4") or 4))
HDR_SUPPORTED = os.environ.get("MMTube_HDR", "1") != "0"

_URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>\"']+", re.IGNORECASE)
_TRIM_CHARS = ".,;:!)]}\"'`"


def extract_url(text: str | None) -> str | None:
    if not text or not text.strip():
        return None
    match = _URL_RE.search(text.strip())
    if not match:
        return None
    return match.group(0).rstrip(_TRIM_CHARS)


def normalize_url(raw: str | None) -> str | None:
    """Port of UrlUtils.normalize + platform allowlist (YouTube, TikTok, Facebook)."""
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


def detect_platform(url: str) -> str | None:
    """Port of UrlUtils.detectPlatform — accepts all mobile & short domains."""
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


def prepare_cookies_file() -> str | None:
    """Load cookies from MMTube_COOKIES_FILE or base64 secret MMTube_COOKIES_B64."""
    direct_path = os.environ.get("MMTube_COOKIES_FILE", "").strip()
    if direct_path and os.path.isfile(direct_path):
        return direct_path
    b64 = os.environ.get("MMTube_COOKIES_B64", "").strip()
    if not b64:
        return None
    try:
        raw = base64.b64decode(b64)
        tmp = Path(tempfile.gettempdir()) / "mmtube_cookies.txt"
        tmp.write_bytes(raw)
        tmp.chmod(0o600)
        return str(tmp)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to decode MMTube_COOKIES_B64: %s", exc)
        return None


def _cookie_options(cookies_path: str | None) -> list[str]:
    if cookies_path and os.path.isfile(cookies_path):
        return ["--cookies", cookies_path]
    return []


def _extractor_args(url: str, tiktok_profile: int = TIKTOK_PROFILE) -> list[str]:
    """Port of ExtractorArgs.kt."""
    platform = detect_platform(url)
    if platform == "YOUTUBE":
        return [
            "--extractor-args",
            "youtube:player_client=android,ios,tv,web_safari,mweb;formats=duplicate",
        ]
    if platform == "TIKTOK":
        if tiktok_profile == 1:
            return ["--extractor-args", "tiktok:api_hostname=api22-normal-c-alisg.tiktokv.com"]
        if tiktok_profile == 2:
            return [
                "--extractor-args",
                "tiktok:app_name=trill;app_version=34.1.2;manifest_app_version=2023401020;aid=1180",
            ]
    return []


def _is_watermarked(fmt: dict) -> bool:
    note = (fmt.get("format_note") or "").lower()
    fid = (fmt.get("format_id") or "").lower()
    return "watermark" in note or "wmk" in fid


def _is_hdr(fmt: dict) -> bool:
    dr = (fmt.get("dynamic_range") or "").upper()
    if dr and dr != "SDR":
        return True
    note = (fmt.get("format_note") or "").upper()
    return "HDR" in note or "HLG" in note or "PQ" in note


def _bit_depth(fmt: dict) -> int:
    vcodec = (fmt.get("vcodec") or "").lower()
    if "vp9.2" in vcodec or ".10." in vcodec or "10bit" in (fmt.get("format_note") or "").lower():
        return 10
    return 8


def _is_progressive(fmt: dict) -> bool:
    return (
        (fmt.get("vcodec") or "none") != "none"
        and (fmt.get("acodec") or "none") != "none"
    )


def score_format(fmt: dict, duration: int, hdr_supported: bool = HDR_SUPPORTED) -> float:
    """100% port of FormatPicker.score() from Android app."""
    height = int(fmt.get("height") or 0)
    if height <= 0 or (fmt.get("vcodec") or "none") == "none":
        return -1.0

    bitrate = float(fmt.get("tbr") or fmt.get("vbr") or 0.0)
    if bitrate <= 0:
        size = fmt.get("filesize") or fmt.get("filesize_approx") or 0
        if size:
            bitrate = (float(size) * 8.0 / max(1, duration) / 1000.0) if duration > 0 else (float(size) / 120_000.0)
    if bitrate <= 0:
        return -1.0

    width = int(fmt.get("width") or 0)
    pixels = float(width * height) if width > 0 else float(height * height) * 1.78
    per_pixel = bitrate * 1000.0 / pixels

    fps = float(fmt.get("fps") or 0)
    fps_bonus = 1.18 if fps >= 50 else (1.06 if fps >= 30 else 1.0)

    hdr = _is_hdr(fmt)
    hdr_bonus = (1.22 if hdr_supported else 0.94) if hdr else 1.0

    vcodec = (fmt.get("vcodec") or "").lower()
    if vcodec.startswith("av01"):
        codec_bonus = 1.08
    elif vcodec.startswith("vp9"):
        codec_bonus = 1.05
    elif vcodec.startswith(("avc", "h264")):
        codec_bonus = 0.99
    else:
        codec_bonus = 1.0

    ten_bit_bonus = 1.06 if (not hdr and _bit_depth(fmt) >= 10) else 1.0
    watermark_bonus = 0.25 if _is_watermarked(fmt) else 1.0

    fid = (fmt.get("format_id") or "").lower()
    note = (fmt.get("format_note") or "").lower()
    no_ratelimit_bonus = 1.08 if ("no_ratelimit" in fid or "no ratelimit" in note) else 1.0
    hd_bonus = 1.05 if ("hd" in fid or "hd" in note) else 1.0
    source_bonus = 1.06 if ("original" in note or "source" in note) else 1.0

    closeness = 1.0 / (1.0 + abs(per_pixel - 0.16) / 0.16)
    bpp_factor = (0.85 + 0.15 * closeness) * (0.82 if per_pixel > 0.5 else 1.0)
    height_factor = 1.0 + min(height, 4320) / 9000.0

    return (
        (bitrate + per_pixel * 90.0)
        * fps_bonus
        * hdr_bonus
        * codec_bonus
        * ten_bit_bonus
        * watermark_bonus
        * no_ratelimit_bonus
        * hd_bonus
        * source_bonus
        * bpp_factor
        * height_factor
    )


@dataclass
class FormatChoice:
    format_spec: str
    height: int
    fps: int
    complete: bool
    watermark_only: bool
    audio_id: str


def choose_best_formats(
    formats: list[dict],
    duration: int,
    no_watermark: bool = NO_WATERMARK,
    watermark_policy: str = WATERMARK_POLICY,
) -> FormatChoice | None:
    """100% port of FormatPicker.choose() including progressive fast-path."""
    all_videos = [
        f for f in formats
        if (f.get("vcodec") or "none") != "none" and int(f.get("height") or 0) > 0
    ]
    if not all_videos:
        return None

    clean_videos = [f for f in all_videos if not _is_watermarked(f)]
    watermarked_videos = [f for f in all_videos if _is_watermarked(f)]

    best_clean = max(clean_videos, key=lambda f: score_format(f, duration), default=None)
    best_wm = max(watermarked_videos, key=lambda f: score_format(f, duration), default=None)

    clean_tbr = float((best_clean or {}).get("tbr") or 0)
    wm_tbr = float((best_wm or {}).get("tbr") or 0)
    clean_much_worse = bool(best_clean and best_wm and clean_tbr > 0 and wm_tbr > 0 and clean_tbr < wm_tbr * 0.7)

    if not no_watermark or watermark_policy == "quality":
        pool = all_videos
    elif not clean_videos:
        pool = all_videos
    elif watermark_policy == "balanced" and clean_much_worse:
        pool = watermarked_videos
    else:
        pool = clean_videos

    ranked = sorted(pool, key=lambda f: score_format(f, duration), reverse=True)
    primary = ranked[0]
    chosen_wm = _is_watermarked(primary)

    audios = [
        f for f in formats
        if (f.get("acodec") or "none") != "none" and (f.get("vcodec") or "none") == "none"
    ]
    best_audio = max(audios, key=lambda f: (float(f.get("abr") or 0), float(f.get("tbr") or 0)), default=None)
    audio_id = str(best_audio.get("format_id")) if best_audio and best_audio.get("format_id") else "bestaudio"

    primary_tbr = float(primary.get("tbr") or 0)
    audio_tbr = float((best_audio or {}).get("tbr") or (best_audio or {}).get("abr") or 0)
    combined_tbr = primary_tbr + audio_tbr
    primary_height = int(primary.get("height") or 0)

    progressive_candidates = [
        f for f in pool
        if _is_progressive(f)
        and str(f.get("protocol") or "").startswith("http")
        and "dash" not in str(f.get("protocol") or "")
        and "m3u8" not in str(f.get("protocol") or "")
        and int(f.get("height") or 0) >= primary_height * 0.9
        and (combined_tbr <= 0 or float(f.get("tbr") or 0) >= combined_tbr * 0.85)
    ]
    if progressive_candidates:
        best_prog = max(progressive_candidates, key=lambda f: float(f.get("tbr") or 0))
        return FormatChoice(
            format_spec=str(best_prog.get("format_id")),
            height=int(best_prog.get("height") or 0),
            fps=int(best_prog.get("fps") or 0),
            complete=True,
            watermark_only=chosen_wm,
            audio_id=audio_id,
        )

    primary_id = str(primary.get("format_id"))
    if _is_progressive(primary):
        spec = primary_id
        complete = True
    else:
        spec = f"{primary_id}+{audio_id}/bestvideo+bestaudio/best"
        complete = False

    return FormatChoice(
        format_spec=spec,
        height=primary_height,
        fps=int(primary.get("fps") or 0),
        complete=complete,
        watermark_only=chosen_wm,
        audio_id=audio_id,
    )


@dataclass
class ProbeInfo:
    url: str
    title: str
    uploader: str
    duration: int
    platform: str
    choice: FormatChoice | None


def probe_media(url: str, cookies_path: str | None = None, timeout: int = 60) -> ProbeInfo:
    """Inspect URL metadata and run app-equivalent format selection."""
    platform = detect_platform(url) or "YOUTUBE"
    profiles_to_try = [TIKTOK_PROFILE, 1, 2] if platform == "TIKTOK" else [0]
    seen: list[int] = []
    for p in profiles_to_try:
        if p not in seen:
            seen.append(p)

    last_err = "unknown error"
    info = None
    for profile in seen:
        cmd = (
            [
                YTDLP_BIN,
                "--dump-json",
                "--no-playlist",
                "--no-warnings",
                "--no-update",
                "--no-check-formats",
                "--socket-timeout", "20",
                "--retries", "3",
                "--extractor-retries", "3",
            ]
            + _cookie_options(cookies_path)
            + _extractor_args(url, profile)
            + [url]
        )
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if proc.returncode == 0 and proc.stdout.strip():
            info = json.loads(proc.stdout.splitlines()[0])
            break
        last_err = (proc.stderr or "probe failed").strip()[-350:]

    if info is None:
        raise RuntimeError(f"Metadata error: {last_err}")

    duration = int(info.get("duration") or 0)
    formats = info.get("formats") or []
    choice = choose_best_formats(formats, duration)

    return ProbeInfo(
        url=url,
        title=(info.get("title") or "MMTube Media")[:120],
        uploader=(info.get("uploader") or info.get("channel") or info.get("uploader_id") or "")[:60],
        duration=duration,
        platform=platform,
        choice=choice,
    )


def download_media(
    probe: ProbeInfo,
    mode: str,
    out_dir: Path,
    cookies_path: str | None = None,
) -> Path:
    """Download max quality video (stream copy) or 320k MP3 audio at max speed."""
    out_dir.mkdir(parents=True, exist_ok=True)
    out_template = str(out_dir / "mmtube_media.%(ext)s")

    cmd = (
        [
            YTDLP_BIN,
            "--no-playlist",
            "--no-warnings",
            "--no-update",
            "--no-part",
            "--newline",
            "--concurrent-fragments", str(FRAGMENTS),
            "-N", str(FRAGMENTS),
            "--http-chunk-size", f"{CHUNK_MB}M",
            "--buffer-size", "256K",
            "--socket-timeout", "25",
            "--fragment-retries", "30",
            "--retries", "10",
        ]
        + _cookie_options(cookies_path)
        + _extractor_args(probe.url)
        + ["-o", out_template]
    )

    if mode == "audio":
        audio_id = probe.choice.audio_id if probe.choice else "bestaudio"
        cmd += [
            "-f", f"{audio_id}/bestaudio/best",
            "-x",
            "--audio-format", "mp3",
            "--audio-quality", "0",
            "--embed-thumbnail",
            "--add-metadata",
        ]
    else:
        fmt = probe.choice.format_spec if probe.choice else "bestvideo+bestaudio/best"
        cmd += [
            "-f", fmt,
            "-S", "res:desc,fps:desc,tbr:desc",
            "--merge-output-format", "mp4",
            "--remux-video", "mp4",
            "--postprocessor-args", "Merger:-movflags +faststart",
        ]

    cmd.append(probe.url)
    logger.info("Running yt-dlp mode=%s platform=%s", mode, probe.platform)
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or "Download failed").strip()[-400:])

    candidates = [
        p for p in out_dir.glob("mmtube_media.*")
        if p.is_file() and p.suffix.lower() not in (".jpg", ".jpeg", ".png", ".webp", ".part", ".ytdl")
    ]
    candidates.sort(key=lambda p: p.stat().st_size, reverse=True)
    if not candidates:
        raise RuntimeError("Download finished but no output file was produced.")
    result = candidates[0]
    if result.stat().st_size == 0:
        raise RuntimeError("Downloaded file is empty.")
    return result
