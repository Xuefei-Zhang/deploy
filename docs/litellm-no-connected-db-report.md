# LiteLLM "No connected db" 问题诊断与修复报告

> 生成日期: 2026-07-05
> 涉及项目: `proxy-switch/`（代理层）

---

## 1. 背景：LiteLLM 为什么需要数据库？

LiteLLM 默认是为 **多租户 SaaS 代理** 场景设计的。它在商业部署中需要完成：

| 功能 | 数据库需求 | 本机单用户是否需要 |
|------|-----------|------------------|
| API Key 鉴权 | 动态查询某个 token 是否有权限、属于哪个用户 | ❌（仅静态 master_key） |
| 调用次数 / Token 用量统计 | 记录每次请求的 input/output tokens | ❌ |
| 按用户 Rate-limit | 查询用户当前速率状态 | ❌ |
| 模型访问控制 | 查询用户被允许的模型列表 | ❌（静态 api_keys.models） |
| 审计日志 | 记录关键操作 | ❌ |

LiteLLM 内部使用 **Prisma ORM** 连接数据库。默认（无任何配置时）它**不要求**数据库存在——大部分功能可以关闭。但有一条代码路径**默认无法关闭**：

**认证 fallback 路径**（`user_api_key_auth.py`）：

```
收到的请求 token
   │
   ├─ 命中 master_key 或 api_keys 静态白名单 → ✅ 放行
   │
   └─ 未命中任何白名单
       │
       └─ fallback 到 Prisma DB 查询 "是否有已注册的动态 key"
           │
           ├─ DB 无连接 → ❌ ProxyException: "No connected db"
           └─ DB 已连接 → 查表验证 token
```

`litellm_settings.store_api_calls: false` **只关闭了写库（spend/log），没有关闭这条 fallback 读库路径**。这是 "No connected db" 的根本原因。

---

## 2. 当前状态（修复前）

### 网络拓扑

```
Claude Code (客户端)
   │
   ├── http://127.0.0.1:8787 (headroom.cli, Context Optimization Layer)
   │      └── 透传 → http://127.0.0.1:15721 (LiteLLM Proxy)
   │
   └── http://127.0.0.1:15721 (LiteLLM Proxy, 直接连接)
          │
          └── http://localhost:9070 (vLLM Backend / Qwen3.6-27B-FP8)
```

### 症状

- 旧 Claude Code 会话（启动较早的）**能正常工作**
- 新打开 Claude Code 会话发 prompt 报错：
  `API Error: 400 No connected db.`
- LiteLLM journal 日志：
  ```
  Jul 05 00:09:37 LiteLLM Proxy:ERROR: auth_exception_handler.py:97 -
    litellm.proxy.proxy_server.user_api_key_auth(): Exception occured -
    No connected db.
  ```

### E2E 测试结果

| 测试项 | 预期 | 实际 |
|--------|------|------|
| LiteLLM 15721 + master_key `sk-litellm-proxy` | ✅ 200 | ✅ 200 |
| LiteLLM 15721 + `sk-vllm-local` | ✅ 200 | ❌ 400 "No connected db" |
| Headroom 8787 + `sk-vllm-local` | ✅ 200 | ✅ 200（headroom 有 key 替换逻辑） |
| Headroom 8787 + 无 token | ❌ 401 | ❌ 401 |
| `claude --print --model claude-opus-4-8` | ✅ 200 | ❌ 400 "No connected db" |

### 根因分析

三条导致 400 的独立路径：

| # | 路径 | 根因 |
|---|------|------|
| 1 | `~/.claude/settings.local.json` 指向错误的 8787 端口（headroom）和 `sk-vllm-local` token | headroom 转发到 LiteLLM, `sk-vllm-local` 不在白名单 → 触发 DB fallback 失败 |
| 2 | LiteLLM 没有 DATABASE_URL, `--no-db` 启动 flag 也不存在 | `user_api_key_auth.py:1645` 在 Prisma client is None 时直接抛异常 |
| 3 | `store_api_calls: false` 只关写不关读 | 配置项命名有误导性，让人以为关了所有数据库交互 |

---

## 3. 修复过程中遇到的问题

### 3.1 第一轮 Fix：加 api_keys 白名单 → 失败

