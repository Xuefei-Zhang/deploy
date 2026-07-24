# GitHub HTTPS 连接不稳定 — 完整诊断报告

**日期**: 2026-07-23
**机器**: xuefeiz2-server (Ubuntu 24.04.4 LTS)
**搜索域**: `taila6b22e.ts.net` (企业网络)
**影响**: GitHub Actions self-hosted runner 全部任务失败

---

## 问题概述

**间歇性中断**，非持续性。TLS 握手阶段被远程重置（`SSL_ERROR_SYSCALL` / `EOF` / `gnutls_handshake failed`）。

### 记录到的故障时间线

| 时间 (UTC) | 事件 |
|------------|------|
| 08:06 | Runner 注册完成，首次 SSL 连接错误 |
| 08:07 | Runner 自动重连成功，显示 online |
| 08:19 | 手动触发 triage workflow — 执行中 SSL 断开，任务失败 |
| 08:27 | 网络短暂恢复（curl 正常返回 200） |
| 08:32 | 重新触发 triage workflow — **git fetch 阶段 TLS 断开，3 次重试后失败** |
| 08:33 | Runner 上报 failure |

**关键特征**：TCP 可达，DNS 正常，但 TLS 握手阶段连接被重置。仅 GitHub 域名受影响。

---

## 诊断结果

### 1. DNS 解析 — ✅ 正常

```
nslookup github.com         → 20.205.243.166
nslookup api.github.com     → 20.205.243.168
nslookup actions.githubusercontent.com → 无法解析 (暂时无记录)
nslookup pipelinesghubeus7.actions.githubusercontent.com → 20.246.184.240
```

DNS 使用 `systemd-resolved` (127.0.0.53)，搜索域 `taila6b22e.ts.net`。

### 2. ICMP — ✅ 正常

```
ping github.com → 0.244ms avg, 0% loss
```

### 3. TCP 连接 (端口 443) — ✅ 正常

```
bash -c 'echo > /dev/tcp/github.com/443'           → OK
bash -c 'echo > /dev/tcp/api.github.com/443'       → OK
bash -c 'echo > /dev/tcp/pipelinesghubeus7...:443' → OK
```

TCP 三次握手成功，端口可达。

### 4. TLS 握手 — ❌ 失败

```
curl -v https://github.com
→ Connected to github.com (20.205.243.166) port 443
→ TLSv1.3 (OUT), TLS handshake, Client hello (1):
→ OpenSSL SSL_connect: SSL_ERROR_SYSCALL
→ curl: (35) OpenSSL SSL_connect: SSL_ERROR_SYSCALL

# git 同样失败：
git fetch https://github.com/Xuefei-Zhang/deploy
→ gnutls_handshake() failed: The TLS connection was non-properly terminated.
```

**关键特征**：TCP 连接建立后，TLS Client Hello 发出，但服务器端在握手阶段重置连接。

### 5. 证书链 — ✅ 正常

`openssl s_client` 成功获取证书链：
```
CN = github.com
  → Sectigo Public Server Authentication CA DV E36
  → Sectigo Public Server Authentication Root E46
  → USERTrust ECC Certification Authority
```
证书有效期：2026-07-03 至 2026-09-30（有效）。

### 6. 其他 HTTPS 站点 — ✅ 正常

```
curl https://www.baidu.com      → HTTP 200
curl https://www.google.com     → HTTP 200
curl https://registry.npmjs.org → HTTP 200
```

**问题仅限于 GitHub 域名**。

### 7. 本地配置 — ✅ 正常

```
OpenSSL 3.0.13 (Library: OpenSSL 3.0.13)
curl 8.5.0 (libcurl/8.5.0 OpenSSL/3.0.13)
git 2.43.0
无 HTTP_PROXY / HTTPS_PROXY 环境变量
无 iptables/nftables 出站拦截规则
/etc/hosts 无 GitHub 相关条目
```

---

## 最新 Workflow 运行详情

### 触发：daily-triage.yml (Run #29991479097)

**执行位置**：本机 self-hosted runner (`deploy-runner`, agentId 23)
**工作目录**：`~/.github-runner/deploy/_work/deploy/deploy`

#### 执行步骤与时间线

```
08:32:25  Runner 收到任务 "triage"
08:32:30  Step 1: actions/checkout@v4
          ├─ git init _work/deploy/deploy
          ├─ git remote add origin https://github.com/Xuefei-Zhang/deploy
          └─ git fetch --depth=1 origin +07cb7aa:...

08:32:35  ❌ 第 1 次 fetch 失败
          → gnutls_handshake() failed: The TLS connection was non-properly terminated.
          → exit code 128
          → Waiting 12 seconds before trying again

08:32:47  ❌ 第 2 次 fetch 失败
          → 相同错误
          → Waiting 10 seconds before trying again

08:33:02  ❌ 第 3 次 fetch 失败
          → 相同错误
          → checkout action 达到最大重试次数

08:33:14  Runner 上报 "Job triage completed with result: Failed"
```

