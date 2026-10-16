# coder390 多模态 500 根因分析：prompt 文本中的字面量 `<image>` 哨兵

- **日期**：2026-10-16
- **环境**：9070 = `sglang-coder390-mixed`（Qwen3.8-27B-Coder390 NVFP4 W4A4-W8A8 + DFlash2，SGLang），对外 alias `Qwen3.6-27B-FP8`；15721 = LiteLLM 代理
- **客户端**：jcode 0.98.1，session `session_cactus_1792140033711_a7d371a2fe6122cc`（PID 158659，cwd `/home/xuefeiz2/data/sinsoft`）
- **状态**：根因已闭环，**未改动任何服务**；仅向 9070 发送过若干 ≤8 token 的探针请求

---

## 事故记录（谁、什么情况、什么错误）

| 字段 | 值 |
|---|---|
| **时间** | 2026-10-16 `17:42:24` 起持续报错；跨 18:16 重启仍在，至 `19:55` 仍在重试 |
| **报错方（Agent / 客户端）** | **jcode 0.98.1**，session `session_cactus_1792140033711_a7d371a2fe6122cc`（PID 158659，cwd `/home/xuefeiz2/data/sinsoft`），provider `openai-compatible`，经 LiteLLM 15721 |
| **服务端** | 9070 `sglang-coder390-mixed`（Qwen3.8-27B-Coder390 NVFP4 W4A4-W8A8 + DFlash2），对外 alias `Qwen3.6-27B-FP8` |
| **错误（客户端）** | HTTP `500` + `litellm.MidStreamFallbackError: litellm.InternalServerError: AnthropicException - Internal server error` |
| **错误（服务端）** | `Mismatch: More 'IMAGE' tokens found than corresponding data provided.` → `RuntimeError: An exception occurred while loading multimodal data:`（detail 为空） |
| **触发原因** | assistant 在一条 tool_use bash 命令中写入字面量 `<image>`，该消息随对话历史**每轮重发** |
| **处置** | 未动服务；**重启无效**（毒在客户端历史），需删除该 turn 或对该 session `/compact` |
| **是否影响其它 Agent** | 仅 jcode 的 cactus session 命中；同客户端 mushroom/panda 有图但干净、giraffe/tulip/unicorn 有 sentinel 但无图暂不触发（见 §5）。其它走 15721 的 agent（Claude Code / OpenCode 等）未受影响 |

---

## TL;DR

**不是服务端 bug，也不是权重/显存问题** —— 是某个 agent session 的历史里混进了一个字面量字符串 `<image>`，SGLang 会把它当成一个真实的图片占位符。该 session 带 7 张图 + 1 个 `<image>` 字面量 ⇒ 文本里 8 个占位符 vs 7 份图像数据 ⇒ `StopIteration` ⇒ 500，且**每次重试都失败、重启服务也无效**（毒在客户端历史里）。

触发事件是一条 assistant 写下的 bash 命令：

```python
prompt = "<image>Detect all objects in this exam room scene."
```

---

## 1. 现象

jcode 对该 session 的每一次请求：

```
POST http://localhost:15721/v1/chat/completions
model: Qwen3.6-27B-FP8
status: 500 Internal Server Error
response: {"error":{"message":"litellm.MidStreamFallbackError: litellm.InternalServerError:
           AnthropicException - Internal server error. ...","code":"500"}}
```

后端 `logs/sglang-coder390-mixed/serve.log` 对应时刻：

```
Mismatch: More 'IMAGE' tokens found than corresponding data provided.
OpenAI stream raised mid-flight: An exception occurred while loading multimodal data:
RuntimeError: An exception occurred while loading multimodal data:
```

调用栈（`/v1/messages` 路径）：

```
entrypoints/anthropic/serving.py:1015   _generate_anthropic_stream
entrypoints/openai/serving_chat.py:1956 _generate_chat_stream
managers/tokenizer_manager.py:902       generate_request
managers/tokenizer_manager.py:1154      _tokenize_one_request
multimodal/processors/qwen_vl.py:1193   process_mm_data_async
multimodal/processors/qwen_vl.py:1014   _process_mm_data_uncached
multimodal/processors/base_processor.py:1284  load_mm_data
multimodal/processors/base_processor.py:1466  legacy_load_mm_data   -> next(task_info_iter) -> StopIteration
multimodal/processors/base_processor.py:1512  legacy_load_mm_data   -> raise RuntimeError
```

