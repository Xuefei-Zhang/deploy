# Deploy TUI 使用指南

## 快速开始

```bash
deploy-tui
```

就一条命令。进去之后键输入映射：

| 按键 | 功能 |
|------|------|
| ↑ ↓ | 切换选中模型 |
| Enter | 部署选中模型 |
| Esc | 退出 |
| S | 刷新状态 |
| R | 重新加载配置 |

## 界面

```
┌─────────────────────────────────────────┐
│         Model Deploy TUI                │
│                                         │
│  [+ ]  qwen35b        llama-server :9070 <<<<<<<<<<<<<
│  [++  qwen25-14b-1m  vllm         :9070
│  [+ ]  qwen35b-9b     vllm         :9070
│  [+Q] qwopus-prod    vllm         :9070
│                                         │
│  Enter: deploy  Esc: quit  S: status   │
└─────────────────────────────────────────┘
```

## 部署流程

1. 用 ↑ ↓ 选中目标模型
2. 按 Enter
3. 程序自动：停当前模型 → 启动选中模型 → 5s 等待启动完成 → 回到 TUI

## 配置

TUI 读取 `model-deploy/config.yaml` 的 `profiles` 段。这意味着它和 `deploy` 命令读取的是同一个配置文件。

⚠️ **`models/*.yaml` 不会自动进入这个列表。** 那份 YAML 只驱动生成物（start.sh /
service / e2e / proxy profile）；TUI 与 `deploy` 认的是 config.yaml 的手写条目。
漏写条目的后果是链路**在 TUI 里彻底消失**（2026-10-20 的 `sglang-coder390-1m-prod`
就是这样：能跑、能验收，但 `P` 选择器里看不到）。现在有门禁兜底：
`tests/test_config_registry.py` 校验条目齐备、`start_script` 存在、以及
`pgrep_pattern` 能匹配自己那条真实 cmdline。

### 互斥链路的切换（同 9070）

`P` → 选中目标 → deploy 时，TUI 会先执行「Stop other profiles」（逐个调用对方的
`start_script stop`），再清端口、再启动。所以同端口的两条 coder390 链路
（`sglang-coder390-mixed-prod` = 262K 生产 / `sglang-coder390-1m-prod` = 1M）
可以直接互切，不必手工先停。

1M 链路冷启比生产慢（KV 池 31.6 GiB + 影子 config），就绪门是 600 s。


## 嵌入方式

TUI 是一个独立的脚本 `model-deploy/deploy-tui.py`，不修改 `deploy` 命令、不修改 config、不引入新依赖。它和 `deploy` 共享 config.yaml，但独立运行。

## Revert

如果你不满意：

```bash
git revert 6500f7f
rm ~/.local/bin/deploy-tui   # 可选
```

TUI 从世界上消失，无任何残留。
