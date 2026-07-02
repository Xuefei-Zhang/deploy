# PRD: 解耦 Proxy 切换与模型部署

**创建日期**: 2026-07-02
**作者**: Claude Code (基于历史对话 + proxy-architecture.html 分析)
**状态**: ready-for-agent

---

## Problem Statement

当前 Claude Code 到后端 LLM 的调用链路存在三个相互耦合的问题：

1. **概念混淆**：`vllm-prod/`（模型部署目录）同时管理了 vLLM server 启动和 cc-switch-proxy 切换，而 `proxy-switch/` 只是一个健康检查框架，`model-deploy/` 是另一个独立的模型部署 CLI。三个目录职责重叠，调用者需要理解多个入口才能完成"启动模型"或"切换 proxy"操作。

2. **Proxy 与模型部署耦合**：`vllm_fp8 start` 命令硬编码了 proxy 的启动（`nohup cc-switch-proxy.py`），proxy 的启动/停止/切换逻辑散落在 `vllm-prod/`、`proxy-tool/` 和 systemd service 文件中。无法在不停止模型的情况下独立切换 proxy 模式，也无法在 proxy 运行时独立重启模型。

3. **缺乏统一入口**：要启动一个完整链路，需要分别调用 `vllm_fp8`（vLLM）、`proxy-tool`（proxy 切换）、`deploy.sh`（健康检查）、`model-deploy/deploy`（模型部署）。没有单一入口可以描述"我要用哪个模型、通过哪个 proxy"的完整意图。

这导致日常运维（切换 proxy 模式、替换模型、验证链路健康）需要记忆多个命令、多个目录、多个 systemd service，容易出错且难以维护。

---

## Solution

设计一个两层架构：

**第一层 — 链路管理（Chain Manager）**：统一管理中间链路（proxy layer）的生命周期。支持在运行时动态切换 proxy 模式（cc-switch ↔ LiteLLM），切换过程中模型保持运行。

**第二层 — 模型部署（Model Deployer）**：统一管理模型推理引擎的生命周期。支持与 proxy 无关地启动/停止/切换/重启模型。

**统一入口 — `deployctl`（或现有 `vllm_fp8` 重构）**：提供单一 CLI 入口，接受"模型 + 链路"的组合参数，协调两层操作。

### 架构原则

- **链路与模型解耦**：proxy 层不知道也不关心后端跑的是什么模型；模型部署不知道也不关心前端用什么 proxy。
- **独立生命周期**：proxy 的切换不影响模型的运行，模型的替换不影响 proxy 的继续服务。
- **统一入口**：用户通过一个命令表达完整意图，CLI 内部协调各层操作。

### 目标调用链

```
Claude Code
  │
  │ ANTHROPIC_BASE_URL = http://127.0.0.1:15721
  ▼
┌───────────────────────────────────────────┐
│  Proxy Layer (链路层)                      │
│  ├── cc-switch-proxy.py  (:15721 → :9070)│  ← 可热切换
│  └── LiteLLM              (:15721 → :9070)│
└───────────────┬───────────────────────────┘
                  │ 转发到上游
                  ▼
┌───────────────────────────────────────────┐
│  Model Layer (模型层)                      │
│  ├── vLLM + Qwen3.6-27B-FP8               │  ← 可热替换
│  ├── vLLM + Qwopus3.6-27B-v2-FP8          │
│  └── llama.cpp + Qwen3.6-35B-A3B-GGUF     │
└───────────────────────────────────────────┘
```

---

## User Stories

1. 作为用户，我希望通过一个命令（如 `deployctl start --model vllm-prod --proxy cc-switch`）启动完整链路（模型 + proxy），这样我就不需要分别调用多个命令。

2. 作为用户，我希望在 vLLM 模型正在运行时，通过一个命令（如 `deployctl proxy switch litellm`）将中间链路从 cc-switch-proxy 切换到 LiteLLM，这样我可以在不同推理场景下快速切换 proxy 模式而不中断模型。

3. 作为用户，我希望在 proxy 保持不变的情况下，通过一个命令（如 `deployctl model switch qwopus`）将当前模型停止并启动另一个模型，这样我可以在不同模型间快速切换而不需要重新配置 proxy。

4. 作为用户，我希望 `deployctl status` 能同时显示模型层和链路层的状态，这样我一眼就能知道当前完整链路的运行状态。

