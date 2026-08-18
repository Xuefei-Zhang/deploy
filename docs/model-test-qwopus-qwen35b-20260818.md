# 模型测试报告 — qwopus & qwen35b

**日期**: 2026-08-18
**测试工具**: `scripts/test-model.sh`（带 trap 兜底回溯）
**恢复目标**: qwen38_fp8（Qwen3.8-27B-FP8，测试前正在运行的生产模型）

## 结果总览

| 模型 | 引擎 | 加载时间 | Smoke 测试 | E2E 代理 | 结果 |
|------|------|---------|-----------|---------|------|
| Qwopus3.6-27B-v2-FP8 (qwopus) | vLLM | 284s | 3/3 PASS | — | ✅ PASS |
| Qwen3.6-35B-A3B-GGUF (qwen35b) | llama.cpp | 41s | 3/3 PASS | ✅ PASS | ✅ PASS |

两个模型**本体都正常**——之前手动测试失败的原因不是模型配置，而是测试流程本身的问题（见下）。

## 测试流程（可复用）

```bash
bash scripts/test-model.sh <model-cli> [timeout_seconds]
# 例: bash scripts/test-model.sh qwopus 600
```

脚本流程：
1. **检测当前模型** — 从 `/tmp/.deploy-current-model` 或进程 cmdline 自学习
2. **停当前模型** — 通过其 CLI 停止（CLI 自动写 `desired-state=stopped`，watchdog 不会误重启）
3. **启动测试模型** — 硬超时保护（默认 600s）
4. **Smoke 测试** — `/v1/models`、`/health`、chat completion
5. **停测试模型，恢复原模型 + 代理**
6. **E2E 验证** — 走代理 15721 发真实请求确认路由
7. **EXIT trap 兜底** — 无论成功/失败/Ctrl-C/超时，都保证切回原模型

## 过程中发现并修复的问题

### 1. watchdog 误重启（根本原因）
CLI 的 `stop` 只做了 `systemctl stop`，没有通知 watchdog"这是故意停的"。
watchdog 看到后端挂了 → 判定为崩溃 → 自动重启旧模型，占住 9070，测试模型起不来。

**修复**: 所有 6 个模型 CLI 的 `stop()` 现在写 `desired-state=stopped`，
`start()` 成功后写 `desired-state=running`。watchdog 本身已有意图识别逻辑，
只是之前收不到信号。共享模块: `common/desired-state.sh`。

### 2. LiteLLM 代理启动即崩
`register_litellm` 的 `start_litellm()` 用裸 `litellm`（PATH 解析到
`~/.local/bin/litellm` wrapper → 缺 `backoff` 依赖的 venv），进程启动即退出，
导致代理重注册失败 → 500。

**修复**: `start_litellm()` 改用 `systemctl --user restart cc-switch-proxy.service`，
systemd 是唯一进程管理器，使用正确的 `~/.venv`（有 backoff 2.2.1）。

### 3. 停模型顺序（500 错误根因）
停后端 9070 时如果代理 15721 还在跑，代理继续往死掉的后端路由 → 500。
**规则: 先停代理，再停后端；恢复时先起后端，再注册代理。**

## 当前状态（测试完成后）

- 9070: Qwen3.8-27B-FP8（qwen38_fp8，测试前运行的模型，已恢复）
- 15721: LiteLLM 代理（systemd 管理，E2E 验证通过）
- watchdog: active
- desired-state: running

## 遗留问题（未处理，需确认）

1. **`sglang_qwen38`（BF16）CLI 缺失** — config.yaml 引用
   `~/deploy/sglang-qwen38-prod/sglang_qwen38`，但该文件不存在；
   `~/.local/bin/sglang_qwen38` 符号链接指向 `start.sh`（没有 stop 子命令）。
   该 profile 无法通过 CLI 停止。
2. **`vllm-fp8.service` 处于 stale `failed` 状态** — 模型实际通过 CLI/watchdog
   运行正常，但 systemd unit 显示 failed（上次崩溃残留）。下次 `vllm_fp8 start`
   会自然覆盖。
