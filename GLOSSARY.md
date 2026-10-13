# Deploy 术语表

本文件钉死的是**数字指的是什么**，不是**怎么测量**。凡是口径有歧义的词，这里给唯一正确说法，其余列为 `_Avoid_`。
落到文件/日志/报告里的每一个速度数字，都必须能对上这里的某一个词。

## 吞吐

**per-request tok/s（单请求吞吐）**:
单个会话实际感受到的生成速度，等于 (1+α) ÷ 每步耗时。
_Avoid_: tok/s、tps —— 单独出现时一律视为口径不明，必须补 per-request 或 aggregate。

**aggregate tok/s（聚合吞吐）**:
同一时刻全部并发请求的 tok/s 之和，等于 步速率 × (1+α) × 并发数。vLLM 日志里的 "Avg generation throughput" 是这个量，`.scratch/jcode-lifecycle.py` 的 `tps` 字段也是这个量。
_Avoid_: 总吞吐、系统速度、吞吐

**α（验收率）**:
投机解码中被接受的草稿 token 数 ÷ 草稿 token 数。它是投机解码有没有用的唯一决定变量。
_Avoid_: 命中率、接受率（易与 prefix cache 命中率混淆）

**ITL**:
客户端流式收到的相邻两个 token 之间的间隔。**跨配置比较只允许用它**，不许用整段墙钟。
_Avoid_: 单 token 延迟

**TTFT（首 token 时间）**:
从发出请求到收到第一个 token 的时间，含排队与 prefill。
_Avoid_: 首字延迟、响应时间

## 引擎

**engine step（步）**:
一次完整的模型前向。开启投机解码后，每步产出 1+α 个 token，所以"步速率"和"token 速率"不是同一个数。
_Avoid_: 迭代、轮

**MTP n**:
`--speculative-config` 里的 `num_speculative_tokens`，即每步草稿几个 token。
_Avoid_: 投机深度、draft 数

## 状态

**warm（热态）**:
同一进程内已经服务过请求的状态（kernel 已完成 autotune、前缀已进缓存）。**跨配置比较必须在热态下进行。**
_Avoid_: 稳定态

**cold（冷态）**:
进程刚启动后的首次请求，或前缀未命中导致整段重算。冷态的 TTFT 与热态不是一个量级，不可混入同一条曲线。
_Avoid_: 首次、空窗、冷启动（当指"进程启动"时另说）

## 身份

**served alias**:
客户端请求时使用的模型名。本机的 alias 是 `Qwen3.6-27B-FP8`。
_Avoid_: 模型名（单独出现时）

**checkpoint**:
磁盘上的权重目录，本机是 `Qwen3.8-27B-FP8`。alias 与 checkpoint 不同名，**任何记录基线、报告结果的地方一律以 checkpoint 为准**。
_Avoid_: 模型（单独出现时）

## 证据与记录

**baseline identity（基线指纹）**:
一条基线必须携带的一组身份字段：checkpoint、生效 cmdline、配置指纹、引擎与驱动的版本、是否热态、引擎 PID 与启动时间。指纹不匹配的基线一律作废，**不许判成 NEUTRAL**。
_Avoid_: 基线（不带指纹时）

**REFUSE-TO-MEASURE（拒不出数）**:
环境不达标（有外来 GPU 进程、宿主 swap 超过阈值、存在未登记的 9070 重启）时框架的合法结局 —— 明确拒绝产出速度数字，而不是产出被污染的数字。
_Avoid_: 测不到、失败

**noise floor（噪声地板）**:
同一配置、同一工况连测多次所得到的自身波动幅度。小于它的差异不许称作优化或退化。
_Avoid_: 误差、波动

**A 档 fixture**:
固化在仓库里的合成 prompt 集，每次测试使用同一份，含长上下文格。
_Avoid_: 测试数据

**B 档 fixture**:
真实客户端（OpenCode / Claude Code）执行一个固定任务的那次会话。
_Avoid_: 真实测试