> 注意 `RuntimeError` 的 detail 是**空的**（`...multimodal data: ` 后面什么都没有），这也是上游的小缺陷。

---

## 2. 机制

### 2.1 占位符正则

`/home/xuefeiz2/3rd/llm_inference/sglang/python/sglang/srt/multimodal/processors/qwen_vl.py:397-403`

```python
# Also match the legacy sglang <image> sentinel used by /generate,
# so the artifact fast path can normalize it before build_input_ids.
self.mm_tokens = MultimodalSpecialTokens(
    image_token="<|vision_start|><|image_pad|><|vision_end|>",
    image_token_id=hf_config.image_token_id,
    image_token_regex=re.compile(
        r"<\|vision_start\|>(?:<\|image_pad\|>)+<\|vision_end\|>|<image>"
    ),
    ...
).build(_processor)
```

关键点：正则末尾的 **`|<image>`** —— 任何出现在 **prompt 文本**里的字面量 `<image>` 都会被匹配成一个 IMAGE 占位符。

### 2.2 计数与取数必须一一对应

`base_processor.py:1093-1150` `submit_data_loading_tasks()`：按正则切分文本，每遇到一个 IMAGE 占位符就 `next(data_iterator)` 取一份图像数据；取不到就打出 warning 并**提前返回**（`task_info` 被截断）。

`base_processor.py:1466` `legacy_load_mm_data()` 拿着被截断的 `task_info` 继续 `next()` ⇒ `StopIteration` ⇒ 1512 行抛 `RuntimeError` ⇒ 500。

### 2.3 为什么 fast path 正常、legacy path 挂

注释里写明：遗留 `<image>` sentinel 只在 **artifact fast path** 里被 normalize；`legacy_load_mm_data` 这条慢路径不做 normalize，直接把 `<image>` 当真图计数。本环境走的就是 legacy 路径。

**后果**：模型/agent 只要在任意文本里"复述"了这个 token（写代码、写 HTML/SVG、贴模板、复述报错信息……），整个会话就中毒，且**不可自愈**。

---

## 3. 复现步骤（A/B/C/D）

### 3.1 脚本

`/tmp/opencode/mm_image_test.py`：

```python
#!/usr/bin/env python3
"""Minimal A/B/C/D probe: does the plain '<image>' sentinel in prompt text
trigger 'Mismatch: More IMAGE tokens than data' on the legacy mm path?

Non-destructive: tiny requests (max_tokens=8) to the live 9070 backend.
"""
import base64, json, urllib.request, urllib.error

PNG_1x1 = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8"
           "z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")

URL = "http://localhost:9070/v1/messages"
MODEL = "Qwen3.6-27B-FP8"


def call(name, content):
    body = {
        "model": MODEL,
        "max_tokens": 8,
        "messages": [{"role": "user", "content": content}],
    }
    req = urllib.request.Request(
        URL,
        data=json.dumps(body).encode(),
        headers={"content-type": "application/json", "anthropic-version": "2023-06-01"},
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            txt = r.read().decode()
            print(f"[{name}] HTTP {r.status}  -> {txt[:200]!r}")
    except urllib.error.HTTPError as e:
        txt = e.read().decode()
        print(f"[{name}] HTTP {e.code}  -> {txt[:300]!r}")
    except Exception as e:
        print(f"[{name}] EXC {type(e).__name__}: {e}")


img = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG_1x1}}
txt_plain = {"type": "text", "text": "say hi in one word"}
txt_sentinel = {"type": "text", "text": "<image>say hi in one word"}
txt_tmpl = {"type": "text", "text": "<|vision_start|><|image_pad|><|vision_end|>say hi"}

call("A  image + plain text", [txt_plain, img])
call("B  image + literal <image>", [txt_sentinel, img])
call("C  image + literal <|image_pad|> template", [txt_tmpl, img])
call("D  no image + literal <image>", [txt_sentinel])
```

