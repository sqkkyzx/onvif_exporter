"""Exercise the packaged video workers and audio decoder without a camera."""

import asyncio
import multiprocessing
import os
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import ffmpeg

from audio_analysis import _volume_db, decode_pcm
from media_runtime import VideoPool
from video_analysis import ENABLE_BRIGHTNESS, sync_detect_stream_frame


def _make_fixture(path: str) -> None:
    # Built-in FFmpeg codecs only. Both streams are finite and generated locally.
    command = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=10:duration=0.4",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000:duration=0.4",
        "-map", "0:v:0", "-map", "1:a:0", "-c:v", "mpeg4", "-threads:v", "1",
        "-q:v", "3", "-c:a", "pcm_s16le", path,
    ]
    try:
        subprocess.run(command, check=True, timeout=15)
    except FileNotFoundError:
        raise RuntimeError("离线媒体自检需要系统 PATH 中的 ffmpeg") from None


def _decode_frame(path: str) -> int:
    # A module-level callable is importable in spawn and frozen workers.
    frame = sync_detect_stream_frame(path)
    if not frame["stream_exists"] or frame.get("error"):
        raise RuntimeError("OpenCV 未能读取合成视频首帧")
    if ENABLE_BRIGHTNESS and not 0 < frame["analysis"]["brightness"] < 255:
        raise RuntimeError("OpenCV 合成视频亮度异常")
    return os.getpid()


async def _check_video(path: str) -> None:
    existing = set(multiprocessing.active_children())
    pool = VideoPool(workers=1, max_tasks=1, timeout=15)
    try:
        first = await pool.run(_decode_frame, path)
        second = await pool.run(_decode_frame, path)
        if len({first, second, os.getpid()}) != 3 or pool.failures or pool.restarts:
            raise RuntimeError("OpenCV 解码进程未正常轮换")
    finally:
        pool.close()
        # kill_workers initiates shutdown but does not wait for the manager
        # to reap an idle replacement process started after the second task.
        async with asyncio.timeout(5):
            while set(multiprocessing.active_children()) - existing:
                await asyncio.sleep(0.02)


def _check_audio(path: str) -> float:
    pcm = decode_pcm(ffmpeg.input(path), seconds=0.25, deadline=time.monotonic() + 10)
    if pcm is None:
        raise RuntimeError("FFmpeg 未能采集有效 PCM 样本")
    volume = _volume_db(pcm)
    # The sine source has one-eighth full-scale peak amplitude (about -21 dBFS RMS).
    if not -21.5 <= volume <= -20.5:
        raise RuntimeError(f"合成音频的平均音量异常 ({volume:.1f} dBFS)")
    return volume


def check_media() -> None:
    """Run the offline CLI check. Failures propagate for nonzero process exit."""
    with TemporaryDirectory(prefix="onvif-media-") as directory:
        path = str(Path(directory) / "test.avi")
        _make_fixture(path)
        asyncio.run(_check_video(path))
        volume = _check_audio(path)
    print(f"ONVIF media OK (OpenCV worker recycling and shutdown, FFmpeg {volume:.1f} dBFS)")
