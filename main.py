import logging
import multiprocessing
import os
import sys
import time
import tomllib
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from prometheus_client import CONTENT_TYPE_LATEST
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, SecretStr

from access_policy import AccessPolicy, RedactingFilter
from audio_analysis import (
    AUDIO_TASK_TIMEOUT_SECONDS,
    ENABLE_AUDIO,
    ENABLE_VAD,
    VAD_AGGRESSIVENESS,
    VAD_MIN_VOICED_RATIO,
    sync_detect_audio_candidates,
)
from camera_probe import (
    ONVIF_CONNECT_TIMEOUT_SECONDS,
    ONVIF_READ_TIMEOUT_SECONDS,
    ONVIF_TIMEOUT_SECONDS,
    PREFER_H264_STREAM,
    ChannelSelectionError,
    positive_seconds,
    ptz_move_vector,
    sync_onvif_control,
    sync_onvif_probe,
)
from media_runtime import MediaRuntime, MediaSnapshot, Sample, stream_identity
from onvif_runtime import OnvifBusy, OnvifPool
from probe_metrics import render_probe
from video_analysis import (
    CAP_PROP_BUFFERSIZE,
    CV_OPEN_ATTEMPTS,
    CV_OPEN_RETRY_DELAY_SECONDS,
    CV_OPEN_TIMEOUT_MSEC,
    CV_READ_ATTEMPTS,
    CV_READ_RETRY_DELAY_SECONDS,
    CV_READ_TIMEOUT_MSEC,
    ENABLE_BRIGHTNESS,
    ENABLE_COLOR_TEMPERATURE,
    ENABLE_CONTRAST,
    ENABLE_SATURATION,
    ENABLE_SHARPNESS,
    build_authenticated_rtsp_uri,
    sync_detect_stream_frame,
)


# ==========================================
# 1. 动态加载项目元数据 (从 pyproject.toml)
# ==========================================
def get_project_metadata():
    # Do not let a pyproject.toml in the caller's directory mask the bundled version.
    base_dir = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    try:
        with (base_dir / "pyproject.toml").open("rb") as file:
            project = tomllib.load(file).get("project", {})
        return (
            project.get("name", "onvif-exporter"),
            project.get("version", "unknown"),
            project.get("description", "ONVIF/CV Exporter for Prometheus"),
        )
    except (OSError, ValueError, AttributeError) as exc:
        logging.getLogger("uvicorn.error").debug("项目元数据读取失败 (%s)", type(exc).__name__)
        return "onvif-exporter", "dev", "ONVIF Exporter (Metadata Missing)"


APP_NAME, APP_VERSION, APP_DESC = get_project_metadata()

# ==========================================
# 2. 核心配置与环境变量
# ==========================================

def positive_int(name: str, default: int) -> int:
    value = int(os.getenv(name, str(default)))
    if value < 1:
        raise ValueError(f"{name} 必须为正整数")
    return value


def exporter_log_level() -> str:
    level = os.getenv("EXPORTER_LOG_LEVEL", "info").strip().lower()
    if level not in ("debug", "info", "warning", "error", "critical"):
        raise ValueError("EXPORTER_LOG_LEVEL 仅支持 debug、info、warning、error、critical")
    return level


