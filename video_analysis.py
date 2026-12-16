"""RTSP video capture and single-frame measurements for the decoder process."""

import os
import time
import urllib.parse

import cv2

# 判定画面为“黑屏”的像素平均亮度界限（范围 0 - 255）。
BLACK_THRESHOLD = int(os.getenv("BLACK_THRESHOLD", "15"))
# OpenCV 侧 RTSP 缓冲帧数。部分 FFmpeg 后端可能不完全遵守该参数，但保留为可调项。
CAP_PROP_BUFFERSIZE = max(0, int(os.getenv("CAP_PROP_BUFFERSIZE", "1")))
# 单次视频流检测最多重新建立多少次 RTSP 连接。每次重试都会创建新的 VideoCapture。
CV_OPEN_ATTEMPTS = max(1, int(os.getenv("CV_OPEN_ATTEMPTS", "3")))
# RTSP 连接重试间隔，避免摄像机连接瞬时抖动直接写入失败状态。
CV_OPEN_RETRY_DELAY_SECONDS = max(0.0, float(os.getenv("CV_OPEN_RETRY_DELAY_SECONDS", "0.5")))
# OpenCV FFmpeg 后端打开和读帧超时。VideoCapture 参数单位为毫秒。
CV_OPEN_TIMEOUT_MSEC = max(100, int(os.getenv("CV_OPEN_TIMEOUT_MSEC", "3000")))
CV_READ_TIMEOUT_MSEC = max(100, int(os.getenv("CV_READ_TIMEOUT_MSEC", "3000")))
# CV 单次检测最多尝试读取多少帧。RTSP/HEVC 偶发丢参考帧时，单帧读取容易误判为无流。
CV_READ_ATTEMPTS = max(1, int(os.getenv("CV_READ_ATTEMPTS", "3")))
# 多次读帧之间的等待时间，给 RTSP/解码器一点时间等到可解码帧。
CV_READ_RETRY_DELAY_SECONDS = max(0.0, float(os.getenv("CV_READ_RETRY_DELAY_SECONDS", "0.3")))


def _env_enabled(name: str, default: bool = True) -> bool:
    return os.getenv(name, str(default)).lower() in ("true", "1", "yes", "on")


# 可独立关闭画面质量分析。视频首帧和 ONVIF 状态仍继续探测。
ENABLE_BRIGHTNESS = _env_enabled("ENABLE_BRIGHTNESS")
ENABLE_CONTRAST = _env_enabled("ENABLE_CONTRAST")
ENABLE_COLOR_TEMPERATURE = _env_enabled("ENABLE_COLOR_TEMPERATURE")
ENABLE_SATURATION = _env_enabled("ENABLE_SATURATION")
ENABLE_SHARPNESS = _env_enabled("ENABLE_SHARPNESS")


def build_authenticated_rtsp_uri(stream_uri: str, user: str, password: str):
    """Safely inject RTSP credentials without duplicating an existing userinfo."""
    parsed = urllib.parse.urlparse(stream_uri)
    if parsed.scheme not in ("rtsp", "rtsps") or not parsed.hostname:
        raise ValueError("无效的 RTSP 地址")

    hostname = parsed.hostname
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"

    userinfo = f"{urllib.parse.quote(user, safe='')}:{urllib.parse.quote(password, safe='')}"
    netloc = f"{userinfo}@{hostname}"
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"

    return parsed._replace(netloc=netloc).geturl()


def sync_detect_stream_frame(stream_uri: str):
    """
    阻塞型：读取视频首帧并完成轻量图像分析。
    不在这里做音频检测，避免慢分析拖住 stream_exists 的缓存更新。
    """
    result = {
        "stream_exists": False,
        "analysis": {},
        "capture_opened": False,
        "open_attempts": 0,
        "read_attempts": 0
    }
    frame = None
    last_error = None

    try:
        # FFmpeg 的 RTSP timeout 单位是微秒；这里与 OpenCV 的毫秒超时保持一致。
        ffmpeg_timeout_usec = max(CV_OPEN_TIMEOUT_MSEC, CV_READ_TIMEOUT_MSEC) * 1000
        os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = (
            f"rtsp_transport;tcp|threads;1|timeout;{ffmpeg_timeout_usec}"
        )

        for open_attempt in range(1, CV_OPEN_ATTEMPTS + 1):
            result["open_attempts"] = open_attempt
            cap = None
            try:
                cap = cv2.VideoCapture(
                    stream_uri,
                    cv2.CAP_FFMPEG,
                    [
                        cv2.CAP_PROP_OPEN_TIMEOUT_MSEC,
                        CV_OPEN_TIMEOUT_MSEC,
                        cv2.CAP_PROP_READ_TIMEOUT_MSEC,
                        CV_READ_TIMEOUT_MSEC
                    ]
                )
                if CAP_PROP_BUFFERSIZE > 0:
                    cap.set(cv2.CAP_PROP_BUFFERSIZE, CAP_PROP_BUFFERSIZE)

                if cap.isOpened():
                    result["capture_opened"] = True
                    for read_attempt in range(1, CV_READ_ATTEMPTS + 1):
                        result["read_attempts"] += 1
                        ret, candidate_frame = cap.read()
                        if ret and candidate_frame is not None and candidate_frame.size > 0:
                            frame = candidate_frame
                            break

                        if candidate_frame is not None:
                            del candidate_frame
                        if read_attempt < CV_READ_ATTEMPTS and CV_READ_RETRY_DELAY_SECONDS > 0:
                            time.sleep(CV_READ_RETRY_DELAY_SECONDS)
            except (cv2.error, OSError, RuntimeError, ValueError) as e:
                last_error = e
            finally:
                if cap is not None:
                    cap.release()

            if frame is not None:
                break
            if open_attempt < CV_OPEN_ATTEMPTS and CV_OPEN_RETRY_DELAY_SECONDS > 0:
                time.sleep(CV_OPEN_RETRY_DELAY_SECONDS)

        if frame is not None:
            result["stream_exists"] = True
            analysis = result["analysis"]

            gray = None
            if ENABLE_BRIGHTNESS or ENABLE_CONTRAST or ENABLE_SHARPNESS:
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            if ENABLE_SHARPNESS:
                analysis["sharpness"] = cv2.Laplacian(gray, cv2.CV_64F).var()
            if ENABLE_BRIGHTNESS:
                brightness = cv2.mean(gray)[0]
                analysis["brightness"] = brightness
                analysis["is_black"] = brightness < BLACK_THRESHOLD
            if ENABLE_CONTRAST:
                _, std_dev = cv2.meanStdDev(gray)
                analysis["contrast"] = std_dev[0][0]
            if ENABLE_SATURATION:
                hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
                analysis["saturation"] = cv2.mean(hsv[:, :, 1])[0]
                del hsv
            if ENABLE_COLOR_TEMPERATURE:
                mean_bgr = cv2.mean(frame)
                analysis["rb_ratio"] = mean_bgr[2] / (mean_bgr[0] + 1e-5)
            if gray is not None:
                del gray
        elif last_error is not None:
            result["error"] = type(last_error).__name__

    except (cv2.error, OSError, RuntimeError, ValueError) as e:
        result["error"] = type(e).__name__
    finally:
        if frame is not None:
            del frame

    return result
