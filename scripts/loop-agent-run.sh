#!/usr/bin/env bash
# loop-agent-run.sh — Orchestrator wrapper for spawning Agents
#
# Called by: GitHub Actions workflow (self-hosted runner) or local systemd timer
#
# Flow:
#   1. Model readiness check (delegates to model-ready-check.sh)
#   2. Build prompt from Skill + STATE.md + GitHub signals
#   3. Spawn Agent (Grok primary, OMP fallback)
#   4. Commit + push results
#
# Usage:
#   bash scripts/loop-agent-run.sh              # Full run
#   bash scripts/loop-agent-run.sh --dry-run    # Show what would happen
#
# Environment variables:
#   GH_TOKEN      — GitHub token (injected by Actions or set manually)
#   LOOP_PROMPT_FILE — Override Skill file path (default: .loop/skills/triage.mds)

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")"/.. && pwd)"
cd "$REPO_ROOT"

DRY_RUN=false
AGENT_TIMEOUT=800
SKILL_FILE="${LOOP_PROMPT_FILE:-.loop/skills/triage.mds}"
STATE_FILE=".loop/STATE.md"
RUN_LOG=".loop/loop-run-log.md"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run) DRY_RUN=true; shift ;;
        --timeout) AGENT_TIMEOUT="$2"; shift 2 ;;
        *) echo "Unknown option: $1"; exit 1 ;;
    esac
done

log() {
    echo "[$(date -u +%H:%M:%S)] $*"
}

# ── Step 1: Model readiness check ──

log "Checking model readiness..."
if ! bash scripts/model-ready-check.sh; then
    log "Model stack not ready; leaving recovery to deploy-watchdog"
    # Record escalation
    NOW=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    mkdir -p .loop
    cat >> .loop/escalations.md << EOF

## ${NOW}
- **类型**: 模型就绪检查失败
- **详情**: model-ready-check.sh 返回非零退出码
- **处理**: 跳过本轮 triage
- **重试**: 下一轮自动重试
EOF
    log "Escalation recorded in .loop/escalations.md"
    exit 1
fi
log "Model stack is ready"

# ── Step 2: Build prompt ──

log "Building Agent prompt..."

# Gather GitHub signals
ISSUES=$(gh issue list --state open --json number,title,labels,createdAt --limit 50 2>/dev/null || echo "[]")
PRS=$(gh pr list --state open --json number,title,labels,createdAt --limit 20 2>/dev/null || echo "[]")

# Read state
STATE=""
if [[ -f "$STATE_FILE" ]]; then
    STATE=$(cat "$STATE_FILE")
fi

# Read skill
SKILL=""
if [[ -f "$SKILL_FILE" ]]; then
    SKILL=$(cat "$SKILL_FILE")
fi

PROMPT="${SKILL}

---

## Current State
${STATE}

## Open Issues (JSON)
${ISSUES}

## Open PRs (JSON)
${PRS}

## Instructions
1. Read the full details of each open Issue and PR via \`gh issue view\` / \`gh pr view\`
2. Classify each into one bucket: Fix / Quarantine / Escalate / Noise
3. Update \`.loop/STATE.md\` with last run time and counts
4. Comment on Issues with your classification
5. Append to \`.loop/loop-run-log.md\`
6. Write any escalations to \`.loop/escalations.md\` (append-only)

## Constraints
- L2 mode: Implement fixes for items classified as "Fix".
- For each fix: make the change, test it, commit separately.
- Do NOT touch Frozen areas (nvfp4-prod, qwen35-9b-deepseek-prod, vllm-next, vllm-nightly)
- Be concise and actionable. Use the repo's existing conventions.
- Repo root: ${REPO_ROOT}"

if $DRY_RUN; then
    log "[DRY RUN] Prompt would be:"
    echo "---PROMPT START---"
    echo "$PROMPT"
    echo "---PROMPT END---"
    log "[DRY RUN] Would spawn Agent with timeout ${AGENT_TIMEOUT}s"
    exit 0
fi

# ── Step 3: Spawn Agent ──

log "Spawning Agent..."

AGENT_OK=false

# Agent binaries — use real paths, not shell aliases (aliases don't expand in scripts)
GROK_BIN="${GROK_BIN:-/home/xuefeiz2/3rd/grok-build/target/debug/xai-grok-pager}"
OMP_BIN="${OMP_BIN:-/home/xuefeiz2/3rd/llm_agent/oh-my-pi/packages/coding-agent/dist/omp}"
OMP_MODEL="${OMP_MODEL:-Qwen3.6-27B-FP8}"

# Try Grok first
if [[ -x "$GROK_BIN" ]]; then
    log "Using Grok (primary)..."
    if timeout "$AGENT_TIMEOUT" "$GROK_BIN" -p "$PROMPT" --always-approve 2>&1; then
        AGENT_OK=true
    else
        EXIT_CODE=$?
        if [[ $EXIT_CODE -eq 124 ]]; then
            log "Grok timed out after ${AGENT_TIMEOUT}s"
        else
            log "Grok failed with exit code $EXIT_CODE"
        fi
    fi
else
    log "Grok binary not found at $GROK_BIN"
fi

# Fallback to OMP if Grok failed or unavailable
if ! $AGENT_OK; then
    if [[ -x "$OMP_BIN" ]]; then
        log "Grok unavailable, falling back to OMP..."
        # OMP needs local model — check again
        if bash scripts/model-ready-check.sh --check-only; then
            if timeout "$AGENT_TIMEOUT" env \
                NO_PROXY="100.64.0.0/10,10.0.0.0/8,172.16.0.0/12,127.0.0.0/8,localhost" \
                ANTHROPIC_BASE_URL="http://127.0.0.1:15721" \
                ANTHROPIC_AUTH_TOKEN="sk-litellm-proxy" \
                PI_CONFIG_DIR=~/.pi \
                PI_CODING_AGENT_DIR=~/.pi/agent \
                "$OMP_BIN" --model "$OMP_MODEL" -p --auto-approve --no-session "$PROMPT" 2>&1; then
                AGENT_OK=true
            else
                log "OMP also failed"
            fi
        else
            log "OMP also needs model — model not ready, skipping"
        fi
    else
        log "No fallback Agent available (OMP not found at $OMP_BIN)"
    fi
fi

if ! $AGENT_OK; then
    log "All Agents failed — recording escalation"
    NOW=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    cat >> .loop/escalations.md << EOF

## ${NOW}
- **类型**: Agent 执行失败
- **详情**: Grok 和 OMP 均不可用或超时
- **处理**: 跳过本轮 triage
- **重试**: 下一轮自动重试
EOF
    exit 1
fi

log "Agent completed successfully"

# ── Step 4: Commit + push ──

log "Committing results..."
git add task_list.md .loop/STATE.md .loop/loop-run-log.md .loop/escalations.md 2>/dev/null || true

if git diff --cached --quiet; then
    log "No changes to commit"
else
    git commit -m "loop: triage run ($(date -u +%Y-%m-%dT%H:%M:%SZ))"
    git push origin HEAD 2>/dev/null || log "WARNING: push failed (may be network issue)"
    log "Committed and pushed"
fi

log "Done"
