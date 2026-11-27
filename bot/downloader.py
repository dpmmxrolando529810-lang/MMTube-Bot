"""MMTube On-Demand Downloader (FormatPicker + Cookies + EJS + WARP + Live Progress)."""
from __future__ import annotations

import base64
import json
import logging
import os
import re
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


def prepare_cookies_file() -> str | None:
    direct = os.environ.get("MMTube_COOKIES_FILE", "").strip()
    if direct and os.path.isfile(direct):
        return direct
    val = os.environ.get("MMTube_COOKIES_B64", "").strip()
    if not val:
        return None
    tmp = Path(tempfile.gettempdir()) / "mmtube_cookies.txt"
    try:
        if "\t" in val or val.startswith("#"):
            tmp.write_text(val + "\n", encoding="utf-8")
        else:
            tmp.write_bytes(base64.b64decode(val))
        tmp.chmod(0o600)
        return str(tmp)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to load MMTube_COOKIES_B64: %s", exc)
        return None


def _proxy_options(url: str) -> list[str]:
    """Feature #82: Per-platform proxy switcher (YT / TikTok / Facebook)."""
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
        if has_cookies:
            return [
                "--remote-components", "ejs:github",
                "--extractor-args",
                "youtube:player_client=default,web_safari,web_embedded,-tv,-tv_downgraded;formats=duplicate",
            ]
        return [
            "--remote-components", "ejs:github",
            "--extractor-args",
            "youtube:player_client=android_vr,web_safari,web;formats=duplicate",
        ]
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
    return "watermark" in note or "wmk" in fid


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


def score_format(fmt: dict, duration: int) -> float:
    height = int(fmt.get("height") or 0)
    if height <= 0 or (fmt.get("vcodec") or "none") == "none":
        return -1.0

    bitrate = float(fmt.get("tbr") or fmt.get("vbr") or 0.0)
    if bitrate <= 0:
        size = fmt.get("filesize") or fmt.get("filesize_approx") or 0
        if size:
            if duration > 0:
                bitrate = float(size) * 8.0 / max(1, duration) / 1000.0
            else:
                bitrate = float(size) / 120_000.0
    if bitrate <= 0:
        return -1.0

    width = int(fmt.get("width") or 0)
    pixels = float(width * height) if width > 0 else float(height * height) * 1.78
    per_pixel = bitrate * 1000.0 / pixels

    fps = float(fmt.get("fps") or 0)
    fps_bonus = 1.18 if fps >= 50 else (1.06 if fps >= 30 else 1.0)

    hdr = _is_hdr(fmt)
    hdr_bonus = (1.22 if HDR_SUPPORTED else 0.94) if hdr else 1.0

    vcodec = (fmt.get("vcodec") or "").lower()
    if vcodec.startswith("av01"):
        codec_bonus = 1.08
    elif vcodec.startswith("vp9"):
        codec_bonus = 1.05
    elif vcodec.startswith(("avc", "h264")):
        codec_bonus = 0.99
    else:
        codec_bonus = 1.0

    ten_bit = 1.06 if (not hdr and _bit_depth(fmt) >= 10) else 1.0
    wm_bonus = 0.25 if _is_watermarked(fmt) else 1.0

    fid = (fmt.get("format_id") or "").lower()
    note = (fmt.get("format_note") or "").lower()
    rl_bonus = 1.08 if ("no_ratelimit" in fid or "no ratelimit" in note) else 1.0
    hd_bonus = 1.05 if ("hd" in fid or "hd" in note) else 1.0
    src_bonus = 1.06 if ("original" in note or "source" in note) else 1.0

    closeness = 1.0 / (1.0 + abs(per_pixel - 0.16) / 0.16)
    bpp = (0.85 + 0.15 * closeness) * (0.82 if per_pixel > 0.5 else 1.0)
    h_factor = 1.0 + min(height, 4320) / 9000.0

    return (
        (bitrate + per_pixel * 90.0)
        * fps_bonus
        * hdr_bonus
        * codec_bonus
        * ten_bit
        * wm_bonus
        * rl_bonus
        * hd_bonus
        * src_bonus
        * bpp
        * h_factor
    )


@dataclass
class FormatChoice:
    format_spec: str
    height: int
    fps: int
    complete: bool
    watermark_only: bool
    audio_id: str