**尝试**：在 `litellm-proxy-config.template.yaml` 的 `api_keys` 数组中增加了 `sk-vllm-local` 条目。

**结果**：验证发现 `api_keys` 在 LiteLLM 中只用于显示/配置展示。**运行时认证根本不读这个列表**——只有 `general_settings.master_key` 会被静态检查。所有其他 token（包括 api_keys 中的条目）全部 fallback 到 Prisma DB。

**教训**：LiteLLM 的 `api_keys` 不是白名单，只是用于 `general_settings.master_key` + 日志的辅助字段。

### 3.2 第二轮 Fix：只改 project 级 settings.local.json → 部分失败

**尝试**：把 `deploy/.claude/settings.local.json` 的 URL 改成 15721，token 改成 `sk-litellm-proxy`（master_key）。

**结果**：从 `/home/xuefeiz2/deploy/` 路径启动 Claude Code 时生效（当时验证 200 OK）。但从 `/home/xuefeiz2/`（HOME 目录）启动时，Claude Code **读的是另一个** `~/.claude/settings.local.json`，仍然指向旧的 8787 + sk-vllm-local。

**教训**：Claude Code 的配置文件依据**启动时的工作目录**定位。HOME 与 project 有独立的 settings.local.json。

### 3.3 第三轮 Fix：headroom Key 替换

**发现**：headroom（8787）在与 LiteLLM 通信时**不是透明转发**——它存储了 `ANTHROPIC_API_KEY=sk-vllm-local` 并在转发到 15721 时用这个 key。这也解释了为什么 "headroom + sk-vllm-local" 能走通。

**尝试**：headroom-proxy.service 的 `Environment=ANTHROPIC_API_KEY` 改成 `sk-litellm-proxy`（master_key）。

**结果**：成功。Headroom → LiteLLM 路径全部 200 OK。

---

## 4. 解决方案

**核心策略：让所有客户端都使用 `master_key = sk-litellm-proxy`，彻底绕开 LiteLLM 的 Prisma DB fallback 路径。**

LiteLLM 认证流程图：

```
请求 token
   │
   ├── 精确匹配 general_settings.master_key ("sk-litellm-proxy")
   │      └── ✅ 放行（不查库）
   │
   └── 不匹配 master_key
          │
          └── 可能的其他静态检查？→ LiteLLM 源码明确显示没有
                 │
                 └── Prisma DB lookup
                        │
                        ├── DB 没配 → ❌ No connected db
                        └── DB 配了 → 查表
```

**因为 `--no-db` 启动 flag 不存在**，唯一可靠的本地路径就是让所有请求都命中 `master_key`。

### 为什么不用 SQLite？

| 方案 | 复杂度 | 风险 |
|------|--------|------|
| master_key 静态度 | 修改两处 `.json` + 一处 `.service` | 极低 |
| 配置 SQLite + Prisma migrate | 需安装 Prisma、创建 schema、注册虚拟 token | 中（不兼容性和 schema 升级） |
| 编译 LiteLLM 自己加 `--no-db` | 需 fork 第三方项目 | 高 |

master_key 是本机部署最稳妥的方案。

---

## 5. 当前改动（共 5 处）

### 5.1 `proxy-switch/litellm-proxy-config.template.yaml`

在 `api_keys` 中增加 `sk-vllm-local` 条目（兜底，master_key 是主路径）：

```yaml
  - key: sk-vllm-local
    metadata:
      name: "vllm-direct-key"
      description: "Same key vLLM backend uses; pass-through for clients that already know it"
    models:
      - claude-opus-4-8 / 4-7 / sonnet-4-6 / 4-5 / haiku-4-5
      - '{{BACKEND_MODEL}}'
      - 'Qwen3.6-27B-FP8'
      - fast
```

> 注意：proxy-tool switch litellm 每次都会从 template 重新生成 litellm-proxy-config.yaml。

### 5.2 `~/.claude/settings.local.json`（用户 HOME 目录）

```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:15721",
    "ANTHROPIC_API_KEY": "sk-litellm-proxy",
    "ANTHROPIC_AUTH_TOKEN": "sk-litellm-proxy"
  }
}
```

