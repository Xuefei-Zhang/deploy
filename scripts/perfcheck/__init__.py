"""perfcheck — LLM 部署性能校验框架（deploy 项目专用）.

分层证据链（自底向上，每层校验上一层）：

   L0 assets    磁盘事实：硬件规格 + 模型 config/权重字节（含 MTP 头）
   L1 theory    物理上限：roofline（decode 带宽模型 / prefill 算力模型）
   L1b spec     投机解码经济学：净收益=f(α, δ, N) + 方法下载事实 + α 实测
   L2 probe     受控微基准：solo / 并发 / 冷 prefill / GEMM 标定
   L2b segments 断点分段：queue/prefill/decode 逐段速度+效率（含 proxy 分解）
   L3 telemetry 生产遥测：/metrics + ~/vllm-logs 历史 CSV
   L4 verdict   对照裁决：实测 ÷ 理论 = 效率；A/B 基线对比 = 增益/中性/回退

核心判据：
  * 一个手段是否值得上，只由 **对照实验**（同工况 A/B + 验收率）裁决，
    不看厂商博客数字。
  * 效率 < 60% → 有配置问题；60-85% → 正常；> 90% → 核对理论输入是否算错。
  * 只读安全：probe/segments/telemetry 只发小请求 / 读计数器，不碰进程
    生命周期；真正换引擎/换 flag 的 A/B 必须走 AGENTS.md 三阶段测试
    生命周期，perfcheck 只负责记录前后数据与出裁决。

用法： cd scripts && python3 -m perfcheck <command>
  或  perfcheck <command>（~/.local/bin 有 symlink）

命令： assets / theory / probe / segments / spec / methods / alpha /
      gemm / telemetry / day / report / ab-baseline / ab-compare
"""

__version__ = "0.2.0"
