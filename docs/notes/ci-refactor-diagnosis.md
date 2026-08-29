# CI 重构诊断报告

> 生成: 2026-08-26
> 来源: 完整手工审计（5 个 workflow 文件 + 脚本 + runner + 历史运行记录）
> 配套: `loopx-ci-refactor-learning-map.md`（LoopX goal 规划，2026-08-25）
> LoopX goal: `deploy-ci-goal`（active）

---

## 1. 现状概览

### 1.1 Workflow 清单

| Workflow | 触发 | Runner | GPU? | 干什么 |
|----------|------|--------|------|--------|
| `daily-triage.yml` | 每日 02:00 UTC schedule + issue/comment 事件 | `[self-hosted, deploy]` | 否（但依赖 9070 在线）| Grok agent 自动分诊 Issue → bot commit+push |
| `proxy-ci.yml` | push/PR main + 周五 04:00 UTC schedule | 云端 ×2 + `[self-hosted,gpu,linux]` ×2 | 部分 | drift gate → 云端单测 → smoke test(continue-on-error) → SSE 流式完整性(CI 必过) |
| `e2e-test.yml` | push/PR main(model-deploy/vllm-prod/qwopus/common) + 周五 04:00 UTC | 云端 ×2 + `[self-hosted,gpu,linux]` | 是 | 配置校验 → 串行部署所有 profile(120min 上限, 会 stop/restore 生产 vLLM) → dry-run |
| `chain-test.yml` | push/PR main(proxy-switch/e2e_streaming) + 周五 04:00 UTC | `[self-hosted,gpu,linux]` | 是 | 等 vLLM+proxy 就绪(必要时重启 proxy) → 跑 e2e_streaming |
| `demo-hello.yml` | 手动 + 自身路径 push | 云端 + `[self-hosted]` + `[self-hosted,gpu]` | 部分 | 教学 demo（对比 cloud vs self-hosted 运行环境）|

### 1.2 Runner 状态

- 位置: `/home/xuefeiz2/actions-runner/`
- systemd 服务: `actions-runner-deploy.service`（active）
- 标签: `self-hosted`, `Linux`, `X64`, `gpu`, `deploy`
- 网络: WARP SOCKS5 → socks5-http-proxy(:10801) → 互联网
- GitHub auth: Fine-grained PAT（通过 `gh auth login --with-token`）

### 1.3 最近运行记录

```
2026-08-26 03:01 ✅ Daily Triage (schedule)
2026-08-25 02:55 ✅ Daily Triage
2026-08-24 02:59 ✅ Daily Triage
2026-08-23 02:59 ✅ Daily Triage
2026-08-22 02:50 ✅ Daily Triage
2026-08-21 04:42 ❌ E2E (cancelled)
2026-08-21 04:28 ❌ Proxy CI (cancelled)
2026-08-21 04:27 ❌ Chain Link (cancelled)
2026-08-21 02:59 ❌ Daily Triage (cancelled)
2026-08-18 02:52 ❌ Daily Triage (cancelled)
2026-08-16 02:56 ❌ Daily Triage (failure)
2026-08-15 02:48 ❌ Daily Triage (failure)
2026-08-14 05:40 ❌ E2E (cancelled)
2026-08-14 05:24 ❌ Proxy CI (cancelled)
2026-08-14 05:23 ❌ Chain Link (cancelled)
2026-08-14 04:05 ❌ Daily Triage (failure)
```

**模式**: Daily Triage 基本稳定，但 8/14 和 8/21 两个周五所有 GPU workflow 同时被 cancel；8/21 triage 也 cancel 了。这与 `gpu-diagnosis-2026-08-24.md` 记录的 GPU Xid 79 硬件脱落高度相关。

---

## 2. 问题清单

### P0 — 结构性阻塞

**P0-1: 零 concurrency 控制 → GPU 撞车必然发生**

三个 GPU workflow（proxy-ci smoke+streaming、e2e-test serial、chain-test）都在周五 UTC 04:00 同时触发，没有任何 `concurrency:` 配置来排队或取消已运行任务。实测结果就是它们互相 cancel（8/14、8/21 重复发生）。daily-triage 跑在 `[deploy]` 标签上不受直接影响，但依赖 9070 在线——如果 GPU workflow 停了 9070，triage 也会失败。

