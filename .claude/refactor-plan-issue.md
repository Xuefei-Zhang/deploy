## Problem Statement

# Problem Statement

当前 `deploy/` 目录下有 5+ 个独立 Bash CLI（`villm_fp8`、`qwopus`、`qwen35b`、`qwen35-9b`、`qwen25-14b-1m`、`qwen35-9b-deepseek`），每个管理一个模型的启动/停止/状。另外有独立的 proxy 切换工具（`cc-switch-proxy`、`litellm-proxy`）。

**核心问题**：

1. **线性增长，记忆负担**：每加一个模型就多一个 CLI 命令、一套启动参数。用户必须记住每个 CLI 的名字和参数才能手动切换模型。

2. **模型层 + 链路层耦合**：`qwopus start` 内联启动了 proxy，`vllm_fp8 start` 不管 proxy，`qwen35b start` 不调 proxy。同一操作在不同模型上的表现不一致，无法统一调度。

3. **已有统一入口但没人用**：`model-deploy/deploy` 有 profile + config.yaml 架构，但因为太长（`deploy start --profile vllm-prod`），没人使用，一直在用独立 CLI。

4. **运维功能下沉在独立 CLI**：`vllm_fp8` 有 report/trace/cleanup，其他模型没有统一接口。

---

## Solution

构建一个统一的 CLI 入口，模型层 + 链路层解耦，插件化扩展。

**目标体验**：

```bash
# 一行搞定：模型 + 链路
deploy start --model qwopus --proxy cc-switch

# 只指定模型，自动补默认 proxy
deploy start --model vllm-prod

# 更短：直接用名字
deploy start qwopus

# 纯默认
deploy start

# 分离操作
deploy model start --model qwopus
deploy proxy switch litellm
deploy proxy status

# 运维子命令统一
deploy report
deploy trace today
deploy cleanup
```

**架构设计**：

```
deploy/
├── deploy              # 统一入口（Python）
├── config.yaml         # 全局配置（合并 model-deploy + proxy 配置）
├── engines/            # 引擎插件（注册式）
│   ├── vllm.py
│   ├── llama.py
│   └── registry.py
├── proxies/            # Proxy 插件（注册式）
│   ├── cc-switch.py
│   ├── litellm.py
│   └── registry.py
└── ops/                # 运维功能
    ├── metrics.py
    ├── crashwatch.py
    ├── tracer.py
    └── reporter.py
```

**配置结构（单一 config.yaml）**：

```yaml
defaults:
  model: vllm-prod
  proxy: cc-switch

models:
  vllm-prod:
    type: vllm
    name: Qwen3.6-27B-FP8
    path: /home/xuefeiz2/models/Qwen3.6-27B-FP8
    port: 9070
    args: [...]

  qwopus:
    type: vllm
    name: Qwopus3.6-27B-FP8
    path: /home/xuefeiz2/models/Qwopus3.6-27B-v2-FP8
    port: 9070

  qwen35b:
    type: llama
    name: Qwen3.6-35B-A3B-GGUF
    path: /home/xuefeiz2/models/Qwen3.6-35B-A3B-GGUF/...
    port: 9070

proxies:
  cc-switch:
    script: deploy/proxy-switch/cc-switch-proxy.py
    port: 15721

  litellm:
    script: deploy/proxy-switch/litellm-proxy-config.yaml
    port: 15721

ops:
  scraper: ~/deploy/vllm-prod/venv/bin/vllm-metrics-scraper
  crashwatcher: ~/deploy/vllm-prod/venv/bin/vllm-crash-watcher
  tracer: ~/deploy/vllm-prod/venv/bin/vllm-trace-helper
  reporter: ~/deploy/vllm-prod/venv/bin/vllm-report
```

**插件化注册机制**（新引擎只需 2 步：

1. 在 `engines/` 下写一个 Python 文件（继承 EngineBase，实现 start/stop/status），registry.register("my-engine", MyEngine)
1. 在 `proxies/` 下写一个 Python 文件（继承 ProxyBase，实现 start/stop/status/switch），registry.register("my-proxy", MyProxy)
1. 在 `config.yaml` 的 `proxies:` 下加定义
1. 在 `config.yaml` 的 `models:` 下加 profile

