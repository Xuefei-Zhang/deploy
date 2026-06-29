# vLLM + Claude Code 本地部署

## 架构

```
┌──────────────┐     ┌──────────────────────────┐     ┌────────────┐
│  Claude Code │────▶│  proxy :15721             │────▶│   vLLM     │
│  (OAuth)     │     │  ┌──────────────────────┐ │     │  :9070     │
└──────────────┘     │  │ proxy-tool manages:  │ │     └────────────┘
                     │  │  - cc-switch (Python)│ │          │
                     │  │  - LiteLLM (Python)  │ │   Qwen3.6-27B-FP8
                     │  └──────────────────────┘ │          200K context
                     └──────────────────────────┘
```

## 文件说明

| 文件 | 作用 |
|------|------|
| `start.sh` | vLLM 启动脚本（由 systemd 调用），**不要修改** |
| `cc-switch-proxy.py` | Python 代理（cc-switch 模式），将 Claude Code 的 Anthropic API 请求转发到 vLLM |
| `litellm-proxy-config.yaml` | LiteLLM 代理配置，模型映射到 vLLM upstream |
| `proxy-tool/proxy-tool` | 统一代理管理器，支持在 cc-switch / LiteLLM 模式间切换 |
| `smoke-test.sh` | 冒烟测试，在两种模式下各发一个请求验证响应 |
| `watchdog.sh` | 看门狗，每 15 秒检查 proxy 进程，挂了自动重启 |
| `requirements.lock` | vLLM 环境依赖锁文件 |
| `.venv/` | vLLM 的 Python 虚拟环境 |

---

## proxy-tool 统一代理管理器

`proxy-tool` 管理两种代理模式（cc-switch / LiteLLM）的启动、停止、切换和日志。

### 安装

将 `proxy-tool` 加入 PATH：
```bash
ln -s ~/deploy/vllm-prod/proxy-tool/proxy-tool ~/.local/bin/proxy-tool
```

### 命令

| 命令 | 作用 |
|------|------|
| `proxy-tool switch cc-switch` | 切换到 cc-switch 模式（纯 Python 轻量代理） |
| `proxy-tool switch litellm` | 切换到 LiteLLM 模式（功能完整代理） |
| `proxy-tool status` | 显示当前模式和运行状态 |
| `proxy-tool logs` | 查看代理实时日志 |
| `proxy-tool start` | 启动当前模式的代理 |
| `proxy-tool stop` | 停止代理 |
| `proxy-tool restart` | 重启代理 |

### 模式对比

| 特性 | cc-switch | LiteLLM |
|------|-----------|---------|
| 语言 | 纯 Python (aiohttp) | Python (FastAPI + litellm) |
| 重量 | 轻量（单文件，无依赖） | 较重（pip install litellm） |
| 模型映射 | 硬编码 MODEL_MAP | YAML 配置（`litellm-proxy-config.yaml`） |
| 多 provider | ❌ 只支持 vLLM | ✅ 支持 vLLM / OpenAI / Anthropic 等 |
| 流式输出 | ✅ | ✅ |
| Prompt Caching | ⚠️ 部分支持 | ✅ 完整支持 |
| 适用场景 | 日常开发、快速切换 | 多 provider、企业级部署 |

### 冒烟测试

```bash
cd ~/deploy/vllm-prod
./smoke-test.sh
```

自动在 cc-switch 和 LiteLLM 两种模式下各发一个请求，验证响应是否有效。

## 原理

Claude Code 通过 OAuth 登录后默认请求 Anthropic 云端模型。为了让它使用本地 vLLM 部署的模型，需要在中间放一个代理：

1. **Claude Code** 向 `ANTHROPIC_BASE_URL=http://127.0.0.1:15721` 发送 Anthropic Messages API 请求
2. **cc-switch-proxy.py** (15721 端口) 接收请求，做模型名映射（`claude-opus-4-7` → `Qwen3.6-27B-FP8`），然后转发到 vLLM
3. **vLLM** (9070 端口) 原生支持 `/v1/messages?beta=true` 端点（Anthropic Messages API 格式），直接处理请求
4. **watchdog.sh** 每 15 秒检查 proxy 进程是否存活，挂了自动重启

## 关键配置