# CV 多 worker 调度：总 CV 任务槽位 = CV_WORKER_COUNT * CV_WORKER_TASK_LIMIT。
CV_WORKER_COUNT = max(1, int(os.getenv("CV_WORKER_COUNT", "1")))
CV_WORKER_TASK_LIMIT = max(1, int(os.getenv("CV_WORKER_TASK_LIMIT", "1")))
CV_WORKER_SLOT_COUNT = CV_WORKER_COUNT * CV_WORKER_TASK_LIMIT
# ONVIF 协议交互是轻量网络请求，独立控制线程数，避免和重内存 CV 并发绑死。
ONVIF_MAX_CONCURRENCY = max(1, int(os.getenv("ONVIF_MAX_CONCURRENCY", "4")))
ONVIF_QUEUE_MAXSIZE = max(0, int(os.getenv("ONVIF_QUEUE_MAXSIZE", str(ONVIF_MAX_CONCURRENCY * 4))))
# 视频流可读状态缓存寿命。它只表示最近是否成功读到视频帧，不等待完整分析结果。
STREAM_CACHE_TTL = positive_int("STREAM_CACHE_TTL", 180)
# 分析结果缓存寿命。黑屏、亮度、清晰度、音量等慢结果独立于视频流可读状态。
ANALYSIS_CACHE_TTL = positive_int("ANALYSIS_CACHE_TTL", 180)
# 触发后台更新任务的“时间临界点”（单位：秒）。
REFRESH_THRESHOLD = int(os.getenv("REFRESH_THRESHOLD", "120"))
# CV 子进程执行多少个任务后重建。OpenCV/FFmpeg 在长生命周期进程里常见 native 内存缓慢增长。
CV_PROCESS_MAX_TASKS = positive_int("CV_PROCESS_MAX_TASKS", 25)
CV_TASK_TIMEOUT_SECONDS = positive_seconds("CV_TASK_TIMEOUT_SECONDS", 45)
# CV 后台队列上限。Prometheus 高频 scrape 或大量 target 异常时，避免无限排队。
CV_QUEUE_MAXSIZE = positive_int("CV_QUEUE_MAXSIZE", CV_WORKER_SLOT_COUNT * 2)
# CV 缓存最大目标数。防止 target 参数变化或动态发现导致字典无限增长。
CV_CACHE_MAX_ENTRIES = positive_int("CV_CACHE_MAX_ENTRIES", 256)
# 缓存清理间隔。清理超过各自 TTL 的旧 target 数据。
CV_CACHE_CLEAN_INTERVAL = int(os.getenv("CV_CACHE_CLEAN_INTERVAL", "120"))
# 是否输出正常 HTTP 请求访问日志。默认关闭，避免 Prometheus 高频抓取刷屏。
ACCESS_LOG_ENABLED = os.getenv("EXPORTER_ACCESS_LOG", "False").lower() in ("true", "1", "yes")
LOG_LEVEL = exporter_log_level()
AUDIO_WORKER_COUNT = positive_int("AUDIO_WORKER_COUNT", 1) if ENABLE_AUDIO else 0
AUDIO_QUEUE_MAXSIZE = positive_int("AUDIO_QUEUE_MAXSIZE", AUDIO_WORKER_COUNT * 2) if ENABLE_AUDIO else 0
policy = AccessPolicy.from_env()
security = HTTPBasic(auto_error=False)


def verify_auth(credentials: Annotated[HTTPBasicCredentials | None, Depends(security)]):
    return policy.verify_auth(credentials)


def verify_control_auth(credentials: Annotated[HTTPBasicCredentials | None, Depends(security)]):
    return policy.verify_control_auth(credentials)


media = None
thread_pool = None
control_pool = None

logger = logging.getLogger("uvicorn.error")


