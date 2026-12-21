# Qwen4 开机部署与 GPU 软件栈分析

2026-12-10，北京时间。范围覆盖从本机开机到代理完成实际推理，以及当前内核、NVIDIA 驱动和 Qwen4 专用环境。分析基于现有日志和运行态检查。

## 结论

**开机后 7 分 37 秒，LiteLLM 首次记录推理请求返回 200。** 其中，开机巡检在模型仍在加载时触发 stop/start，两次启动相隔 80 秒。第二次启动的主模型权重加载独占 205 秒。优化顺序是先消除巡检重启，再测清冷加载和首个代理请求之间的等待。

**当前 Qwen4 可以继续使用 595.112.07 server-open。** 显卡算力、venv 的 CUDA 版本、已加载模块、NVML 和当前内核 headers 均匹配。10 月确实出现过驱动模块与 NVML 混版。今天在内核日志里反复出现的是 NVIDIA DRM 的 GEM 映射错误，还有模块签名告警。两类当前告警值得追踪，现有记录无法把它们与这次推理启动耗时建立因果关系。

## 开机到可用的分段耗时

实际运行的是 Qwen4-35B-A3B-NVFP4 + DFlash2，SGLang 监听 9070。客户端看到的服务名沿用 Qwen3.6-27B-FP8，LiteLLM 监听 15721。开机基准取 `uptime -s` 的 08:52:49。

| 时刻或区间 | 耗时 | 实际发生的事 |
|---|---:|---|
| 08:52:49 → 08:53:05 | 16 秒 | 开机到 SGLang 用户单元启动 |
| 08:53:05 → 08:53:46 | 41 秒 | 首次启动进入权重加载。32 秒出首条引擎日志，之后完成参数、tokenizer 和并行组件初始化 |
| 08:53:46 → 08:54:20 | 34 秒 | 首次开始加载主权重，随后 systemd 停止单元 |
| 08:54:20 → 08:54:25 | 5 秒 | 巡检脚本 stop 后等待并重新 start |
| 08:54:25 → 08:54:54 | 29 秒 | 二次启动。3 秒后 Python 进程出现，随后初始化 SGLang、tokenizer 和 scheduler |
| 08:54:54 → 08:58:19 | **205.05 秒** | ModelOpt Mixed Precision 主权重加载。11 个 safetensors 分片，约 44 GiB，分片进度约 193 秒，其余约 12 秒处于同一加载区间 |
| 08:58:20 → 08:58:28 | 7.43 秒 | 载入 DFlash2 draft 权重，随后初始化 draft runner |
| 08:58:28 → 08:58:39 | 约 11 秒 | 分配 Mamba 和主模型、draft 模型 KV 缓存，包括 Mamba slot-copy 内核预热 |
| 08:58:40 → 08:59:03 | 22.5 秒 | FlashInfer GDN prefill 预热，4 次 |
| 08:59:03 → 08:59:12 | 8.8 秒 | CUDA Graph 捕获，target verify 7.26 秒，draft 1.54 秒 |
| 08:59:13 → 08:59:15 | 2 秒 | Uvicorn 绑定 9070，HTTP app 完成启动 |
| 08:59:16 | 开机后 6 分 27 秒 | 后端首次记录 `GET /v1/models` 为 200，开始多模态启动预热 |
| 08:59:18 | 开机后 6 分 29 秒 | Agent sweep 记录 “Stack ready”，随即启动各 Agent |
| 08:59:21 | 开机后 6 分 32 秒 | 后端已完成多模态 `/v1/chat/completions` 和一个 `/v1/messages` 请求 |
| 09:00:07 | 开机后 7 分 18 秒 | SGLang 打印启动完成。同一秒记录预热后 `/freeze_gc` 的 10 秒客户端读超时 |
| 09:00:26 | **开机后 7 分 37 秒** | LiteLLM 日志中首个 `POST /v1/chat/completions` 返回 200 |
| 09:00:58 | 开机后 8 分 09 秒 | Agent sweep 结束。Claude、OMP、Grok 通过，OpenCode、JCode、dsh 失败 |

LiteLLM 在 08:53:29 已监听，watchdog 在 08:53:31 报代理恢复。08:55 至 08:59 上游仍在加载时，LiteLLM 多次返回 500。模型列表、引擎预热结束、首个可用代理请求和各 Agent 通过是四个可分别验收的事件。日志只给出首个观察到的代理成功，代理从何时起能够完成请求还需要持续低频探针测量。08:59:21 到 09:00:26 的 65 秒含多路请求和启动收尾，现有日志无法逐秒归因。

### 优化优先级

