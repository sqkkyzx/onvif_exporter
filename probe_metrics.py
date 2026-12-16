"""Emit status flags and only the measurements actually available for a camera."""

from prometheus_client import CollectorRegistry, Gauge, generate_latest

from media_runtime import MediaSnapshot


def render_probe(result=None, *, media: MediaSnapshot | None = None, expected=None,
                 audio_enabled=False, vad_enabled=False):
    registry = CollectorRegistry()

    def emit(metric_name, help_text, value, **labels):
        # An unlabelled Gauge starts at zero, so don't register missing samples.
        if value is None:
            return
        gauge = Gauge(metric_name, help_text, labelnames=tuple(labels), registry=registry)
        if labels:
            gauge = gauge.labels(**labels)
        gauge.set(value)

    emit("probe_success", "ONVIF 探测成功", result is not None)
    if result is None:
        return generate_latest(registry)

    device, _, ptz, mac, drift, video, focus = result
    emit("onvif_device_info", "ONVIF 设备信息", 1,
         manufacturer=getattr(device, "Manufacturer", None) or "unknown",
         model=getattr(device, "Model", None) or "unknown",
         firmware=getattr(device, "FirmwareVersion", None) or "unknown",
         mac=mac, encoding=video["encoding"])
    emit("onvif_video_stream_profile_info", "当前视频 Profile", 1,
         token=video["profile_token"], name=video["profile_name"])
    if video.get("video_source_token"):
        emit("onvif_video_source_info", "当前视频源", 1, token=video["video_source_token"])
    emit("onvif_system_time_drift_seconds", "摄像机时间漂移（秒）", drift)
    emit("onvif_video_resolution_width", "分辨率宽", video["width"])
    emit("onvif_video_resolution_height", "分辨率高", video["height"])
    emit("onvif_video_framerate_limit", "帧率限制", video["fps"])
    emit("onvif_imaging_autofocus_enabled", "自动对焦", focus if focus in (0, 1) else None)
    emit("onvif_ptz_supported", "成功获得 PTZ 坐标", ptz is not None)
    for axis in ("pan", "tilt", "zoom"):
        emit(f"onvif_ptz_{axis}", f"当前 {axis}", (ptz or {}).get(axis))
        emit(f"onvif_ptz_expected_{axis}", f"期望 {axis}", (expected or {}).get(axis))

    def cache_status(prefix, sample):
        emit(f"onvif_{prefix}_cache_valid", "缓存仍在有效期内", sample.valid)
        emit(f"onvif_{prefix}_cache_age_seconds", "缓存年龄（秒），无缓存为 -1", sample.age)

    cache_status("video_stream", media.stream)
    cache_status("video_analysis", media.image)
    emit("onvif_video_stream_exists", "视频首帧读取成功", media.stream.value)
    image = media.image.value or {}
    emit("onvif_video_is_black_screen", "视频黑屏", image.get("is_black"))
    emit("onvif_video_cv_brightness", "平均亮度", image.get("brightness"))
    emit("onvif_video_cv_contrast", "对比度", image.get("contrast"))
    emit("onvif_video_cv_saturation", "饱和度", image.get("saturation"))
    emit("onvif_video_cv_red_blue_ratio", "红蓝通道比", image.get("rb_ratio"))
    emit("onvif_video_cv_sharpness", "清晰度", image.get("sharpness"))

    if audio_enabled:
        cache_status("audio", media.audio)
        audio = media.audio.value or {}
        success = bool(audio.get("audio_probe_success"))
        emit("onvif_audio_probe_success", "音频采样成功且未过期", success)
        if success:
            emit("onvif_audio_mean_volume_db", "采样平均音量（dBFS）", audio["audio_volume_db"])
            emit("onvif_audio_stream_profile_info", "当前音频采样 Profile", 1,
                 token=audio["audio_profile_token"], name=audio["audio_profile_name"])
        if vad_enabled:
            vad_success = success and bool(audio.get("vad_probe_success"))
            emit("onvif_audio_vad_probe_success", "VAD 分析成功且未过期", vad_success)
            if vad_success:
                emit("onvif_audio_vad_active", "检测到人声", audio["vad_active"])
    return generate_latest(registry)