def make_media_runtime():
    return MediaRuntime(
        video_fn=sync_detect_stream_frame, video_workers=CV_WORKER_SLOT_COUNT,
        video_timeout=CV_TASK_TIMEOUT_SECONDS,
        max_tasks=CV_PROCESS_MAX_TASKS, video_queue_size=CV_QUEUE_MAXSIZE,
        audio_fn=sync_detect_audio_candidates, audio_workers=AUDIO_WORKER_COUNT if ENABLE_AUDIO else 0,
        audio_queue_size=AUDIO_QUEUE_MAXSIZE, stream_ttl=STREAM_CACHE_TTL,
        analysis_ttl=ANALYSIS_CACHE_TTL, refresh_after=REFRESH_THRESHOLD,
        cache_limit=CV_CACHE_MAX_ENTRIES, clean_interval=CV_CACHE_CLEAN_INTERVAL,
        image_enabled=any((ENABLE_BRIGHTNESS, ENABLE_CONTRAST, ENABLE_SATURATION,
                           ENABLE_SHARPNESS, ENABLE_COLOR_TEMPERATURE)),
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    global media, thread_pool, control_pool
    # Attach after Uvicorn has installed its handlers, including ASGI startup.
    for name in ("uvicorn.access", "uvicorn.error"):
        log = logging.getLogger(name)
        if not any(isinstance(item, RedactingFilter) for item in log.filters):
            log.addFilter(RedactingFilter())
    media = make_media_runtime()
    media.start()
    thread_pool = OnvifPool(ONVIF_MAX_CONCURRENCY, ONVIF_QUEUE_MAXSIZE)
    control_pool = OnvifPool(1, 0) if policy.control_enabled else None
    auth_status = "已开启" if policy.auth_enabled else "已禁用"
    banner = f"""
    ========================================================
    🚀 {APP_NAME} v{APP_VERSION} 初始化完成
    ========================================================
    * 描述: {APP_DESC}
    * CV 调度 worker: {CV_WORKER_COUNT} workers x {CV_WORKER_TASK_LIMIT} tasks/worker = {CV_WORKER_SLOT_COUNT} process slots
    * CV 子进程任务上限: {CV_PROCESS_MAX_TASKS} tasks/child
    * 每项后台任务时限: 视频 {CV_TASK_TIMEOUT_SECONDS}s / 音频 {AUDIO_TASK_TIMEOUT_SECONDS}s
    * CV RTSP 打开尝试: {CV_OPEN_ATTEMPTS} 次 / 间隔 {CV_OPEN_RETRY_DELAY_SECONDS}s / open_timeout={CV_OPEN_TIMEOUT_MSEC}ms / read_timeout={CV_READ_TIMEOUT_MSEC}ms
    * CV 单连接读帧尝试: {CV_READ_ATTEMPTS} 次 / 间隔 {CV_READ_RETRY_DELAY_SECONDS}s / buffer={CAP_PROP_BUFFERSIZE}
    * ONVIF 选流策略: {"优先 H.264" if PREFER_H264_STREAM else "仅按最低分辨率"}
    * ONVIF 探测并发: {ONVIF_MAX_CONCURRENCY} / 等候上限 {ONVIF_QUEUE_MAXSIZE} / 独立控制线程 {int(policy.control_enabled)}
    * ONVIF 时限: 总计 {ONVIF_TIMEOUT_SECONDS}s / 连接 {ONVIF_CONNECT_TIMEOUT_SECONDS}s / 读取 {ONVIF_READ_TIMEOUT_SECONDS}s
    * 缓存机制: stream={STREAM_CACHE_TTL}s / analysis={ANALYSIS_CACHE_TTL}s / {REFRESH_THRESHOLD}s 静默刷新 / 最多 {CV_CACHE_MAX_ENTRIES} targets
    * CV 队列上限: {CV_QUEUE_MAXSIZE} / 独立音频线程 {AUDIO_WORKER_COUNT} / 音频队列上限 {AUDIO_QUEUE_MAXSIZE}
    * 日志级别: {LOG_LEVEL} / HTTP 访问日志: {"已开启" if ACCESS_LOG_ENABLED else "已关闭"}
    * HTTP 鉴权: {auth_status}
    ========================================================
    """
    logger.info(banner)

    try:
        yield
    finally:
        await media.close()
        thread_pool.shutdown()
        if control_pool is not None:
            control_pool.shutdown()


# ==========================================
# FastAPI
# ==========================================
app = FastAPI(
    title=APP_NAME,
    version=APP_VERSION,
    description=APP_DESC,
    lifespan=lifespan,
    docs_url=None if policy.auth_enabled else "/docs",
    openapi_url=None if policy.auth_enabled else "/openapi.json",
    redoc_url=None
)


@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    # The default validation response includes invalid inputs, possibly passwords.
    return JSONResponse(status_code=422, content={"detail": "请求参数或 JSON 格式无效"})


def collect_media(target, port, user, password, credential, result):
    _, stream_uri, _, mac, _, video, _ = result
    clean_uri = policy.validate_stream_uri(target, stream_uri)
    auth_uri = build_authenticated_rtsp_uri(clean_uri, user, password)
    candidates = []
    if ENABLE_AUDIO:
        for candidate in video["audio_candidates"]:
            try:
                uri = policy.validate_stream_uri(target, candidate["uri"])
                uri = build_authenticated_rtsp_uri(uri, user, password)
            except (HTTPException, ValueError):
                logger.warning("跳过无效或不同主机的音频候选地址")
                continue
            candidates.append({**candidate, "uri": uri})

    key = media.key(
        target, port, credential, user, password, mac,
        video["profile_token"], video.get("video_source_token"), stream_identity(clean_uri),
    )
    return media.snapshot(key, auth_uri, candidates)


@app.get("/probe", dependencies=[Depends(verify_auth)], response_class=PlainTextResponse,
         openapi_extra=None if policy.auth_enabled else {"security": [{}]})
async def probe(
    target: str,
    user: str | None = None,
    password: str | None = None,
    port: Annotated[int, Query(ge=1, le=65535)] = 80,
    expected_pan: FiniteFloat | None = None,
    expected_tilt: FiniteFloat | None = None,
    expected_zoom: FiniteFloat | None = None,
    credential: str | None = None,
    profile_token: str | None = None,
    video_source_token: str | None = None,
):
    """实时读取 ONVIF，返回仍然有效的异步测量结果。"""
    target = policy.validate_target(target, port)
    user, password = policy.resolve(target, port, user, password, credential)
    started = time.monotonic()
    try:
        result = await thread_pool.run(
            sync_onvif_probe, target, user, password, port, profile_token, video_source_token,
            timeout=ONVIF_TIMEOUT_SECONDS,
        )
    except OnvifBusy as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - isolate vendor errors and keep credentials out of ASGI tracebacks
        logger.warning("[%s] ONVIF 探测失败 (%s)", target, type(exc).__name__)
        return Response(render_probe(), media_type=CONTENT_TYPE_LATEST)

    elapsed = time.monotonic() - started
    try:
        snapshot = collect_media(target, port, user, password, credential, result)
    except (HTTPException, ValueError):
        # An unusable RTSP endpoint must never receive camera credentials.
        logger.warning("[%s] 已拒绝无效或不同主机的视频流地址", target)
        snapshot = MediaSnapshot(Sample(), Sample(), Sample(), "rejected", "rejected")

    body = render_probe(
        result, media=snapshot,
        expected={"pan": expected_pan, "tilt": expected_tilt, "zoom": expected_zoom},
        audio_enabled=ENABLE_AUDIO, vad_enabled=ENABLE_VAD,
    )
    logger.debug(
        "probe target=%s port=%d total=%.3fs onvif=%.3fs video=%s audio=%s",
        target, port, time.monotonic() - started, elapsed, snapshot.video_state, snapshot.audio_state,
    )
    return Response(body, media_type=CONTENT_TYPE_LATEST)


class ControlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    target: str
    port: int = Field(default=80, ge=1, le=65535)
    credential: str | None = None
    user: str | None = None
    password: SecretStr | None = None
    mode: Literal["ptz", "move", "preset"]
    profile_token: str | None = None
    video_source_token: str | None = None
    pan: FiniteFloat | None = None
    tilt: FiniteFloat | None = None
    zoom: FiniteFloat | None = None
    preset: str | None = None


@app.post("/control", dependencies=[Depends(verify_control_auth)], include_in_schema=policy.control_enabled)
async def control_ptz(command: ControlRequest):
    """使用独立的控制凭据，接收 JSON 格式的 PTZ 指令。"""
    if command.mode in ("ptz", "move"):
        try:
            ptz_move_vector(command.pan, command.tilt, command.zoom)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if command.mode == "preset" and not (command.preset or "").strip():
        raise HTTPException(status_code=400, detail="调用预置位需要非空 preset")

    target = policy.validate_target(command.target, command.port)
    user, password = policy.resolve(
        target, command.port, command.user,
        command.password.get_secret_value() if command.password is not None else None,
        command.credential, from_query=False,
    )
    try:
        message = await control_pool.run(
            sync_onvif_control, target, user, password, command.port, command.mode,
            command.pan, command.tilt, command.zoom, command.preset, command.profile_token,
            command.video_source_token, timeout=ONVIF_TIMEOUT_SECONDS,
        )
        return {"status": "success", "target": target, "message": message}
    except ChannelSelectionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OnvifBusy as exc:
        raise HTTPException(status_code=503, detail="ONVIF 控制线程忙，指令未提交") from exc
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail="ONVIF 控制超时，执行结果未知，请先确认设备状态") from exc
    except Exception as exc:
        logger.error("[%s] PTZ 控制失败 (%s)", target, type(exc).__name__)
        raise HTTPException(status_code=500, detail="控制指令执行失败") from exc