1. **让开机巡检等待现有加载。** 08:54:20 loop harness 记录 “Model stack not ready — attempting restore”，同秒单元被停止。`scripts/model-ready-check.sh` 的恢复路径直接 stop、sleep、start。watchdog 更早已识别出同一单元仍处于加载期。巡检应复用这一判断，等正在加载的单元完成，再根据失败、超时或主动停止状态决定是否恢复。这里观察到的两次启动间隔是 80 秒，首次若继续运行的实际节省需要重测。harness 后续也因 300 秒超时跳过本轮，说明巡检等待与真实冷启动时长需要对齐。
2. **测量 205 秒主模型加载的构成。** 同一服务日志另有 91.44、93.14、240.85 秒三次主权重加载。44 GiB 文件大于约 30 GiB 可用物理内存总量，第二次启动的服务 cgroup 峰值约 21.4 GiB，swap 峰值约 2.9 GiB。冷读、swap、CPU 权重处理及 H2D 拷贝均值得分段测量；历史记录缺少对应的高频磁盘和换页数据，193 秒分片进度覆盖整个分片加载路径。受控复测时同时记录磁盘读吞吐和延迟、进程 I/O、换页、内存压力及 loader 阶段耗时，再选择优化加载器并发、存储还是增加内存。91–93 秒只能作为历史样本，不能当作冷开机目标。
3. **用真实代理请求定义可用，延后批量验收。** 用小请求记录 15721 首个生成 token，校验响应模型与内容。将多 Agent sweep 作为后续验收，保留失败明细。单独记录多模态预热、`freeze_gc`、首个代理请求和启动时批量并发，查清尾部等待。Draft 权重和两段 CUDA Graph 本次合计约 16 秒，当前优化优先级低于主权重和巡检。

## 硬件和实际依赖

