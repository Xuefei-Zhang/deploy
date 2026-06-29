## Parent

P0 — proxy-tool 统一代理管理器

## What to build

在 `~/deploy/vllm-prod/proxy-tool` 下创建 CLI 脚本，支持 `switch <litellm|cc-switch>`, `status`, `logs`, `start`, `stop`, `restart` 命令。通过修改 systemd user service 的 ExecStart 来切换模式。

### 核心逻辑

```bash
proxy-tool switch <mode>
  → 生成 ~/.config/systemd/user/cc-switch-proxy.service (ExecStart 按模式切换)
  → systemctl --user daemon-reload
  → systemctl --user enable cc-switch-proxy
  → systemctl --user restart cc-switch-proxy
  → 等待服务就绪，打印结果
```

### 命令列表

| 命令 | 作用 |
|------|------|
| `switch <litellm\|cc-switch>` | 切换代理模式 |
| `status` | 显示当前模式及服务状态 |
| `logs [lines]` | 查看实时日志（默认 50 行） |
| `start` | 启动当前已配置的模式 |
| `stop` | 停止代理 |
| `restart` | 重启当前模式 |
| `help` | 显示用法 |

### 设计要点

- 固定监听端口 15721 — Claude Code settings.json 无需改动
- systemd service 名统一为 `cc-switch-proxy.service`
- ExecStart 根据模式切换：
  - litellm: `/usr/bin/litellm --config ~/deploy/vllm-prod/litellm-proxy-config.yaml --port 15721 --num_workers 1`
  - cc-switch: `/usr/bin/python3 ~/deploy/vllm-prod/cc-switch-proxy.py --port 15721 --upstream http://localhost:9070`
- Restart=always 保证崩溃自动重启
- 切换时自动停旧启新，无端口冲突

## Acceptance criteria

- [ ] `proxy-tool switch litellm` 能启动 LiteLLM 在端口 15721
- [ ] `proxy-tool switch cc-switch` 能启动 cc-switch-proxy 在端口 15721
- [ ] `proxy-tool status` 正确显示当前模式
- [ ] `proxy-tool logs` 能查看实时日志
- [ ] 切换模式时自动停止旧进程、启动新进程
- [ ] systemd service 配置了 Restart=always（崩溃自动重启）
- [ ] CLI 脚本可执行（chmod +x）

## Blocked by

- [ ] #1: 创建 LiteLLM Proxy 配置文件