运行：

```bash
cd /tmp/opencode && python3 mm_image_test.py
```

### 3.2 实测结果

| 用例 | Payload | 结果 |
|---|---|---|
| **A** | 1 图 + 纯文本 | **200 OK** |
| **B** | 1 图 + 字面量 `<image>` | **500** `Internal server error` |
| **C** | 1 图 + `<\|vision_start\|><\|image_pad\|><\|vision_end\|>` | **500** `Internal server error` |
| **D** | 字面量 `<image>`，**不带图** | **200 OK**（不进 mm 路径，不触发） |

原始输出：

```
[A  image + plain text] HTTP 200  -> '{"id":"msg_0eefb8d1df0f4fda84a77851ee6c43f7",...,"stop_rea'
[B  image + literal <image>] HTTP 500  -> '{"type":"error","error":{"type":"api_error","message":"Internal server error"}}'
[C  image + literal <|image_pad|> template] HTTP 500  -> '{"type":"error","error":{"type":"api_error","message":"Internal server error"}}'
[D  no image + literal <image>] HTTP 200  -> '{"id":"msg_92d6028938b642088c0dcd7d55d296a9",...,"stop_reason":"ma'
```

结论：**只要有图 + 文本里出现 sentinel 字面量 ⇒ 必 500**。D 说明"无图"时 mm 路径根本不进，因此 giraffe/tulip/unicorn 这类"有 sentinel 但没图"的 session 不会挂。

---

## 4. 证据链（为什么确定就是 cactus 的这条消息）

### 4.1 时间戳 1 秒吻合

- 触发消息 `message_1792143743459_16783377279950212171` 生成时间：**`2026-10-16 17:42:23.459`**
- serve.log 中**第一条** `Mismatch`：**`17:42:24`**（此前从未出现过）

| 时刻 | 事件 |
|---|---|
| 17:42:23.459 | assistant 写下 `prompt = "<image>Detect all objects..."` |
| 17:42:24 | 第一次 `Mismatch: More 'IMAGE' tokens found than corresponding data provided.` |

### 4.2 毒字符串全库唯一

对 session 存储做全量计数：

| 字面量 | `.json` 快照 | `.journal.jsonl`（含 17:24 之后的增量） |
|---|---|---|
| `<image>` | 0 | **1** |
| `<\|image_pad\|>` | 0 | 0 |
| `<\|vision_start\|>` / `<\|vision_end\|>` | 0 | 0 |

唯一一处位于 `...journal.jsonl` 第 47 行，`content[2].input.command`（tool_use 的 bash 命令）：

```python
prompt = "<image>Detect all objects in this exam room scene."
messages = [{"role":"user","content":prompt}]
inputs = processor.apply_chat_template(messages, tokenize=True, ...)
```

### 4.3 请求侧计数（serve.log）

失败请求行（`Receive: obj=GenerateReqInput(...)`）字段统计：

```
len(line)            = 533069
text 字段可见长度     = 2088  （中间被 ' ... ' 省略）
ImageData(           = 7
data:image           = 7
modalities 'image'   = 7
<|vision_start|>     = 0   ← 占位符都落在被省略的中段
```

即：**7 份图像数据**，但文本里的占位符**多于 7**。多出来的那一个就是 `<image>`。

> **方法学提醒**：`serve.log` 的 `Receive:` 行会对 `text` 字段做中段省略（本次 533 KB 的行里只有 2088 字符可见），所以**不能**从服务端日志数占位符；毒字符串是从**客户端 session 存储**里找到的。

### 4.4 失败簇与重启无关

```
17:42:24 – 17:47:11
18:19:10 – 18:22:10
19:39:35 – 19:41:04
19:53:36 – 19:55:05   （用户只保留该 session 后，仍在重试）
```

同一 session、同一错误、跨重启复现 ⇒ 与显存/KV/权重无关（权重每轮启动都是 `modelopt_mixed mem usage=21.84 GB` + DFlash2 `2.38 GB`，稳定）。

---

## 5. 影响面