**P0-2: `ci-gpu-lifecycle.sh` 写好了但无人引用**

`scripts/ci-gpu-lifecycle.sh` 实现了 AGENTS.md 三阶段测试生命周期（Phase 1 backup → Phase 2 run → Phase 3 restore），有清晰的 exit code 语义（0=通过, 1=测试失败, 2=恢复失败, 3=参数错误）。然而 `grep -r "ci-gpu-lifecycle" .github/workflows/` 返回空。每个 workflow 用自己的 ad-hoc 方式：

- `e2e-test.yml` → `bash model-deploy/run-e2e-all.sh`（四阶段 stop→test→offload→restore 内置在脚本中）
- `chain-test.yml` → 内联 "Ensure services ready"：等 9070 就绪，失败则 `systemctl --user restart cc-switch-proxy`
- `proxy-ci.yml` → smoke-test 里内联启动 proxy；streaming-sse 直接 assert 服务在线否则 exit 1

**后果**: 生命周期逻辑三处重复，不一致，且都绕过了 lifecycle 脚本的标准化恢复路径。

**P0-3: 路径过滤重复维护 + 覆盖不全**

```
chain-test:  proxy-switch/**, e2e_streaming/**, .github/workflows/chain-test.yml
proxy-ci:    proxy-switch/**, model-deploy/models/**, model-deploy/templates/**,
             deploy-lib/**, e2e_streaming/**, .github/workflows/proxy-ci.yml
e2e-test:    model-deploy/**, vllm-prod/**, qwopus-prod/**, common/**, .github/workflows/e2e-test.yml
```

`proxy-switch/**` + `e2e_streaming/**` 在 chain-test 和 proxy-ci 中重复。同时新增的目录（sglang-qwen38-prod、sglang-qwen38-fp8-prod、qwen38-prod、qwen38-fp8-prod、qwen35b-prod、a2a/）不在任何 CI 触发路径中——改这些目录不会触发任何 CI。

### P1 — 一致性与卫生

**P1-1: 环境重复创建，无缓存**

每个 self-hosted job 都从头 `python3 -m venv .venv-ci` + pip install（无 `--cache-dir` 复用 GitHub Actions cache）。云端 job 用 setup-python@v5 3.12，self-hosted 用系统 python3 版本未锁定。

**P1-2: `demo-hello.yml` 教学遗留物**

纯 demo 用途，有三个 job（cloud、self-hosted、gpu-runner），没有任何业务价值。占据 CI 记录空间。

**P1-3: smoke-test 矛盾设计**

proxy-ci 的 smoke-test job 设置了 `continue-on-error: true`（不挡 CI），失败时又开 GitHub Issue。长期运行会产生 Issue 噪音，且违背"all-green 但 broken"的 AGENTS.md 教训——真正危险的不报 red。

**P1-4: 硬编码凭据散落**

`sk-litellm-proxy` 明文出现在 3 个 workflow 的 curl 命令中。虽然是本地 key（非互联网暴露），但不应散落在多处以防后续被误推。

### P2 — 与 AGENTS.md 契约的张力

**P2-1: CI job 直接操作生产服务**

chain-test 失败时执行 `systemctl --user restart cc-switch-proxy`。CI 不应该在失败恢复路径上直接触碰生产 proxy——这绕过了所有 guardrails。

**P2-2: e2e-test 会 stop 生产 vLLM**

`run-e2e-all.sh` 的 Phase 2 Offload 会 systemctl stop 当前生产模型。虽然最终会 restore，但如果测试中途 timeout（120min 上限期间）或 runner 失联，9070 可能持续空闲——意味着全机 AI 后端 down。

---

## 3. 重构方案

### 总纲

```
Tier 0 ─ 云门禁层（无 GPU，纯云端，快速失败）
          ├── YAML/schema 校验
          ├── Python 语法检查
          ├── drift gate (generate-artifacts.py --check)
          └── 云端单元测试

Tier 1 ─ GPU 串行测试层（self-hosted，互斥，有生命周期保护）
          ├── 一个 concurrency group 控制
          ├── ci-gpu-lifecycle.sh 统一包装
          │   Phase 1: 快照 9070/15721 状态 → receipt
          │   Phase 2: 硬超时执行测试
          │   Phase 3: 无论成败恢复生产模型
          └── fail-fast: 第一个 profile 挂就停

Tier 2 ─ Agent 层（不碰 9070，只读 + Issue 操作）
          └── daily-triage（独立 concurrency group，[deploy] 标签隔离）
```

