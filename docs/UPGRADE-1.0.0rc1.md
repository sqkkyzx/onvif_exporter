# 从 v1.0.0b2 升级到 v1.0.0rc1 并演练回退

这份指南以 `v1.0.0b2`（`57efd35`）为起点，目标接口与指标见 [1.0 兼容契约](CONTRACT-1.0.md)。rc1 是候选版本。建议先迁移一个只读点位，保留原来的制品、启动配置、Prometheus 抓取任务、告警规则和仪表盘，验收通过后再切下一批。两版均使用内存缓存，切换进程会丢失缓存，无需迁移数据库。

**回退前先封住控制入口。** b2 的 `GET /control` 与监控共用 Basic 认证，且不识别 `ENABLE_CONTROL=false`。在独立于 Exporter 的入口只放行监控所需的 `GET /probe` 和 `GET /metrics`，限制直连 9121 的来源，停用旧控制调用和自动重试。若无法阻断旧控制入口，先保持隔离。

## 1. 核实两套制品

- 记录生产实例使用的镜像摘要或二进制 SHA-256、启动参数、运行账号及凭据来源。备份含密码的旧配置时限制读取权限。确认旧凭据仍有效，轮换后应同步更新回退配置。
- 目标镜像平台为 `linux/amd64`，发布包名为 `onvif-exporter-linux-x86_64-v1.0.0rc1.tar.gz`。镜像版本标签不带 `v`。核对候选制品的来源、构建提交、版本及摘要，按摘要固定部署，不依赖 `latest`。
- rc1 将原来的单文件拆为多个模块。源码部署需整体替换并按 `uv.lock` 准备独立 Python 3.14 环境。容器用新版 [Dockerfile](../Dockerfile) 重建，移除旧的 `/app/main.py` 覆盖挂载。二进制启用音频时仍需系统 FFmpeg。
- b2 发布的 Linux 二进制缺少 ONVIF 所需的 WSDL/XSD。保留实际可探测的 b2 镜像或源码环境作为回退项。**不要给 b2 传入 `--check-wsdl` 或 `--check-media`**，旧版仅识别 `--version`，其他参数可能使它直接启动监听。b2 还可能从当前目录的 `pyproject.toml` 读取版本。

在 rc1 仓库根目录用准备好的虚拟环境、系统 FFmpeg 和 promtool 执行下列离线检查。期望版本为 `onvif-exporter 1.0.0rc1`，两项自检分别输出 `ONVIF WSDL OK` 和 `ONVIF media OK`。

```bash
.venv/bin/python -B main.py --version
.venv/bin/python -B main.py --check-wsdl
.venv/bin/python -B main.py --check-media
.venv/bin/python -B scripts/check_migration.py
promtool check rules examples/prometheus/onvif.rules.yml
promtool test rules examples/prometheus/onvif.test.yml
```

[迁移演练](../scripts/check_migration.py) 需要本地 Git 标签 `v1.0.0b2` 及其对象。脚本校验完整提交 ID，在临时目录中载入原版 `main.py` 和 `pyproject.toml`，依次验证 b2、rc1 双模式、rc1 仅命名凭据和重新载入的 b2。它使用同一套本地依赖，对 ASGI 路由发起内存请求，模拟 ONVIF 返回值，检查冷缓存、HTTP 认证、参数拒绝和回退后的抓取。它不启动服务、视频或音频工作进程，不发出控制动作，也不验证已发布制品或真实设备。

对已核实来源的 **rc1** 成品另做检查。以下命令分别在解压后的 Linux 目录和已有本地镜像的主机执行。`IMAGE` 指向已核验的 rc1 镜像摘要或本地镜像 ID。

```bash
./onvif-exporter --version
./onvif-exporter --check-wsdl
ffmpeg -version
./onvif-exporter --check-media
```

```bash
docker run --rm --pull=never --network none "${IMAGE:?set IMAGE}" python main.py --version
docker run --rm --pull=never --network none "$IMAGE" python main.py --check-wsdl
docker run --rm --pull=never --network none "$IMAGE" ffmpeg -version
docker run --rm --pull=never --network none "$IMAGE" python main.py --check-media
```

## 2. 在独立实例准备凭据

