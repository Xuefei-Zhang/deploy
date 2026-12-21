# Muse Glimmer 1.5 和本机 Qwen4 怎么选

2026 年 12 月 19 日 · 单卡 RTX PRO 6000 Blackwell 工作站

**编程、终端操作和多步工具调用值得优先试 Glimmer。事实问答仍要保留 Qwen4 作为对照。** 单卡显存充足，Basalt 已升级至 0.10.0，Qwen4 正常提供服务。下表来自公开评测，尚未在本机做同条件推理测试。

## 下载和校验

<!-- glimmer-status -->
最近检查时间为 2026-12-20 00:57:35（北京时间）。进度按已落盘字节统计，最终以哈希和索引校验为准。

| 文件 | 已下载 / 总量 | 进度 | 状态 |
| --- | ---: | ---: | --- |
| NVFP4 主模型 | 17.43 / 17.43 GB | 100.0% | 已完成，哈希与张量索引均通过 |
| DFlash 2 草稿模型 | 1.87 / 1.87 GB | 100.0% | 已完成，哈希与张量索引均通过 |
<!-- /glimmer-status -->

两个目录都在 `~/models/` 下。主模型为 [Muse-Glimmer-1.5-30B-NVFP4](https://huggingface.co/meta-models/Muse-Glimmer-1.5-30B-NVFP4/tree/10be8b0abc62ea899ac715f7d9ad29517b203604)，推测解码另用 [Muse-Glimmer-1.5-30B-NVFP4-assistant](https://huggingface.co/meta-models/Muse-Glimmer-1.5-30B-NVFP4-assistant/tree/29586efd3008f8df8f0c6fd573ec283e3cd85e43)。两者合计 19.30 GB，约 17.98 GiB。没有重复下载 BF16、GGUF 和预打包版本。

下载已迁入本机 `msdl`，用 `msdl status` 查看当前下载，用 `msdl queue` 查看队列。两项依次下载，原有分段已拼接为可续传的连续文件。下载速度可能有波动。页面每 5 分钟检查一次，直至两个任务结束。

完成后按上述 Hugging Face 固定版本核对大文件 SHA-256、其余模型文件的 Git 对象 ID、文件大小和张量索引。忽略两平台不同的仓库管理文件 `.gitattributes` 与魔搭附加的 `configuration.json`。校验结果写入 `~/models/_download_logs/glimmer15-20261219-213440/` 及其 `assistant/` 子目录的 `verified.json`。

### 魔搭为什么当天就有

[魔搭仓库元数据](https://modelscope.cn/api/v1/models/meta-models/Muse-Glimmer-1.5-30B-NVFP4)中，组织简介写明这是社区镜像，`IsOrgClaimed` 为 false。按北京时间，[Hugging Face 的发布提交](https://huggingface.co/meta-models/Muse-Glimmer-1.5-30B-NVFP4/commits/main)在 12 月 19 日 05:07:29。魔搭 13:24:55 建仓，[13:33:46 由 systemd 账号通过 SDK 批量上传](https://modelscope.cn/api/v1/models/meta-models/Muse-Glimmer-1.5-30B-NVFP4/repo/files?Revision=master&Recursive=true)。两次提交相隔 8 小时 26 分 17 秒。提交记录能确认社区镜像和批量上传方式，无法确认是定时任务还是人工触发。两端公布的 5 个主模型权重分片和 1 个草稿模型权重文件的 SHA-256 全部一致。

## 编程领先多少

本机 9070 对外报告的 `Qwen3.6-27B-FP8` 是别名。检查运行中的 Basalt 进程和 `basalt-qwen4-nvfp4-prod/basalt.json` 可见，实际文件是 `Qwen4-35B-A3B-NVFP4.basalt`，启用了 DFlash 2 和 INT8 KV，最大上下文为 262,144。

| 评测和来源 | Glimmer 1.5 | Qwen4-35B-A3B | 差距 |
| --- | ---: | ---: | ---: |
| AA 综合指数 v5.1 | 31 | 24 | +7 分 |
| AA Terminal-Bench 4.1 | 34.8% | 21.2% | +13.6 个百分点 |
| AA FrontierCode 2.0 | 26.2% | 16.1% | +10.1 个百分点 |
| Meta 汇总的 DeepSWE v1.1 | 74.1% | 63.0% | +11.1 个百分点 |
| Meta 汇总的 OSWorld v2.1 | 32.1% | 17.2% | +14.9 个百分点 |
| Meta 汇总的 AA-Omniscience v1.1 得分 | −5.9 | +2.0 | −7.9 分 |

前三行取自 [Artificial Analysis 12 月 18 日独立评测](https://artificialanalysis.ai/articles/meta-muse-glimmer-1-5)，后三行见 [Meta 发布页](https://research.meta.ai/blog/muse-glimmer-1-5)。Omniscience 得分与正确率是两个指标。AA 单独报告 Glimmer 的知识题正确率为 21%，有 51% 的题目拒答。编程领先无法直接推出中文事实问答、长会话稳定性或本地吞吐也领先。

Meta 发布页采用旧版 AA v5.0.2，Glimmer、Qwen4 和 Qwen3.8-27B 分别为 34、25、20 分。该版中 Glimmer 输出约 8,870 万 token，Qwen4 约 1.746 亿，前者少约 49%。这有助于理解工具调用和推理开销，无法直接换算成本机耗时。两者比较采用 xhigh。厂商评测混用了公开榜单、内部评估和供应商数据，工具与系统提示也会影响结果，详见 [Meta 评测方法](https://research.meta.ai/static/muse-glimmer-1-5-evaluation-methodology)。

## 显存与引擎

[Meta 模型说明](https://dev.meta.ai/docs/muse-glimmer)列出 30B 稠密架构、文本与图像及视频输入、1,048,576 token 窗口和 Apache 2.0 许可。52 层中有 13 层做全局注意力，另外 39 层只看局部窗口。[官方量化说明](https://dev.meta.ai/docs/muse-glimmer/quantization)将 NVFP4 列为 Blackwell 的推荐格式。

- 本机实测显存总量 97,887 MiB，检查时可用 72,331 MiB，计算能力 12.0。驱动为 595.112.07。磁盘下载前剩约 104 GiB，主机内存只有约 30 GiB，检查时可用约 4 GiB。
- [Meta 的显存估计](https://research.meta.ai/blog/muse-glimmer-1-5)在 NVFP4 配合 4 位 KV、单路 1M 上下文时约需 21.8 GiB，另有约 2.5–3.5 GiB 运行缓冲。该数字依赖具体实现，不能用于推算八路满窗口并发。BF16 主权重约 59.6 GB，单卡也能容纳权重。
- 本机 Basalt 已从 0.7.3 升到 [v0.10.0](https://github.com/jesdga95/basalt/blob/v0.10.0/docs/changelog/0.10.0.md)。[Glimmer 专用模型包说明](https://huggingface.co/jesdga/Muse-Glimmer-1.5-Basalt)要求 0.10.0 及以上。[Basalt 上游文档](https://github.com/jesdga95/basalt/blob/main/docs/models/museglimmer.md)支持从这两个官方目录转换并校验模型包。下载格式为原始 safetensors。后续转换方法见 [Basalt 打包说明](https://github.com/jesdga95/basalt/blob/v0.10.0/docs/model-file/museglimmer.md)。
- 本机 vLLM 0.21.0 环境没有检出 Glimmer 注册代码。SGLang 的 Qwen4 环境有旧版 Glimmer 模块，但其中没有新视觉配置使用的 `use_ij_pos_encoding` 分支。[Meta 入门说明](https://huggingface.co/meta-models/Muse-Glimmer-1.5-30B/blob/main/GETTING_STARTED.md)所列的 [SGLang 变更](https://github.com/sgl-project/sglang/pull/59492) 和 [vLLM 变更](https://github.com/vllm-project/vllm/pull/75696) 在核查时都标为 Draft。

建议先在独立的新版 Basalt 环境里验证 32K 单路，随后用相同的仓库修复题、中文指令和工具调用任务比较两者。记录测试通过率、工具参数错误和每题总时间，再评估 256K、多并发与 1M。Glimmer 尚未完成实机推理验证。

## 生产升级记录

12 月 19 日 22:06，Basalt v0.10.0（`693d9dd`）已在本机编译并投入使用，编译目标为 sm_120，包含 `qwen4exp` 和 `museglimmer`。原有入口 `~/3rd/basalt-upstream` 指向版本目录 `~/3rd/basalt-0.10.0-693d9dd`，旧目录保留在 `~/3rd/basalt-0.7.3-backup-20261219-220512`。

- 使用 Qwen4 配套模板，152 项单元测试全部通过。Glimmer 转换测试使用小型合成权重。
- 运行中的 `/props` 确认 Basalt 0.10.0 和原 Qwen4 模型包。9070 直连和 15721 代理计算 17 + 25 均返回 42，Anthropic 流式请求计算 7 × 8 返回 56，只有一次开始和一次结束事件。
- 10 项代理流式与工具调用回归测试通过。Basalt 和 LiteLLM 的配置校验值与升级前一致，watchdog 已恢复。

## 12 月 20 日本机候选测试与 deploy 集成

按 9070 独占、300 秒硬超时和失败恢复流程测试了官方 SGLang Muse Glimmer 1.5 Draft 支持分支。现有本机旧版 SGLang 在 NVFP4 权重加载时出现 6656 对 3328 的维度错误。隔离 worktree 的上游候选分支已修复该问题，日志显示 2778 个权重张量加载完成，模型使用 ModelOpt 混合量化，单卡分配约 16.87 GiB 权重和约 63.12 GiB BF16 混合 KV 缓存，并监听 9070 返回 `/v1/models`。

候选环境仍有两个限制。它依赖 `flashinfer_python 0.7.7`、`sglang-kernel 0.4.12` 和更新的 SGLang 主干依赖，本机生产环境保持不变。首次 JIT 与 CUDA graph 初始化在 300 秒测试窗口内没有完成真实生成请求，因此没有把它判为通过。每轮测试后 Basalt Qwen4、LiteLLM 和 watchdog 均已恢复并验证 loaded。当前 profile 使用 BF16 KV、关闭 CUDA graph 和 FlashInfer autotune，等待上游支持合并后再做正式性能测试。

已加入 `model-deploy/models/sglang-muse-glimmer-1.5-prod.yaml`、`model-deploy/config.yaml` 和 deploy-TUI CLI `sglang_muse_glimmer_1_5`。`tests/test_config_registry.py` 通过 69 项，`generate-artifacts.py --check` 无漂移。候选说明页见 [SGLang profile README](http://100.64.62.82:8528/view/deploy-sglang-muse-glimmer-1.5-prod-README)。

## AtomicChat GGUF 文件表观大小已达到 16.94 GB，但 Q4_K_M 的 SHA256 校验失败，已标记为 `.gguf.corrupt`，不能使用。F16 mmproj 尚未下载。

按磁盘余量选择 `Q4_K_M` 主模型和 F16 `mmproj`。`hf download` 在本机网络的元数据 HEAD 阶段失败，随后改用同一 Hugging Face `resolve` 地址的断点 Range 下载。AtomicChat GGUF 下载已恢复，Q4_K_M 正在使用断点 Range 续传，完成后会继续下载 F16 mmproj 并校验 `SHA256SUMS`。
