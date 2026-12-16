# ONVIF Exporter 1.0.0b3 复审与后续计划

2026-12-16 · 对比基线 [v1.0.0b2](https://github.com/sqkkyzx/onvif_exporter/releases/tag/v1.0.0b2)（`57efd35`）· 本地开发版

**保留 `1.0.0b3` Beta。** 复审列出的九项问题已在本地处理。下表记录修复结果和对应回归。升级时需同步替换告警规则，控制接口和缺失值语义也有调整，详见 [README](../README.md#升级前必读)。

## 九项修复与验收

| 范围 | 当前行为 | 离线验证 |
| --- | --- | --- |
| PTZ 来源 | 使用所选 Profile 自身或明确同源且 token 唯一的 PTZ Profile。多源或来源不完整的多 Profile 设备控制时必须明确选择通道。 | [选择和拒绝路径](../tests/test_channels.py) |
| 可选服务地址 | 逐项过滤无效 XAddr。Media 缺失时明确失败。 | [模拟 SOAP 能力响应](../tests/test_onvif_transport.py) |
| 视频总时限 | 默认 45 秒，卡死后终止整个解码池。其他受影响任务在原时限内最多重试一次。 | [阻塞子进程、并发超时和下一目标恢复](../tests/test_media_runtime.py) |
| PTZ 坐标 | 每轴只输出有限值。保留零值，严格全零检查仅针对齐全的三轴。移动可只提交 PanTilt 或 Zoom。 | [部分坐标与指标输出](../tests/test_probe_metrics.py)和[移动请求序列化](../tests/test_onvif_transport.py) |
| 发布恢复 | 原运行复用提交和制品，校验已有标签、镜像和附件，仅补发缺项。 | [升版判定](../tests/test_release_version.py)和[逐步中断模拟](../tests/test_publish_release.py) |
| 音频关闭 | 取消排队任务。线程中的当前采样结束或超时后不再拉起下一候选。 | [采样期间停机](../tests/test_audio_shutdown.py) |
| 音轨断开 | 对标有 `expect_audio="true"` 的点位区分静音、采样失败和指标缺失。 | [静音转断轨、抓取抖动及恢复](../examples/prometheus/onvif.test.yml) |
| 音频总时限 | 单候选最长 8 秒，全部候选共享 12 秒，均可调整。 | [采样预算](../tests/test_audio_analysis.py) |
| 缓存间歇过期 | 按同键的抓取间隔提前刷新并保留 TTL 硬过期。规则跨过短缺样，长期低覆盖率另行告警。 | [刷新时序](../tests/test_refresh.py)和[规则时序](../examples/prometheus/onvif.test.yml) |

尚未连接摄像机、运行真实发布流程或验证本版的两种 Linux 制品。建议在非发布分支先完成制品验证，再决定是否推送升版提交到 `master`。

## 原始复审记录

以下四项为修复前的现象和验收要求，源码链接指向当前实现。

| 顺序 | 发现与证据 | 建议修复与验收 |
| --- | --- | --- |
| 1 | **显式选定通道仍可能选到来源不明的 PTZ。** [通道筛选](../camera_probe.py) 只统计非空来源。[控制路径](../camera_probe.py) 复用兼容回退。构造一个来源 A 的视频 Profile 和另一个未声明来源的 PTZ Profile，指定 A 后仍会选中后者。离线仅验证了选择结果，未发送控制命令。 | 写操作只接受明确选中的 Profile 或可证明同源的候选。无法确认时拒绝控制，请求不得抵达 PTZ 服务。保留同源主辅码流的正常回退。来源不完整的 NVR 先保持 `ENABLE_CONTROL=false`。 |
| 2 | **可选服务的异常地址会导致整次探测失败。** [地址改写](../onvif_runtime.py) 遍历所有服务。在[模拟能力响应](../tests/test_onvif_transport.py)中只清空 Events、Imaging 或 PTZ 的 `XAddr`，即可在读取设备信息前失败，连已禁用的 Events 也会影响结果。 | 逐项验证地址，跳过无效可选服务，明确报告缺少必需的 Media 服务。覆盖空值、畸形地址、合法占位地址与 IPv6，断言仍可读取可用媒体。 |
| 3 | **解码进程卡住时无法恢复。** [VideoPool.run](../media_runtime.py) 等待结果，只有进程异常退出才重建。[OpenCV](../video_analysis.py) 配置了打开和读帧超时。若原生调用一直不返回，默认唯一视频槽位就会被占满。此项为代码路径推断。 | 为整个视频任务设置时限，超时后终止失效进程、释放任务标记并恢复调度。用阻塞任务验证下一目标能得到新样本，其他并发任务不会重复重建池，音频和 ONVIF 可继续工作。 |
| 4 | **部分 PTZ 坐标被整组丢弃。** [状态读取](../camera_probe.py) 同时访问 PanTilt 与 Zoom。模拟设备只返回其中一组时，另一组的有效测量也会丢失，导致 [PTZ 偏离规则](../examples/prometheus/onvif.rules.yml) 漏报。 | 按轴保留有限值，包括零。分别覆盖仅 PanTilt、仅 Zoom、无坐标和全零。明确需要 PTZ 的点位才告警，区分能力缺失、读取失败和位置偏离。 |

[ONVIF 的 PTZVector 定义](https://github.com/onvif/specs/blob/development/wsdl/ver10/schema/onvif.xsd#L5280-L5293) 允许 PanTilt 和 Zoom 分别缺省。当前锁定依赖附带的 `onvif.xsd` 也使用相同约束。

## 后续运行可靠性和告警质量

1. **排队和超时观测**。已有视频任务超时计数。后续补充 ONVIF 等待数及实际在用线程、媒体任务队列等待时长和执行时长，区分调用方超时和实际线程释放。指标标签不要携带 URI、凭据或异常文本。参见 [Prometheus 线程池指标建议](https://prometheus.io/docs/practices/instrumentation/#threadpools) 和 [Requests 超时语义](https://requests.readthedocs.io/en/latest/user/quickstart/#timeouts)。
2. **减少重复通知**。验证 [现有规则](../examples/prometheus/onvif.rules.yml) 在不同抓取周期的行为。为黑屏、偏色、低对比度设置抑制关系。静音转采样失败期间两条告警可能短暂重叠。
3. **按实际任务评估成功率**。目前五分钟均值会重复统计缓存值。后续按后台任务成功数和完成数计算实际首帧成功率。队列压力应结合已有的 `*_queue_full_total`，缓存占用阈值应引用实际容量。

## 制品与协议兼容性

- **构建与发布**。核对 [工作流](../.github/workflows/docker-build.yml) 使用的 GHCR 和 Docker Hub 标签读取权限，以及原始发布包的保留策略。后续固定 PyInstaller、hooks、uv 和基础镜像版本，维护定期更新流程。
- **解码进程回收。** [Python 3.14 文档](https://docs.python.org/3.14/library/concurrent.futures.html#concurrent.futures.ProcessPoolExecutor) 记录了 3.14.7 修复的一处 `max_tasks_per_child` 回收死锁。建议核实镜像和二进制的实际 Python 补丁版本，至少覆盖两次进程回收。若使用 `kill_workers()`，应计入整个池的其他在途任务一起终止的影响。
- **协议演进。** 目前锁定的 `onvif-zeep 0.2.12` 服务表提供 Media v1，未注册 Media2。先保留旧设备路径，再验证 Media2 服务发现、Profile 映射、HTTPS 及认证兼容性。根据 [ONVIF 的 Profile S 过渡说明](https://www.onvif.org/profiles/profile-s/profile-s-deprecation-qna/)，2027 年 3 月 31 日为新产品和新固件提交 Profile S 符合性申请的截止日。既有设备不会因日期到来而自动失效。

## 后续里程碑与建议验收条件

| 目标版本 | 验收条件 |
| --- | --- |
| `1.0.0b3` | 在非发布分支验证 Linux 二进制和 Docker 镜像均能离线完成一次合成视频解码与音频采样，确认多进程启动与退出。 |
| `1.0.0b4` | 能基于指标定位排队、超时和缓存失效。用固定摄像机、PTZ 和多通道 NVR 做只读兼容回归，记录设备固件与协议支持情况。 |
| `1.0.0rc1` | 冻结 API 和指标语义，验证从 b2 升级、回退以及发布中断恢复。明确 Media2 与认证支持矩阵，不对未验证设备承诺兼容。 |
| `1.0.0` | 建议至少 20 路运行 7 天，记录刷新覆盖率、队列等待、RSS 趋势和异常恢复。健康通道在部分设备离线时继续产出新样本，日志不出现凭据，容器和二进制行为一致。 |

画面冻结、机位变化和分时段基线排在上述可靠性工作之后。先从静止画面与冻结画面的区分入手，使用有标注的样本评估误报，再决定是否默认启用。
