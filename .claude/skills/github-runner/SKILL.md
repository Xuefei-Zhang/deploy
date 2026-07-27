---
name: github-runner
description: >
  Configure, diagnose, and fix the self-hosted GitHub Actions runner on this machine.
  Covers runner registration, label management, proxy/WARP networking, gh CLI auth,
  and CI workflow troubleshooting.
user_invocable: true
---

# GitHub Runner Skill

Configure, diagnose, and repair the self-hosted GitHub Actions runner for `Xuefei-Zhang/deploy`.

## Machine Network Topology

```
GitHub Actions → WARP SOCKS5 (port 40000) → socks5-http-proxy (port 10801) → Internet
                                   ↑
                    /home/xuefeiz2/projects/netorch/scripts/socks5-http-proxy.py
```

All outbound HTTPS traffic (git push, gh CLI, runner → GitHub) goes through this chain:

1. **WARP** (`/bin/warp-svc`): System-level SOCKS5 proxy on `127.0.0.1:40000`
2. **socks5-http-proxy** (systemd user service): Bridges SOCKS5 → HTTP CONNECT on `127.0.0.1:10801`
3. **Consumers** set `http_proxy=https_proxy=http://127.0.0.1:10801`

**Local traffic bypasses the proxy:** `http.127.0.0.1.proxy=` and `http.localhost.proxy=` in `~/.gitconfig`.

### Key Services

| Service | Status | Purpose |
|---------|--------|---------|
| `warp-svc` | system process (PID ~2269) | WARP client, SOCKS5 on port 40000 |
| `socks5-http-proxy.service` | systemd --user, enabled | SOCKS5→HTTP bridge on port 10801 |
| `actions-runner-deploy.service` | systemd --user, enabled | GitHub Actions runner |

## Runner Location

```
/home/xuefeiz2/actions-runner/          ← Active runner (OLD installation)
~/.github-runner/deploy/                ← UNUSED (disable gh-runner-deploy.service)
```

**Always use `/home/xuefeiz2/actions-runner/`.** The new runner at `~/.github-runner/deploy/` is unconfigured and its service (`gh-runner-deploy`) is disabled.

### Runner Config

- **Service**: `~/.config/systemd/user/actions-runner-deploy.service`
- **Working dir**: `/home/xuefeiz2/actions-runner`
- **Credentials**: `/home/xuefeiz2/actions-runner/.credentials` (encrypted)
- **Runner ID**: 22, Name: `xuefeiz2-server`
- **Version**: 2.336.0
- **Env vars**: `http_proxy=http://127.0.0.1:10801`, `https_proxy=http://127.0.0.1:10801`, `no_proxy=localhost,127.0.0.1`
- **Depends on**: `socks5-http-proxy.service` (via `Requires=`)

### Runner Labels

```
self-hosted, Linux, X64, gpu, deploy
```

**Required labels by workflow:**
| Workflow | Needs |
|----------|-------|
| `daily-triage.yml` | `[self-hosted, deploy]` |
| `chain-test.yml` | `[self-hosted, gpu, linux]` |
| `e2e-test.yml` | `[self-hosted, gpu, linux]` |
| `proxy-ci.yml` (smoke + streaming) | `[self-hosted, gpu, linux]` |

Labels are managed via **GitHub Web UI** → Settings → Actions → Runners. Fine-grained PATs do NOT support the runner management API.

## GitHub CLI Authentication

**Use Fine-grained PAT, NOT `gh auth login`.**

### Why Fine-grained PAT

| Auth Method | Expiry | Refresh | Notes |
|-------------|--------|---------|-------|
| `gh auth login` (OAuth `gho_`) | ~8 hours | No | **DO NOT USE** — expires silently |
| Fine-grained PAT (`github_pat_`) | Never (unless manually set) | N/A | **USE THIS** |

### Configure Fine-grained PAT

```bash
gh auth login --with-token <<< "github_pat_11..."
```

### Required PAT Permissions

The Fine-grained PAT needs these repository permissions:

- **Contents**: Read & write (git push/pull, PR creation)
- **Actions**: Read & write (workflow dispatch, run listing)
- **Issues**: Read & write (issue creation, comments)
- **Pull requests**: Read & write (PR creation, review)

Repository access must be set to **"All repositories"** (not "Only select repositories").

### Verify Auth

```bash
gh auth status
# Should show: Token: github_pat_11AF36NTI...
```

## How Git and GitHub Work on This Machine

### Git Configuration (`~/.gitconfig`)

```ini
[http]
    postBuffer = 524288000       # 500MB for large pushes
    lowSpeedLimit = 0            # No low-speed timeout
    lowSpeedTime = 999999
    sslVerify = false            # Skip SSL verification (WARP may interfere)

[https]
    sslVerify = false

[url "https://"]
    insteadOf = git://           # Force HTTPS over git://

[http "127.0.0.1"]
    proxy =                      # No proxy for localhost

[http "localhost"]
    proxy =                      # No proxy for localhost
```