5. 作为用户，我希望 `deployctl stop` 能按层级停止（只停模型、只停 proxy、或全部停止），这样我可以在调试时灵活控制哪些组件需要停止。

6. 作为用户，我希望在 proxy 切换过程中（约 30 秒），Claude Code 的 request 能优雅处理（retry 或 timeout），这样切换不会导致静默失败。

7. 作为用户，我希望模型替换过程中 proxy 继续服务（不中断），这样切换到新模型时 Claude Code 不需要重新连接。

8. 作为用户，我希望通过配置文件（YAML/JSON）定义所有可用的模型 profile 和 proxy profile，这样新增模型或 proxy 模式不需要修改代码。

9. 作为用户，我希望 `deployctl init` 能生成默认配置文件，这样新环境或新用户可以快速上手。

10. 作为用户，我希望 `deployctl logs` 能按层级查看日志（`deployctl logs --layer model` 或 `deployctl logs --layer proxy`），这样我可以在排查问题时快速定位是哪一层出了问题。

11. 作为用户，我希望在 proxy 切换时自动更新 Claude Code 的配置（`ANTHROPIC_BASE_URL` 指向正确的端口），这样我不需要手动修改 Claude Code 的 settings.json。

12. 作为用户，我希望健康检查命令（`deployctl check`）能同时验证模型层和链路层，这样我可以确认整个链路是否可用。

13. 作为用户，我希望当 proxy 或模型启动失败时，CLI 能提供清晰的错误信息和排查建议，这样我能快速定位问题。

14. 作为用户，我希望在模型切换时（如从 vLLM 切换到 llama.cpp），CLI 能自动检测端口冲突并询问是否强制停止当前进程，这样我避免手动查找和终止进程。

15. 作为用户，我希望 proxy 模式切换时支持灰度验证（先启动新 proxy 到备用端口，验证成功后切换），这样切换失败时可以零停机回滚。

16. 作为用户，我希望 `deployctl history` 能记录每次模型切换和 proxy 切换的操作历史，这样我可以追踪变更。

17. 作为用户，我希望支持 dry-run 模式（`deployctl start --dry-run`），这样我可以在实际执行前看到将要执行的操作。

18. 作为维护者，我希望 systemd service 文件由 CLI 自动生成（而不是手动维护），这样 service 配置和 CLI 逻辑始终保持一致。

19. 作为用户，我希望 proxy 层支持端口可配置（默认 15721），这样在特殊场景下可以部署到不同端口。

20. 作为用户，我希望模型层支持 YaRN 上下文扩展参数的声明式配置（在 profile YAML 中指定），这样我可以按需启用长上下文而不需要手动修改启动脚本。

---

## Implementation Decisions

### 模块划分

系统将分为三个模块：

#### 1. Chain Manager（链路管理器）

**职责**：管理 proxy 层（cc-switch-proxy / LiteLLM）的生命周期。

**能力**：
- `start`：根据配置启动选定的 proxy 模式（cc-switch 或 LiteLLM）
- `stop`：停止当前 proxy
- `restart`：重启当前 proxy
- `switch <mode>`：动态切换 proxy 模式（cc-switch ↔ LiteLLM）
  - 停止当前 proxy
  - 生成新的 systemd service 文件（或更新现有文件）
  - 启动新 proxy
  - 等待就绪（最多 30 秒）
  - 返回成功/失败状态
- `status`：显示当前 proxy 模式、端口、systemd 状态
- `logs`：查看 proxy 日志
- 端口默认 15721，可配置
- 自动生成 systemd service 文件（`~/.config/systemd/user/cc-switch-proxy.service`）

**边界**：不关心后端模型是什么，只转发请求到配置的 upstream 地址。

#### 2. Model Deployer（模型部署器）

**职责**：管理推理引擎（vLLM / llama.cpp）的生命周期。

**能力**：
- `start --profile <name>`：根据 profile 启动模型
  - 解析 YAML 配置生成启动参数
  - 生成 systemd service 文件
  - 等待 API 就绪
  - 返回成功/失败
- `stop --profile <name>`：停止指定模型的 systemd service
- `restart --profile <name>`：停止后重新启动
- `switch <target-profile>`：停止当前模型，启动目标模型
  - 检测端口冲突
  - 询问用户是否强制停止（或自动停止）
  - 等待新模型就绪
- `status [--profile <name>]`：显示模型状态
- `list`：列出所有可用 profile
- `check`：验证模型 API 是否响应正常
- 支持 YaRN 上下文扩展配置（profile 中的 `yarn` 字段）

