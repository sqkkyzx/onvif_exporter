# ONVIF Exporter

![image](ONVIF%20Exporter%20Banner.png)

## 📖 项目描述 (Description)

**ONVIF Exporter** 是一个专为安防监控系统和企业级网络设施设计的高性能 Prometheus Exporter。

它采用类似 `blackbox-exporter` 的动态探测模式，通过 ONVIF 获取固件版本、云台 PTZ 坐标和系统时间漂移，同时通过 **OpenCV** 和 **FFmpeg** 异步分析 RTSP 音视频流。

即使摄像机在线，画面仍可能出现黑屏、模糊或偏色。可结合亮度、对比度、清晰度和红蓝比等指标为不同场景设置告警阈值。

---

## ✨ 核心特性 (Features)

* **🚀 双轨制解耦架构**。ONVIF 网络请求与 CV 视频流解码分离。探测设有排队上限和总时限，PTZ 控制使用独立线程。设备发现时跳过未使用的事件订阅。
* **🧵 多 worker 自动分配**: 通过 `CV_WORKER_COUNT * CV_WORKER_TASK_LIMIT` 控制 CV 总任务槽位，让不同摄像机并行刷新，避免多路设备串行等待。
* **🛡️ 进程级内存隔离与回收 (OOM Protection)**: 针对高分辨率视频监控，将底层 C++ 库（OpenCV/FFmpeg）封装进独立进程池，并定期重建 CV 子进程，降低 native 内存长期累积导致卡顿的风险。
* **📉 H.264 优先低分辨率取流**: 通过 ONVIF `GetProfiles()` 读取所有媒体 Profile，默认优先选择 H.264，再选择低分辨率 RTSP 流进行 CV 分析，降低边缘节点 CPU 与内存压力并避开 HEVC 抖动。
* **🎙️ 音频独立选流与人声检测**: 视频继续使用低分辨率流，音量检测根据 ONVIF 音频配置选择候选 Profile；次码流没有音频时可使用带音频的主码流，并可通过 WebRTC VAD 判断人声活动。
* **🧩 流状态与分析结果分离缓存**: `onvif_video_stream_exists` 只表示最近是否读到视频首帧；亮度、黑屏、清晰度、音量等分析结果单独缓存，慢分析不会拖慢流状态落库。
* **🎯 动态期望阈值巡检**: 独创的 Label 映射魔法。支持为成百上千个摄像头单独下发 `expected_pan/tilt/zoom` 期望坐标，一旦设备被人为恶意扭动导致偏离，即可触发精准告警。
* **👁️ CV 画面与硬件故障分析**:
* **黑屏/遮挡**: 基于灰度计算的图像异常告警。
* **跑焦/起雾**: 引入拉普拉斯算子 (Laplacian) 计算画面锐度，精准抓取失焦镜头。
* **红外机械故障**: 计算红蓝通道比值，发现硬件级“红眼”偏色故障。
* **PTZ 伪造拦截**: 针对劣质定焦摄像头谎报 PTZ 坐标（0,0,0）的情况，提供严格的拦截机制，保证数据纯洁。


* **🎛️ 摄像机控制**。可选的 `POST /control` 支持绝对移动、相对移动和预置位。控制默认关闭，启用时需要独立的 HTTP Basic 凭据。

## 升级前必读

本文对应发布候选版本 **`1.0.0rc1`**。已发布的 `v1.0.0b2` 镜像不包含以下修复，旧版 Linux x86_64 二进制还缺少 ONVIF WSDL/XSD 文件。请使用对应版本的制品或从当前源码构建。请先阅读[升级及回退指南](docs/UPGRADE-1.0.0rc1.md)，核对[接口、设备兼容范围及指标契约](docs/CONTRACT-1.0.md)。历次变更见 [b3](docs/releases/v1.0.0b3.md)、[b4](docs/releases/v1.0.0b4.md) 和 [rc1](docs/releases/v1.0.0rc1.md)。

