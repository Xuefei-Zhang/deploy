# T02: 修复 — 从 `openai/` 迁移到 `anthropic/` 前缀

> **状态**: 已完成
> **完成日期**: 2026-07-21
> **提交**: 791d554 + 3eb798c

## 修改文件

### `proxy-switch/litellm-proxy-config.template.yaml`
- 所有 3 个 route 的 `model` 从 `openai/__CURRENT_MODEL__` 改为 `anthropic/__CURRENT_MODEL__`
- 所有 3 个 route 的 `api_base` 从 `http://localhost:{{BACKEND_PORT}}/v1` 改为 `http://localhost:{{BACKEND_PORT}}`
- 添加详细注释说明约束

### `proxy-switch/start-litellm.sh`
- `grep 'model: openai/'` 改为 `grep 'model: openai/\|model: anthropic/'`（2 处）

### `e2e_streaming/sse.py`
- `StreamAnalysis` 新增 `start_event_count` 字段
- `analyze_anthropic_stream` 中计数 `message_start` 事件

### `e2e_streaming/tests/test_anthropic.py`
- `test_basic_stream` 中新增 `message_start` 重复断言
- 修复 `run_all()` kwargs 传递

### `e2e_streaming/tests/test_openai.py`
- 修复 `run_all()` kwargs 传递

## 关键约束

**`anthropic/` 前缀 + `api_base` 必须配对修改**：
- `anthropic/` 前缀 → `api_base` 不能以 `/v1` 结尾（handler 自动 append `/v1/messages`）
- `openai/` 前缀 → `api_base` 以 `/v1` 结尾（handler append `/chat/completions`）

## 回滚方案

```bash
git checkout HEAD~1 -- proxy-switch/litellm-proxy-config.template.yaml proxy-switch/start-litellm.sh
bash proxy-switch/start-litellm.sh --force
```