---

## Commits

### Phase 1: 基础架构 — deploy CLI 可用 + config 合一

1. **symlink deploy to PATH**: 把 `model-deploy/deploy` symlink 到 `~/.local/bin/deploy`，验证 `deploy list` 能跑通

2. **merge config.yaml**: 把 `model-deploy/config.yaml` 搬到 `deploy/config.yaml`，同时把 proxy 配置合并进来

3. **refactor: extract engine registry**: `build_llama_command` / `build_vllm_command` 移到 `engines/llama.py` + `engines/vllm.py`，registry 注册

4. **refactor: deploy reads new config**: 验证 `deploy start --profile vllm-prod` 从新 config 读取

### Phase 2: 链路层 — Proxy 插件化

5. **add: proxies/ module**: `ProxyBase`, start/stop/status/restart/switch

6. **add: cc-switch proxy plugin**: 迁移 proxy 逻辑

7. **add: litellm proxy plugin**

8. **add: deploy proxy commands**: `deploy proxy start/stop/status/switch <mode>`

9. **add: deploy start --proxy**: `deploy start --model qwopus --proxy cc-switch`

10. **add: deploy start with defaults**: `deploy start` 不加参数时用 defaults

11. **add: deploy start <name>**: `deploy start qwopus` = `deploy start --model qwopus`

12. **add: deploy model commands**: `deploy model start/stop/status/restart --model <name>`

### Phase 3: 运维命令迁移

13. **add: ops/ module skeleton**

14. **migrate: scraper → ops/metrics.py**

15. **migrate: crashwatcher → ops/crashwatch.py**

16. **migrate: tracer → ops/tracer.py**

17. **migrate: reporter → ops/reporter.py**

18. **add: deploy report/trace/cleanup**: CLI 挂载运维子命令

19. **add: deploy start auto-launches ops**: 启动模型后自动启动 scraper + crashwatch

### Phase 4: 迁移 + 清理

20. **remove: qwopus start proxy hardcode**: 不再内联启动 proxy

21. **document: update README.md**: 用新 CLI 重写

22. **document: mark old scripts deprecated**

---

## Decision Document

- **CLI 名称**: 复用 `deploy`（现有），不做新命名
- **配置合一**: 单一 `config.yaml`
- **插件机制**: 注册式，代码 + config 两步
- **旧 CLI 保留**: `vllm_fp8`、`qwopus`、`qwen35b` 共存一段时间
- **默认值补充**: model/proxy 任一缺失时从 config 读取 defaults
- **模型层 + 链路层独立操作**

---

## Testing Decisions

测试外部行为（CLI 退出码 + 输出），不测试内部函数。

1. **config.yaml 加载**: 默认值正确生效
2. **deploy start with defaults**: 不加参数时启动默认 model + proxy
3. **deploy start --model qwopus**: 启动指定模型 + proxy
4. **deploy proxy switch**: proxy 切换功能
5. **deploy status**: 状态输出包含 model + proxy 信息
6. **start → stop → start**: 无残留进程

Prior art: `proxy-switch/deploy.sh` health check, `model-deploy/test-all.sh`

---

## Out of Scope

- systemd service 文件自动生成（在当前手动维护 service 文件，此次不做
- **dry-run 模式**: 后续加
- **vllm-grafana 集成**: 独立于 model deploy
- **自定义 service 文件文件**: 不迁入 CLI 生成
- **自定义 service 文件**: 不迁入 CLI 生成
- **自定义 custom service 文件文件**: 不迁入 CLI 生成生成
- **deployctl history command**: PRD 提出的历史操作功能，后续加

---

## Further Notes

- PRD（`docs/PRD-proxy-model-decoupling.md`）的两层架构 + config-driven 设计理念被采纳。差异：复用已有 deploy CLI。不重置 deployctl。

- 配置迁移需仔细处理每个模型的启动参数。特别是 `vllm_fp8` 中的 VLLM 参数（attention-backend、served-model-name、chat-template）和 `qwen35b` 中的 llama-server 参数。

- 运维命令迁移可分两批：先做 report/trace（最常用），再做 cleanup。

- `llmorchestration/llmorch` 是现有的编排工具（可能为新模型提供基础），此次不涉及。
