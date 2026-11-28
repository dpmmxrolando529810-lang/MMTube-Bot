"""High-speed Telegram uploader — 2026 #1 wzgram (WarpCrypto Rust, 20.4 MB/s) + Telethon 16x3 Fallback."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import mmap
import os
import socket
import subprocess
import time
from pathlib import Path
from typing import Callable

import requests

logger = logging.getLogger("mmtube.upload")

MAX_MTPROTO_BYTES = 2000 * 1024 * 1024  # 2 GB Telegram Bot MTProto hard ceiling
MAX_BOT_API_BYTES = 48 * 1024 * 1024    # 48 MB safe standard Bot API fallback

try:
    import wzgram as _wzgram  # type: ignore[import-not-found]
    HAS_WZGRAM = True
except Exception:  # noqa: BLE001
    _wzgram = None
    HAS_WZGRAM = False

try:
    import cryptg as _cryptg  # type: ignore[import-not-found]
    HAS_CRYPTG = True
except Exception:  # noqa: BLE001
    _cryptg = None
    HAS_CRYPTG = False


def _tune_sender_socket(sender) -> None:
    """Enable TCP_NODELAY and 4 MB SO_SNDBUF on an MTProtoSender socket for max cross-DC throughput."""
    try:
        conn = getattr(sender, "_connection", None)
        writer = getattr(conn, "_writer", None) if conn else None
        sock = writer.get_extra_info("socket") if writer else None
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024 * 1024)
    except Exception:  # noqa: BLE001
        pass


def probe_video_meta(path: Path) -> tuple[int, int, int]:
    """Return (duration_sec, width, height) using ffprobe (respecting rotation metadata)."""
    try:
        out = subprocess.check_output(
            [
                "ffprobe",
                "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=width,height:stream_tags=rotate:stream_side_data=rotation:format=duration",
                "-of", "json",
                str(path),
            ],
            text=True,
            timeout=30,
        )
        data = json.loads(out)
        streams = data.get("streams") or [{}]
        stream = streams[0]
        fmt = data.get("format") or {}
        width = int(stream.get("width") or 0)
        height = int(stream.get("height") or 0)
        duration = int(float(fmt.get("duration") or 0))

        rot = 0
        tags = stream.get("tags") or {}
        if "rotate" in tags:
            try:
                rot = int(float(tags["rotate"]))
            except ValueError:
                rot = 0
        else:
            for sd in stream.get("side_data_list") or []:
                if "rotation" in sd:
                    try:
                        rot = int(float(sd["rotation"]))
                        break
                    except ValueError:
                        pass
        if abs(rot) % 180 == 90 and width > 0 and height > 0:
            width, height = height, width

        return duration, width, height
    except Exception:  # noqa: BLE001
        return 0, 0, 0


def extract_thumbnail(video_path: Path, duration: int) -> Path | None:
    """Extract a fast JPEG thumbnail (max 320px wide) for Telegram video preview."""
    thumb = video_path.with_suffix(".thumb.jpg")
    seek = min(5, max(1, duration // 4)) if duration > 2 else 0
    try:
        subprocess.run(
            [
                "ffmpeg", "-y",
                "-ss", str(seek),
                "-i", str(video_path),
                "-vframes", "1",
                "-vf", "scale=320:-2",
                "-q:v", "4",
                str(thumb),
            ],
            capture_output=True,
            timeout=25,
            check=True,
        )
        if thumb.is_file() and thumb.stat().st_size > 0:
            return thumb
    except Exception:  # noqa: BLE001
        pass
    return None


def _prepare_video_meta_and_thumb(path: Path, fallback_duration: int) -> tuple[int, int, int, Path | None]:
    """Run ffprobe + thumbnail extraction off the asyncio event loop (overlapped with upload)."""
    dur, w, h = probe_video_meta(path)
    final_dur = dur or fallback_duration
    thumb = extract_thumbnail(path, final_dur)
    return final_dur, w, h, thumb


async def _upload_via_wzgram(
    bot_token: str,
    api_id: int,
    api_hash: str,
    chat_id: int,
    path: Path,
    mode: str,
    title: str,
    uploader: str,
    duration: int,
    caption: str,
    workers: int,
    on_progress: Callable[[float, int, int, float, int], None] | None = None,
) -> str | None:
    """2026 #1 Telegram MTProto engine: wzgram + WarpCrypto (Rust, up to 20.4 MB/s on GitHub Runners)."""
    from wzgram import Client  # type: ignore[import-not-found]

    logger.info("MTProto upload via wzgram (WarpCrypto Rust): workers=%d", workers)
    app = Client(
        name="mmtube_wz_uploader",
        api_id=api_id,
        api_hash=api_hash,
        bot_token=bot_token,
        in_memory=True,
        no_updates=True,
        max_concurrent_transmissions=workers,
    )

    t0 = time.monotonic()
    last = {"t": 0.0}

    def _progress_cb(current: int, total: int) -> None:
        if not on_progress:
            return
        now = time.monotonic()
        if now - last["t"] < 2.0 and current < total:
            return
        last["t"] = now
        spd = current / max(0.05, now - t0)
        eta = int(max(0, total - current) / spd) if spd > 0 else 0
        pct = min(100.0, current * 100.0 / max(1, total))
        on_progress(pct, current, total, spd, eta)

    thumb: Path | None = None
    await app.start()
    try:
        if mode == "audio":
            sent_msg = await app.send_audio(
                chat_id=chat_id,
                audio=str(path),
                caption=caption,
                duration=max(0, duration),
                title=title[:60],
                performer=uploader[:60] or None,
                progress=_progress_cb,
            )
            media = getattr(sent_msg, "audio", None) or getattr(sent_msg, "document", None)
            return getattr(media, "file_id", None) if media else None

        final_dur, w, h, thumb = await asyncio.to_thread(
            _prepare_video_meta_and_thumb, path, duration
        )
        sent_msg = await app.send_video(
            chat_id=chat_id,
            video=str(path),
            caption=caption,
            duration=max(0, final_dur),
            width=w or 1920,
            height=h or 1080,
            thumb=str(thumb) if thumb else None,
            supports_streaming=True,
            progress=_progress_cb,
        )
        media = getattr(sent_msg, "video", None) or getattr(sent_msg, "document", None)
        return getattr(media, "file_id", None) if media else None
    finally:
        if thumb:
            thumb.unlink(missing_ok=True)
        await app.stop()