| 项目 | 本机实测 | 判断 |
|---|---|---|
| CPU / 内存 | Core Ultra 9 285K，24 逻辑 CPU，约 30 GiB OS 可见 RAM，15 GiB swap | 关注模型加载时的内存压力与换页 |
| 系统 / 模型盘 | Ubuntu 24.04.4 LTS，模型位于 CF600 2 TB NVMe 的 ext4 分区，根分区约 146 GiB 可用 | 权重已位于 NVMe，实际加载带宽仍待测 |
| GPU | RTX PRO 6000 Blackwell Workstation Edition，约 96 GiB，PCIe 能力上限 Gen5 ×16 | CUDA 算力 12.0，实测 PyTorch 可识别；链路能力上限与启动时实测速率是两个指标。[NVIDIA CUDA GPU 列表](https://developer.nvidia.com/cuda/gpus) |
| 当前内核 | 6.17.0-40-generic，匹配 headers 和 build 链接，NVIDIA vermagic 匹配；6.8.0-155 与 7.0.0-44 也有 headers 及 DKMS installed 记录 | 本次内核与模块 ABI 一致。其余内核的 DKMS 状态只说明模块已安装 |
| 驱动及用户态 | 595.112.07，Ubuntu `nvidia-dkms-595-server-open`，已加载模块、磁盘模块和 NVML 均为同一版本 | 目前 Ubuntu 本机 APT 索引的同分支候选同版。[NVIDIA 显卡支持列表](https://www.nvidia.com/en-us/drivers/details/282636/) |
| 宿主 CUDA | `nvcc` 13.2.78，启动脚本显式设置 `CUDA_HOME=/usr/local/cuda` 并添加 lib64 搜索路径 | 宿主工具链参与本部署的 JIT 和链接，需与 venv 软件包分别核验 |
| Qwen4 专用 venv | Python 3.12.3，SGLang `0.0.0.dev1+g0baf6b37b`，PyTorch 2.14.1 / CUDA 13.0，`sm_120`，sglang-kernel 0.4.11，FlashInfer 0.7.4，Triton 3.8.0，CUDA runtime 13.0.96 / NVRTC 13.0.88 | `uv pip check` 检查 209 个包通过。本次实际模型加载及推理亦成功 |

CUDA 13.x 的 minor-version compatibility 下限为 R580，受对应功能限制。CUDA 13.2 GA 随附的 Linux 驱动是 595.45.04，本机 595.112.07 在该版本之上。结合实际 `sm_120` 和推理日志，当前 Qwen4 venv 没有提出升级驱动或替换宿主 CUDA 的要求。[NVIDIA CUDA 兼容性](https://docs.nvidia.com/deploy/cuda-compatibility/latest/minor-version-compatibility.html) · [CUDA 13.2 Release Notes](https://docs.nvidia.com/cuda/archive/13.2.0/cuda-toolkit-release-notes/index.html)

## 历史报错与当前稳定维护

- **历史可证实的故障。** 10 月 10 日的修复日志显示，磁盘与已加载 NVIDIA 模块为 595.71.05，用户态 NVML 为 595.91.07，`nvidia-smi` 报 `Driver/library version mismatch`。当时 DKMS 已为运行中的 6.17.0-40 安装模块。修复日志随后记录磁盘及已加载模块统一到 595.91.07。用户记忆和这次留档吻合，是否另有历史 headers 构建失败仍缺直接日志。[Ubuntu NVIDIA 驱动与故障说明](https://ubuntu.com/server/docs/how-to/graphics/install-nvidia-drivers/)
- **今天的故障信号。** 内核日志有 `module verification failed … tainting kernel`，Secure Boot 关闭，open 内核模块实际加载成功。另有约 2,276 条 `nvidia-drm Failed to lookup gem object for mapping`，涉及显示 GEM 映射。扫描本次内核日志未发现 NVIDIA NVRM Xid 或 API mismatch。DRM 报错可以按时间与显示会话、桌面异常或 Xorg 崩溃记录对齐，当前数据不足以把它归因到 headers、模型加载或某个待升级版本。
- **维护选择。** 近期保留 595.112.07 server-open。本机 `ubuntu-drivers devices` 的通用推荐为 620-open，生产推理环境已有与 R595 匹配的运行证据。若计划升级，优先评估 Ubuntu 仓库可用的同分支补丁。NVIDIA 已发布 595.112.13，本机所查 APT 候选仍为 .07，现有发布与实测数据不足以承诺修复本机 GEM 错误或缩短加载。[NVIDIA R595.112.13 Release Notes](https://docs.nvidia.com/datacenter/tesla/tesla-release-notes-595-112-13/index.html)
- **内核维护。** 当前实际启动 6.17.0-40，已安装 HWE 元包选到 7.0.0-44，且 GRUB 配置采用位置索引 `1>2`。后续计划内核维护时，核对选择条目和实际启动版本，逐项检查 headers、DKMS 或同 ABI 预编译模块、`vermagic`、NVML 与模块版本、GPU 探针和实际代理推理，保留已验证的启动条目用于回退。将内核验证与驱动分支切换安排在不同批次，便于定位回归。[Ubuntu NVIDIA 内核模块安装方式](https://ubuntu.com/server/docs/how-to/graphics/install-nvidia-drivers/)

## 本机证据索引

- `logs/sglang-qwen4-nvfp4/serve.log` 约第 12406–12556 行，包含本次权重、缓存、预热、graph 和 `freeze_gc` 时间。
- `journalctl --user -b -u sglang-qwen4-nvfp4 -u cc-switch-proxy -u deploy-watchdog`，用于核对两次启动、代理监听与请求结果。
- `/tmp/deploy-loop-harness.log` 本次 08:54–08:59 段、`scripts/model-ready-check.sh` 约第 97 行，核对巡检恢复路径。
- `logs/agent-e2e/boot-20261210-085305.log` 与 `logs/agent-e2e/latest.json`，核对 Agent 验收结果。
- `/var/log/nvidia-driver-fix-20261010-161028.log` 及同日 `161514` 修复记录、`journalctl -k -b`，核对历史混版与本次 DRM 记录。

本次交付用现有日志作回溯，未进行受控重启或驱动升级试验。将 15721 的真实推理作为用户可用时间，开机时日志对比以北京时间为准。

## 第一次意外 stop 的具体修复方案

**让 watchdog 负责自动恢复，定时巡检只检查就绪。** 本次直接调用链是 `loop-harness.py` 先执行 `model-ready-check.sh --check-only`，探测失败后再次调用同一脚本的恢复入口。恢复入口无条件对默认模型执行 `stop → sleep 5 → start`，还会在仅有代理故障时走到同一条路径。

| 巡检观察到的状态 | 应有行为 |
|---|---|
| 9070 还未就绪，任一占用 9070 的模型单元正在启动，且在加载预算内 | 记为加载中，本轮延期。Qwen4 单元是 `Type=simple`，加载时可以已经显示 `active`；同时考虑 `activating` |
| 后端正常，代理异常 | 由 watchdog 的代理恢复分支处理，模型继续运行 |
| 用户期望状态为 `stopped` | 本轮跳过，尊重手动停止 |
| 用户期望运行，模型退出、失败或超出加载预算 | 交给 watchdog 串行处理，并在动作前复核实际单元和期望状态 |
| 后端与代理推理健康 | 巡检继续运行 Agent 任务 |

落地时先移除 `loop-harness.py` 的第二次调用，并同步检查 `loop-agent-run.sh` 和 `ci-gpu-lifecycle.sh`。前者同样直接调用有副作用的默认入口。后者有独立生命周期，需保留显式部署动作，避免由就绪探针暗中接管。共同入口 `model-ready-check.sh` 应默认只做探测，避免其他调用者重现这条路径。

用命令替身回放 08:54:20 的状态作为回归验收。输入为 `sglang-qwen4-nvfp4.service active 75s`、9070 尚未就绪、代理监听，预期是延期且模型 CLI 的 stop/start 调用数都为零。再覆盖仅代理故障、用户手动停止及已就绪三种状态。下一次获准冷启动时验证同一模型单元从开机启动连续存活到 15721 首个生成 token，并比较这次的 7 分 37 秒。已移除 harness 的第二次恢复调用，共同入口只探测。替身回放与四个回归用例均通过，未重启生产模型。