def choose_best_formats(formats: list[dict], duration: int) -> FormatChoice | None:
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

    ranked = sorted(pool, key=lambda f: score_format(f, duration), reverse=True)
    primary = ranked[0]
    chosen_wm = _is_watermarked(primary)

    audios = [
        f for f in formats
        if (f.get("acodec") or "none") != "none"
        and (f.get("vcodec") or "none") == "none"
    ]
    best_a = max(
        audios,
        key=lambda f: (float(f.get("abr") or 0), float(f.get("tbr") or 0)),
        default=None,
    )
    audio_id = str(best_a["format_id"]) if best_a and best_a.get("format_id") else "bestaudio"

    p_tbr = float(primary.get("tbr") or 0)
    a_tbr = float((best_a or {}).get("tbr") or (best_a or {}).get("abr") or 0)
    comb = p_tbr + a_tbr
    p_h = int(primary.get("height") or 0)

    progs = [
        f for f in pool
        if _is_progressive(f)
        and str(f.get("protocol") or "").startswith("http")
        and "dash" not in str(f.get("protocol") or "")
        and "m3u8" not in str(f.get("protocol") or "")
        and int(f.get("height") or 0) >= p_h * 0.9
        and (comb <= 0 or float(f.get("tbr") or 0) >= comb * 0.85)
    ]
    if progs:
        best_p = max(progs, key=lambda f: float(f.get("tbr") or 0))
        return FormatChoice(
            format_spec=str(best_p.get("format_id")),
            height=int(best_p.get("height") or 0),
            fps=int(best_p.get("fps") or 0),
            complete=True,
            watermark_only=chosen_wm,
            audio_id=audio_id,
        )

    pid = str(primary.get("format_id"))
    if _is_progressive(primary):
        spec = pid
        complete = True
    else:
        spec = f"{pid}+{audio_id}/bestvideo+bestaudio/best"
        complete = False

    return FormatChoice(
        format_spec=spec,
        height=p_h,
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
    used_cookies: bool = False
    used_proxy: bool = False


def probe_media(url: str, cookies_path: str | None = None) -> ProbeInfo:
    platform = detect_platform(url) or "YOUTUBE"
    attempts: list[tuple[str, int, str | None, bool, int]] = []
    if platform == "TIKTOK":
        for p in dict.fromkeys([TIKTOK_PROFILE, 1, 2]):
            attempts.append((f"tiktok-p{p}", p, None, False, 45))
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
    info = None
    used_ck = False
    used_px = False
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
            info = json.loads(proc.stdout.splitlines()[0])
            used_ck = bool(ck)
            used_px = use_px
            break
        err_tail = (proc.stderr or "probe failed").strip().splitlines()
        err_line = err_tail[-1][:220] if err_tail else "probe failed"
        errors.append(f"{label}: {err_line}")

    if info is None:
        real_errs = [e for e in errors if "timed out" not in e]
        summary = real_errs[0] if real_errs else (errors[0] if errors else "unknown error")
        raise RuntimeError(f"Metadata error: {summary}")

    duration = int(info.get("duration") or 0)
    choice = choose_best_formats(info.get("formats") or [], duration)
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
    )


def _safe_float(val: str) -> float:
    try:
        cleaned = val.strip().replace("%", "")
        if not cleaned or cleaned.upper() in ("NA", "NONE", "N/A"):
            return 0.0
        return float(cleaned)
    except ValueError:
        return 0.0


def download_media(
    probe: ProbeInfo,
    mode: str,
    out_dir: Path,
    cookies_path: str | None = None,
    on_progress: Callable[[float, int, int, float, int], None] | None = None,
) -> Path:
    """Download max quality media with live progress callback."""
    out_dir.mkdir(parents=True, exist_ok=True)
    out_template = str(out_dir / "mmtube_media.%(ext)s")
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

    cmd = (
        [
            YTDLP_BIN,
            "--no-playlist",
            "--no-warnings",
            "--no-update",
            "--no-part",
            "--newline",
            "--progress",
            "--progress-template", prog_tpl,
            "--concurrent-fragments", str(FRAGMENTS),
            "-N", str(FRAGMENTS),
            "--http-chunk-size", f"{CHUNK_MB}M",
            "--buffer-size", "256K",
            "--socket-timeout", "25",
            "--fragment-retries", "30",
            "--retries", "10",
        ]
        + px_args
        + _cookie_options(ck)
        + _extractor_args(probe.url, has_cookies=bool(ck))
        + ["-o", out_template]
    )

    if mode == "audio":
        aid = probe.choice.audio_id if probe.choice else "bestaudio"
        cmd += [
            "-f", f"{aid}/bestaudio/best",
            "-x",
            "--audio-format", "best",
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
                if now - last_emit >= 2.5:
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

    skip_ext = (".jpg", ".jpeg", ".png", ".webp", ".part", ".ytdl")
    files = [
        p for p in out_dir.glob("mmtube_media.*")
        if p.is_file() and p.suffix.lower() not in skip_ext
    ]
    files.sort(key=lambda p: p.stat().st_size, reverse=True)
    if not files:
        raise RuntimeError("No output file produced.")
    if files[0].stat().st_size == 0:
        raise RuntimeError("Downloaded file is empty.")
    return files[0]
