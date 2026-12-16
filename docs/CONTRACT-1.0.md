# ONVIF Exporter 1.0 兼容契约

从 `v1.0.0rc1` 开始，1.0 系列以本文列出的 HTTP 方法、路径、入参、响应语义、指标名、标签键、单位和环境配置为兼容基线。客户端应允许新增可选字段和指标。删除或重命名现有字段、增加必填项、改动已有指标的标签集合、类型或缺失值含义，都需要单独评估迁移影响。

错误文案、日志、指标顺序、数值的文本格式、HELP 文本、内部 Python 符号和线程调度顺序可以变化。设备返回的型号、Profile 名、token、坐标范围和可用能力由设备决定。基线面向当前 ONVIF Media v1 路径，不承诺 Media2 或特定固件兼容性。

## 设备协议和认证范围

| 路径 | 1.0 候选版支持范围 |
| --- | --- |
| 设备发现 | 使用指定主机和端口上的 HTTP Device Management 服务，读取 GetCapabilities。缺少可用 Media v1 地址时探测失败。未实现 WS-Discovery、Media2-only 入口或事件订阅。 |
| SOAP 认证 | 使用锁定的 onvif-zeep 和 WS-Security UsernameToken 摘要。仅依赖 HTTP Digest 的设备、双向 TLS、厂商私有鉴权未验证。 |
| 可选能力 | Imaging 与 PTZ 按可用性读取。无效的可选服务地址不阻断视频。服务地址的主机、端口固定到指定摄像机，保留有效地址的协议和路径，不跟随重定向。不能将 HTTPS 服务地址等同于已支持仅允许 HTTPS 的设备发现入口。 |
| 音视频 | 使用 Media v1 Profile 返回的同主机 RTSP 地址，允许设备自己的流端口。视频由 OpenCV 解码，音频由系统 FFmpeg 采集。RTSPS 受后端支持限制。无法保证不同主机的代理流或所有编码型号兼容。 |
| 控制 | 使用 ONVIF PTZ 的 AbsoluteMove、RelativeMove 和 GotoPreset。已用本地 SOAP 序列化测试，尚未在实体设备上执行移动验收。 |

## HTTP 接口

内置服务默认监听 `0.0.0.0:9121`。两个 GET 接口成功时返回 UTF-8 的 Prometheus 文本，媒体类型为 `text/plain`，带 `version` 参数。错误响应采用 JSON 的 `detail` 字段。按 HTTP 状态和指标判断结果，避免解析自然语言文案。

| 请求 | 认证 | 成功响应 |
| --- | --- | --- |
| `GET /metrics` | 监控端 Basic，默认关闭 | HTTP 200，当前 Exporter 进程的配置和运行状态，无需相机参数，不触发探测。 |
| `GET /probe` | 与 `/metrics` 相同 | HTTP 200，单个目标的 ONVIF 结果和有效的后台采样。调用者还需提供相机凭据。 |
| `POST /control` | 默认关闭，启用后强制独立的控制端 Basic | HTTP 200，JSON 包含 `status="success"`、规范化的 `target` 和字符串 `message`。 |

### 目标与参数

`/probe` 使用查询参数，`/control` 使用 `application/json` 对象并拒绝未知字段。两者共用以下字段。

| 字段 | 约束 |
| --- | --- |
| `target` | 必填。单个 ASCII 主机名、IPv4 或 IPv6 地址。IPv6 可加方括号。主机名转小写。协议、路径、端口、用户信息不能写入该字段。 |
| `port` | 默认 `80`，整数范围 `1–65535`。控制请求须使用 JSON 整数。 |
| `credential` | 绑定目标的凭据名，不能与 `user` 或 `password` 同用。 |
| `user`、`password` | 直接提供摄像机凭据时，用户名默认 `admin`，密码必填且非空。URL 受 `ALLOW_QUERY_CREDENTIALS` 限制，控制请求的 JSON 不受该开关限制。 |
| `profile_token`、`video_source_token` | 可选，分别精确指定 Profile 和视频源，同时指定时需同时匹配。所选 Profile 的 token 必须唯一。 |