@app.get("/metrics", dependencies=[Depends(verify_auth)], response_class=PlainTextResponse,
         openapi_extra=None if policy.auth_enabled else {"security": [{}]})
async def metrics():
    """Exporter 自身状态监控"""
    pool, video, audio = media.video_pool, media.video_jobs, media.audio_jobs
    probes = thread_pool.stats
    samples = {
        "cv_worker_count": CV_WORKER_COUNT,
        "cv_worker_task_limit": CV_WORKER_TASK_LIMIT,
        "cv_worker_slots": CV_WORKER_SLOT_COUNT,
        "onvif_max_concurrency": ONVIF_MAX_CONCURRENCY,
        "onvif_queue_capacity": ONVIF_QUEUE_MAXSIZE,
        "onvif_timeout_seconds": ONVIF_TIMEOUT_SECONDS,
        "onvif_connect_timeout_seconds": ONVIF_CONNECT_TIMEOUT_SECONDS,
        "onvif_read_timeout_seconds": ONVIF_READ_TIMEOUT_SECONDS,
        "cv_queue_capacity": CV_QUEUE_MAXSIZE,
        "cv_task_timeout_seconds": CV_TASK_TIMEOUT_SECONDS,
        "cv_task_timeouts_total": pool.timeouts,
        "audio_task_timeout_seconds": AUDIO_TASK_TIMEOUT_SECONDS,
        "cap_prop_buffersize": CAP_PROP_BUFFERSIZE,
        "cv_open_attempts": CV_OPEN_ATTEMPTS,
        "cv_open_retry_delay_seconds": CV_OPEN_RETRY_DELAY_SECONDS,
        "cv_open_timeout_msec": CV_OPEN_TIMEOUT_MSEC,
        "cv_read_timeout_msec": CV_READ_TIMEOUT_MSEC,
        "cv_read_attempts": CV_READ_ATTEMPTS,
        "cv_read_retry_delay_seconds": CV_READ_RETRY_DELAY_SECONDS,
        "prefer_h264_stream": 1 if PREFER_H264_STREAM else 0,
        "enable_brightness": 1 if ENABLE_BRIGHTNESS else 0,
        "enable_contrast": 1 if ENABLE_CONTRAST else 0,
        "enable_color_temperature": 1 if ENABLE_COLOR_TEMPERATURE else 0,
        "enable_saturation": 1 if ENABLE_SATURATION else 0,
        "enable_sharpness": 1 if ENABLE_SHARPNESS else 0,
        "enable_audio": int(ENABLE_AUDIO),
        "enable_vad": int(ENABLE_AUDIO and ENABLE_VAD),
        "vad_aggressiveness": VAD_AGGRESSIVENESS,
        "vad_min_voiced_ratio": VAD_MIN_VOICED_RATIO,
        "stream_cache_ttl_seconds": STREAM_CACHE_TTL,
        "analysis_cache_ttl_seconds": ANALYSIS_CACHE_TTL,
        "cv_cache_entries": len(media.images.entries),
        "cv_stream_cache_entries": len(media.streams.entries),
        "cv_analysis_cache_entries": len(media.images.entries),
        "cv_queue_size": video.queue.qsize(),
        "cv_probing_targets": len(video.active),
        "cv_pool_failures_total": pool.failures,
        "cv_pool_restarts_total": pool.restarts,
        "cv_queue_full_total": video.dropped,
        "cv_worker_errors_total": video.failures,
        "audio_worker_count": media.audio_workers,
        "audio_queue_capacity": AUDIO_QUEUE_MAXSIZE if ENABLE_AUDIO else 0,
        "audio_queue_size": audio.queue.qsize(),
        "audio_probing_targets": len(audio.active),
        "audio_queue_full_total": audio.dropped,
        "audio_worker_errors_total": audio.failures,
        "audio_cache_entries": len(media.audio.entries),
        "onvif_queue_size": probes.waiting,
        "onvif_in_flight": probes.in_flight,
        "onvif_queue_full_total": probes.queue_full,
        "onvif_queue_timeouts_total": probes.queue_timeouts,
        "onvif_timeouts_total": probes.timeouts,
        "onvif_tasks_total": probes.tasks,
        "onvif_queue_wait_seconds_total": probes.queue_wait,
        "onvif_task_duration_seconds_total": probes.duration,
        "cv_cache_capacity": media.streams.limit,
        "audio_task_timeouts_total": audio.timeouts,
    }
    for prefix, jobs in (("cv", video), ("audio", audio)):
        samples[f"{prefix}_tasks_total"] = jobs.tasks
        samples[f"{prefix}_task_successes_total"] = jobs.successes
        samples[f"{prefix}_queue_wait_seconds_total"] = jobs.queue_wait
        samples[f"{prefix}_task_duration_seconds_total"] = jobs.duration

    lines = [f"# {APP_NAME} v{APP_VERSION} Core is running."]
    for suffix, value in samples.items():
        name = f"onvif_exporter_{suffix}"
        kind = "counter" if suffix.endswith("_total") else "gauge"
        lines.extend((f"# TYPE {name} {kind}", f"{name} {value}"))
    body = "\n".join(lines) + "\n"
    return Response(body, media_type=CONTENT_TYPE_LATEST)


def main():
    multiprocessing.freeze_support()
    import uvicorn

    if "--version" in sys.argv:
        print(f"{APP_NAME} {APP_VERSION}")
        return

    if "--check-wsdl" in sys.argv:
        from scripts.check_wsdl import check_wsdl

        check_wsdl()
        return

    if "--check-media" in sys.argv:
        from media_check import check_media

        check_media()
        return

    log_config = uvicorn.config.LOGGING_CONFIG
    log_config["formatters"]["access"]["fmt"] = "%(asctime)s - %(levelname)s - [%(client_addr)s] - \"%(request_line)s\" %(status_code)s"
    log_config["formatters"]["default"]["fmt"] = "%(asctime)s - %(levelname)s - %(message)s"

    log_config["formatters"]["access"]["datefmt"] = "%Y-%m-%d %H:%M:%S"
    log_config["formatters"]["default"]["datefmt"] = "%Y-%m-%d %H:%M:%S"

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=9121,
        log_config=log_config,
        log_level=LOG_LEVEL,
        access_log=ACCESS_LOG_ENABLED,
        server_header=False
    )


if __name__ == "__main__":
    main()
