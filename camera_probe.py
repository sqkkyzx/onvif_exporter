"""Read camera capabilities and operate PTZ on the selected ONVIF channel."""

import datetime
import logging
import math
import os
import sys
import time
import urllib.parse

from onvif import ONVIFError
from zeep.exceptions import Error as ZeepError

from audio_analysis import ENABLE_AUDIO
from onvif_runtime import open_camera

logger = logging.getLogger("uvicorn.error")


def positive_seconds(name: str, default: float) -> float:
    value = float(os.getenv(name, str(default)))
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} 必须是大于 0 的有限秒数")
    return value


ONVIF_TIMEOUT_SECONDS = positive_seconds("ONVIF_TIMEOUT_SECONDS", 8)
ONVIF_CONNECT_TIMEOUT_SECONDS = positive_seconds("ONVIF_CONNECT_TIMEOUT_SECONDS", 2)
ONVIF_READ_TIMEOUT_SECONDS = positive_seconds("ONVIF_READ_TIMEOUT_SECONDS", 3)
# 是否开启严格的 PTZ 全零异常检测 (默认 False，可通过 ENV 设为 True)
STRICT_ZERO_PTZ_CHECK = os.getenv("STRICT_ZERO_PTZ_CHECK", "False").lower() in ("true", "1", "yes")
# 选流时优先使用 H.264。HEVC/H.265 更容易触发 OpenCV/FFmpeg 解码抖动和更高 CPU 占用。
PREFER_H264_STREAM = os.getenv("PREFER_H264_STREAM", "True").lower() in ("true", "1", "yes")


def get_profile_resolution(profile) -> tuple[int, int] | None:
    video_conf = getattr(profile, "VideoEncoderConfiguration", None)
    if video_conf is None:
        return None

    resolution = getattr(video_conf, "Resolution", None)
    if resolution is None:
        return None

    width = getattr(resolution, "Width", None)
    height = getattr(resolution, "Height", None)
    if width is None or height is None:
        return None

    try:
        width = int(width)
        height = int(height)
    except (TypeError, ValueError):
        return None

    if width <= 0 or height <= 0:
        return None

    return width, height


def get_profile_encoding(profile) -> str:
    video_conf = getattr(profile, "VideoEncoderConfiguration", None)
    if video_conf is None:
        return ""

    encoding = getattr(video_conf, "Encoding", "")
    return str(encoding or "").upper().replace(".", "").replace("-", "")


def get_profile_codec_priority(profile) -> int:
    if not PREFER_H264_STREAM:
        return 0

    encoding = get_profile_encoding(profile)
    if encoding in ("H264", "AVC"):
        return 0
    if encoding and encoding not in ("H265", "HEVC"):
        return 1
    if not encoding:
        return 2
    return 3


def profile_has_audio(profile) -> bool:
    """Return whether an ONVIF media profile advertises an audio source/encoder."""
    return any(
        getattr(profile, attr, None) is not None
        for attr in ("AudioSourceConfiguration", "AudioEncoderConfiguration")
    )


def get_profile_video_source_token(profile) -> str | None:
    config = getattr(profile, "VideoSourceConfiguration", None)
    token = getattr(config, "SourceToken", None)
    return str(token) if token is not None and str(token) else None


class ChannelSelectionError(ValueError):
    """A requested ONVIF channel cannot be resolved unambiguously."""


def _multiple_video_sources(profiles) -> bool:
    return len({get_profile_video_source_token(p) for p in profiles} - {None}) > 1


def _unique_profiles(profiles):
    # Check uniqueness before filtering by channel. SOAP calls use only the
    # profile token, even if a device advertises it on more than one source.
    unique = {}
    for profile in profiles:
        token = getattr(profile, "token", None)
        if token:
            unique[token] = profile if token not in unique else None
    return [p for p in unique.values() if p is not None]


def _channel_profiles(profiles, stream_profile):
    """Keep legacy audio fallbacks, but never mix known channels."""
    multiple = _multiple_video_sources(profiles)
    source = get_profile_video_source_token(stream_profile)
    if multiple and source is None:
        return []
    return [
        p for p in _unique_profiles(profiles)
        if not multiple or get_profile_video_source_token(p) == source
    ]


def select_audio_profiles(profiles, preferred_profile):
    """Order advertised audio candidates; metadata is a hint, not proof of audio."""
    candidates = [
        (
            0 if profile is preferred_profile else 1,
            get_profile_resolution(profile) or (0, 0),
            index,
            profile
        )
        for index, profile in enumerate(_channel_profiles(profiles, preferred_profile))
        if profile_has_audio(profile)
    ]
    ordered = [item[3] for item in sorted(candidates, key=lambda item: (item[0], item[1][0] * item[1][1], item[2]))]
    if not any(profile is preferred_profile for profile in ordered):
        # Missing ONVIF metadata must not exclude a video stream that carries audio.
        ordered.append(preferred_profile)
    return ordered