| session | 图片数 | 危险字面量 | 判定 |
|---|---|---|---|
| **cactus** `...1792140033711...` | 10（请求中 7） | `<image>` ×1 | **挂** |
| mushroom `...1792137826268...` | 4 | 无 | 安全 |
| panda `...1791982216662...` | 2 | 无 | 安全 |
| giraffe `...1787633919564...` | 0 | `<\|image_pad\|>` 等 | 安全（无图不触发） |
| tulip `...1787713141675...` | 0 | `<\|vision_start\|>` 等 | 安全（无图不触发） |
| unicorn `...1792072433025...` | 0 | `<\|image_pad\|>` 等 | 安全（无图不触发） |

⇒ 当前只有 **cactus** 会失败；但 giraffe/tulip/unicorn 是"定时炸弹"，一旦后续回合带上图片就会立刻挂。

---

## 6. 规避与修复

### 6.1 立即恢复（针对 cactus）

- **重启服务无效** —— 毒在客户端历史里。
- 在 jcode 里**删除/undo** 那条包含 `prompt = "<image>..."` 的 turn（消息 id `message_1792143743459_16783377279950212171`），或对该 session 执行 **`/compact`**。
  - 已确认当前 compaction summary 文本里**不含** `<image>`，所以 compact 能真正清掉。
- **不要直接手改正在使用的 session 文件**（PID 158659 仍持有该 session，写入会被覆盖/冲突）。

### 6.2 治本（尚未实施）

1. **LiteLLM pre-call hook 转义**：在 15721 的 hook 里把文本 content 中的 `<image>` / `<|image_pad|>` / `<|vision_start|>` / `<|vision_end|>` / `<|video_pad|>` 等 sentinel 转义（如零宽字符插入或 `&lt;`），使任何 session 都不会被自家输出毒化。需重启一次代理（9070 模型不受影响）。
2. **上游 SGLang（暂不提 issue，仅记录）**：
   - `legacy_load_mm_data` 不 normalize 遗留 `<image>` sentinel（fast path 做了）——同一份文本两条路径行为不一致；
   - 该情形应返回 **400 + 明确消息**，而不是 500 + 空 detail 的 `RuntimeError`。

### 6.3 给 agent 的规范建议

禁止在输出文本中"原样复述"模型特殊 token / chat template 片段；如必须示范，需转义。这属于 agent 输出卫生问题，任何客户端都可能踩到。

---

## 附：本次取证用到的命令

```bash
# 1) 定位失败请求与调用栈
grep -an "Mismatch:" logs/sglang-coder390-mixed/serve.log | tail
grep -an "exception occurred while loading multimodal data" logs/sglang-coder390-mixed/serve.log | tail

# 2) 客户端存储里找毒字符串（关键：journal 比 .json 快照新）
grep -oF '<image>' ~/.jcode/sessions/session_cactus_*.journal.jsonl | wc -l
grep -oF '<|image_pad|>' ~/.jcode/sessions/session_cactus_*.json | wc -l

# 3) 失败请求的字段统计（text 中段被省略，只能数 image_data）
python3 - <<'PY'
with open('logs/sglang-coder390-mixed/serve.log','rb') as f:
    for i,l in enumerate(f,1):
        if i==659735:
            s=l.decode('utf-8','replace')
            print(len(s), s.count('ImageData('), s.count('<|vision_start|>'), ' ... ' in s)
PY

# 4) 活体复现
cd /tmp/opencode && python3 mm_image_test.py
```

## 附：本次会话中确认的其它无害项（避免误判）

- `461 × 400 Bad Request` 绝大多数是 `/api/show` 探针，无害；少量是 `Requested token count exceeds the model's maximum context length of 262144 tokens`（符合 200K compact 纪律）。
- `Xid` 的 grep 命中全部落在请求体文本里，**不是** GPU Xid 错误；未发现 OOM / CUDA OOM。
- 早期观察到的"显存从 76 GB 掉到 60 多/70 GB"是**启动竞态**导致的一次性显存挤压（watchdog 在模型启动同一秒触发 restart，旧 PID 未释放 VRAM ⇒ 可用 62.96 GB ⇒ mamba cache 44→37 slots、KV 416,528→330,833 tokens），18:16 干净重启后已恢复 75,498 MiB / 416,528 tokens。**与本 500 无关**。
