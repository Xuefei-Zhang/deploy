# 故障分析: vLLM 400 "auto tool choice requires ..." 错误

**日期:** 2026-06-26  
**状态:** 待验证（需第三方 API Code 独立调试）

---

## 现象

- **改动前:** vllm_fp8 部署正常，Claude Code 可正常工用
- **改动后:** 启动 vllm_fp8，Claude Code 报 400:

```
auto tool choice requires enable auto tool choice and --tool-call-parser to be set
```

---

## 已知事实

### start.sh 相关参数改动

| 参数 | 旧值 | 新值 | 影响 |
|------|------|------|------|
| gpu-memory-utilization | 0.75 | 0.85 | KV cache 预算 |
| max-num-seqs | 4 | **8** | 并发序列数 |
| max-num-batched-tokens | 8392 | **16384** | 批量预填充 |
| max-num-partitioned-batches | 1 (默认) | **2** | 分区批次数 |

**以上改动与 tool_call_parser 无关。** 但需要排查互斥效应。

### vLLM 配置确认

```bash
--enable-auto-tool-choice \
--tool-call-parser qwen3_coder
```

- `qwen3_coder` 在 vLLM 0.21.0 的 `ToolParserManager.list_registered()` 已注册

---

## 排查路径

### 路径 1: 验证 start.sh 语法（最简单）

检查 start.sh 改动引入的语法错误：
- 注释格式是否正确（`#` vs `##`）
- 多余的反斜杠 `\` 行尾遗漏
- 参数值解析错误

```bash
# 验证方法
cd /home/xuefeiz2/deploy/vllm-prod
source .venv/bin/activate
python3 -c "
import sys
from vllm.entrypoints.openai.api_server import make_parser

parser = make_parser()
args = parser.parse_args([
    '--model', '/home/xuefeiz2/models/Qwen3.6-27B-FP8',
    '--gpu-memory-utilization 0.85',
    '--enable-auto-tool-choice',
    '--tool-call-parser qwen3_coder',
])
print('Parsed args successfully')
print(f'  enable_auto_tool_choice: {args.enable_auto_tool_choice}')
print(f'  tool_call_parser: {args.tool_call_parser}')
"
```

### 路径 2: vLLM 版本兼容性

**假设:** `--enable-auto-tool-choice` + `--tool-call-parser qwen3_coder` 在 vLLM 0.21.0 的行为跟 0.20.x 不一样

**排查:** 在第三方 API 环境中确认 vLLM 版本与配置兼容性

### 路径 3: cc-switch-proxy 转发异常

**假设:** cc-switch-proxy 在 Anthropic Messages 格式转发时剥离了 `tool_call_parser` 信息

**排查:** 检查 proxy 的 `proxy_post_with_data` 函数

### 路径 4: 模型 self-talk/reasoning 字段冲突

**假设:** `--reasoning-parser qwen3` 与 `--enable-auto-tool-choice` 在 vLLM 0.21.0 有互斥

**排查:** 在第三方环境中测试是否有冲突

---

## 验证步骤 (第三方 API)

```yaml
1. 使用第三方 API Cloud 部署 vLLM:
   - 同样的模型 (Qwen3.6-27B-FP8)
   - 同样的参数 (除 gpu-memory-utilization 外)
   - 不启动 cc-switch-proxy

2. 直接请求验证:
   curl http://localhost:8787/v1/messages \
     -H "Content-Type: application/json" \
     -d '{
       "model": "Qwen3.6-27B-FP8",
       "messages": [{"role":"user","content":"use ping tool"}],
       "tools": [{"type":"tool","name":"ping","description":"ping","input_schema":{"type":"object"}}],
       "tool_choice": {"type":"auto"}
     }'

3. 根据 curl 结果断代定位
```

---

## 最可能的两个根因（按概率排序）

### #1: vLLM 启动参数解析错误 (65% 概率)

改动引入了注释语法问题，导致某个参数没被正确解析。**具体可疑点:**

```
## 旧配置注释
--tool-call-parser qwen3_coder \
```

start.sh 开始部分还在 `##` 注释里，但 `##` 可能被 `cat` 命令意外解析了。

**临时验证:** 在终端直接运行 vLLM（不用 start.sh），确认参数本身可用：

```bash
source /home/xuefeiz2/deploy/vllm-prod/.venv/bin/activate
vllm serve /home/xuefeiz2/models/Qwen3.6-27B-FP8 \
  --gpu-memory-utilization 0.85 \
  --enable-auto-tool-choice \
  --tool-call-parser qwen3_coder \
  --max-num-seqs 4 \
  # 保持其他参数最小化，仅验证参数组合是否解析正确
```

### #2: max-num-partitioned-batches 冲突 (25% 概率)

vLLM 0.21.0 的 `--max-num-partitioned-batches 2` 可能与 `--enable-auto-tool-choice` 在 model-verification 路径有互斥。

**排查:** 在第三方环境中单独测试设置此参数后是否正常

---

## 改动前的已知工作配置

```bash
# start.sh 修改前（正常工作）
--gpu-memory-utilization 0.75 \
--max-num-seqs 4 \
--max-num-batched-tokens 8392 \
--enable-auto-tool-choice \
--tool-call-parser qwen3_coder \
# max-num-partitioned-batches 没有显式设置 (默认 1)
```

## 改动后的配置

```bash
--gpu-memory-utilization 0.85 \
--max-num-seqs 8 \
--max-num-batched-tokens 16384 \
--max-num-partitioned-batches 2 \
--enable-auto-tool-choice \
--tool-call-parser qwen3_coder \
```

**关键新增点:** `--max-num-partitioned-batches 2`

---

*注意: 400 的具体错误信息已确认包含 "tool call parser not set"，但确切的完整信息需要部署后抓取。*