### 具体行动项（按优先级）

| # | 行动 | 影响范围 | 工作量 | 阻塞 |
|---|------|---------|--------|------|
| **A1** | 三个 GPU workflow 加 `concurrency` group，错开 schedule cron | proxy-ci, e2e-test, chain-test | 小 | 无 |
| **A2** | GPU workflow 接入 `ci-gpu-lifecycle.sh` 替代内联生命周期 | proxy-ci smoke/streaming, e2e-test, chain-test | 中 | A1 |
| **A3** | 路径过滤统一：提取共享路径为 workflow 级 env 或注释规范 | 全部 | 小 | 无 |
| **A4** | 删/arch 掉 `demo-hello.yml` | demo-hello | 小 | 无 |
| **A5** | self-hosted venv 复用（一次性 CI venv + pip cache） | proxy-ci, e2e-test, chain-test | 小 | 无 |
| **A6** | smoke-test 改 `continue-on-error: false` 或取消 Issue 创建 | proxy-ci | 小 | 无 |
| **A7** | `sk-litellm-proxy` 收口到单一环境变量或 secret | 全部 | 小 | 无 |
| **A8** | chain-test 删除 `systemctl restart cc-switch-proxy`，改走 lifecycle 或跳过 | chain-test | 小 | A2 |
| **A9** | e2e-test 确认 restore 可靠性（lifecycle receipt artifact 上传） | e2e-test | 小 | A2 |

### 执行策略

每个行动项独立 commit，每改一个 workflow 就 push 一次触发 CI 验证（CI 绿才继续下一个）。遵循 LoopX todo → claim → 改 → CI 绿 → complete with evidence 的闭环。

---

## 4. 红线（不可违反）

1. **端口 9070 独占** — 不改变单模型独占假设
2. **Frozen 区域** — `nvfp4-prod/`, `vllm-next/`, `vllm-nightly/`, `qwen35-9b-deepseek-prod/` 不碰
3. **SSE streaming 测试** — `test_streaming_sse.py` 保持 CI-required 地位
4. **deploy 标签** — 只给 daily-triage 用
5. **测试超时** — 300s 硬超时 + 三阶段恢复
6. **anthropic/ 前缀** — 不可回退到 openai/ 前缀
7. **flash-attn 禁止** — 不安装

---

## 5. 附录：触发条件矩阵

```
┌─────────────────────────┬────────────┬──────────────────────┬────────────────────┐
│ Workflow                │ push/main  │ PR                   │ schedule           │
├─────────────────────────┼────────────┼──────────────────────┼────────────────────┤
│ daily-triage            │ ❌          │ ❌                    │ Mon-Fri 02:00 UTC  │
│                         │            │                      │ + issue events     │
├─────────────────────────┼────────────┼──────────────────────┼────────────────────┤
│ proxy-ci                │ proxy-switch,   │ 同 push 路径        │ Fri 04:00 UTC      │
│                         │ model-deploy/     │                      │                    │
│                         │ models/**,        │                      │                    │
│                         │ templates/**,     │                      │                    │
│                         │ deploy-lib/**,    │                      │                    │
│                         │ e2e_streaming/**  │                      │                    │
├─────────────────────────┼────────────┼──────────────────────┼────────────────────┤
│ e2e-test                │ model-deploy/**,  │ 同 push 路径        │ Fri 04:00 UTC      │
│                         │ vllm-prod/**,     │                      │                    │
│                         │ qwopus-prod/**,   │                      │                    │
│                         │ common/**         │                      │                    │
├─────────────────────────┼────────────┼──────────────────────┼────────────────────┤
│ chain-test              │ proxy-switch/**,  │ 同 push 路径        │ Fri 04:00 UTC      │
│                         │ e2e_streaming/**  │                      │                    │
└─────────────────────────┴────────────┴──────────────────────┴────────────────────┘
```