**边界**：不关心前端用什么 proxy，只提供标准的 vLLM / llama-server API。

#### 3. Deploy CLI（统一入口）

**职责**：提供统一的命令行接口，协调 Chain Manager 和 Model Deployer。

**能力**：
- `start --model <profile> [--proxy <mode>]`：启动完整链路
  - 先启动模型（Model Deployer）
  - 后启动 proxy（Chain Manager），指向模型端口
  - 显示完整状态
- `stop [--model] [--proxy] [--all]`：按层级停止
- `status`：显示模型层 + 链路层的完整状态
- `proxy switch <mode>`：委托给 Chain Manager
- `proxy start/stop/restart`：委托给 Chain Manager
- `model start/stop/restart/switch`：委托给 Model Deployer
- `check`：先检查模型层，再检查链路层
- `logs --layer <model|proxy|all>`：按层查看日志
- `history`：记录并展示操作历史
- `init`：生成默认配置文件
- `--dry-run`：dry-run 模式

### 配置文件

**全局配置**：`~/deploy/config.yaml`（或 `~/.config/deploy/config.yaml`）

```yaml
defaults:
  proxy_port: 15721
  proxy_timeout: 30
  model_timeout: 300

proxies:
  cc-switch:
    script: ~/deploy/proxy-switch/cc-switch-proxy.py
    args:
      upstream: http://localhost:9070
  litellm:
    config: ~/deploy/proxy-switch/litellm-proxy-config.yaml
    args:
      num_workers: 1

models:
  vllm-prod:
    engine: vllm
    config: ~/deploy/model-deploy/config.yaml
  qwen35b:
    engine: llama-server
    config: ~/deploy/model-deploy/config.yaml
  qwopus:
    engine: vllm
    config: ~/deploy/model-deploy/config.yaml
```

**模型 Profile 配置**：`~/deploy/model-deploy/config.yaml`（保持现有格式不变）

**Proxy 配置**：`~/deploy/proxy-switch/litellm-proxy-config.yaml`（保持现有格式不变）

### 接口设计

#### Chain Manager ↔ Model Deployer 接口

两个模块通过配置共享端口信息，但不直接调用对方：

- Chain Manager 从配置中读取 `upstream` 地址（模型端口）
- Model Deployer 从配置中读取 `port`
- 两者都写入相同的 systemd user directory（`~/.config/systemd/user/`）
- 两者都写入相同的日志目录（`~/vllm-logs/`）

#### CLI 对外接口

CLI 是唯一的对外接口。Chain Manager 和 Model Deployer 都是内部模块，通过 Python 函数调用，不直接暴露命令行。

### 切换时序

#### Proxy 切换（cc-switch ↔ LiteLLM）

```
1. 收到 switch 命令
2. 检测当前 proxy 状态
3. 停止当前 proxy (systemctl stop)
4. 生成新 service 文件
5. 启动新 proxy (systemctl start)
6. 等待就绪 (轮询 :15721/v1/models，最多 30s)
7. 返回结果
```

在步骤 3-6 期间（约 5-30 秒），Claude Code 的 request 可能会失败。这是可接受的。

#### 模型替换（model switch）

```
1. 收到 switch 命令
2. 检测端口占用
3. 如果端口被占用，询问用户是否强制停止（或自动停止）
4. 停止当前模型 (systemctl stop)
5. 等待模型进程退出
6. 生成新 service 文件（含新模型的启动参数）
7. 启动新模型 (systemctl start)
8. 等待 API 就绪 (轮询 :9070/v1/models，最多 300s)
9. 返回结果
```

在步骤 4-8 期间，proxy 继续运行但上游不可达。这是可接受的。

---

## Testing Decisions

### 测试策略

由于这是一个 CLI 工具 + systemd service 管理系统，测试重点在于：

1. **外部行为测试**：验证命令执行后的系统状态变化（systemd service 状态、端口监听状态、进程存在性）
2. **配置解析测试**：验证 YAML/JSON 配置的解析正确性（包括 edge cases：缺失字段、无效值）
3. **切换流程测试**：验证 proxy 切换和模型替换的完整流程

### 测试模块

#### Chain Manager 测试
- 验证 cc-switch-proxy 的启动/停止/重启
- 验证 LiteLLM 的启动/停止/重启
- 验证 proxy 切换流程（cc-switch → LiteLLM → cc-switch）
- 验证 service 文件生成的正确性
- 验证端口检测逻辑
- 验证超时处理（proxy 启动超过 30 秒的情况）