| 变更 | 迁移方法 |
| --- | --- |
| 旧的 `GET /control` 已移除 | 只有需要 PTZ 控制时才开启 `ENABLE_CONTROL`，改用独立 Basic 认证和 JSON POST 请求。 |
| 监控与控制权限分开 | 两组 Basic 用户名、密码必须各自成对配置。只设置其中一项或配置空值会导致启动失败。 |
| 可在 Exporter 端保存摄像机账号 | 仅传 `credential` 引用。配置凭据文件后，默认拒绝在抓取 URL 中传入 `user` 或 `password`。 |
| 缺失值和过期值不再填充 | 依赖 `0`、`-1` 或 `-99` 作为测量占位值的仪表盘、告警应改用状态指标。真实的 `0` 会保留，缓存年龄无记录时仍为 `-1`。 |
| 音频独立刷新 | 改用 `onvif_audio_cache_valid` 和 `onvif_audio_probe_success` 判断音量是否有效。可用 `ENABLE_AUDIO=false` 关闭全部音频工作。 |
| 多通道 PTZ 选择更严格 | 多源或来源信息不完整的多 Profile 设备必须指定通道才能控制。坐标按轴返回，缺失的轴不补零。 |
| 告警规则已更新 | 替换旧规则，自定义摄像机任务添加 `onvif_camera: "true"`，需要监测断轨的目标添加 `expect_audio: "true"`。见[告警配置](#告警规则)。 |
| RTSP 初始地址必须与目标同主机 | 若设备经 NAT、代理或域名访问，请核对设备返回的地址与探测目标。异常的备选音频地址会被跳过。 |
| 默认关闭逐次探测诊断 | 排障时设置 `EXPORTER_LOG_LEVEL=debug`。HTTP 访问日志仍由 `EXPORTER_ACCESS_LOG` 单独控制。 |

## 🛠️ 安装与部署

### 方式一：Docker 本地构建

先按下文创建 `camera-credentials.json`，再在仓库根目录执行以下命令。示例仅将端口映射到本机。跨主机抓取时，请使用受信网络、TLS 反向代理和访问控制。

```bash
docker build -t onvif-exporter:local .
docker run -d --name onvif-exporter \
  -p 127.0.0.1:9121:9121 --restart unless-stopped \
  -e ALLOWED_TARGETS=192.168.1.3,192.168.1.4 \
  -e CAMERA_CREDENTIALS_FILE=/run/secrets/cameras.json \
  -v "$PWD/camera-credentials.json:/run/secrets/cameras.json:ro" \
  onvif-exporter:local
```

### 方式二：Docker Compose

先按下文创建 `camera-credentials.json`，然后在项目根目录运行 `docker compose up -d --build`。如需监控端认证，另在环境变量中同时配置 `EXPORTER_AUTH_USERNAME` 和 `EXPORTER_AUTH_PASSWORD`，并为 Prometheus 的两个抓取任务配置相应的 `basic_auth`。

```yaml
services:
  onvif-exporter:
    build: .
    image: onvif-exporter:local
    ports:
      - "127.0.0.1:9121:9121"
    restart: unless-stopped
    volumes:
      - ./camera-credentials.json:/run/secrets/cameras.json:ro
    environment:
      CAMERA_CREDENTIALS_FILE: /run/secrets/cameras.json
      ALLOWED_TARGETS: "192.168.1.3,192.168.1.4"
      ALLOW_QUERY_CREDENTIALS: "false"
      ENABLE_CONTROL: "false"
      ONVIF_MAX_CONCURRENCY: "4"
      ONVIF_TIMEOUT_SECONDS: "8"
      CV_WORKER_COUNT: "1"
      CV_WORKER_TASK_LIMIT: "1"
      CV_QUEUE_MAXSIZE: "2"
      STREAM_CACHE_TTL: "180"
      ANALYSIS_CACHE_TTL: "180"
      REFRESH_THRESHOLD: "120"
      ENABLE_AUDIO: "true"
      AUDIO_WORKER_COUNT: "1"
      AUDIO_QUEUE_MAXSIZE: "2"
      ENABLE_VAD: "false"
```

### 方式三：Debian LXC 二进制运行

请使用包含上述修复的构建产物，文件名格式如下。

```text
onvif-exporter-linux-x86_64-vX.Y.Z.tar.gz
```

在 Debian LXC 里安装运行时依赖并启动：

```bash
sudo apt-get update
sudo apt-get install -y ffmpeg

tar -xzf onvif-exporter-linux-x86_64-vX.Y.Z.tar.gz
cd onvif-exporter-linux-x86_64-vX.Y.Z
chmod +x ./onvif-exporter

./onvif-exporter --check-wsdl
./onvif-exporter --check-media
CV_WORKER_COUNT=1 CV_WORKER_TASK_LIMIT=1 ONVIF_MAX_CONCURRENCY=4 ./onvif-exporter
```

二进制内置 Python 运行时和 Python 依赖；`ffmpeg` 仍使用系统命令，用于音频采样。服务默认监听 `0.0.0.0:9121`。

`--check-wsdl` 会离线加载设备、媒体、PTZ、图像和事件服务定义，逐一构造 SOAP 请求。成功时打印 `ONVIF WSDL OK`，失败时以非零状态退出。检查过程不会连接摄像机或启动 HTTP 服务。源码环境可运行 `python main.py --check-wsdl`。

---

`--check-media` 用本机 FFmpeg 生成合成视频和 440 Hz 音频，检查 OpenCV 在轮换后的子进程能读取首帧、进程能退出、FFmpeg 采样音量约为 -21 dBFS。全程不访问摄像机。成功输出 `ONVIF media OK`。

## 摄像机凭据与目标范围

示例 `camera-credentials.json` 使用场景名称作为键。请替换示例值，只给运行服务的账号读取权限，并将文件排除在版本管理之外。凭据在启动时读取，更新后需重启 Exporter。

```json
{
  "classroom": {
    "user": "viewer",
    "password": "REPLACE_WITH_CAMERA_PASSWORD",
    "targets": ["192.168.1.3:2000", "192.168.1.4:2000"]
  }
}
```

* 每个凭据都要列出允许使用的目标。建议绑定到具体 ONVIF 端口。只填主机名或 IP 时允许该主机的任意有效 ONVIF 端口。IPv6 带端口时写成 `[2001:db8::1]:80`。
* `ALLOWED_TARGETS` 是额外的全局限制，适用于探测与控制。CIDR 只匹配直接传入的 IP，域名须单独列出。请确保 DNS 和摄像机网络可信，并通过网络策略限制出站访问。初始 RTSP 地址检查不覆盖原生解码器后续的重定向。
* 监控端和控制端的 Basic 凭据用于访问 Exporter。摄像机凭据用于 ONVIF 和 RTSP。建议给监控端提供只读摄像机账号，控制端按需使用具备 PTZ 权限的摄像机账号。
* 旧版查询参数仅用于迁移。Exporter 会从访问日志中移除查询串，代理和 Prometheus 自身仍可能记录 URL。请限制主机上读取进程参数的权限，FFmpeg 命令行会使用带认证的 RTSP 地址。

## ⚙️ 环境变量说明

以下环境变量均为可选；不设置时使用默认值。默认值按低内存边缘节点、跨公网拉取 RTSP 画面、20-100ms 延迟的保守场景设计，优先限制内存峰值并保证长期运行稳定。

| 环境变量 | 默认值 | 用法 |
| --- | --- | --- |
| `CV_WORKER_COUNT` | `1` | CV 调度 worker 数。每个 worker 从后台队列领取不同摄像机的刷新任务。 |
| `CV_WORKER_TASK_LIMIT` | `1` | 每个 CV worker 可同时分配的任务槽数。总 CV 并发 = `CV_WORKER_COUNT * CV_WORKER_TASK_LIMIT`，对应进程池最大子进程数。 |
| `ONVIF_MAX_CONCURRENCY` | `4` | 同时执行的 ONVIF 探测线程数。PTZ 控制另用一个独立线程。 |
| `ONVIF_QUEUE_MAXSIZE` | `ONVIF_MAX_CONCURRENCY × 4` | 最多允许多少个探测请求等待空闲线程，默认 16。设为 0 时，线程全忙即拒绝新请求。 |
| `ONVIF_TIMEOUT_SECONDS` | `8` | 单次探测或控制的 ONVIF 总时限，包含排队、服务发现和后续 SOAP 请求。建议小于 Prometheus 的 `scrape_timeout`。 |
| `ONVIF_CONNECT_TIMEOUT_SECONDS` | `2` | 每次 SOAP 请求的连接超时上限，按总时限的剩余时间缩短。 |
| `ONVIF_READ_TIMEOUT_SECONDS` | `3` | 每次 SOAP 请求的读取等待上限，按总时限的剩余时间缩短。 |
| `STREAM_CACHE_TTL` | `180` | 视频流可读状态缓存寿命，单位秒。该缓存只表示最近是否成功从 RTSP 读到首帧，不等待完整分析结果。 |
| `ANALYSIS_CACHE_TTL` | `180` | 画面分析和音频采样各自的有效期，单位秒。两类结果使用独立时间戳 |
| `REFRESH_THRESHOLD` | `120` | 达到该年龄或按最近抓取间隔预计下次将过期时，触发后台刷新。建议小于两个 TTL。 |
| `BLACK_THRESHOLD` | `15` | 黑屏判定亮度阈值，范围 `0-255`。平均灰度低于该值时 `onvif_video_is_black_screen=1`。夜间红外场景可适当调低。 |
| `STRICT_ZERO_PTZ_CHECK` | `False` | 是否启用严格 PTZ 全零拦截。设置为 `true`、`1` 或 `yes` 时，只在三个轴都有效且全为零时丢弃整组。部分坐标中的零会保留。 |
| `CV_TASK_TIMEOUT_SECONDS` | `45` | 从提交给解码进程池开始计算的总时限，覆盖启动、连接、重试、读帧和图像分析。超时后终止该池。 |
| `CV_PROCESS_MAX_TASKS` | `25` | 每个 CV 子进程最多处理多少次视频分析任务后自动重建。用于释放 OpenCV/FFmpeg 可能累积的 native 内存。设置太小会增加进程重建开销，设置太大则内存回收变慢。 |
| `CV_QUEUE_MAXSIZE` | `worker slots * 2` | CV 后台刷新队列最大长度。队列满时会跳过本次后台刷新，避免请求堆积导致内存上涨。 |
| `CV_CACHE_MAX_ENTRIES` | `256` | CV 缓存最多保留多少个 target。适合限制动态 target 或异常请求造成的缓存字典增长。 |
| `CV_CACHE_CLEAN_INTERVAL` | `120` | 清理过期 CV 缓存的间隔，单位秒。流状态缓存按 `STREAM_CACHE_TTL` 清理，分析结果缓存按 `ANALYSIS_CACHE_TTL` 清理。 |
| `EXPORTER_LOG_LEVEL` | `info` | 内置服务的日志等级，可选 `debug`、`info`、`warning`、`error`、`critical`。仅 `debug` 输出逐次探测耗时、选流和入队状态。无效值会阻止启动。 |
| `EXPORTER_ACCESS_LOG` | `False` | 是否输出正常 HTTP 请求访问日志。默认关闭，避免 Prometheus 高频抓取时日志刷屏。设置为 `true`、`1` 或 `yes` 可打开。 |
| `EXPORTER_FFMPEG_VERBOSE_ERROR` | `False` | 开启时额外记录白名单内的错误分类，始终省略原始命令和 stderr |
| `FFMPEG_AUDIO_SAMPLE_SECONDS` | `2` | 单个候选的音频采样时长，单位秒，建议至少 0.02 秒 |
| `AUDIO_TASK_TIMEOUT_SECONDS` | `12` | 音频工作线程开始采样后，所有候选共用的总时限，单位秒。 |
| `FFMPEG_AUDIO_TIMEOUT_SECONDS` | `8` | 单个候选的 FFmpeg 进程超时，包含连接和采样时间 |
| `CAP_PROP_BUFFERSIZE` | `1` | OpenCV `VideoCapture` buffer size。部分 FFmpeg 后端可能不会完全遵守，但保留为可调项。 |
| `CV_OPEN_ATTEMPTS` | `3` | 单次视频流检测最多重新建立 RTSP 连接的次数。每次都会释放旧 `VideoCapture` 并创建新连接。 |
| `CV_OPEN_RETRY_DELAY_SECONDS` | `0.5` | RTSP 连接重试之间的等待时间，单位秒。正常一次成功时不会产生额外等待。 |
| `CV_OPEN_TIMEOUT_MSEC` | `3000` | OpenCV FFmpeg 后端打开 RTSP 连接的超时时间，单位毫秒。 |
| `CV_READ_TIMEOUT_MSEC` | `3000` | OpenCV FFmpeg 后端读取视频帧的超时时间，单位毫秒。底层 FFmpeg RTSP 微秒超时会由该值和打开超时自动换算。 |
| `CV_READ_ATTEMPTS` | `3` | 单次视频流检测最多尝试读取多少帧。RTSP/HEVC 偶发坏帧时，提高该值可以降低误判。 |
| `CV_READ_RETRY_DELAY_SECONDS` | `0.3` | 多次读帧之间的等待时间，单位秒。 |
| `PREFER_H264_STREAM` | `True` | ONVIF 选流时优先选择 H.264，再按分辨率最低选择。设置为 `false` 时仅按低分辨率优先。 |
| `ENABLE_BRIGHTNESS` | `True` | 关闭时省略亮度和黑屏判定 |
| `ENABLE_CONTRAST` | `True` | 是否计算对比度指标；关闭后省略该测量值。 |
| `ENABLE_COLOR_TEMPERATURE` | `True` | 关闭时省略红蓝通道比 |
| `ENABLE_SATURATION` | `True` | 是否计算饱和度指标；关闭后省略该测量值。 |
| `ENABLE_SHARPNESS` | `True` | 是否计算清晰度指标；关闭后省略该测量值。 |
| `ENABLE_AUDIO` | `True` | 关闭时跳过音频候选查询、采样和 VAD，省略相关测量和状态指标。 |
| `AUDIO_WORKER_COUNT` | `1` | 独立运行音频采样的最大线程数。 |
| `AUDIO_QUEUE_MAXSIZE` | `音频线程数 × 2` | 音频等待队列上限，默认 2。 |
| `ENABLE_VAD` | `False` | 是否启用 WebRTC VAD 人声活动检测。它分析 16 kHz、20 ms PCM 帧，不以音量阈值单独判定。 |
| `VAD_AGGRESSIVENESS` | `2` | WebRTC VAD 严格程度，`0-3`；越高越能抑制噪声，但小声人声可能更容易漏检。 |
| `VAD_MIN_VOICED_RATIO` | `0.2` | 一个采样窗口内被 WebRTC 判为语音的帧比例达到该值时，`onvif_audio_vad_active=1`。 |
| `EXPORTER_AUTH_USERNAME` / `EXPORTER_AUTH_PASSWORD` | 未设置 | 保护 `/probe`、`/metrics`，开启后隐藏自动文档。 |
| `ENABLE_CONTROL` | `False` | 显式启用 `POST /control`。 |
| `CONTROL_AUTH_USERNAME` / `CONTROL_AUTH_PASSWORD` | 未设置 | 启用控制时必填，密码不得复用监控端密码。Basic 凭据使用 ASCII，用户名不能包含冒号。 |
| `CAMERA_CREDENTIALS_FILE` | 未设置 | JSON 文件路径。每项包含 `user`、`password`、`targets`。 |
| `ALLOW_QUERY_CREDENTIALS` | 未配置凭据文件时为 `True` | 控制 `/probe` 是否允许 URL 直接传相机账号密码。 |
| `ALLOWED_TARGETS` | 未设置 | 逗号分隔的主机名、IP 或 CIDR。未配置时不限制目标，显式空值会拒绝启动。 |

### 调参建议

ONVIF、视频解码任务和音频任务的秒数超时参数均接受大于零的有限值，可填小数。默认每次探测最多等待 8 秒，建议 Prometheus 设置 `scrape_timeout: 10s` 或更长。

* 探测队列已满或排队超时会返回 HTTP 503，Prometheus 记录 `up=0`。已开始执行的 ONVIF 探测超时会返回 HTTP 200 和 `probe_success=0`。
* 总时限限制 HTTP 接口等待 ONVIF 的时间。已经进入同步网络调用的线程可能稍后才退出，在此期间仍占用一个并发名额。后台 RTSP 分析继续使用各自的超时配置。
* 为防止重定向重复发送 SOAP 指令，请直接配置可用的 ONVIF 服务地址和端口。探测与控制均不跟随 HTTP 重定向。
* 2C2G、Wyse 3040 这类边缘节点建议 `CV_WORKER_COUNT=1`、`CV_WORKER_TASK_LIMIT=1`、`CV_QUEUE_MAXSIZE=2`。
* 20 路左右摄像机、CPU/内存余量足够时，可以先试 `CV_WORKER_COUNT=4`、`CV_WORKER_TASK_LIMIT=2`、`CV_QUEUE_MAXSIZE=32`，让不同摄像机并行刷新。
* 默认刷新阈值为 120 秒，也可能提前刷新。视频流状态和分析结果的默认有效期均为 180 秒。
* 如果程序运行几小时后变卡，优先把 `CV_PROCESS_MAX_TASKS` 调小到 `10-20`，让 CV 子进程更频繁回收。
* 如果 `/metrics` 中 `onvif_exporter_cv_queue_size` 长期接近 `CV_QUEUE_MAXSIZE`，说明视频分析跟不上抓取速度。低内存机器优先增大 `REFRESH_THRESHOLD`、增大 `STREAM_CACHE_TTL` / `ANALYSIS_CACHE_TTL` 或降低 Prometheus `scrape_interval` 频率；只有内存和 CPU 还有余量时，才增加 worker slots。
* 两个 TTL 都应留出一次抓取间隔、排队和实际处理耗时的余量。抓取间隔大于等于 TTL 时，提前刷新也无法保证每次都有有效结果。

### 音频、视频与缓存

视频任务的总时限从提交给进程池开始，不计入后台队列等待和随机错峰延迟。解码超时会终止同一池的全部子进程，清除该目标旧结果并释放槽位。超时任务等待下次抓取再调度。受牵连的其他任务、进程崩溃时的在途任务可在各自原有时限内重试一次。音频线程和 ONVIF 线程独立运行。视频和音频可能同时建立 RTSP 连接，设备限制连接数时可调低并发或关闭音频。

视频先按编码优先级再按分辨率选择，H.264 主码流可能优先于 H.265 次码流。音频优先使用声明了音频配置的当前视频 Profile，尝试备用候选后保留当前视频 URI 兜底。ONVIF 查询备用 URI 另有 2 秒预算。后台采样默认单个 FFmpeg 最长 8 秒，所有候选合计 12 秒。若第一项用满 8 秒，剩余候选只能共用约 4 秒。停机时取消排队任务，已运行的 FFmpeg 可在本次时限内结束，随后不再采样下一候选。

每个候选只采集一次 16 kHz 单声道 PCM。音量和 WebRTC VAD 使用同一段音频。FFmpeg 必须正常退出，样本至少覆盖请求时长的 90%，且不少于 20 毫秒。VAD 失败仍保留有效音量。纯静音通常得到约 `-91 dBFS`。音频采样失败时省略音量，开启 `EXPORTER_FFMPEG_VERBOSE_ERROR` 可以查看错误分类。

缓存按目标、端口、账号、凭据、视频源、Profile 和流地址隔离，缓存键使用带进程随机密钥的摘要。视频、画面和音频分别计时。同一缓存键按上两次抓取的间隔估算下一次抓取时间。例如每 60 秒抓取、刷新阈值 70 秒、TTL 90 秒、任务耗时 2 秒时，第 60 秒的抓取会返回有效结果并提前刷新。排队或刷新期间只返回尚未过期的结果。队列已满时放弃本次入队，后续抓取会重新尝试。

## ⚙️ Prometheus 配置指南

以下示例搭配前面的凭据文件使用。Prometheus 与 Exporter 位于同一主机，摄像机 ONVIF 端口为 2000。抓取 `/metrics` 的独立任务用于监测 Exporter 运行情况。

```yaml
scrape_configs:
  - job_name: onvif_exporter
    metrics_path: /metrics
    # 开启监控端认证时，在两个任务中同时启用 basic_auth。
    # basic_auth:
    #   username: observer
    #   password_file: /run/secrets/exporter-password
    static_configs:
      - targets: ["127.0.0.1:9121"]

  - job_name: onvif_cameras
    metrics_path: /probe
    # basic_auth:
    #   username: observer
    #   password_file: /run/secrets/exporter-password
    scrape_interval: 60s
    scrape_timeout: 10s
    params:
      port: ["2000"]
      credential: ["classroom"]
    static_configs:
      - targets: ["192.168.1.3"]
        labels:
          expect_audio: "true"
          __expected_pan: "0.5"
          __expected_tilt: "0"
          __expected_zoom: "0.7"
      - targets: ["192.168.1.4"]
    relabel_configs:
      - source_labels: [__address__]
        target_label: __param_target
      - source_labels: [__param_target]
        target_label: instance
      - source_labels: [__expected_pan]
        regex: "(.+)"
        target_label: __param_expected_pan
      - source_labels: [__expected_tilt]
        regex: "(.+)"
        target_label: __param_expected_tilt
      - source_labels: [__expected_zoom]
        regex: "(.+)"
        target_label: __param_expected_zoom
      - target_label: __address__
        replacement: "127.0.0.1:9121"
```

`credential: ["classroom"]` 引用 Exporter 端的摄像机凭据。示例中的 `observer` 和密码文件对应 Exporter 的监控端 Basic 认证，文件需由 Prometheus 进程读取。请按实际配置修改。只给配置了期望值的坐标启用偏离告警。`expected_pan=0` 是有效的目标坐标。旧的 `user`、`password` 参数仅在允许 URL 凭据时生效，不能与 `credential` 混用。

`expect_audio` 和 `expect_ptz` 是 Prometheus 保留在目标上的普通标签，不传给 Exporter。示例中第一台需要音频并配置了三轴期望值，第二台不要求音频或 PTZ。只有水平和俯仰的设备可只填 `__expected_pan` 和 `__expected_tilt`。不要把这类点位设为 `expect_ptz: "true"`。

### 多通道摄像机或 NVR

`/probe` 和 `/control` 都支持以下可选参数。

| 参数 | 用法 |
| --- | --- |
| `video_source_token` | 限制 ONVIF 视频源，再按编码和分辨率选流。 |
| `profile_token` | 精确指定视频 Profile。若同时传入视频源，两项必须匹配。 |

示例探测 `http://127.0.0.1:9121/probe?target=192.168.1.3&port=2000&credential=classroom&video_source_token=channel2`。请替换为设备实际的源标识。对同一 IP 的不同通道，需要给抓取任务保留不同的 `channel` 或 `instance` 标签，避免时序混合。

探测按轴读取坐标。设备返回的坐标和有效限位声明在同一坐标空间时，会省略超限的轴，保留其余有效值。限位缺失、上下限无效或空间不匹配时，只检查数值是否有限。

PTZ 优先使用所选视频 Profile 自身的 PTZ 配置。切换到其他 Profile 时，双方必须声明相同的非空视频源，且候选的 Profile token 在整台设备上唯一。只有单个 Profile 或全部 Profile 明确同源、且均未声明 PTZ 配置时，才允许用当前视频 token 尝试兼容访问。多源或来源不完整的多 Profile 设备还必须在控制请求中指定 `profile_token` 或 `video_source_token`。找不到可靠的 PTZ 候选时，控制请求会在发送动作前被拒绝，探测仍保留视频数据。

Events、Imaging、PTZ 等可选服务的地址为空或无效时会跳过该服务。必需的 Media 地址缺失或无效时，探测失败。

## 🎛️ 摄像机控制 API

默认关闭。设置 `ENABLE_CONTROL=true` 以及独立的 `CONTROL_AUTH_USERNAME`、`CONTROL_AUTH_PASSWORD` 后，使用 HTTP Basic 认证访问 `POST /control`。请求体为 JSON，必须指定 `target` 和 `mode`。端口 `port` 默认 80。推荐使用绑定目标的 `credential`，也可以在 JSON 中传入摄像机的 `user` 和 `password`。以下命令会实际移动摄像机，运行前请核对预置位和设备权限。curl 会提示输入控制端的 Basic 密码。

```bash
curl --user "$CONTROL_AUTH_USERNAME" \
  --header 'Content-Type: application/json' \
  --data '{"target":"192.168.1.3","port":2000,"credential":"classroom","mode":"preset","preset":"1"}' \
  http://127.0.0.1:9121/control
```

| mode | 额外参数 | 说明 |
| --- | --- | --- |
| `ptz` | `pan` 和 `tilt` 一组，`zoom` 一组 | 绝对坐标，至少提供一组，使用 JSON 数值。 |
| `move` | `pan` 和 `tilt` 一组，`zoom` 一组 | 相对位移，至少提供一组，坐标范围由设备决定。 |
| `preset` | `preset` | 已存在的非空预置位 token，使用字符串。 |

移动时只发送给定的坐标组。例如只传 `"zoom": 0` 会发送零值变焦坐标，不会向设备发送水平或俯仰坐标。只提供 `pan` 或只提供 `tilt` 会被拒绝。设备是否支持单独变焦或转动取决于设备能力。

成功时返回包含 `status`、`target` 和 `message` 的 JSON。控制线程独立运行，不排队、不自动重试。

| HTTP 状态 | 含义 |
| --- | --- |
| 400 / 422 | 参数缺失、格式错误或通道不匹配。 |
| 401 / 403 | Basic 认证失败，或目标、凭据不在允许范围内。 |
| 404 / 405 | 控制未启用，或使用了旧的 GET 方法。 |
| 500 | ONVIF 控制失败。 |
| 503 | 控制线程忙，指令未提交。 |
| 504 | 已超时，设备可能已执行。请先确认当前位置再决定是否重新发送。 |

## 📊 核心指标字典 (Metrics Dictionary)

ONVIF 失败时，`/probe` 只返回 `probe_success 0`。成功时按设备能力、功能开关和缓存有效性返回样本。`/metrics` 返回 Exporter 自身运行状态。

| Metric Name | Type | 来源 | Labels | 描述 (Description) |
| --- | --- | --- | --- | --- |
| `probe_success` | Gauge | `/probe` | 无 | 探测是否整体成功。`1` 表示 ONVIF 网络通信和鉴权成功，`0` 表示失败。 |
| `onvif_device_info` | Gauge | `/probe` | `manufacturer`, `model`, `firmware`, `mac`, `encoding` | 设备静态信息，值固定为 `1`，具体信息通过 labels 表示。 |
| `onvif_system_time_drift_seconds` | Gauge | `/probe` | 无 | 摄像头 UTC 系统时间与 Exporter 服务器时间的漂移秒数。正数表示摄像头时间落后于服务器。 |
| `onvif_video_stream_profile_info` | Gauge | `/probe` | `token`, `name` | 实际用于 RTSP/CV 分析的 ONVIF 媒体 Profile。默认优先选择 H.264，再在同编码优先级内选择低分辨率 Profile。 |
| `onvif_video_source_info` | Gauge | `/probe` | `token` | 选中的视频源，设备未提供时省略。 |
| `onvif_audio_cache_valid` | Gauge | `/probe` | 无 | 最近一次音频尝试仍在有效期内，成功与否见 `onvif_audio_probe_success`。 |
| `onvif_audio_cache_age_seconds` | Gauge | `/probe` | 无 | 音频缓存年龄，无缓存为 -1。 |
| `onvif_audio_stream_profile_info` | Gauge | `/probe` | `token`, `name` | 最近一次分析中成功测到音量的音频 Profile；没有成功结果时不输出样本。可能与视频 Profile 不同。 |
| `onvif_audio_probe_success` | Gauge | `/probe` | 无 | 当前有有效音量时为 `1`，无结果、失败或过期时为 `0`。 |
| `onvif_audio_vad_active` | Gauge | `/probe` | 无 | 人声活动状态；仅在 `ENABLE_VAD=true` 时有效，由 WebRTC VAD 对 16 kHz 音频帧判定，不是简单音量阈值。 |
| `onvif_audio_vad_probe_success` | Gauge | `/probe` | 无 | 最近一次 WebRTC VAD 分析是否成功；`0` 时不能把 `onvif_audio_vad_active=0` 解读为无人声。 |
| `onvif_video_resolution_width` | Gauge | `/probe` | 无 | 实际用于 RTSP/CV 分析的视频编码分辨率宽度。 |
| `onvif_video_resolution_height` | Gauge | `/probe` | 无 | 实际用于 RTSP/CV 分析的视频编码分辨率高度。 |
| `onvif_video_framerate_limit` | Gauge | `/probe` | 无 | 实际用于 RTSP/CV 分析的视频编码帧率上限。 |
| `onvif_imaging_autofocus_enabled` | Gauge | `/probe` | 无 | 自动对焦状态。`1` 表示 `AUTO`，`0` 表示 `MANUAL`，无法确定时省略。 |
| `onvif_ptz_supported` | Gauge | `/probe` | 无 | 本次是否至少取得一个有效的 PTZ 坐标。仅返回实际取得的轴，单轴缺失不影响其余轴。 |
| `onvif_ptz_pan` | Gauge | `/probe` | 无 | 云台 Pan 当前坐标。仅在成功获取 PTZ 数据时设置。 |
| `onvif_ptz_tilt` | Gauge | `/probe` | 无 | 云台 Tilt 当前坐标。仅在成功获取 PTZ 数据时设置。 |
| `onvif_ptz_zoom` | Gauge | `/probe` | 无 | 云台 Zoom 当前坐标。仅在成功获取 PTZ 数据时设置。 |
| `onvif_ptz_expected_pan` | Gauge | `/probe` | 无 | 期望 Pan 坐标。仅当请求参数 `expected_pan` 存在时返回。 |
| `onvif_ptz_expected_tilt` | Gauge | `/probe` | 无 | 期望 Tilt 坐标。仅当请求参数 `expected_tilt` 存在时返回。 |
| `onvif_ptz_expected_zoom` | Gauge | `/probe` | 无 | 期望 Zoom 坐标。仅当请求参数 `expected_zoom` 存在时返回。 |
| `onvif_video_stream_exists` | Gauge | `/probe` | 无 | 是否成功从 RTSP 流中读取首帧。该指标只依赖视频首帧读取结果，不等待音频、亮度、清晰度等完整分析结果。 |
| `onvif_video_stream_cache_valid` | Gauge | `/probe` | 无 | 视频流可读状态缓存是否仍在 `STREAM_CACHE_TTL` 内。`0` 表示缺失或已过期，此时省略 `onvif_video_stream_exists`。 |
| `onvif_video_stream_cache_age_seconds` | Gauge | `/probe` | 无 | 视频流可读状态缓存年龄，单位秒；无缓存时为 `-1`。 |
| `onvif_video_analysis_cache_valid` | Gauge | `/probe` | 无 | 视频分析结果缓存是否仍在 `ANALYSIS_CACHE_TTL` 内。`0` 表示分析结果不是新鲜数据。 |
| `onvif_video_analysis_cache_age_seconds` | Gauge | `/probe` | 无 | 视频分析结果缓存年龄，单位秒；无缓存时为 `-1`。 |
| `onvif_video_is_black_screen` | Gauge | `/probe` | 无 | 黑屏判定。`1` 表示平均亮度低于 `BLACK_THRESHOLD`，`0` 表示未判定为黑屏。 |
| `onvif_audio_mean_volume_db` | Gauge | `/probe` | 无 | 16 kHz 单声道 PCM 的平均音量（dBFS），未取得有效结果时省略。 |
| `onvif_video_cv_brightness` | Gauge | `/probe` | 无 | 首帧灰度平均亮度，范围约 `0-255`。 |
| `onvif_video_cv_contrast` | Gauge | `/probe` | 无 | 首帧灰度标准差，用于表示画面对比度。 |
| `onvif_video_cv_saturation` | Gauge | `/probe` | 无 | HSV 饱和度通道平均值，用于观察画面色彩饱和程度。 |
| `onvif_video_cv_red_blue_ratio` | Gauge | `/probe` | 无 | 红蓝通道均值比值。明显偏离 `1.0` 时可用于发现偏色、IR-Cut 滤光片异常等问题。 |
| `onvif_video_cv_sharpness` | Gauge | `/probe` | 无 | 拉普拉斯方差锐度值。数值大幅下降通常提示跑焦、起雾、脏污或遮挡。 |
| `onvif_exporter_cv_worker_count` | Gauge | `/metrics` | 无 | 当前 CV 调度 worker 数。 |
| `onvif_exporter_cv_worker_task_limit` | Gauge | `/metrics` | 无 | 每个 CV worker 的任务槽数。 |
| `onvif_exporter_cv_worker_slots` | Gauge | `/metrics` | 无 | 当前 CV 总任务槽数，即 `CV_WORKER_COUNT * CV_WORKER_TASK_LIMIT`。 |
| `onvif_exporter_onvif_max_concurrency` | Gauge | `/metrics` | 无 | 当前 ONVIF 探测线程最大并发数。 |
| `onvif_exporter_onvif_queue_capacity` | Gauge | `/metrics` | 无 | ONVIF 探测等待队列容量。 |
| `onvif_exporter_onvif_timeout_seconds` | Gauge | `/metrics` | 无 | ONVIF 探测和控制总时限，单位秒。 |
| `onvif_exporter_onvif_connect_timeout_seconds` | Gauge | `/metrics` | 无 | SOAP 连接超时上限，单位秒。 |
| `onvif_exporter_onvif_read_timeout_seconds` | Gauge | `/metrics` | 无 | SOAP 读取超时上限，单位秒。 |
| `onvif_exporter_cv_queue_capacity` | Gauge | `/metrics` | 无 | 当前 CV 后台刷新队列容量。 |
| `onvif_exporter_cap_prop_buffersize` | Gauge | `/metrics` | 无 | 当前 OpenCV `CAP_PROP_BUFFERSIZE` 配置值。 |
| `onvif_exporter_cv_open_attempts` | Gauge | `/metrics` | 无 | 当前单次 CV 检测最大 RTSP 连接建立次数。 |
| `onvif_exporter_cv_open_retry_delay_seconds` | Gauge | `/metrics` | 无 | 当前 RTSP 连接重试间隔秒数。 |
| `onvif_exporter_cv_open_timeout_msec` | Gauge | `/metrics` | 无 | 当前 OpenCV 打开 RTSP 连接超时毫秒数。 |
| `onvif_exporter_cv_read_timeout_msec` | Gauge | `/metrics` | 无 | 当前 OpenCV 读取 RTSP 视频帧超时毫秒数。 |
| `onvif_exporter_cv_read_attempts` | Gauge | `/metrics` | 无 | 当前单次 CV 检测最大读帧次数。 |
| `onvif_exporter_cv_read_retry_delay_seconds` | Gauge | `/metrics` | 无 | 当前多次读帧之间等待秒数。 |
| `onvif_exporter_prefer_h264_stream` | Gauge | `/metrics` | 无 | 当前是否启用 H.264 优先选流。`1` 表示启用。 |
| `onvif_exporter_stream_cache_ttl_seconds` | Gauge | `/metrics` | 无 | 当前视频流状态缓存 TTL。 |
| `onvif_exporter_analysis_cache_ttl_seconds` | Gauge | `/metrics` | 无 | 当前分析结果缓存 TTL。 |
| `onvif_exporter_cv_cache_entries` | Gauge | `/metrics` | 无 | 当前分析结果缓存 target 数量。保留该旧指标名用于观察总体缓存规模。 |
| `onvif_exporter_cv_stream_cache_entries` | Gauge | `/metrics` | 无 | 当前视频流状态缓存 target 数量。 |
| `onvif_exporter_cv_analysis_cache_entries` | Gauge | `/metrics` | 无 | 当前分析结果缓存 target 数量。 |
| `onvif_exporter_cv_queue_size` | Gauge | `/metrics` | 无 | Exporter 当前 CV 后台刷新队列长度。长期接近 `CV_QUEUE_MAXSIZE` 表示后台分析处理不过来。 |
| `onvif_exporter_cv_probing_targets` | Gauge | `/metrics` | 无 | Exporter 当前正在排队或分析的 CV target 数量。 |

---

### 采集器故障与音频调度指标

`/metrics` 还提供以下指标。累计计数器在服务重启后重置。

| 指标 | 用途 |
| --- | --- |
| `onvif_exporter_cv_task_timeout_seconds` / `onvif_exporter_audio_task_timeout_seconds` | 视频解码与音频候选的任务总时限，单位秒。 |
| `onvif_exporter_cv_task_timeouts_total` | 超过视频解码总时限的任务数。 |
| `onvif_exporter_cv_pool_failures_total` / `onvif_exporter_cv_pool_restarts_total` | 解码池失效及实际重建次数。 |
| `onvif_exporter_cv_worker_errors_total` / `onvif_exporter_audio_worker_errors_total` | 后台任务异常次数。 |
| `onvif_exporter_cv_queue_full_total` / `onvif_exporter_audio_queue_full_total` | 因队列已满跳过的刷新次数。 |
| `onvif_exporter_enable_audio` / `onvif_exporter_enable_vad` | 音频与 VAD 是否实际启用。 |
| `onvif_exporter_audio_worker_count` / `onvif_exporter_audio_queue_capacity` | 音频并发数和等待队列容量。 |
| `onvif_exporter_audio_queue_size` / `onvif_exporter_audio_probing_targets` | 等待和全部在途音频任务数。 |
| `onvif_exporter_audio_cache_entries` | 当前音频缓存条目数。 |

### 运行监控与容量判断

以下指标在 `/metrics` 上提供，均以 `onvif_exporter_` 开头，无设备、URL 或账号标签。计数器随进程重启清零。

| 指标后缀 | 含义 |
| --- | --- |
| `onvif_queue_size` / `onvif_in_flight` | 等待进入探测线程的请求数和仍占用线程的任务数。HTTP 调用方先超时时，线程可能仍在运行。控制线程单独计算，不计入此处。 |
| `onvif_queue_full_total` / `onvif_queue_timeouts_total` / `onvif_timeouts_total` | 排队被拒、排队超时、执行阶段超时的累计次数。 |
| `{onvif,cv,audio}_tasks_total` | 已完成的任务数，包括异常结束。每个后台刷新只计一次，不重复计算缓存命中。 |
| `{onvif,cv,audio}_queue_wait_seconds_total` / `{onvif,cv,audio}_task_duration_seconds_total` | 对已完成任务累计排队等待和执行槽占用秒数。视频执行时长包括随机错峰等待。 |
| `{cv,audio}_task_successes_total` | 成功取得视频首帧或有效音量的任务次数。 |
| `audio_task_timeouts_total` | 耗尽整次采样时间预算的音频任务数。单个候选超时后回退成功不会增加该值。 |
| `cv_cache_capacity` | 每份媒体缓存的条目上限，与 `CV_CACHE_MAX_ENTRIES` 一致。 |

近 10 分钟实际首帧成功率和平均音频排队秒数可分别使用以下 PromQL。无任务完成时省略结果。

```promql
rate(onvif_exporter_cv_task_successes_total[10m])
/ (rate(onvif_exporter_cv_tasks_total[10m]) > 0)
```

```promql
rate(onvif_exporter_audio_queue_wait_seconds_total[10m])
/ (rate(onvif_exporter_audio_tasks_total[10m]) > 0)
```

## 告警规则

[设备读数判读指南](docs/DEVICE-READINGS.md)说明如何区分未声明能力、操作不支持、读数异常、采样超时和有效偏差。

将[完整规则文件](examples/prometheus/onvif.rules.yml)复制到 Prometheus 配置目录，在主配置中加入以下路径。升级时替换原有同名告警，避免重复。仅更新 Exporter 不会自动修改 Prometheus 配置。

```yaml
rule_files:
  - onvif.rules.yml
```

规则每 30 秒评估一次，提供 30 秒和 60 秒抓取的时序用例。按点位保留区分通道的标签。以 `onvif_cameras` 开头的抓取任务自动纳入，可用 `onvif_camera: "false"` 排除。其他任务名应在原有 `relabel_configs` 中加入下面两行，确保 `up` 和探测指标均保留相同的标记。不要只在 `metric_relabel_configs` 中添加。

```yaml
- target_label: onvif_camera
  replacement: "true"
```

使用 `file_sd_configs` 时可以沿用原来的坐标源标签名，将它们依次映射到 `__param_expected_pan`、`__param_expected_tilt` 和 `__param_expected_zoom`，并设置 `regex: "(.+)"` 以忽略空值。抓取间隔 30 秒、超时 20 秒的网络若经常出现连接或读取超时，可先试探测总时限 16 秒、连接 4 秒、读取 5 秒，结合等待队列和超时计数评估效果。

- **音频**。有有效音量且持续 15 分钟接近静音时触发 `OnvifAudioSilent`。设置 `expect_audio: "true"` 后，还会监测采样失败、音频指标缺失和缓存覆盖率。普通断轨约 5 分钟触发 `OnvifAudioProbeFailed`。此前持续静音的点位可以在连续两次抓取都失败后接续告警。关闭采样或状态指标缺失 5 分钟会触发 `OnvifAudioMetricsMissing`。不设标签时仅检查已有音量，设为 `"false"` 时也跳过静音告警。
- **PTZ**。偏离告警只比较配置了期望值的轴，零值有效。缺少要求的轴时，`OnvifPtzUnsupportedOrFailed` 等待 10 分钟后触发。需要三轴齐全但不检查具体位置时可以设置 `expect_ptz: "true"`。
- **缓存与画面**。规则取最近 150 秒内的最新有效值，容许短暂缺样，黑屏期间抑制同一目标的次要画质告警。收到健康测量时立即按新值判断。10 分钟内反复过期且有效率低于 80% 时另有覆盖率告警。Exporter 始终遵守 TTL，不会把已过期的值作为新测量返回。
- **采集器**。视频或音频队列持续达到 80% 或反复拒绝刷新、ONVIF 排队或探测反复超时、音频任务反复超时都会告警。缓存容量采用实际配置上限。

可在项目根目录用 [promtool 用例](examples/prometheus/onvif.test.yml)复核静音转断轨、缓存交替过期、PTZ 部分坐标和恢复时序。

```bash
promtool check rules examples/prometheus/onvif.rules.yml
promtool test rules examples/prometheus/onvif.test.yml
```

## 开发与发布

### 本地检查

在项目根目录使用 Python 3.14 和 uv，安装系统 FFmpeg 可运行合成音频用例。测试使用模拟设备、内存中的 SOAP 响应和本地媒体样本，无需摄像机密码。

```bash
uv sync --locked --no-dev
uv pip check
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python main.py --check-wsdl
.venv/bin/python main.py --check-media
.venv/bin/python main.py --version
```

[契约测试](tests/test_contract.py) 读取文档中的 TOML 基线，检查接口、默认配置、34 个探测指标与 65 个运行指标。包含原始 `v1.0.0b2` 标签及对应 Git 对象的完整检出还可运行 `.venv/bin/python -B scripts/check_migration.py`，在内存中验证升级、切换凭据和回退。

默认的 `python -m unittest discover` 也可发现完整测试集。手动调试示例见 [test_main.http](test_main.http)。把 HTTP Client 的私有变量放在本地 `http-client.private.env.json` 中。调用 `/probe` 会访问配置的设备，控制示例默认整段注释。

### 代码结构

| 文件 | 职责 |
| --- | --- |
| `main.py` | FastAPI 入口、服务生命周期、HTTP 调度和自身指标 |
| `access_policy.py` | 凭据、目标限制、监控和控制权限、日志脱敏 |
| `onvif_runtime.py` | ONVIF 线程池、排队、传输时限和会话管理 |
| `camera_probe.py` | Profile 选择、设备能力、状态和云台控制 |
| `video_analysis.py` / `audio_analysis.py` | 视频帧、音量和 VAD 分析 |
| `media_runtime.py` | 后台队列、进程池恢复和缓存 |
| `probe_metrics.py` | 摄像机 Prometheus 样本生成 |
| `media_check.py` / `scripts/check_wsdl.py` | 可在源码、镜像和单文件程序中运行的离线自检 |
| `scripts/check_migration.py` / `scripts/check_artifact.py` | b2 升级回退演练与隔离制品验收 |

### 自动发布条件

[GitHub Actions 工作流](.github/workflows/docker-build.yml) 对分支推送和拉取请求执行依赖检查、单元测试、WSDL 自检和 Prometheus 规则测试。检查通过后构建 Docker 镜像及 Linux x86_64 二进制，分别核对版本、协议定义、子进程轮换及合成音视频采样，并在隔离的网络环境验证真实 HTTP 入口和关闭行为。只有发布任务具备写入权限。

- 仅 `master` 推送且 `pyproject.toml` 高于推送前版本时进入发布流程。升版时同步更新 `uv.lock`。同版本普通提交仅验证。降版、缺少基线、已有更高版本标签或同名标签指向其他提交时中止。
- [版本检查脚本](scripts/release_version.py) 接受 `X.Y.Z`、`X.Y.Z.devN`、`X.Y.ZaN`、`X.Y.ZbN` 和 `X.Y.ZrcN`。用 `python scripts/release_version.py --before "$(git rev-parse HEAD)" --outputs` 预览工作区升版判断。只有正式版在 Release 发布成功后更新 `latest`。
- 首次发布前需保证 GHCR、Docker Hub 两个仓库的标签列表可读。工作流保存验证过的镜像、二进制、提交 SHA 和校验值，保留期设置为 30 天。[发布脚本](scripts/publish_release.py) 在写入之前核对 Git 标签、两个镜像仓库和 GitHub Release，创建缺失的标签、推送版本镜像、上传附件并发布草稿。
- **发布中断时，在原 Actions 运行中重新运行失败作业或所有作业。** 工作流按制品 ID 取回原包，允许复用指向同一提交的同名标签，已完成且摘要匹配的步骤会跳过。只允许清理本次发布草稿内同名、零字节且状态为 `starter` 的未完成上传。已上传的附件和版本镜像不会被覆盖。
- 已有标签但原包过期、丢失或不唯一，或提交、版本、摘要、Release 标记不匹配时停止。检查冲突并保留现有制品，不要移动标签或删除正式附件。