def get_profile_stream_uri(media_service, profile, target: str) -> str:
    req = media_service.create_type('GetStreamUri')
    req.ProfileToken = profile.token
    req.StreamSetup = {'Stream': 'RTP-Unicast', 'Transport': {'Protocol': 'RTSP'}}
    stream_uri = media_service.GetStreamUri(req).Uri
    parsed_rtsp = urllib.parse.urlparse(stream_uri)
    if parsed_rtsp.hostname in ('0.0.0.0', '127.0.0.1', 'localhost', '::', '::1'):
        host = f"[{target}]" if ":" in target else target
        fixed_rtsp_netloc = f"{host}:{parsed_rtsp.port or 554}"
        stream_uri = parsed_rtsp._replace(netloc=fixed_rtsp_netloc).geturl()
    return stream_uri


# Services may be absent or return incomplete SOAP structures. Only degrade
# optional lookups for service, transport and response conversion failures.
OPTIONAL_LOOKUP_ERRORS = (
    ONVIFError, ZeepError, OSError, RuntimeError, AttributeError, LookupError, TypeError, ValueError, OverflowError,
)


def get_audio_stream_candidates(media_service, profiles, stream_profile, stream_uri: str, target: str):
    """Resolve audio URIs without letting unsupported profiles fail the video probe."""
    candidates = []
    seen_uris = set()
    # Optional lookups also share a 2s budget inside the overall probe deadline.
    lookup_deadline = time.monotonic() + 2.0
    for profile in select_audio_profiles(profiles, stream_profile):
        try:
            if profile is stream_profile:
                uri = stream_uri
            else:
                remaining = lookup_deadline - time.monotonic()
                if remaining <= 0:
                    continue
                transport = media_service.zeep_client.transport
                previous_timeout = transport.operation_timeout
                # requests uses separate connect/read timeouts. Restore the
                # transport even on exceptions; each camera owns this client.
                transport.operation_timeout = (remaining / 2, remaining / 2)
                try:
                    uri = get_profile_stream_uri(media_service, profile, target)
                finally:
                    transport.operation_timeout = previous_timeout
        except OPTIONAL_LOOKUP_ERRORS as exc:
            logger.warning("获取备选音频流地址失败 (%s)", type(exc).__name__)
            continue
        if not isinstance(uri, str) or not uri or uri in seen_uris:
            continue
        seen_uris.add(uri)
        candidates.append({
            "uri": uri,
            "profile_token": str(profile.token),
            "profile_name": str(getattr(profile, "Name", "") or "")
        })
    if not candidates:
        candidates.append({
            "uri": stream_uri,
            "profile_token": str(stream_profile.token),
            "profile_name": str(getattr(stream_profile, "Name", "") or "")
        })
    return candidates


def select_lowest_resolution_profile(profiles):
    profiles_with_video = [
        (
            get_profile_codec_priority(profile),
            resolution[0] * resolution[1] if resolution is not None else sys.maxsize,
            index,
            profile
        )
        for index, profile in enumerate(profiles)
        if getattr(profile, "VideoEncoderConfiguration", None) is not None
        for resolution in [get_profile_resolution(profile)]
    ]
    if profiles_with_video:
        return min(profiles_with_video, key=lambda item: (item[0], item[1], item[2]))[3]

    return profiles[0]


def select_video_profile(profiles, profile_token=None, video_source_token=None):
    """Apply explicit selectors together before the usual codec/size ordering."""
    if not profiles:
        raise ChannelSelectionError("设备未返回媒体 Profile")
    candidates = profiles
    if video_source_token is not None:
        candidates = [p for p in candidates if get_profile_video_source_token(p) == video_source_token]
    if profile_token is not None:
        candidates = [p for p in candidates if getattr(p, "token", None) == profile_token]
    if not candidates:
        raise ChannelSelectionError("没有同时匹配指定通道参数的媒体 Profile")

    selected = select_lowest_resolution_profile(candidates)
    token = getattr(selected, "token", None)
    if not token or sum(getattr(p, "token", None) == token for p in profiles) != 1:
        raise ChannelSelectionError("所选媒体 Profile 的 token 缺失或不唯一")
    return selected


def _ptz_source(profile) -> str | None:
    token = get_profile_video_source_token(profile)
    return token if token and token.strip() else None


def _single_ptz_channel(profiles) -> bool:
    """A missing source on one of several profiles could hide another channel."""
    if len(profiles) == 1:
        return True
    sources = {_ptz_source(p) for p in profiles}
    return len(sources) == 1 and None not in sources