#### Model Deployer 测试
- 验证 vLLM profile 的启动/停止
- 验证 llama-server profile 的启动/停止
- 验证 YaRN 参数注入的正确性
- 验证端口冲突检测
- 验证模型就绪检测（轮询逻辑）
- 验证超时处理

#### CLI 测试
- 验证所有命令的参数解析
- 验证 `--dry-run` 模式的输出
- 验证 `status` 的格式输出
- 验证错误路径（无效 profile、服务不可达）

### 测试前置条件

由于测试涉及 systemd 服务和实际的 LLM 推理引擎，测试环境需要：
- systemd user session 可用
- vLLM 和 llama-server 的二进制文件可用
- GPU 资源（或 mock）

对于 CI 环境，建议使用 mock systemd 和 mock HTTP server 来验证核心逻辑。

---

## Out of Scope

1. **多模型并发**：当前架构每个端口只能跑一个模型。多模型并行（如 vLLM 的 multi-engine）不在本次范围内。
2. **Web UI / Dashboard**：不提供图形化管理界面。
3. **自动扩缩容**：不处理基于负载的自动模型/proxy 切换。
4. **认证与授权**：不涉及 API key 管理或多用户支持。
5. **跨机器部署**：不涉及分布式部署或多节点管理。
6. **模型下载**：不处理模型文件的下载和管理。
7. **GPU 资源调度**：不处理多 GPU 场景（当前只有单 GPU）。
8. **Metrics 收集与分析**：metrics 收集由 `vllm-metrics-scraper` 独立管理，本次 PRD 不修改它。
9. **Grafana 集成**：不修改 Grafana 仪表盘或 Prometheus 配置。
10. **Claude Code 自动配置**：不自动修改 Claude Code 的 settings.json（用户手动配置）。

---

## Further Notes

### 与现有组件的关系

| 现有组件 | 在新架构中的命运 |
|----------|------------------|
| `vllm-prod/vllm_fp8` | 重构为统一 CLI 入口 |
| `vllm-prod/cc-switch-proxy.py` | 移到 `proxy-switch/`，成为 Chain Manager 的一部分 |
| `vllm-prod/proxy-tool/` | 移到 `proxy-switch/`，合并到 Chain Manager |
| `vllm-prod/watchdog.sh` | 评估是否需要（systemd Restart=always 已提供保活） |
| `vllm-prod/services/` | systemd service 文件由 CLI 自动生成 |
| `proxy-switch/deploy.sh` | 保留，作为健康检查入口（职责不变） |
| `model-deploy/deploy` | 保留为 Model Deployer 的内部实现 |
| `model-deploy/config.yaml` | 保留为模型 profile 配置文件 |
| `vllm-metrics-scraper` | 保留不变 |
| `vllm-crash-watcher` | 保留不变 |
| `vllm-grafana/` | 保留不变 |

### 迁移风险

1. **systemd service 文件覆盖**：CLI 生成的 service 文件会覆盖手动维护的 service 文件。需要确保迁移后所有 service 都通过 CLI 管理。
2. **watchdog.sh 冗余**：systemd 的 `Restart=always` 已经提供了 proxy 保活，`watchdog.sh` 可能是冗余的。建议在迁移时评估是否可以删除。
3. **vllm_fp8 的行为变化**：重构后的 `vllm_fp8`（或 `deployctl`）的 `start` 命令将不再自动启动 proxy。用户需要明确指定是否启动 proxy。这是行为变更，需要文档说明。

### 建议的迁移顺序

1. 将 `cc-switch-proxy.py`、`proxy-tool/`、`litellm-proxy-config.yaml` 从 `vllm-prod/` 移到 `proxy-switch/`
2. 重构 `proxy-switch/deploy.sh` 为统一 CLI（`deployctl`）
3. 将 `model-deploy/deploy` 集成到 CLI 中
4. 更新 systemd service 文件为 CLI 自动生成
5. 清理 `vllm-prod/` 中的遗留文件
6. 删除 `watchdog.sh`（如果 systemd 保活足够）

### 命名建议

- CLI 名称：`deployctl`（deploy control）或 `vllmctl`
- 模块名称：`chain_manager`（链路管理）、`model_deployer`（模型部署）
- 配置文件：`config.yaml`（全局配置）、`profiles.yaml`（模型/代理 profile 列表）