async def _parallel_upload_same_dc(
    client,
    path: Path,
    workers: int = 16,
    pipeline_depth: int = 3,
    on_progress: Callable[[float, int, int, float, int], None] | None = None,
):
    """Fallback MTProto uploader using 16x3 pipelined TCP_NODELAY sockets + mmap RAM reads."""
    from telethon import helpers
    from telethon.errors import FloodWaitError
    from telethon.network import MTProtoSender
    from telethon.tl.alltlobjects import LAYER
    from telethon.tl.functions import InvokeWithLayerRequest
    from telethon.tl.functions.upload import SaveBigFilePartRequest, SaveFilePartRequest
    from telethon.tl.types import InputFile, InputFileBig

    file_size = path.stat().st_size
    file_id = helpers.generate_random_long()
    is_big = file_size > 10 * 1024 * 1024
    part_size = 512 * 1024  # 512 KB true MTProto maximum chunk size
    total_parts = math.ceil(file_size / part_size)

    t_start = time.monotonic()
    state = {"done": 0, "last_emit": 0.0}

    def emit(done_bytes: int, force: bool = False) -> None:
        if not on_progress:
            return
        now = time.monotonic()
        if not force and (now - state["last_emit"] < 2.0):
            return
        state["last_emit"] = now
        elapsed = max(0.05, now - t_start)
        speed = done_bytes / elapsed
        remain = max(0, file_size - done_bytes)
        eta = int(remain / speed) if speed > 0 else 0
        pct = min(100.0, done_bytes * 100.0 / max(1, file_size))
        on_progress(pct, done_bytes, file_size, speed, eta)

    if total_parts <= 2:
        def _cb(sent: int, total: int) -> None:
            emit(sent)

        res = await client.upload_file(str(path), part_size_kb=512, progress_callback=_cb)
        emit(file_size, force=True)
        return res

    if file_size < 15 * 1024 * 1024:
        target_workers = min(workers, 6)
    elif file_size < 100 * 1024 * 1024:
        target_workers = min(workers, 12)
    else:
        target_workers = workers

    worker_count = min(target_workers, total_parts)
    pipe_depth = max(1, min(4, pipeline_depth))

    async def _open_sender():
        sender = MTProtoSender(client.session.auth_key, loggers=client._log)
        conn = client._connection(
            client.session.server_address,
            client.session.port,
            client.session.dc_id,
            loggers=client._log,
            proxy=client._proxy,
            local_addr=client._local_addr,
        )
        await sender.connect(conn)
        _tune_sender_socket(sender)
        await sender.send(InvokeWithLayerRequest(LAYER, client._init_request))
        return sender

    opened = await asyncio.gather(
        *[_open_sender() for _ in range(worker_count)],
        return_exceptions=True,
    )
    senders = [s for s in opened if not isinstance(s, Exception)]
    if not senders:
        raise RuntimeError(f"Failed to open parallel MTProto senders: {opened[0]}")

    total_slots = len(senders) * pipe_depth
    queue: asyncio.Queue[tuple[int, bytes] | None] = asyncio.Queue(
        maxsize=total_slots * 2
    )
    md5_hash = hashlib.md5() if not is_big else None

    async def reader():
        with path.open("rb") as f:
            with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
                for part_idx in range(total_parts):
                    start = part_idx * part_size
                    end = min(file_size, start + part_size)
                    chunk = mm[start:end]
                    if md5_hash is not None:
                        md5_hash.update(chunk)
                    await queue.put((part_idx, chunk))
        for _ in range(total_slots):
            await queue.put(None)

    async def uploader_slot(sender):
        while True:
            item = await queue.get()
            if item is None:
                queue.task_done()
                break
            part_idx, chunk = item
            try:
                if is_big:
                    req = SaveBigFilePartRequest(
                        file_id=file_id,
                        file_part=part_idx,
                        file_total_parts=total_parts,
                        bytes=chunk,
                    )
                else:
                    req = SaveFilePartRequest(
                        file_id=file_id,
                        file_part=part_idx,
                        bytes=chunk,
                    )
                for attempt in range(6):
                    try:
                        await sender.send(req)
                        break
                    except FloodWaitError as fw:
                        wait_s = min(120, int(getattr(fw, "seconds", 5)) + 1)
                        logger.warning("FloodWait %ss on upload part %s", wait_s, part_idx)
                        await asyncio.sleep(wait_s)
                    except Exception:
                        if attempt == 5:
                            raise
                        await asyncio.sleep(1.0 * (attempt + 1))
                state["done"] += len(chunk)
                emit(state["done"])
            finally:
                queue.task_done()

    try:
        tasks = [asyncio.create_task(reader())]
        for s in senders:
            for _ in range(pipe_depth):
                tasks.append(asyncio.create_task(uploader_slot(s)))
        await asyncio.gather(*tasks)
        emit(file_size, force=True)
    finally:
        await asyncio.gather(
            *[sender.disconnect() for sender in senders],
            return_exceptions=True,
        )

    if is_big:
        return InputFileBig(id=file_id, parts=total_parts, name=path.name)
    return InputFile(
        id=file_id,
        parts=total_parts,
        name=path.name,
        md5_checksum=md5_hash.hexdigest() if md5_hash else "",
    )