def select_ptz_profile(profiles, stream_profile):
    # select_video_profile has already checked that this exact token is unique.
    if getattr(stream_profile, "PTZConfiguration", None) is not None:
        return stream_profile
    source = _ptz_source(stream_profile)
    if source is not None:
        for candidate in _unique_profiles(profiles):
            if _ptz_source(candidate) == source and getattr(candidate, "PTZConfiguration", None) is not None:
                return candidate
    # Some single-camera devices accept the stream token despite omitting PTZ metadata.
    if _single_ptz_channel(profiles) and all(getattr(p, "PTZConfiguration", None) is None for p in profiles):
        return stream_profile
    return None


def _outside_axis_limits(config, vector, group, field, value):
    """Apply only usable bounds expressed in the same coordinate space as the status."""
    bounds = getattr(getattr(config, group + "Limits", None), "Range", None)
    default = "DefaultAbsolutePantTiltPositionSpace" if group == "PanTilt" else "DefaultAbsoluteZoomPositionSpace"
    space = getattr(vector, "space", None) or getattr(config, default, None)
    if not space or getattr(bounds, "URI", None) != space:
        return False
    axis_range = getattr(bounds, field.upper() + "Range", None)
    try:
        low, high = float(axis_range.Min), float(axis_range.Max)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return False
    if not (math.isfinite(low) and math.isfinite(high) and low < high):
        return False
    return not (low <= value <= high)


def _ptz_coordinates(position, config=None) -> dict[str, float] | None:
    pan_tilt = getattr(position, "PanTilt", None)
    zoom = getattr(position, "Zoom", None)
    coords = {}
    for axis, vector, field in (("pan", pan_tilt, "x"), ("tilt", pan_tilt, "y"), ("zoom", zoom, "x")):
        try:
            value = float(getattr(vector, field, None))
        except (TypeError, ValueError, OverflowError):
            continue
        group = "Zoom" if axis == "zoom" else "PanTilt"
        if math.isfinite(value) and not _outside_axis_limits(config, vector, group, field, value):
            coords[axis] = value
    if STRICT_ZERO_PTZ_CHECK and len(coords) == 3 and not any(coords.values()):
        return None
    return coords or None


def camera_session(target, port, user, password, deadline):
    return open_camera(
        target, port, user, password,
        deadline=deadline if deadline is not None else time.monotonic() + ONVIF_TIMEOUT_SECONDS,
        connect_timeout=ONVIF_CONNECT_TIMEOUT_SECONDS,
        read_timeout=ONVIF_READ_TIMEOUT_SECONDS,
    )


def sync_onvif_probe(target: str, user: str, password: str, port: int = 80,
                     profile_token: str | None = None, video_source_token: str | None = None,
                     *, deadline: float | None = None):
    """阻塞型：ONVIF 协议交互，所有服务共用同一截止时间。"""
    with camera_session(target, port, user, password, deadline) as cam:
        dev_info = cam.devicemgmt.GetDeviceInformation()
        if dev_info is None:
            raise ValueError("设备信息响应为空")

        mac_address = "unknown"
        try:
            net_interfaces = cam.devicemgmt.GetNetworkInterfaces()
            if net_interfaces:
                mac_address = net_interfaces[0].Info.HwAddress or "unknown"
        except OPTIONAL_LOOKUP_ERRORS as e:
            logger.debug("获取设备 MAC 地址失败 (%s)", type(e).__name__)

        time_drift = None
        try:
            sys_time = cam.devicemgmt.GetSystemDateAndTime()
            if sys_time and sys_time.UTCDateTime:
                utc = sys_time.UTCDateTime
                cam_dt = datetime.datetime(
                    utc.Date.Year, utc.Date.Month, utc.Date.Day,
                    utc.Time.Hour, utc.Time.Minute, utc.Time.Second,
                    tzinfo=datetime.UTC
                )
                time_drift = time.time() - cam_dt.timestamp()
        except OPTIONAL_LOOKUP_ERRORS as e:
            logger.debug("获取设备时间失败 (%s)", type(e).__name__)

        media_service = cam.create_media_service()
        profiles = media_service.GetProfiles()
        stream_profile = select_video_profile(profiles, profile_token, video_source_token)
        source = get_profile_video_source_token(stream_profile)
        ptz_profile = select_ptz_profile(profiles, stream_profile)
        stream_uri = get_profile_stream_uri(media_service, stream_profile, target)
        audio_candidates = (
            get_audio_stream_candidates(media_service, profiles, stream_profile, stream_uri, target)
            if ENABLE_AUDIO else []
        )

        video_conf = getattr(stream_profile, "VideoEncoderConfiguration", None)
        rate_control = getattr(video_conf, "RateControl", None)
        stream_width, stream_height = get_profile_resolution(stream_profile) or (None, None)
        video_metrics = {
            "width": stream_width,
            "height": stream_height,
            "fps": getattr(rate_control, "FrameRateLimit", None),
            "encoding": getattr(video_conf, "Encoding", None) or "unknown",
            "profile_token": str(stream_profile.token),
            "video_source_token": source or "",
            "profile_name": str(getattr(stream_profile, "Name", "") or ""),
            "audio_candidates": audio_candidates
        }
        logger.debug(
            "onvif_profiles count=%d audio_candidates=%d ptz_candidate=%d",
            len(profiles), len(audio_candidates), int(ptz_profile is not None),
        )

        focus_mode_val = -1.0
        if source is not None:
            try:
                settings = cam.create_imaging_service().GetImagingSettings({'VideoSourceToken': source})
                focus_mode_val = {"AUTO": 1.0, "MANUAL": 0.0}.get(settings.Focus.AutoFocusMode, -1.0)
            except OPTIONAL_LOOKUP_ERRORS as e:
                logger.debug("获取图像设置失败 (%s)", type(e).__name__)

        ptz_data = None
        if ptz_profile is not None:
            try:
                position = cam.create_ptz_service().GetStatus({'ProfileToken': ptz_profile.token}).Position
                ptz_data = _ptz_coordinates(position, getattr(ptz_profile, "PTZConfiguration", None))
            except OPTIONAL_LOOKUP_ERRORS as e:
                logger.debug("获取 PTZ 状态失败 (%s)", type(e).__name__)

        return dev_info, stream_uri, ptz_data, mac_address, time_drift, video_metrics, focus_mode_val