**Key points:**
- `sslVerify = false` is intentional — WARP can cause SSL verification issues
- `git://` URLs are rewritten to `https://`
- Localhost traffic bypasses proxy (for vLLM, proxy, etc.)
- No global `http.proxy` set — each consumer (runner, systemd service) sets its own `http_proxy` env var

### Git Remote

```
origin  https://github.com/Xuefei-Zhang/deploy.git (fetch)
origin  https://github.com/Xuefei-Zhang/deploy.git (push)
```

Push/pull works via `gh` CLI credential helper: `credential.https://github.com.helper=!/usr/bin/gh auth git-credential`

## Diagnosis Checklist

### Runner Not Receiving Jobs

1. **Check process**: `ps aux | grep Runner.Listener`
2. **Check service**: `systemctl --user status actions-runner-deploy`
3. **Check labels**: GitHub Web UI → Settings → Actions → Runners → verify `deploy`, `gpu`, `linux` labels present
4. **Check proxy chain**:
   ```bash
   systemctl --user status socks5-http-proxy   # should be active
   ps aux | grep warp-svc                      # should be running
   curl -x http://127.0.0.1:10801 https://github.com -o /dev/null -s -w "%{http_code}"   # should be 200
   ```
5. **Check diag log**: `tail -50 /home/xuefeiz2/actions-runner/_diag/Runner_*.log | head -20`
   - Look for "Connected to GitHub" (good) vs "proxy tunnel request...failed with status code 502" (WARP/proxy issue)
6. **Check for `ForceTokenRefreshMessage`**: Runner received label change notification — wait for reconnection

### Runner Connects But Jobs Fail

1. **Check workflow logs**: `gh run list --limit 5` then `gh run view <id>`
2. **Check services on the machine**: vLLM on 9070, proxy on 15721 — scheduled runs may find them down
3. **GPU availability**: `nvidia-smi` — is GPU memory free?
4. **Port conflicts**: `ss -tlnp | grep 9070`

### gh CLI Returns 403

1. **Check auth type**: `gh auth status --show-token` — should start with `github_pat_`, NOT `gho_`
2. **Check PAT permissions**: GitHub Web UI → Settings → Developer settings → Fine-grained tokens
3. **Runner API limitation**: Fine-grained PATs do NOT support runner registration (`/actions/runners/register`). Use Web UI instead.

## Testing

### Test Runner Receives Jobs

```bash
# Trigger a manual workflow dispatch
gh api repos/Xuefei-Zhang/deploy/actions/workflows/demo-hello.yml/dispatches \
  --raw-field 'ref=fix/issue-11-streaming-break'

# Check if job is picked up
gh run list --limit 3
# Status should go: queued → in_progress → completed
```

### Test Full Proxy Chain

```bash
# WARP → socks5-http-proxy → GitHub
curl -x http://127.0.0.1:10801 -s -o /dev/null -w "%{http_code}\n" https://github.com

# Direct git push test
git push origin --dry-run

# gh API test
gh api user --jq '.login'
```

### Test Runner Labels Match Workflows

```bash
# Verify all needed labels exist on the runner
# (Fine-grained PAT cannot query runner API — use Web UI or check locally)
grep -o '"labels":.*' /home/xuefeiz2/actions-runner/.runner 2>/dev/null || true
# Actual labels are stored on GitHub server side — check Web UI
```

## Common Operations

### Restart Runner

```bash
systemctl --user restart actions-runner-deploy
# Verify reconnection:
journalctl --user -u actions-runner-deploy -n 10 --no-pager
# Should see "Connected to GitHub" and "Listening for Jobs"
```

### Add/Remove Runner Labels

**Must use GitHub Web UI** — Fine-grained PATs don't support runner API.

1. Go to: `https://github.com/Xuefei-Zhang/deploy/settings/administration/actions/runners`
2. Click the runner name → Edit labels
3. Add/remove labels, save

After label change, runner receives `ForceTokenRefreshMessage` and reconnects automatically. Wait ~30 seconds.

### Re-register Runner (Last Resort)

Only if credentials are corrupted or runner is permanently disconnected:

1. Remove runner via Web UI
2. Run `/home/xuefeiz2/actions-runner/config.sh remove --token <token>`
3. Re-register via Web UI (copy the registration command)
4. Run `./config.sh --url ... --token ...`
5. Restart service: `systemctl --user restart actions-runner-deploy`

## Key Files

| File | Purpose |
|------|---------|
| `/home/xuefeiz2/actions-runner/.runner` | Runner ID, server URLs, work directory |
| `/home/xuefeiz2/actions-runner/.credentials` | Encrypted OAuth credentials |
| `/home/xuefeiz2/actions-runner/.env` | Environment vars (LANG, NVM_BIN, LD_LIBRARY_PATH) |
| `~/.config/systemd/user/actions-runner-deploy.service` | Runner systemd service |
| `~/.config/systemd/user/socks5-http-proxy.service` | SOCKS5→HTTP bridge |
| `~/.gitconfig` | Git config (no SSL verify, no localhost proxy) |
| `.github/workflows/*.yml` | CI workflow definitions |