### ~/.claude/settings.json
```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:15721",
    "ANTHROPIC_API_KEY": "PROXY_MANAGED",
    "ANTHROPIC_AUTH_TOKEN": "PROXY_MANAGED",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"
  }
}
```

### cc-switch-proxy.py 模型映射
```python
MODEL_MAP = {
    "claude-opus-4-7": "Qwen3.6-27B-FP8",
    "claude-opus-4-7[1m]": "Qwen3.6-27B-FP8",
    "claude-sonnet-4-6": "Qwen3.6-27B-FP8",
    "claude-sonnet-4-5": "Qwen3.6-27B-FP8",
    "claude-haiku-4-5": "Qwen3.6-27B-FP8",
}
```

Claude Code 内部可能请求任何 `claude-*` 模型名，代理统一映射到本地 vLLM 的实际模型名。

## 使用

### 启动（一切自动）
```bash
vllm_fp8 start
```
这条命令会依次启动：vLLM（systemd）→ 等待 ready → cc-switch-proxy → watchdog

### 停止
```bash
vllm_fp8 stop
```
停止 vLLM、proxy、watchdog、scraper、crash_watcher

### 状态
```bash
vllm_fp8 status
```
显示 vLLM + GPU + proxy + watchdog 状态

### 验证
```bash
# 检查 proxy 是否运行
curl http://127.0.0.1:15721/health

# 检查 vLLM 是否运行
curl http://localhost:9070/v1/models

# 测试 Claude Code
claude -p "hello"
```

### 查看日志
```bash
# proxy-tool 模式
proxy-tool logs

# 手动查看
tail -f /tmp/cc-switch-proxy.log    # proxy 日志
tail -f /tmp/watchdog.log           # watchdog 日志
~/deploy/vllm-prod/start.log        # vLLM 日志

# systemd 日志（如果使用 systemd 管理）
journalctl --user -u cc-switch-proxy -f
```

## 支持的 Claude Code 功能

| 功能 | 状态 |
|------|------|
| 基础对话 | ✅ |
| Tool Use (Bash/Read/Write/Edit/Git) | ✅ |
| 多轮工具交互 | ✅ |
| 流式输出 | ✅ |
| Extended Thinking | ✅ |
| 多模态（图片输入） | ✅ |
| 文件操作 | ✅ |
| Prompt Caching | ⚠️ vLLM prefix caching 有效但不返回统计 |
| 多模型切换 | ⚠️ 全部映射到同一模型 |
| Computer Use | ❌ |
| Web Search | ❌ |

## 故障排查

### "unable to connect to api"
```bash
# 1. 检查 proxy 是否运行
ss -tlnp | grep 15721
# 2. 检查 vLLM 是否运行
ss -tlnp | grep 9070
# 3. 重新运行 start（会自动清理旧进程并重启）
vllm_fp8 stop && vllm_fp8 start
```

### proxy 进程消失
watchdog 应该会自动重启。如果 watchdog 也没了：
```bash
vllm_fp8 stop && vllm_fp8 start
```

### 重启服务器后
`vllm_fp8 start` 即可。vLLM 通过 systemd 自启动，proxy 和 watchdog 由 vllm_fp8 管理。

## 为什么需要代理而不是直连？

vLLM 0.21+ 确实原生支持 `/v1/messages`（Anthropic 格式），理论上可以直连。但 Claude Code OAuth 登录后：
1. 默认请求 `claude-opus-4-7[1m]` 等模型名，vLLM 不认识
2. 需要代理做模型名映射
3. 代理同时保留了 cc-switch 的 15721 端口约定，兼容 cc-switch 的配置体系

## 已知问题

### 不要把 proxy 逻辑加到 start.sh 中

`start.sh` 被 systemd 以 `Type=simple` 作为 ExecStart 运行。如果 start.sh 把 vLLM 后台化（`&`）然后启动 proxy，start.sh 退出后 systemd 会认为服务已死并 kill 所有子进程。

**正确做法**：proxy + watchdog 由 `vllm_fp8` 管理（在 systemd start 成功后启动），不依赖 start.sh 存活。

## 依赖

- Python 3.12+ (系统 python3)
- `aiohttp` (通过 `pip install aiohttp --break-system-packages` 安装)

cc-switch-proxy.py 使用系统 python3 而非 .venv，因为 .venv 是给 vLLM 专用的。