探测可分别指定 `expected_pan`、`expected_tilt`、`expected_zoom`，必须是有限数，允许零。仅在 ONVIF 成功时回传所给的期望值。它们不会触发移动。未指定 Profile 时在符合条件的候选中按编码优先级、分辨率和设备返回顺序选择。不同通道的 `instance`、`channel` 等时序标签由抓取端保留。

控制必填 `mode`。`ptz` 表示绝对移动，`move` 表示相对移动。两者都要求至少一组坐标，`pan` 与 `tilt` 必须成对，`zoom` 可以单独提交。坐标使用有限 JSON 数值，允许零，省略的组不会补零。`preset` 模式要求非空字符串 `preset`。多源或来源不完整的多 Profile 设备必须明确指定通道。PTZ 状态与控制仅使用所选 Profile 自身或可确认同源且 token 唯一的候选。设备完全省略 PTZ 配置时，单 Profile 或明确同源的设备可以用所选 Profile 自身尝试。

### 失败边界

| 情况 | 响应 |
| --- | --- |
| ONVIF 探测失败、通道无法匹配或已提交探测超时 | `/probe` 返回 200，唯一的样本为 `probe_success 0`。 |
| ONVIF 成功，RTSP 地址不可用、尚未采样、采样失败或已过期 | `/probe` 返回 200 和 `probe_success 1`。按相应缓存及采样状态判断媒体可用性。 |
| 缺少必填请求字段、端口越界、非有限坐标、控制字段类型错误或未知字段 | 422，省略请求原文。 |
| 目标格式错误、相机凭据参数冲突或缺失、控制动作缺少坐标组或预置位、控制通道不明确 | 400。 |
| Basic 认证失败、目标或命名凭据不在允许范围 | 认证失败为 401，目标或凭据授权失败为 403。 |
| 控制未开启或使用旧的 `GET /control` | 关闭时合法 POST 为 404，GET 为 405。 |
| ONVIF 探测队列满、排队超时、控制线程忙 | 503。控制请求不排队，忙时未提交。媒体后台队列满只跳过对应刷新。 |
| 已提交的控制调用超时或其他设备错误 | 超时为 504，执行结果未知，先核实设备状态。其他控制失败为 500。 |

## 指标语义

- `/probe` 以 `probe_success` 判断 ONVIF 探测。设备信息与 Profile 信息的值为 1，信息保存在标签中。系统时差按 Exporter 时间减摄像机时间计算，单位秒。自动对焦开启为 1，手动为 0。没有取得的测量省略，有效零值保留。
- `onvif_ptz_supported=1` 表示本次至少获得一轴有限坐标。各轴独立输出。只有在设备提供同一坐标空间内的有效上下限时，才会过滤超限坐标。期望值可以在对应实测值缺失时出现。严格零值检查只丢弃三轴齐全且全为零的坐标。
- 首帧、画面分析、音频三份缓存分别计时。年龄单位秒，无条目时为 -1。年龄达到 TTL 即失效，清理前仍可能观察到过期年龄。有效的首帧失败记录会给出 `onvif_video_stream_exists=0`，没有有效记录时省略该样本。重复抓取缓存不增加后台任务数。
- 亮度和饱和度为通道均值，对比度为灰度标准差，锐度为拉普拉斯方差，红蓝通道比为无量纲值。黑屏由平均灰度严格低于阈值判定。关闭亮度同时关闭黑屏测量。关闭其他单项测量时相应样本省略。
- 音频缓存有效只说明最近一次尝试仍在有效期内。只有 `onvif_audio_probe_success=1` 时才输出音量和实际采样 Profile。静音约为 -91 dBFS。VAD 仅在成功时输出活动值，失败不影响已有音量。关闭音频时省略全部 `/probe` 音频指标，关闭 VAD 时省略两项 VAD 指标。
- `/metrics` 中 `onvif_exporter_onvif_*` 的队列和任务统计只计探测，不含控制。`queue_full_total`、`queue_timeouts_total`、`timeouts_total` 分别统计排队被拒、排队超时、提交后等待或 SOAP 调用超时。任务在同步工作结束时计入完成数，HTTP 请求超时后仍占用的线程继续计入 `in_flight`。
- 视频与音频的 `queue_size` 只计等待，`probing_targets` 包含等待及执行中的任务。`tasks_total` 统计实际完成的任务，`task_successes_total` 统计成功读取首帧或有效音量的任务。`queue_wait_seconds_total` 累计队列等待秒数，`task_duration_seconds_total` 累计执行槽占用秒数，视频包括错峰等待。`cv_cache_capacity` 是每份缓存的条目上限，旧名 `cv_cache_entries` 与 `cv_analysis_cache_entries` 同指画面分析缓存。
- 两类媒体的 `queue_full_total` 统计因满队列而跳过的刷新，`worker_errors_total` 统计工作任务抛出的异常。`cv_task_timeouts_total` 统计超出进程池解码时限的任务，`audio_task_timeouts_total` 统计耗尽全部候选共享时限的任务。某次 FFmpeg 超时后另一候选在预算内成功，仍算一次成功的音频任务。

