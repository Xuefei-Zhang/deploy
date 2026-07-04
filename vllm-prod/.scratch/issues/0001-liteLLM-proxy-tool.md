## Parent

P0 — proxy-tool 统一代理管理器

## What to build

创建 LiteLLM 代理配置 + proxy-tool CLI 工具，实现两种模式的切换能力。

### 1. LiteLLM Proxy 配置文件

文件: `~/deploy/vllm-prod/litellm-proxy-config.yaml`

```yaml
model_list:
  - model_name: claude-opus-4-8
    litellm_params:
      model: openai/Qwen3.6-27B-FP8
      api_base: http://localhost:9070
      api_key: sk-vllm-local
  # ... 其他 claude-* 模型同理（opus/sonnet/haiku + [1m] 变体）

general_settings:
  master_key: PROXY_MANAGED
  # 不配 database_url → 无数据库模式，纯代理转发
```

设计要点：
- `master_key: PROXY_MANAGED` — 匹配 Claude Code settings.json 中的 API Key
- `model: openai/Qwen3.6-27B-FP8` — 走 OpenAI 兼容协议到 vLLM
- 不配 database_url → 秒级启动，纯转发模式
- 必须覆盖 cc-switch-proxy.py MODEL_MAP 中的所有模型名

### 2. proxy-tool CLI

文件: `~/deploy/vllm-prod/proxy-tool`（可执行 bash 脚本）

```bash
proxy-tool switch <mode>    # litellm | cc-switch
proxy-tool status           # 显示当前模式
proxy-tool logs [n]         # 查看日志
proxy-tool start/stop/restart
```

核心逻辑：通过修改 systemd user service 的 ExecStart 来切换模式，统一服务名 `cc-switch-proxy.service`。

两种模式的 ExecStart：
- litellm: `/usr/bin/litellm --config ~/deploy/vllm-prod/litellm-proxy-config.yaml --port 15721 --num_workers 1`
- cc-switch: `/usr/bin/python3 ~/deploy/vllm-prod/cc-switch-proxy.py --port 15721 --upstream http://localhost:9070`

### 3. systemd service 管理

CLI 写入 `~/.config/systemd/user/cc-switch-proxy.service`：
- 统一服务名，切换时只改 ExecStart
- Restart=always 保证崩溃自动重启
- `proxy-tool switch` 后自动 daemon-reload + enable + restart

## Acceptance criteria

- [ ] `litellm-proxy-config.yaml` 存在，包含所有 claude-* 模型映射
- [ ] `master_key` 设置为 `PROXY_MANAGED`
- [ ] 不含 database_url
- [ ] 手动 `litellm --config <file> --port 4000` 能正常启动（不报错）
- [ ] `proxy-tool switch litellm` 能启动 LiteLLM 在端口 15721
- [ ] `proxy-tool switch cc-switch` 能启动 cc-switch-proxy 在端口 15721
- [ ] `proxy-tool status` 正确显示当前模式
- [ ] CLI 脚本可执行（chmod +x）
- [ ] systemd service 配置了 Restart=always

## Blocked by

None - can start immediately