async def upload_via_mtproto(
    bot_token: str,
    api_id: int,
    api_hash: str,
    chat_id: int,
    path: Path,
    mode: str,
    title: str,
    uploader: str,
    duration: int,
    caption: str,
    on_progress: Callable[[float, int, int, float, int], None] | None = None,
) -> str | None:
    """Upload up to 2 GB via wzgram (WarpCrypto Rust) primary, with Telethon 16x3 pipelined fallback."""
    workers = max(2, min(20, int(os.environ.get("UPLOAD_WORKERS", "16") or 16)))
    pipeline_depth = max(1, min(4, int(os.environ.get("UPLOAD_PIPELINE", "3") or 3)))
    engine = os.environ.get("UPLOAD_ENGINE", "auto").strip().lower()

    if engine in ("auto", "wzgram") and HAS_WZGRAM:
        try:
            return await _upload_via_wzgram(
                bot_token=bot_token,
                api_id=api_id,
                api_hash=api_hash,
                chat_id=chat_id,
                path=path,
                mode=mode,
                title=title,
                uploader=uploader,
                duration=duration,
                caption=caption,
                workers=workers,
                on_progress=on_progress,
            )
        except Exception as exc:  # noqa: BLE001
            if engine == "wzgram":
                raise
            logger.warning("wzgram upload failed (%s); falling back to Telethon 16x3", exc)

    from telethon import TelegramClient
    from telethon.errors import FloodWaitError
    from telethon.network.connection import ConnectionTcpAbridged
    from telethon.sessions import MemorySession, StringSession
    from telethon.tl.types import DocumentAttributeAudio, DocumentAttributeVideo

    saved_session = os.environ.get("TELEGRAM_STRING_SESSION", "").strip()
    session = StringSession(saved_session) if saved_session else MemorySession()
    logger.info(
        "MTProto upload init (Telethon): cryptg=%s, string_session=%s, workers=%dx%d",
        HAS_CRYPTG,
        bool(saved_session),
        workers,
        pipeline_depth,
    )

    client = TelegramClient(
        session,
        api_id,
        api_hash,
        connection=ConnectionTcpAbridged,
        flood_sleep_threshold=60,
    )
    await client.start(bot_token=bot_token)
    thumb: Path | None = None
    try:
        meta_task = (
            asyncio.create_task(
                asyncio.to_thread(_prepare_video_meta_and_thumb, path, duration)
            )
            if mode != "audio"
            else None
        )

        try:
            uploaded = await _parallel_upload_same_dc(
                client,
                path,
                workers=workers,
                pipeline_depth=pipeline_depth,
                on_progress=on_progress,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Parallel upload fallback to native upload_file: %s", exc)
            t0 = time.monotonic()
            last = {"t": 0.0}

            def _fallback_cb(sent: int, total: int) -> None:
                if not on_progress:
                    return
                now = time.monotonic()
                if now - last["t"] < 2.0 and sent < total:
                    return
                last["t"] = now
                spd = sent / max(0.05, now - t0)
                eta = int(max(0, total - sent) / spd) if spd > 0 else 0
                pct = min(100.0, sent * 100.0 / max(1, total))
                on_progress(pct, sent, total, spd, eta)

            uploaded = await client.upload_file(
                str(path), part_size_kb=512, progress_callback=_fallback_cb
            )

        async def _send_with_backoff(**kwargs):
            for _ in range(4):
                try:
                    return await client.send_file(chat_id, **kwargs)
                except FloodWaitError as fw:
                    wait_s = min(120, int(getattr(fw, "seconds", 5)) + 1)
                    logger.warning("FloodWait %ss on send_file", wait_s)
                    await asyncio.sleep(wait_s)
            return await client.send_file(chat_id, **kwargs)

        sent_msg = None
        if mode == "audio":
            attrs = [
                DocumentAttributeAudio(
                    duration=max(0, duration),
                    title=title[:60],
                    performer=uploader[:60] or None,
                )
            ]
            sent_msg = await _send_with_backoff(
                file=uploaded,
                caption=caption,
                attributes=attrs,
                force_document=False,
            )
        else:
            final_dur, w, h, thumb = await meta_task  # type: ignore[misc]
            attrs = [
                DocumentAttributeVideo(
                    duration=max(0, final_dur),
                    w=w or 1920,
                    h=h or 1080,
                    supports_streaming=True,
                )
            ]
            sent_msg = await _send_with_backoff(
                file=uploaded,
                caption=caption,
                attributes=attrs,
                thumb=str(thumb) if thumb else None,
                supports_streaming=True,
                force_document=False,
            )
        try:
            from telethon.utils import pack_bot_file_id
            if sent_msg and sent_msg.media:
                return pack_bot_file_id(sent_msg.media)
        except Exception:
            pass
        return None
    finally:
        if thumb:
            thumb.unlink(missing_ok=True)
        await client.disconnect()


def upload_via_bot_api(
    bot_token: str,
    chat_id: int,
    path: Path,
    mode: str,
    title: str,
    uploader: str,
    caption: str,
) -> str | None:
    """Fallback standard Bot API upload for files <= 48 MB when API_ID/HASH not set."""
    endpoint = "sendAudio" if mode == "audio" else "sendVideo"
    field = "audio" if mode == "audio" else "video"
    url = f"https://api.telegram.org/bot{bot_token}/{endpoint}"
    data: dict[str, str] = {"chat_id": str(chat_id), "caption": caption}
    if mode == "audio":
        data["title"] = title[:60]
        if uploader:
            data["performer"] = uploader[:60]
    else:
        data["supports_streaming"] = "true"
    with path.open("rb") as fh:
        resp = requests.post(url, data=data, files={field: (path.name, fh)}, timeout=600)
    resp.raise_for_status()
    payload = resp.json()
    if not payload.get("ok"):
        raise RuntimeError(f"Telegram API error: {payload}")
    res = payload.get("result") or {}
    media = res.get("audio") or res.get("video") or res.get("document") or {}
    return media.get("file_id")
