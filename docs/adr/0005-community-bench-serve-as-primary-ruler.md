# 采纳社区标准 client（vllm bench serve）为主标尺，纪律仍套在本地四件套里

V0 的负载发生器是自研的（`suite._decode_once` 线程并发 + p50/p95 自算），只有
per-req 口径、没有 request-rate 模式、没有真实数据分布。后果是：70+ vs 15
tok/s 式的分歧无法归因，容量问题（并发扫掠、过饱和点）根本答不了；而 B 档
agent 会话——本链路的主载荷——只有手工 jsonl，没进过任何标准档位。

我们决定：**主标尺换成 `vllm bench serve`**（vLLM 0.21.0 venv 自带，零新增
依赖，业界事实标准——InferenceMAX 自己也用它当 client）。但不裸调 CLI，而是
包一层 L2c `bench_serve.py`：社区 client 只当「负载发生器 + 标准指标」，本
框架四件套（环境门 ADR-0002 / 记录层 ADR-0004 / 裁决层 / GLOSSARY 口径）套在
外面。**统一标准 = 社区负载 × 本地纪律。** GuideLLM / AIPerf 不进 V1（pip
依赖与维护成本 > 边际收益），其方法论（goodput 双阈值 SLA、trace 回放、
per-user throughput）以引用方式吸收，goodput 阈值留给真实流量画像反推（D3）。

同时登记两个已在本机 grep 确认的上游缺陷及裁决：

- **vllm#39963**：`vllm bench serve` 的 aiohttp session 默认
  `read_bufsize=64KB`，50K+ ctx 高并发下客户端吞吐塌 ~10×、TTFT 飙到分钟级
  —— 客户端伪影，服务端无辜；修复 PR #40050 的参数化在本版本不存在。
  裁决：≥50K ctx 的 perf cell **不许**用默认社区 client 并发跑；合法路径三
  选一：c=1 跑（默认守卫，长 ctx 单请求本就是目标工况）、PYTHONPATH 注入
  `sitecustomize-longctx` 放大缓冲（T4，不动共享 venv）、或 170K 特型格继续
  走内部流式 client。bench JSON 出现此类塌陷时，先怀疑客户端再怀疑引擎。
- **vllm#24684**：`--dataset-path` 不再隐含 `--dataset-name sharegpt`。
  裁决：`build_cmd` 强制显式 `dataset_name`，缺失即 `ValueError`——宁可炸在
  构造期，不许静默回落 `random` 造成口径漂移（上游实测输入 token 差 14%）。

## Considered Options

- **引 GuideLLM（vLLM 文档钦点）当主标尺**：否决理由：需要 pip 安装，违反
  "零外联 / 不动共享 venv" 的项目默认；其 sweep / 过饱和检测能力可用
  `vllm bench sweep serve` + 本框架并发扫掠覆盖。
- **裸调 `vllm bench serve`，不包一层**：否决理由：T0 第一次冒烟即
  `OSError`——served alias 不能当 tokenizer（`tokenizer_id = args.tokenizer or
  model_id`，零外网下 alias 无法解析）；且输出 JSON 字段与本框架口径不同名，
  转换不显式化就等于把"人肉对齐"制度化（G3 正是要治这个）。
- **自研 client 继续演进，不借社区**：否决理由：重复造轮子且对外不可对标；
  request-rate / prefix_repetition / goodput 这些负载画像自研成本高。
- **数据集下载 sharegpt/sonnet（真实分布）**：否决理由：违反默认零外联；
  留作决策点 D4，若开则数据集指纹一起冻结。

## Consequences

- `bench_serve.py` 的 argv 构造每次显式带 `--tokenizer <checkpoint>`、
  `--dataset-name`；alias 只出现在 `--model`。
- bench cell 与 perf cell 同门：环境门 CONTAMINATED 即 REFUSED（不出数）；
  ≥50K ctx 并发默认拒跑。身份六字段（checkpoint / cmdline / 配置指纹 /
  引擎+驱动版本 / warm-cold / PID+启动时间）由模块自动补齐，不依赖人肉。
- 新增 `q_bench_random_c4`（quick）与 `f_bench_prefixrep_c2`（full）格；
  quick 预算 +≤120s。GLOSSARY 增 §5.1 映射表；suite 的 MODEL/PORT/unit 按
  profile 注入（`qwen38-fp8-prod` / `vllm-prod`），治 G5。
- 一个不满足的后果：`per_req_tok_s`  bench 口径（1000/mean TPOT）与内部
  client 的 `warm_tok_s` 虽同源但采样实现不同，跨 client 比较要以 ITL/α 为
  桥，不能直接把两个 per-req 数相减——GLOSSARY 已注明。
