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

TUI 读取 `model-deploy/config.yaml` 的 `profiles` 段。这意味着它和 `deploy` 命令读取的是同一个配置文件——你现在支持的四个模型（vllm-prod / qwopus-prod / qwen35b / nvfp4-prod）都会出现在 TUI 里。

## 嵌入方式

TUI 是一个独立的脚本 `model-deploy/deploy-tui.py`，不修改 `deploy` 命令、不修改 config、不引入新依赖。它和 `deploy` 共享 config.yaml，但独立运行。

## Revert

如果你不满意：

```bash
git revert 6500f7f
rm ~/.local/bin/deploy-tui   # 可选
```

TUI 从世界上消失，无任何残留。