1. 保持 `ENABLE_CONTROL=false`。用成对的 `EXPORTER_AUTH_USERNAME` 和 `EXPORTER_AUTH_PASSWORD` 保护两个抓取入口，并为 Prometheus 的两项任务配置对应的 `basic_auth`。用户名和密码须为非空 ASCII，用户名不能含冒号。b2 缺一项会放行，rc1 会拒绝启动。跨主机抓取时使用可信网络和 TLS。
2. 按 [凭据文件格式](../README.md#摄像机凭据与目标范围) 为只读摄像机账号设置名称、密码和明确的 `targets`。优先绑定实际 ONVIF 主机和端口，格式如 `camera.invalid:2000`。将文件只读挂载到 `CAMERA_CREDENTIALS_FILE` 指定的位置，变更后重启。另用 `ALLOWED_TARGETS` 限定主机、IP 或 CIDR。此项不带端口，CIDR 仅匹配直接传入的 IP。
3. 新实例与抓取配置一起切换时，直接设置 `ALLOW_QUERY_CREDENTIALS=false`。若同一实例必须分批接收旧查询和新查询，可临时设为 `true`。同一次请求只能选一种凭据。迁移完立刻改回 `false` 并重启，检查代理和监控平台上的历史 URL，安排旧密码轮换。启用凭据文件后，默认拒绝旧查询。
4. 暂不恢复控制自动化。如果确需启用，单独配置 `CONTROL_AUTH_USERNAME`、`CONTROL_AUTH_PASSWORD` 和 `ENABLE_CONTROL=true`，控制密码不得复用监控密码。改用带独立 Basic 认证的 JSON `POST /control`。该接口仍允许在 JSON 中传摄像机账号密码，`ALLOW_QUERY_CREDENTIALS` 只约束 URL。命名凭据文件未按调用者区分权限，需要隔离高权限相机账号时请拆分实例和凭据文件。

## 3. 同步切换 Prometheus 和告警

保留原 `target`、`port` 和期望坐标映射。按 [README 中的 Prometheus 配置指南](../README.md) 把相机任务的 `params.user`、`params.password` 一起删除，替换为凭据引用。以下是同一组目标共用账号和端口时的片段。

```yaml
params:
  credential: ["classroom"]
  port: ["2000"]
```

- b2 高阶示例使用 `__expected_pan__`，新示例使用 `__expected_pan`。原命名可保留，若改名需同时改 `labels` 和 `source_labels`。Tilt 和 Zoom 同理。传给接口的 `__param_expected_pan` 等保持不变，缺轴时跳过空值，保留真实的 `0`。
- 已有任务名可保留，在目标或 `relabel_configs` 中添加普通标签 `onvif_camera: "true"`。`onvif_cameras` 前缀仍可自动匹配。相同设备的不同通道通过 `profile_token` 或 `video_source_token` 指定，另保留普通 `channel` 标签或不同的 `instance`。对照实际视频源、画面及音频，确认每路时序唯一。标签变化会产生新时序并重置对应告警的等待时间。
- 需要检测断轨的点位加普通标签 `expect_audio: "true"`。省略时只检测已有音量的持续静音，显式 `"false"` 也关闭静音检测。要求三轴齐全的点位加 `expect_ptz: "true"`，其他设备仅检查配置了期望值的轴。两个标签均保留在 Prometheus 中。
- 用 [rc1 规则文件](../examples/prometheus/onvif.rules.yml) 替换原规则，在完整配置目录运行 `promtool check config prometheus.yml`。示例采用 60 秒抓取、30 秒评估、10 秒抓取超时，默认 ONVIF 总时限 8 秒。规则同时覆盖 30 秒抓取、20 秒抓取超时的配置。其他周期请检查 150 秒窗口和最低样本数，重新执行时序回归。并行试运行时隔离新旧规则和通知，避免旧占位值进入新规则。

| 观察结果 | rc1 的判断与处理 |
| --- | --- |
| `up=0` | 先查 Exporter 可达性、Basic 认证、参数错误和 HTTP 503 排队拒绝。 |
| `up=1`、`probe_success=0` | 请求已完成，ONVIF 探测失败。检查设备认证、通道、Media 服务和超时。其他相机指标此时省略。 |
| `probe_success=1`、视频缓存无效 | 先等待后台刷新。若持续无数据，检查 RTSP 主机名或地址与探测目标是否一致、队列和解码超时。跨主机流地址会被拒绝。 |
| `onvif_video_stream_exists=0` | 有效缓存记录了首帧读取失败。无法测量时该指标会缺失。 |
| 图像、PTZ 或音量缺失 | 去掉假定缺失等于 `0`、`-1` 或 `-99` 的仪表盘补值逻辑。图像查 `onvif_video_analysis_cache_valid`，音频同时查 `onvif_audio_cache_valid` 和 `onvif_audio_probe_success`。缓存年龄无记录时仍为 `-1`。 |

## 4. 真实环境验收清单

下面各项需要在获准的测试环境记录结果。保留制品摘要、设备型号、固件、时间、通道和脱敏后的指标，避免记录 URL 中的密码。

- [ ] 固定机、部分轴 PTZ、多通道 NVR 各选一个只读点位。确认 Media v1 服务、实际选流和通道一致。单独记录 Media2-only、HTTPS、NAT 及厂商认证兼容性。
- [ ] 每个实例分别抓取 `/metrics` 和 `/probe`。观察从冷启动到首次有效数据，再跨过至少两个缓存有效期，检查持续刷新和队列拒绝、超时计数。对比 b2 的 CPU、RSS、网络流量与采样覆盖率。
- [ ] 在隔离测试源模拟单路掉线、静音、断轨、恢复。其他设备需继续刷新。确认故障与恢复通知符合预期，静音转断轨时采样失败应能接替静音告警。
- [ ] 验证控制默认关闭，监控账号不能发控制请求。确认多源或来源不完整的设备能明确指定同源通道。真实移动需另行授权，控制超时返回 504 时先核对设备位置，避免自动重发。
- [ ] 按下节完成一次回退并确认旧采集恢复，再决定是否扩大上线范围。

## 5. 回退步骤

遇到持续鉴权失败、通道错配、告警异常、刷新长期中断或资源超出预算时，停止扩大范围。若发现凭据泄露或控制越权，先隔离入口并撤销受影响的凭据。

1. 停用控制调用，确认外部入口已经阻断旧版 `GET /control` 且无法绕过。停止向候选实例发送新请求。已提交的控制动作不会随版本回退撤销。
2. 恢复已验证的 b2 制品、旧环境和受保护的旧抓取配置。b2 需要 URL 中的摄像机密码，只传 `credential` 会返回 422。若环境禁止 URL 凭据，保持隔离并修复 rc1，避免重新暴露密码。
3. 恢复原 Prometheus 规则、仪表盘和目标标签。移除 b2 不支持的通道参数，恢复成原有点位映射。b2 无法依靠新参数区分同一主机和端口的多路通道。验证完整配置后，在维护窗口切回原抓取地址并停止重复抓取。
4. 核实旧版监控认证生效、两项任务 `up=1`、目标 `probe_success=1`，并等待旧缓存重新填充。确认只有一套规则发送通知、控制入口仍被阻断。记录失败原因和恢复耗时，保留脱敏证据供再次演练。
