# Deploy · Loop Budget

## 模式：本地模型（无 API 成本）

- 所有 Agent 使用本机模型（vLLM / llama.cpp）
- 无 token 计费 → 无 daily/per_run cap
- 无 API rate limit → 但有 GPU 并发限制（最多 3 个 Agent 同时运行）

## 实际约束

- GPU 内存：port 9070 独占，同一时间只能跑一个推理模型
- 上下文窗口：200K-256K → 超出则持久化到 STATE.md 等文件
- 磁盘 I/O：Agent 读写大量文件时注意
- Agent 超时：5 分钟 per spawn

## 上下文持久化策略

一个 Agent session 干不完的任务，通过文件持久化交接：

1. 当前 Agent 写入 STATE.md / task_list.md / run-log
2. 新 Agent 启动时读取这些文件，知道之前的工作
3. 不需要限制单轮 token 数——干不完就存下来，下一轮继续

## 并行设计

多 Agent 并行工作模式（L2+）：

| Agent 角色 | 职责 | 隔离方式 |
|-----------|------|---------|
| Implementer | 按 triage 结果执行修复 | git worktree |
| Reviewer | 独立验证修复质量 | 独立 session |
| Tester | 运行测试，验证正确性 | 独立 session |

并行调度：
- 每个 Agent 是独立的 `grok -p` / `omp -p` 进程
- 通过 git worktree 隔离文件系统
- 通过 STATE.md 协调任务分配
- GPU 内存共享（都走同一个 vLLM 端口）
- **并发上限：3 个 Agent 同时运行**（超过则排队等待空槽）

## Run Log

- 每次运行 append 到 loop-run-log.md
- 记录：时间、任务数、结果、duration
- 不记录 token cost（无此概念）
