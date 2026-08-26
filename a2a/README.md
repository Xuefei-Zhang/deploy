# A2A Workers — 本机 Agent2Agent 接入

把 Grok CLI 和 Claude Code 包成本机 **A2A v1.0 server**（JSON-RPC over HTTP），
让任何进程（或任何机器）能用标准 agent-to-agent 协议委托任务给它们。
协议层与模型链路完全解耦：各 agent 内部仍走自己的本地模型（9070/15721 不动）。

> 背景：A2A（Agent2Agent）是 Google 发起、现由 Linux Foundation 托管的开放协议，
> 当前稳定版 v1.0。规范见 <https://a2a-protocol.org>，SDK 见 `a2aproject/a2a-*`。

---

## 组件

| 文件 | 作用 |
|---|---|
| `worker.py` | A2A server 包装器（`a2a-sdk` 1.1.2，独立 venv `a2a/.venv`）。一个进程包一个 agent |
| `a2a_client.py` | 纯标准库 client（`urllib`），系统 Python 直接可用，也可 `import` |
| `services/a2a-grok.service` | systemd user service → `worker.py grok 41241` |
| `services/a2a-claude.service` | systemd user service → `worker.py claude 41242` |

| 服务 | Agent | 端口 | 端点 |
|---|---|---|---|
| `a2a-grok.service` | Grok CLI (`xai-grok-pager`) | 41241 | `http://127.0.0.1:41241/a2a/jsonrpc` |
| `a2a-claude.service` | Claude Code CLI | 41242 | `http://127.0.0.1:41242/a2a/jsonrpc` |

- 端口 41241/41242 为 A2A 专属，勿复用；不碰 9070/15721。
- 单任务超时 800s（env `AGENT_WORKER_TIMEOUT` 可调）。
- 服务已 `enabled`，开机自启；管理：`systemctl --user {start|stop|status|restart} a2a-grok a2a-claude`。

## 数据流（一次任务的完整链路）

```
调用方（脚本/CLI/harness）              本机 127.0.0.1
┌─────────────┐  ① HTTP POST (真实 TCP 连接，即使 loopback)
│ a2a_client   │ ──────────────────▶ ┌──────────────────────────┐
│ (urllib)     │  {"method":         │ a2a-grok.service (uvicorn)│
│              │   "SendMessage",    │  a2a-sdk dispatcher       │
│              │   "params":{message}│    ↓ 校验 / 建 Task        │
│              │  } + A2A-Version:1.0│    ↓ ④ fork+exec (普通子进程) │
│              │                     │ ┌──────────────────────┐  │
│              │ ◀────────────────── │ │ xai-grok-pager -p .. │  │
└─────────────┘  ⑤ JSON-RPC response │ │ (headless, 模型链路走   │  │
    ③ 轮询 GetTask 拿终态+artifact     │ │  自己的本地模型)        │  │
                                     │ └──────────────────────┘  │
                                     └──────────────────────────┘
```

关键点：**A2A 协议只存在于"调用方 ↔ worker"这一层外部契约**。
worker 内部调 headless agent 是普通的 `fork+exec` 子进程调用
（`xai-grok-pager -p "..."` / `claude -p "..."`），**不是** A2A。
agent 内部实现（grok、claude、甚至 shell 脚本）对调用方完全不可见——
这正是 A2A "opaque agent" 的设计本意。

调用方看到的任务是一个有生命周期的资源：
`submitted → working → completed / failed / canceled / rejected`。

## 用法

### ① 一次性 CLI

```bash
# 能力发现（agent card：我是谁、会什么、端点在哪）
curl -s http://127.0.0.1:41241/.well-known/agent-card.json

# 发任务，阻塞到终态，打印 artifact
python3 a2a/a2a_client.py http://127.0.0.1:41241 "任务文本" --timeout 300
python3 a2a/a2a_client.py --card http://127.0.0.1:41242
```

### ② 脚本里当库用

```python
import sys
sys.path.insert(0, '/home/xuefeiz2/deploy/a2a')
from a2a_client import run_agent, artifact_text, get_agent_card

card = get_agent_card('http://127.0.0.1:41241')   # 发现
task = run_agent('http://127.0.0.1:41241', "检查 loop 昨晚的 run log", timeout=300)
if task['status']['state'] == 'TASK_STATE_COMPLETED':
    print(artifact_text(task))
```

fan-out（同一份代码并发派给两个 worker，实测 12.9s / 3.7s 并行完成）：

```python
import concurrent.futures
with concurrent.futures.ThreadPoolExecutor(2) as ex:
    f1 = ex.submit(run_agent, 'http://127.0.0.1:41241', "任务A", 180)
    f2 = ex.submit(run_agent, 'http://127.0.0.1:41242', "任务B", 180)
```

### ③ 按能力路由（协议换来的核心增量）

调用方不写死 agent，按可用性/能力挑 worker，某个挂了自动换：

```python
from a2a_client import run_agent, artifact_text, A2AError

def dispatch(task_text, timeout=300):
    for base in ('http://127.0.0.1:41241', 'http://127.0.0.1:41242'):
        try:
            task = run_agent(base, task_text, timeout=timeout)
            if task.get('status', {}).get('state') == 'TASK_STATE_COMPLETED':
                return artifact_text(task)
        except A2AError:
            continue
    raise RuntimeError('no worker available')
```

将来 OMP 或其他 agent 接入 = 再加一个 worker 进程 + 一张 agent card，
调用方代码零改动。对比 `scripts/loop-harness.py` 里写死 argv 的 `AGENTS` 字典，
这就是"进程边界 → HTTP 端点"的提升。

## v1.0 协议坑（client 已处理，手写调用时注意）

1. 请求必须带 **`A2A-Version: 1.0`** 头；缺头按 0.3 处理，v1.0 handler 直接拒绝。
2. JSON-RPC 方法名是 **PascalCase**：`SendMessage` / `GetTask` / `CancelTask`，
   不是 0.3 时代的 `message/send` / `tasks/get`。
3. `message` 对象必须有 **`message_id`**（任意唯一字符串，UUID 即可）。
4. server 端（executor 实现时）必须先 enqueue `Task` 对象，再发任何
   `TaskStatusUpdateEvent`，否则报 `INVALID_AGENT_RESPONSE`。

## 边界

- **每任务一个一次性进程**，无会话续接（与现有 `spawn_agent` 用法一致）。
- 中间过程对调用方**不可见**（opaque）；任务文本是全部输入，stdout 是 artifact。
  要实时进度需给 worker 加 SSE streaming（`SendStreamingMessage`），当前未启用。
- 并发不限制在 worker 侧。若多调用方同时派任务，**调用方自己**要遵守
  现有的 max 3 并发 agent 约束（GPU/KV cache）。
- 任务状态存内存（`InMemoryTaskStore`）：worker 重启后历史任务不可查，
  但正在执行的任务不受影响（子进程会被 kill）。

## 跨机器

loopback 只是默认值。在另一台机器（如 Mac Mini）跑同样的
`worker.py`（需自备 agent CLI + 模型链路），client 把
`127.0.0.1` 换成 Tailscale IP 即可，代码零改动——
这是 A2A 相对裸 spawn 白拿的能力。