- `ANTHROPIC_API_KEY` = Anthropic SDK canonical env var
- `ANTHROPIC_AUTH_TOKEN` = 某些 SDK 版本 / LiteLLM 兼容名
- 两都设，覆盖任意客户端读取路径

### 5.3 `deploy/.claude/settings.local.json`（项目目录）

同上。此文件在 `vim ~/deploy/` 时生效。

### 5.4 `~/.config/systemd/user/headroom-proxy.service`

```ini
Environment=ANTHROPIC_API_KEY=sk-litellm-proxy    # was: sk-vllm-local
```

headroom 转发时携带 master_key，使 8787 → 15721 路径 200 OK。

### 5.5 `docs/new-agent-onboarding.md`

在 TL;DR 后增加了**一键配置示例**（`.claude/settings.local.json` 模板），供未来新 Agent 自我配置。

### 5.6 `TODO.md` — 第 3 项标记 ✅

---

## 6. 未来可能进一步的 TODO

### 6.1 Headroom 多余中间层

headroom（port 8787）在 LiteLLM 正常运行时是一个多余的优化层。它不做 Context Optimization（无 prompt 压缩 / 缓存功能）。建议：

- 如果不使用特定 headroom 功能，直接关闭：`systemctl --user stop headroom-proxy.service && systemctl --user disable headroom-proxy.service`
- 或编辑 headroom 环境变量使其转发 master_key（已做）

### 6.2 ~/.claude.json OAuth 缓存

`~/.claude.json` 可能缓存的 OAuth token / 会话信息，在某些 Claude Code 版本中会**覆盖** `ANTHROPIC_API_KEY` 环境变量。如果未来再次出现新会话 400 但 env 正确的情况，请检查：

```bash
grep -E 'oauthAccount|primaryApiKey|subscription' ~/.claude.json
```

如果命中，建议备份后清空这两个字段，再启动新会话。

### 6.3 多部署目录同步

`deploy/.claude/settings.local.json` 仅对 `/home/xuefeiz2/deploy/` 路径有效。如果存在独立的子部署目录（如 `vllm-prod/`、`qwen35b-prod/` 等）且有独立的 Claude Code 启动，需要同步 config。

可以考虑自动化脚本：
```bash
for dir in ~/deploy/*-prod/ ~/deploy/vllm-next/; do
    mkdir -p "$dir/.claude"
    cp ~/deploy/.claude/settings.local.json "$dir/.claude/"
done
```

### 6.4 LiteLLM 版本升级后的回归测试

LiteLLM 新版本可能改变 auth 顺序（如增加额外静态检查），或增加 `--no-db` flag。升级后需重新跑 E2E 验证。

快速验证命令：

```bash
# 基础连通
curl -s http://localhost:15721/v1/chat/completions \
  -H "Authorization: Bearer sk-litellm-proxy" \
  -d '{"model":"claude-opus-4-8","messages":[{"role":"user","content":"hi"}],"max_tokens":10}'

# 用 sk-vllm-local 通
curl -s http://localhost:15721/v1/messages \
  -H "x-api-key: sk-vllm-local" \
  -H "anthropic-version: 2023-06-01" \
  -d '{"model":"claude-opus-4-8","max_tokens":10,"messages":[{"role":"user","content":"hi"}]}'

# Claude Code 直测
claude --print --model claude-opus-4-8 --dangerously-skip-permissions 'say hello'
```

---

## 参考链接

| 文件 | 内容 |
|------|------|
| `proxy-switch/litellm-proxy-config.yaml` | 当前生效的 LiteLLM 配置 |
| `proxy-switch/litellm-proxy-config.template.yaml` | 配置模板（proxy-tool 运行时从这里生成） |
| `proxy-switch/proxy-tool/proxy-tool` | proxy 模式切换工具 |
| `docs/new-agent-onboarding.md` | 新 Agent 配置指南 |
| `TODO.md` | 项目 TODO |

### LiteLLM 源码（有问题时查）

```
~/deploy/.venv/lib/python3.12/site-packages/litellm/proxy/auth/user_api_key_auth.py  # 认证逻辑
~/deploy/.venv/lib/python3.12/site-packages/litellm/proxy/proxy_server.py            # proxy 主入口
~/deploy/.venv/lib/python3.12/site-packages/litellm/proxy/_types.py                   # ProxyException("No connected db")
```
