"""Decode each audio candidate once for both volume and voice activity."""

import logging
import math
import os
import struct
import subprocess
import time
from threading import Event

import ffmpeg
import webrtcvad

logger = logging.getLogger("uvicorn.error")
_RATE = 16000
_FRAME_BYTES = _RATE * 20 // 1000 * 2  # WebRTC VAD, 20 ms of mono s16le


def _positive_seconds(name: str, default: float) -> float:
    value = float(os.getenv(name, str(default)))
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} 必须是大于 0 的有限秒数")
    return value


FFMPEG_AUDIO_SAMPLE_SECONDS = _positive_seconds("FFMPEG_AUDIO_SAMPLE_SECONDS", 2)
FFMPEG_AUDIO_TIMEOUT_SECONDS = _positive_seconds("FFMPEG_AUDIO_TIMEOUT_SECONDS", 8)
AUDIO_TASK_TIMEOUT_SECONDS = _positive_seconds("AUDIO_TASK_TIMEOUT_SECONDS", 12)
FFMPEG_VERBOSE_ERROR = os.getenv("EXPORTER_FFMPEG_VERBOSE_ERROR", "").lower() in ("true", "1", "yes", "on")
ENABLE_AUDIO = os.getenv("ENABLE_AUDIO", "true").lower() in ("true", "1", "yes", "on")
ENABLE_VAD = os.getenv("ENABLE_VAD", "").lower() in ("true", "1", "yes", "on")
VAD_AGGRESSIVENESS = min(3, max(0, int(os.getenv("VAD_AGGRESSIVENESS", "2"))))
VAD_MIN_VOICED_RATIO = min(1.0, max(0.0, float(os.getenv("VAD_MIN_VOICED_RATIO", "0.2"))))


def _failure_detail(stderr: bytes) -> str:
    # Even a single stderr line can contain the full URI, a query fragment or
    # a server-controlled message. Only emit known diagnostic categories.
    if not FFMPEG_VERBOSE_ERROR:
        return ""
    text = (stderr or b"").lower()
    for marker, reason in (
        (b"401 unauthorized", "认证失败"),
        (b"403 forbidden", "拒绝访问"),
        (b"404 not found", "流不存在"),
        (b"matches no streams", "无音轨"),
        (b"connection refused", "拒绝连接"),
        (b"timed out", "连接或读取超时"),
        (b"invalid data", "音频数据无效"),
        (b"decoder", "解码器异常"),
    ):
        if marker in text:
            return f" reason={reason}"
    return " reason=其他错误"


def _sample_pcm(uri: str, *, deadline: float, stop_event: Event | None) -> bytes | None:
    # A fallback profile may be a high-bitrate main stream. Request only audio
    # and select a single track so multiple tracks cannot interleave in the pipe.
    source = ffmpeg.input(uri, rtsp_transport="tcp", allowed_media_types="audio")
    return decode_pcm(source, seconds=FFMPEG_AUDIO_SAMPLE_SECONDS, deadline=deadline, stop_event=stop_event)


def decode_pcm(source, *, seconds: float, deadline: float, stop_event: Event | None = None) -> bytes | None:
    """Decode a prepared FFmpeg input. The offline check supplies its own local fixture."""
    command = (
        source["a:0"]
        .output("pipe:", format="s16le", acodec="pcm_s16le", ac=1, ar=_RATE, t=seconds)
        .global_args("-nostdin", "-hide_banner", "-loglevel", "error", "-xerror")
        .compile()
    )
    # Building the command also consumes time. Recheck both limits at launch.
    remaining = deadline - time.monotonic()
    if remaining <= 0 or (stop_event is not None and stop_event.is_set()):
        return None
    completed = subprocess.run(
        command, capture_output=True, timeout=min(FFMPEG_AUDIO_TIMEOUT_SECONDS, remaining), check=False,
    )
    if completed.returncode != 0:
        logger.warning("FFmpeg 音频检测失败: status=%d%s", completed.returncode, _failure_detail(completed.stderr))
        return None

    # Tolerate small timestamp/packet gaps. An early EOF with exit status 0
    # must not turn a fraction of the configured sample into a valid result.
    pcm = completed.stdout
    minimum_bytes = max(_FRAME_BYTES, 2 * math.ceil(_RATE * seconds * 0.9))
    if not isinstance(pcm, bytes) or len(pcm) % 2 or len(pcm) < minimum_bytes:
        logger.warning("FFmpeg 音频检测失败: PCM 样本不完整或格式无效")
        return None
    return pcm


def _volume_db(pcm: bytes) -> float:
    # Match volumedetect's rounded integer mean-square power and silence floor.
    count = len(pcm) // 2
    energy = sum(sample * sample for (sample,) in struct.iter_unpack("<h", pcm))
    power = (energy + count // 2) // count
    return round(10 * math.log10(power / 32768**2), 1) if power else -91.0


def _voice_active(pcm: bytes) -> bool:
    vad = webrtcvad.Vad(VAD_AGGRESSIVENESS)
    count = len(pcm) // _FRAME_BYTES
    voiced = sum(
        vad.is_speech(pcm[start:start + _FRAME_BYTES], _RATE)
        for start in range(0, count * _FRAME_BYTES, _FRAME_BYTES)
    )
    return voiced / count >= VAD_MIN_VOICED_RATIO


def sync_detect_audio_candidates(candidates, *, stop_event: Event | None = None):
    """Share one monotonic deadline across all profiles for this audio refresh."""
    deadline = time.monotonic() + AUDIO_TASK_TIMEOUT_SECONDS
    attempts = []
    for candidate in candidates:
        started = time.monotonic()
        if started >= deadline:
            if attempts:
                attempts[-1]["deadline_exceeded"] = True
            break
        if stop_event is not None and stop_event.is_set():
            break
        pcm = None
        try:
            pcm = _sample_pcm(candidate["uri"], deadline=deadline, stop_event=stop_event)
        except subprocess.TimeoutExpired as exc:
            logger.warning("FFmpeg 音频检测超时: timeout=%.3fs", exc.timeout)
        except FileNotFoundError:
            logger.error("FFmpeg 音频检测失败: 找不到 ffmpeg")
        except (OSError, subprocess.SubprocessError, ffmpeg.Error, ValueError, RuntimeError):
            # Exception messages and subprocess commands may contain credentials.
            logger.error("FFmpeg 音频采样异常")

        finished = time.monotonic()
        if finished >= deadline or (stop_event is not None and stop_event.is_set()):
            pcm = None
        attempts.append({
            "profile_token": candidate["profile_token"],
            "profile_name": candidate["profile_name"],
            "success": pcm is not None,
            "deadline_exceeded": finished >= deadline,
            "elapsed": finished - started,
        })
        if pcm is None:
            continue
        volume_db = _volume_db(pcm)
        vad_active = vad_success = False
        if ENABLE_VAD:
            try:
                vad_active = _voice_active(pcm)
                vad_success = True
            except Exception:  # noqa: BLE001 - preserve decoded volume on any native VAD failure
                logger.warning("WebRTC VAD 检测失败，已保留音量结果")
        return {
            "audio_volume_db": volume_db,
            "audio_probe_success": True,
            "vad_active": vad_active,
            "vad_probe_success": vad_success,
            "audio_profile_token": candidate["profile_token"],
            "audio_profile_name": candidate["profile_name"],
        }, attempts
    return None, attempts