def ptz_move_vector(pan: float | None, tilt: float | None, zoom: float | None):
    """ONVIF PTZVector has two optional groups. Never fill an omitted axis with zero."""
    if (pan is None) != (tilt is None):
        raise ValueError("pan 和 tilt 必须同时提供")
    if pan is None and zoom is None:
        raise ValueError("移动需要 pan 和 tilt，或 zoom")
    if any(value is not None and not math.isfinite(value) for value in (pan, tilt, zoom)):
        raise ValueError("移动坐标必须是有限数值")
    vector = {}
    if pan is not None:
        vector["PanTilt"] = {"x": pan, "y": tilt}
    if zoom is not None:
        vector["Zoom"] = {"x": zoom}
    return vector


def sync_onvif_control(target: str, user: str, password: str, port: int,
                       mode: str, pan: float | None, tilt: float | None, zoom: float | None, preset: str | None,
                       profile_token: str | None = None, video_source_token: str | None = None,
                       *, deadline: float | None = None):
    """阻塞型：发送 ONVIF PTZ 控制指令"""
    if mode in ("ptz", "move"):
        vector = ptz_move_vector(pan, tilt, zoom)
        coords = ", ".join(
            f"{name}:{value}" for name, value in (("Pan", pan), ("Tilt", tilt), ("Zoom", zoom)) if value is not None
        )
    with camera_session(target, port, user, password, deadline) as cam:
        media_service = cam.create_media_service()
        profiles = media_service.GetProfiles()
        stream_profile = select_video_profile(profiles, profile_token, video_source_token)
        explicit = any((token or "").strip() for token in (profile_token, video_source_token))
        if not explicit and not _single_ptz_channel(profiles):
            raise ChannelSelectionError("多通道或来源不完整的设备需要指定 profile_token 或 video_source_token")
        ptz_profile = select_ptz_profile(profiles, stream_profile)
        if ptz_profile is None:
            raise ChannelSelectionError("未找到与所选通道同源的 PTZ Profile")
        token = ptz_profile.token
        ptz_service = cam.create_ptz_service()

        if mode == "ptz":
            # 绝对移动
            req = ptz_service.create_type('AbsoluteMove')
            req.ProfileToken = token
            req.Position = vector
            ptz_service.AbsoluteMove(req)
            return f"AbsoluteMove 到 [{coords}] 成功"

        elif mode == "move":
            # 相对移动
            req = ptz_service.create_type('RelativeMove')
            req.ProfileToken = token
            req.Translation = vector
            ptz_service.RelativeMove(req)
            return f"RelativeMove 偏移 [{coords}] 成功"

        elif mode == "preset":
            # 调用预置位
            req = ptz_service.create_type('GotoPreset')
            req.ProfileToken = token
            req.PresetToken = preset
            ptz_service.GotoPreset(req)
            return f"GotoPreset [预置位:{preset}] 成功"

        else:
            raise ValueError(f"未知的 mode: {mode}")