#### 失败根因

**`git fetch` 的 TLS 握手被重置**。checkout action 内置了 3 次重试（12s, 10s 间隔），全部失败后任务终止。

#### 未执行的步骤

以下步骤因 checkout 失败而**从未执行**：
- `git config user.name / user.email`
- `timeout 300 bash scripts/loop-agent-run.sh`（模型检查、prompt 构建、Agent 启动）
- `git commit + push`

---

## 历史运行记录

| Run ID | 触发时间 (UTC) | 耗时 | 结果 | 失败原因 |
|--------|---------------|------|------|----------|
| 29983495337 | 05:55:44 | 4m43s | ❌ failure | SSL 断开 |
| 29983835443 | 06:02:38 | 32s | ❌ failure | SSL 断开 |
| 29990844987 | 08:19:24 | ~2min | ❌ failure | SSL 断开（checkout 后，Agent 阶段） |
| 29991479097 | 08:32:18 | ~50s | ❌ failure | SSL 断开（git fetch 阶段） |

**100% 失败率**。所有运行均因 SSL 连接中断而失败。

---

## 影响范围

| 组件 | 影响 |
|------|------|
| GitHub CLI (`gh`) | 间歇性无法调用 API |
| `curl https://github.com` | 间歇性 SSL_ERROR_SYSCALL |
| `curl https://api.github.com` | 间歇性 SSL_ERROR_SYSCALL |
| `git fetch/push/clone` over HTTPS | 间歇性 gnutls_handshake failed |
| `curl https://actions.githubusercontent.com` | 连接超时 + SSL 错误 |
| GitHub Actions Runner | 全部任务失败 |
| 普通 HTTPS 站点（百度、Google、npm） | 不受影响 |
| TCP/ICMP 到 GitHub IP | 不受影响 |

---

## 根因分析

**最可能的原因**：企业网络（搜索域 `taila6b22e.ts.net`）的 **HTTPS 中间人代理/SSL 拦截** 对 GitHub 域名进行了间歇性连接重置。

特征支持这一判断：
1. **TCP 可达但 TLS 握手被重置** — 典型的 SSL 拦截行为（代理接受 TCP 连接但在 TLS 阶段拒绝）
2. **仅 GitHub 受影响**，其他 HTTPS 站点正常 — 选择性拦截
3. **DNS 解析正常** — 不是 DNS 污染或劫持
4. **证书本身有效** — 不是证书过期或不信任
5. **间歇性恢复** — 临时性策略/故障，非永久性阻断
6. **TLS 1.2 和 TLS 1.3 都失败** — 不是协议版本问题

**其他可能性**（按概率排序）：
1. GitHub 侧对特定 IP 段的临时限制
2. 企业防火墙的 TLS 证书缓存问题（过期/不匹配）
3. 企业代理的连接池耗尽或速率限制
4. GitHub CDN 节点故障（但其他 CDN 正常，可能性低）

---

## 需要进一步排查的方向

### 优先级 1：企业网络层面

1. 联系网络管理员，确认 `taila6b22e.ts.net` 是否有 HTTPS 中间人代理
2. 确认是否对 `*.github.com` 和 `*.githubusercontent.com` 域名有特殊策略
3. 确认代理的 SSL 拦截是否对 GitHub 证书链有兼容性问题

### 优先级 2：TLS 细节

4. 检查代理是否只允许 TLS 1.2（虽然测试显示 TLS 1.2 也失败）
5. 确认 SNI 是否被正确发送（某些代理基于 SNI 做策略）
6. 检查是否有连接数/速率限制（GitHub 连接频繁时更容易触发）

### 优先级 3：时间模式

7. 记录故障持续时间，看是否有周期性模式（如每天固定时段）
8. 检查是否在网络负载高时更容易出现

---

## 临时缓解措施

- Runner 会自动重试并恢复，无需手动干预
- 如果频繁发生，考虑配置 `HTTPS_PROXY` 绕过企业代理
- 或者配置 `no_proxy` 排除 GitHub 域名
- 或者在企业防火墙上添加 GitHub 域名的白名单

---

## 系统信息

| 项目 | 值 |
|------|-----|
| OS | Ubuntu 24.04.4 LTS |
| OpenSSL | 3.0.13 (30 Jan 2024) |
| curl | 8.5.0 (libcurl/8.5.0 OpenSSL/3.0.13) |
| git | 2.43.0 |
| DNS | systemd-resolved (127.0.0.53) |
| 搜索域 | taila6b22e.ts.net |
| GitHub IP | 20.205.243.166 |
| Runner 版本 | 2.336.0 (agentId: 23) |
| Runner 路径 | ~/.github-runner/deploy/ |