### 可执行清单

[契约测试](../tests/test_contract.py) 直接读取下方 TOML。`probe` 列出完整能力下的 Gauge 和标签键，空数组表示无标签。`metrics` 列出默认配置下、尚未提交任何任务时的样本值。它们全部无标签，`_total` 结尾的是进程重启后重置的 Counter，其余是 Gauge。布尔值开启为 1，关闭为 0。

```toml
[probe]
probe_success = []
onvif_device_info = ["manufacturer", "model", "firmware", "mac", "encoding"]
onvif_video_stream_profile_info = ["token", "name"]
onvif_video_source_info = ["token"]
onvif_system_time_drift_seconds = []
onvif_video_resolution_width = []
onvif_video_resolution_height = []
onvif_video_framerate_limit = []
onvif_imaging_autofocus_enabled = []
onvif_ptz_supported = []
onvif_ptz_pan = []
onvif_ptz_tilt = []
onvif_ptz_zoom = []
onvif_ptz_expected_pan = []
onvif_ptz_expected_tilt = []
onvif_ptz_expected_zoom = []
onvif_video_stream_cache_valid = []
onvif_video_stream_cache_age_seconds = []
onvif_video_analysis_cache_valid = []
onvif_video_analysis_cache_age_seconds = []
onvif_video_stream_exists = []
onvif_video_is_black_screen = []
onvif_video_cv_brightness = []
onvif_video_cv_contrast = []
onvif_video_cv_saturation = []
onvif_video_cv_red_blue_ratio = []
onvif_video_cv_sharpness = []
onvif_audio_cache_valid = []
onvif_audio_cache_age_seconds = []
onvif_audio_probe_success = []
onvif_audio_mean_volume_db = []
onvif_audio_stream_profile_info = ["token", "name"]
onvif_audio_vad_probe_success = []
onvif_audio_vad_active = []

[metrics]
onvif_exporter_onvif_max_concurrency = 4
onvif_exporter_onvif_queue_capacity = 16
onvif_exporter_onvif_timeout_seconds = 8
onvif_exporter_onvif_connect_timeout_seconds = 2
onvif_exporter_onvif_read_timeout_seconds = 3
onvif_exporter_onvif_queue_size = 0
onvif_exporter_onvif_in_flight = 0
onvif_exporter_onvif_queue_full_total = 0
onvif_exporter_onvif_queue_timeouts_total = 0
onvif_exporter_onvif_timeouts_total = 0
onvif_exporter_onvif_tasks_total = 0
onvif_exporter_onvif_queue_wait_seconds_total = 0
onvif_exporter_onvif_task_duration_seconds_total = 0
onvif_exporter_prefer_h264_stream = 1
onvif_exporter_stream_cache_ttl_seconds = 180
onvif_exporter_analysis_cache_ttl_seconds = 180
onvif_exporter_cv_cache_capacity = 256
onvif_exporter_cv_cache_entries = 0
onvif_exporter_cv_stream_cache_entries = 0
onvif_exporter_cv_analysis_cache_entries = 0
onvif_exporter_cv_worker_count = 1
onvif_exporter_cv_worker_task_limit = 1
onvif_exporter_cv_worker_slots = 1
onvif_exporter_cv_queue_capacity = 2
onvif_exporter_cv_queue_size = 0
onvif_exporter_cv_probing_targets = 0
onvif_exporter_cv_task_timeout_seconds = 45
onvif_exporter_cv_task_timeouts_total = 0
onvif_exporter_cv_tasks_total = 0
onvif_exporter_cv_task_successes_total = 0
onvif_exporter_cv_queue_wait_seconds_total = 0
onvif_exporter_cv_task_duration_seconds_total = 0
onvif_exporter_cv_pool_failures_total = 0
onvif_exporter_cv_pool_restarts_total = 0
onvif_exporter_cv_queue_full_total = 0
onvif_exporter_cv_worker_errors_total = 0
onvif_exporter_cap_prop_buffersize = 1
onvif_exporter_cv_open_attempts = 3
onvif_exporter_cv_open_retry_delay_seconds = 0.5
onvif_exporter_cv_open_timeout_msec = 3000
onvif_exporter_cv_read_timeout_msec = 3000
onvif_exporter_cv_read_attempts = 3
onvif_exporter_cv_read_retry_delay_seconds = 0.3
onvif_exporter_enable_brightness = 1
onvif_exporter_enable_contrast = 1
onvif_exporter_enable_color_temperature = 1
onvif_exporter_enable_saturation = 1
onvif_exporter_enable_sharpness = 1
onvif_exporter_enable_audio = 1
onvif_exporter_enable_vad = 0
onvif_exporter_vad_aggressiveness = 2
onvif_exporter_vad_min_voiced_ratio = 0.2
onvif_exporter_audio_worker_count = 1
onvif_exporter_audio_queue_capacity = 2
onvif_exporter_audio_queue_size = 0
onvif_exporter_audio_probing_targets = 0
onvif_exporter_audio_cache_entries = 0
onvif_exporter_audio_task_timeout_seconds = 12
onvif_exporter_audio_task_timeouts_total = 0
onvif_exporter_audio_tasks_total = 0
onvif_exporter_audio_task_successes_total = 0
onvif_exporter_audio_queue_wait_seconds_total = 0
onvif_exporter_audio_task_duration_seconds_total = 0
onvif_exporter_audio_queue_full_total = 0
onvif_exporter_audio_worker_errors_total = 0
```

