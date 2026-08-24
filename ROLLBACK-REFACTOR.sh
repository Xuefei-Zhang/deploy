#!/bin/bash
# =============================================================
# REFACTOR 回滚脚本 — 不需要 Agent,不需要网络,纯本地执行
#
# 触发条件: 合并 refactor/deploy-2026 后发现问题
# 执行者: 终端直接 ./ROLLBACK-REFACTOR.sh
#
# 回滚前请确认:
#   1. 当前进程没有异常(只读命令坏了 ≠ 需要回滚)
#   2. 生产服务(vLLM:9070 / proxy:15721)如果挂了,先恢复服务再回滚
# =============================================================
set -e

DEPLOY_ROOT="$HOME/deploy"
BACKUP_TAG="revert-to-pre-refactor"

# --- 0. 确认当前状态 ---
echo "[0/5] 确认当前 HEAD"
cd "$DEPLOY_ROOT"
CURRENT_HEAD=$(git rev-parse HEAD)
echo "  当前 HEAD: $CURRENT_HEAD"

# 检查是否有 revert commit 已存在(防止重复回滚)
if git log --oneline -1 --grep="revert-all-refactor" >/dev/null 2>&1; then
  echo "  ⚠️  检测到之前已执行过回滚,跳过。"
  exit 0
fi

# --- 1. 确保生产服务正常(如果有服务挂了,先恢复)---
echo "[1/5] 生产服务状态"
VLLM_PID=$(ss -tlnp 2>/dev/null | grep ':9070 ' | grep -oP 'pid=\K[0-9]+' | head -1)
PROXY_PID=$(ss -tlnp 2>/dev/null | grep ':15721 ' | grep -oP 'pid=\K[0-9]+' | head -1)
echo "  vLLM :9070  PID: ${VLLM_PID:-无}"
echo "  proxy :15721  PID: ${PROXY_PID:-无}"

# 如果 vLLM 挂了但 vllm-qwen38-fp8.service 还活着,尝试恢复
if [ -z "$VLLM_PID" ]; then
  echo "  ⚠️  9070 上没有进程! 尝试 systemctl start vllm-qwen38-fp8..."
  systemctl --user restart vllm-qwen38-fp8
  sleep 5
  VLLM_PID=$(ss -tlnp 2>/dev/null | grep ':9070 ' | grep -oP 'pid=\K[0-9]+' | head -1)
  if [ -n "$VLLM_PID" ]; then
    echo "  ✓  vLLM 已恢复 (PID $VLLM_PID)"
  else
    echo "  ✗  vLLM 恢复失败 — 需要手动检查 journalctl --user -u vllm-qwen38-fp8 -n 30 --no-pager"
  fi
fi

# 如果 proxy 挂了,重启
if [ -z "$PROXY_PID" ]; then
  echo "  ⚠️  15721 上没有进程! 尝试 systemctl restart cc-switch-proxy..."
  systemctl --user restart cc-switch-proxy
  sleep 5
  PROXY_PID=$(ss -tlnp 2>/dev/null | grep ':15721 ' | grep -oP 'pid=\K[0-9]+' | head -1)
  if [ -n "$PROXY_PID" ]; then
    echo "  ✓  proxy 已恢复 (PID $PROXY_PID)"
  else
    echo "  ✗  proxy 恢复失败 — 需要手动检查 journalctl --user -u cc-switch-proxy -n 30 --no-pager"
  fi
fi

# --- 2. Git 硬回滚 ---
echo "[2/5] Git 硬回滚"
# 记录回滚前的状态
REV_BEFORE_REVERT=$(git rev-parse HEAD)
echo "  回滚前 HEAD: $REV_BEFORE_REVERT"

# git reset --hard 到合并前的 commit
# 这个 commit 是 merge commit 的父节点,通过 log 找
PRE_MERGE_COMMIT=$(git log --oneline --merges --grep="refactor/deploy-2026" -1 --format="%H" | head -1)
if [ -z "$PRE_MERGE_COMMIT" ]; then
  # 如果找不到 merge commit,用 revert-to-pre-refactor tag(应该在合并前打)
  PRE_MERGE_COMMIT=$(git rev-parse "$BACKUP_TAG" 2>/dev/null || true)
fi