## 启动配置

环境变量与凭据文件在启动时读取，修改后需重启。布尔开关统一建议使用 `true`、`false`。兼容值 `1` 和 `yes` 也可开启。访问策略开关另接受 `on/off`、`0/no`，无效值拒绝启动。音频、VAD 和五项画面开关也接受 `on`。请勿依赖拼写错误或越界配置的处理结果。

| 环境变量与默认值 | 有效配置 |
| --- | --- |
| `EXPORTER_AUTH_USERNAME`、`EXPORTER_AUTH_PASSWORD`，默认未设置 | 同时设置非空 ASCII 用户名和密码，用户名不能含冒号。开启后隐藏自动文档。 |
| `ENABLE_CONTROL=false`，`CONTROL_AUTH_USERNAME`、`CONTROL_AUTH_PASSWORD` 默认未设置 | 启用控制须独立配置 Basic 凭据，格式同上，密码不得与监控端相同。 |
| `ALLOWED_TARGETS`，默认未限制 | 逗号分隔主机名、IP 或 CIDR，显式空值无效。CIDR 仅匹配传入的 IP。 |
| `CAMERA_CREDENTIALS_FILE`，默认未设置 | UTF-8 JSON 对象，凭据名对应且仅包含 `user`、`password`、非空 `targets` 数组。绑定主机可省略端口，带端口的 IPv6 用方括号。 |
| `ALLOW_QUERY_CREDENTIALS` | 未配置凭据文件时默认开启，配置后默认关闭。禁用 URL 凭据时，探测需可用的命名凭据。 |
| `EXPORTER_LOG_LEVEL=info`、`EXPORTER_ACCESS_LOG=false`、`EXPORTER_FFMPEG_VERBOSE_ERROR=false` | 日志级别允许 `debug/info/warning/error/critical`。访问日志与 FFmpeg 错误分类独立控制。 |
| `ONVIF_MAX_CONCURRENCY=4`、`ONVIF_QUEUE_MAXSIZE` 默认为并发数 × 4 | 并发数至少 1，等待上限可为 0。控制另有一个不排队的线程。 |
| `ONVIF_TIMEOUT_SECONDS=8`、`ONVIF_CONNECT_TIMEOUT_SECONDS=2`、`ONVIF_READ_TIMEOUT_SECONDS=3` | 正有限秒数。总时限包括排队，单次连接和读取受剩余时间约束。 |
| `PREFER_H264_STREAM=true`、`STRICT_ZERO_PTZ_CHECK=false` | 编码优先级和完整三轴零值过滤。 |
| `STREAM_CACHE_TTL=180`、`ANALYSIS_CACHE_TTL=180`、`REFRESH_THRESHOLD=120`、`CV_CACHE_CLEAN_INTERVAL=120` | 整数秒。两个 TTL 必须为正。达到刷新阈值或按上次抓取间隔预计下次过期时，可提前安排刷新。 |
| `CV_WORKER_COUNT=1`、`CV_WORKER_TASK_LIMIT=1`、`CV_QUEUE_MAXSIZE` 默认为槽数 × 2 | 槽数为前两项之积，三项均为正整数。 |
| `CV_PROCESS_MAX_TASKS=25`、`CV_CACHE_MAX_ENTRIES=256`、`CV_TASK_TIMEOUT_SECONDS=45` | 子进程任务上限和每份缓存容量为正整数，解码总时限为正有限秒数。 |
| `CAP_PROP_BUFFERSIZE=1`、`CV_OPEN_ATTEMPTS=3`、`CV_READ_ATTEMPTS=3` | 缓冲帧数允许 0，各尝试次数至少 1。 |
| `CV_OPEN_TIMEOUT_MSEC=3000`、`CV_READ_TIMEOUT_MSEC=3000`、`CV_OPEN_RETRY_DELAY_SECONDS=0.5`、`CV_READ_RETRY_DELAY_SECONDS=0.3` | 单次超时为至少 100 毫秒的整数，重试间隔为非负秒数。 |
| `ENABLE_BRIGHTNESS`、`ENABLE_CONTRAST`、`ENABLE_COLOR_TEMPERATURE`、`ENABLE_SATURATION`、`ENABLE_SHARPNESS` 默认开启，`BLACK_THRESHOLD=15` | 黑屏阈值按灰度范围 0–255 配置。关闭全部画面测量仍读取首帧。 |
| `ENABLE_AUDIO=true`、`AUDIO_WORKER_COUNT=1`、`AUDIO_QUEUE_MAXSIZE` 默认为线程数 × 2 | 启用时线程数和队列容量为正整数。关闭时有效线程数、容量及 VAD 开关指标均为 0。 |
| `FFMPEG_AUDIO_SAMPLE_SECONDS=2`、`FFMPEG_AUDIO_TIMEOUT_SECONDS=8`、`AUDIO_TASK_TIMEOUT_SECONDS=12` | 正有限秒数。样本至少覆盖请求时长的 90% 且不少于 20 毫秒。候选共用音频任务总时限。 |
| `ENABLE_VAD=false`、`VAD_AGGRESSIVENESS=2`、`VAD_MIN_VOICED_RATIO=0.2` | 严格程度取 0–3。人声帧比例大于等于阈值即判定活动，建议阈值大于 0 且不超过 1。 |

在项目根目录使用已安装锁定依赖的 Python 执行 `python -m unittest tests.test_contract -v`。用例在内存内调用 ASGI，使用模拟设备结果，既不监听端口也不连接设备。完整工作流和部署示例见 [README](../README.md)。