if [ -z "$PRE_MERGE_COMMIT" ]; then
  # 兜底:手动指定合并前的 HEAD (应该是 aee52b9)
  echo "  ⚠️  无法自动找到合并前的 commit,请使用以下方式之一:"
  echo "    A. 手动执行: git reset --hard aee52b9  (SGLang import commit)"
  echo "    B. 如果不确定,输入要回滚到的 commit hash"
  read -r CONFIRM_COMMIT
  if [ -n "$CONFIRM_COMMIT" ]; then
    PRE_MERGE_COMMIT=$(git rev-parse "$CONFIRM_COMMIT" 2>/dev/null || echo "$CONFIRM_COMMIT")
  else
    echo "  ✗  用户未输入,取消回滚。"
    exit 1
  fi
fi

echo "  回滚目标: $PRE_MERGE_COMMIT ($(git log --oneline -1 $PRE_MERGE_COMMIT))"
echo "  ⚠️  即将执行: git reset --hard $PRE_MERGE_COMMIT"
echo "  这会丢弃合并后的所有更改,工作区会完全恢复到合并前状态。"
read -r CONFIRM
if [ "$CONFIRM" != "yes" ]; then
  echo "  用户未确认,取消回滚。"
  exit 0
fi

git reset --hard "$PRE_MERGE_COMMIT"
echo "  ✓  git reset --hard 完成"

# --- 3. 恢复 symlink (如果改过了) ---
echo "[3/5] 恢复 symlink"
# sglang_qwen38 symlink 如果被改到新包装器,需要恢复
if [ -L "$HOME/.local/bin/sglang_qwen38" ]; then
  LINK_TARGET=$(readlink -f "$HOME/.local/bin/sglang_qwen38")
  if echo "$LINK_TARGET" | grep -q "sglang_qwen38\$"; then
    # 新包装器名是 sglang_qwen38 (不带路径),裸脚本是 start.sh
    echo "  ⚠️  sglang_qwen38 symlink 可能已改: $(readlink "$HOME/.local/bin/sglang_qwen38")"
    echo "  如需恢复裸脚本: ln -sf $DEPLOY_ROOT/sglang-qwen38-prod/start.sh ~/.local/bin/sglang_qwen38"
  else
    echo "  ✓  sglang_qwen38 symlink 未变动"
  fi
fi

# --- 4. 重新生成 artifacts (确保文件与代码匹配)---
echo "[4/5] 重新生成 artifacts"
python3 model-deploy/generate-artifacts.py --no-restart
echo "  ✓  artifacts 已重新生成"

# --- 5. 验证回滚 ---
echo "[5/5] 验证回滚后状态"
echo "  HEAD: $(git rev-parse --short HEAD) ($(git log --oneline -1 --format='%s'))"
VLLM_PID=$(ss -tlnp 2>/dev/null | grep ':9070 ' | grep -oP 'pid=\K[0-9]+' | head -1)
PROXY_PID=$(ss -tlnp 2>/dev/null | grep ':15721 ' | grep -oP 'pid=\K[0-9]+' | head -1)
echo "  vLLM :9070  PID: ${VLLM_PID:-无}"
echo "  proxy :15721  PID: ${PROXY_PID:-无}"
if [ -n "$VLLM_PID" ]; then
  curl -s --max-time 4 http://localhost:9070/v1/models 2>/dev/null | python3 -c 'import sys,json; print("  9070 serves:", [m["id"] for m in json.load(sys.stdin)["data"]])' 2>/dev/null || echo "  9070 无响应"
fi

echo
echo "════════════════════════════════════════════════"
echo " 回滚完成! 代码已恢复到合并前状态。"
echo " 如果 vLLM 或 proxy 未运行,手动执行:"
echo "   systemctl --user restart vllm-qwen38-fp8"
echo "   systemctl --user restart cc-switch-proxy"
echo "════════════════════════════════════════════════"

# 记录回滚
if git log --oneline -1 --grep="revert-all-refactor" >/dev/null 2>&1; then
  echo "  (已存在回滚标记,不重复提交)"
else
  git -c user.name='manual-rollback' -c user.email='rollback@local' commit -q --allow-empty -m "revert-all-refactor: rolled back to $PRE_MERGE_COMMIT $(date +%Y-%m-%dT%H:%M:%S)"
fi
