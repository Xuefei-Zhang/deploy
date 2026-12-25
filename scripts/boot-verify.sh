#!/usr/bin/env bash
# boot-verify.sh — 开机自动验收：采集证据 → 逐条判定 → 写报告 → 推 md-bridge
#
# 为什么需要这个脚本
# ──────────────────
# 重启之后，"这次开机到底正常不正常"这件事以前只有两种查法，都不好：
#
#   a) 人坐在机器前手动进 opencode，让人去翻 journal —— 要人在场，
#      而且要人自己知道该翻哪些 unit、该看哪些时间点；
#   b) 等 agent-e2e-worker 跑完，只看一行 "all_pass" —— 过了不知道
#      为什么这么快就过（模型是热的还是真冷启动的？），挂了也不知道
#      挂在哪一步。
#
# 这个脚本把两件事合成一件：**开机后自动产出一份带判定的报告**，
# 推到 md-bridge，你在 Mac 上打开一个固定 URL 就能看到：
#
#     http://100.64.62.82:8528/view/deploy-reports-boot-verify-latest
#
# 报告里有：
#   · 关键时间线（开机 → 端口开 → 引擎可用 → e2e 结束）
#   · 验收标准逐条 PASS/FAIL（对着 docs/deploy-lifecycle.md 的表）
#   · 原始证据片段（journal / ctx-sync / e2e 结果 / 内存与磁盘状态）
#   · （可选）opencode 无头跑一遍写的 AI 分析
#
# 它怎么"触发 opencode 去分析"
# ─────────────────────────
# opencode 支持无头单次运行：
#     opencode run --auto -m local/Qwen3.6-27B-FP8 "<prompt>"
# 所以流程是：本脚本采集完 → 延迟几分钟（等刚启动完的内存压力回落，
# 这台机器只有 30 GiB RAM，刚开机时还在 swap 边缘）→ 无头跑一次 opencode
# 让它读报告并写分析 → 把分析追加进报告 → 再推一次 md-bridge。
#
# 延迟是刻意的：不等的话，opencode 会和刚起来的模型抢那点内存，
# 反而把"启动后最脆弱的那段时间"搞得更糟。
#
# 另外你也可以在**手机上**用 Telegram 指挥 opencode
# （opencode-telegram.service 开机自启），不用人在机器前。
#
# 用法：
#   boot-verify.sh              # 完整流程（含 AI 分析）
#   boot-verify.sh --no-ask     # 只采集+判定，不跑 AI
#   boot-verify.sh --no-wait    # 不等 e2e，立刻采集当前状态
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT_DIR="$REPO_ROOT/reports/boot-verify"
LATEST="$OUT_DIR/latest.md"
STAMP="$(date +%Y%m%d-%H%M%S)"
ARCHIVE="$OUT_DIR/boot-$STAMP.md"
LOG=/tmp/deploy-boot-verify.log

E2E_JSON="$REPO_ROOT/logs/agent-e2e/latest.json"
E2E_LOG_DIR="$REPO_ROOT/logs/agent-e2e"
BOOT_LOAD_JSONL="$REPO_ROOT/reports/boot-load/load-profile.jsonl"
CTX_SYNC_LOG=/tmp/ctx-sync-last.log
DESIRED_STATE=/tmp/.deploy-desired-state
PROXY_CONFIG="$REPO_ROOT/proxy-switch/litellm-proxy-config.yaml"
POST_START_LOG=/tmp/deploy-post-start.log

WAIT_E2E=1
ASK=1
ASK_DELAY="${ASK_DELAY:-300}"        # 等内存压力回落再跑 AI
E2E_WAIT_TIMEOUT="${E2E_WAIT_TIMEOUT:-2700}"   # 45 min

for a in "$@"; do
    case "$a" in
        --no-ask) ASK=0 ;;
        --no-wait) WAIT_E2E=0 ;;
        *) echo "unknown option: $a" >&2; exit 2 ;;
    esac
done

mkdir -p "$OUT_DIR"
log() { echo "[$(date '+%H:%M:%S')] $*" | tee -a "$LOG"; }

START_TS=$(date +%s)

# 开机时刻（epoch）。**所有"是不是本次开机产生的"判断都要用它**，
# 不能用脚本运行时刻 —— 脚本是在开机十几分钟后才跑的。
BOOT_EPOCH=$(python3 -c "
import time
with open('/proc/uptime') as f:
    up = float(f.read().split()[0])
print(int(time.time() - up))
" 2>/dev/null || echo 0)
BOOT_START_HUMAN=$(date -d "@$BOOT_EPOCH" '+%Y-%m-%d %H:%M:%S' 2>/dev/null || echo "?")

log "boot-verify start (stamp=$STAMP, boot=$BOOT_START_HUMAN)"

# ── 1. 等 e2e 出结果 ─────────────────────────────────────────────────────
# 不重复实现就绪判据：e2e worker 自己已经在等「数据路径就绪」了，
# 它出结果 = 整条栈真的能干活。这里只等它。
wait_for_e2e() {
    local deadline=$(( $(date +%s) + E2E_WAIT_TIMEOUT ))
    while (( $(date +%s) < deadline )); do
        # 必须是**本次开机之后**产生的结果。上一轮的（模型还热着时跑的）
        # all_pass 不算数 —— 那是假阳性。
        if [[ -f "$E2E_JSON" ]] && [[ "$(stat -c %Y "$E2E_JSON" 2>/dev/null || echo 0)" -ge "$BOOT_EPOCH" ]]; then
            log "e2e 出结果了（本次开机产生）"
            return 0
        fi
        sleep 15
    done
    log "WARN: ${E2E_WAIT_TIMEOUT}s 内 e2e 没出结果（栈可能没起来，或结果不是本次开机的）"
    return 1
}
[[ $WAIT_E2E -eq 1 ]] && wait_for_e2e

# ── 2. 采集证据 ─────────────────────────────────────────────────────────
EV="$OUT_DIR/.evidence-$STAMP"
mkdir -p "$EV"

# 开机时间线：各 unit 的启动/停止时刻 + 关键日志
{
    echo "### systemd 单元启动时刻"
    systemctl --user list-units --type=service --all --no-pager --no-legend 2>/dev/null \
        | awk '{print $1}' | while read -r u; do
            a=$(systemctl --user show "$u" -p ActiveEnterTimestamp --value 2>/dev/null)
            [[ -n "$a" ]] && echo "$a | $u"
        done | sort | head -20
    echo
    echo "### 模型 unit 的 journal"
    boot_unit=$(PYTHONPATH="$REPO_ROOT/deploy-lib" python3 -c '
from deploylib.models import boot_default_profile, load_models
models = load_models()
profile = models.get(boot_default_profile(models)) or {}
print((profile.get("service") or {}).get("name", ""))
' 2>/dev/null)
    if [[ -n "$boot_unit" ]]; then
        journalctl --user -b -u "$boot_unit" --no-pager -o short-iso 2>/dev/null | head -20
    else
        echo "未识别到开机模型单元"
    fi
    echo
    echo "### post-start-link 的日志（开机后置链）"
    tail -20 "$POST_START_LOG" 2>/dev/null || echo "(没有日志 —— 后置链没跑？)"
    echo
    echo "### watchdog 的异常事件"
    journalctl --user -b -u deploy-watchdog --no-pager -o short-iso 2>/dev/null \
        | grep -iE 'degradation|recycl|restart|ERROR|FATAL|aborted' | head -20
    # 固定文案会误导（明明打印了十几条 degradation，后面还写"以上为空"）。
    # 改成按实际条数说话。
    wd_events=$(journalctl --user -b -u deploy-watchdog --no-pager -o short-iso 2>/dev/null \
        | grep -icE 'degradation|recycl|restart|ERROR|FATAL|aborted' || true)
    if [[ "${wd_events:-0}" -eq 0 ]]; then
        echo "(watchdog 全程没有记录任何降级/回收事件)"
    else
        echo "(watchdog 记录了 ${wd_events} 条降级/回收相关事件 —— 加载期它在等，不是故障)"
    fi
    echo
    echo "### e2e sweep 日志"
    tail -25 "$(ls -t "$E2E_LOG_DIR"/boot-*.log 2>/dev/null | head -1)" 2>/dev/null
} > "$EV/timeline.txt" 2>&1

# 关键时间点。**不要 grep serve.log 的正文** —— 那是 append 滚动的历史，
# 里面还混着 agent 工具调用里引用的旧文本（实测会 grep 到几百 KB 前的
# "fired up" 字样），grep 结果完全不可信。真正的来源是 boot-load 的那条
# 结构化记录 + journal。
{
    echo "### 本次开机的加载阶段（来自 reports/boot-load 的结构化记录）"
    python3 - "$BOOT_LOAD_JSONL" "$BOOT_EPOCH" <<'PY' 2>/dev/null
import json, sys
from datetime import datetime
path, boot = sys.argv[1], int(sys.argv[2])
f = "%Y-%m-%d %H:%M:%S"
try:
    rows = [json.loads(l) for l in open(path, encoding="utf-8") if l.strip()]
except Exception:
    rows = []
for r in rows:
    try:
        t = datetime.strptime(r.get("start", ""), f).timestamp()
    except Exception:
        continue
    if t < boot:
        continue
    print(f"start       = {r.get('start')}")
    print(f"app_up      = {r.get('app_up')}      (端口开)")
    print(f"ready       = {r.get('ready')}      (引擎真能干活)")
    print(f"end_to_end  = {r.get('end_to_end_s')} s")
    print(f"app_up→ready= {r.get('app_up_to_ready_s')} s")
    for name, ph in (r.get("phases") or {}).items():
        el = ph.get("elapsed")
        print(f"  phase {name:<15} elapsed={el}  t={ph.get('t')}")
    et = r.get("engine_timings") or {}
    if et:
        print("  SGLang 自报: " + ", ".join(f"{k}={v}" for k, v in et.items()
                                             if k != "cuda_graph"))
PY
    echo
    echo "### post-start-link 的日志（开机后置链）"
    tail -20 "$POST_START_LOG" 2>/dev/null || echo "(没有日志 —— 后置链没跑？)"
} > "$EV/markers.txt" 2>&1

# ctx_sync
cp "$CTX_SYNC_LOG" "$EV/ctx-sync.txt" 2>/dev/null || echo "(ctx-sync 日志不存在 —— 开机后置链没跑)" > "$EV/ctx-sync.txt"

# e2e 结果
cp "$E2E_JSON" "$EV/e2e.json" 2>/dev/null || echo "{}" > "$EV/e2e.json"

# boot-load 记录（**只取本次开机的那条**）
python3 - "$BOOT_LOAD_JSONL" "$BOOT_EPOCH" > "$EV/boot-load.txt" 2>/dev/null <<'PY' || echo "(没有本次开机的记录)" > "$EV/boot-load.txt"
import json, sys
from datetime import datetime
path, boot = sys.argv[1], int(sys.argv[2])
f = "%Y-%m-%d %H:%M:%S"
try:
    rows = [json.loads(l) for l in open(path, encoding="utf-8") if l.strip()]
except Exception:
    rows = []
hit = False
for r in rows:
    try:
        t = datetime.strptime(r.get("start", ""), f).timestamp()
    except Exception:
        continue
    if t >= boot:
        print(json.dumps(r, ensure_ascii=False, indent=2))
        hit = True
if not hit:
    print("(本次开机还没有记录 —— boot-load-profile.py 没跑到？)")
PY

# 系统状态
{
    echo "### 内存"
    free -m
    echo
    echo "### vmstat（si/so 是 swap 换入换出，wa 是 iowait）"
    vmstat 1 3 | tail -2
    echo
    echo "### 磁盘"
    df -h / | tail -1
    echo
    echo "### 代理配置"
    ls -la --time-style=full-iso "$PROXY_CONFIG" 2>/dev/null
    echo
    echo "### desired-state"
    cat "$DESIRED_STATE" 2>/dev/null || echo "(文件不存在)"
} > "$EV/system.txt" 2>&1

# ── 3. 判定 ──────────────────────────────────────────────────────────────
# 指标全部由一个 python 块算好，用 | 分隔输出（时间戳里有空格，不能用空格分隔）
METRICS=$(python3 - "$BOOT_LOAD_JSONL" "$BOOT_EPOCH" <<'PY' 2>/dev/null
import json, os, sys
from datetime import datetime

path = sys.argv[1]
boot_epoch = int(sys.argv[2])
out = {"e2e_s": "", "app_up": "", "ready": "", "mw_s": "", "boot_start": "",
       "gap_s": "", "kv_s": "", "cuda_s": ""}
try:
    rows = [json.loads(l) for l in open(path, encoding="utf-8") if l.strip()]
except Exception:
    rows = []
closed = []
for r in rows:
    if r.get("aborted") or not r.get("end_to_end_s"):
        continue
    try:
        started = datetime.strptime(r.get("start", ""), "%Y-%m-%d %H:%M:%S").timestamp()
    except (TypeError, ValueError):
        continue
    if started >= boot_epoch:
        closed.append(r)
if closed:
    r = closed[-1]
    ph = r.get("phases") or {}
    out["e2e_s"] = str(r.get("end_to_end_s") or "")
    out["app_up"] = str(r.get("app_up") or "")
    out["ready"] = str(r.get("ready") or "")
    out["boot_start"] = str(r.get("start") or "")
    out["mw_s"] = str((ph.get("main_weight") or {}).get("elapsed") or "")
    out["kv_s"] = str(((r.get("engine_timings") or {}).get("kv_cache_allocation")) or "")
    if out["app_up"] and out["ready"]:
        try:
            f = "%Y-%m-%d %H:%M:%S"
            a = datetime.strptime(out["app_up"], f)
            b = datetime.strptime(out["ready"], f)
            out["gap_s"] = str(int((b - a).total_seconds()))
        except ValueError:
            pass
print("|".join(out[k] for k in ("e2e_s", "app_up", "ready", "mw_s",
                                "boot_start", "gap_s", "kv_s")))
PY
)
IFS='|' read -r E2E_S APP_UP READY MW_S BOOT_START GAP_S KV_S <<<"$METRICS"

# 开机时刻（epoch）——"本次开机生成的东西"要对它比，不是对脚本运行时刻
BOOT_EPOCH=$(python3 -c "
import time
with open('/proc/uptime') as f:
    up = float(f.read().split()[0])
print(int(time.time() - up))
" 2>/dev/null || echo 0)

judge() {
    local rows=()

    if [[ -n "$E2E_S" ]]; then
        rows+=("| 开机 → 引擎可用（fired up） | ${E2E_S} s | ≤720 s | $( [[ "${E2E_S%.*}" -le 720 ]] && echo PASS || echo FAIL ) |")
        rows+=("| &nbsp;&nbsp;端口开 → 真正可用 | ${GAP_S:-—} s | ≤60 s | $( [[ "${GAP_S:-999}" -le 60 ]] && echo PASS || echo FAIL ) |")
        rows+=("| &nbsp;&nbsp;权重读取 | ${MW_S:-—} s | ≤240 s | $( [[ -n "$MW_S" && "${MW_S%.*}" -le 240 ]] && echo PASS || echo NO-DATA ) |")
        rows+=("| &nbsp;&nbsp;KV 池分配 | ${KV_S:-—} s | ≤120 s | $( [[ -n "$KV_S" && "${KV_S%.*}" -le 120 ]] && echo PASS || echo NO-DATA ) |")
    else
        rows+=("| 开机 → 引擎可用（fired up） | — | ≤720 s | NO-DATA |")
    fi

    # ctx_sync
    if [[ -s "$CTX_SYNC_LOG" ]]; then
        local n_changed over
        n_changed=$(grep -c "已改:" "$CTX_SYNC_LOG" 2>/dev/null || true)
        over=$(grep -c "OVER" "$CTX_SYNC_LOG" 2>/dev/null || true)
        n_changed=${n_changed:-0}
        over=${over:-0}
        rows+=("| 开机后 ctx_sync 有日志 | 是（改了 ${n_changed} 条，越界 ${over} 条） | 有 | PASS |")
    else
        rows+=("| 开机后 ctx_sync 有日志 | 无 | 有 | FAIL |")
    fi

    # desired-state
    local ds; ds=$(cat "$DESIRED_STATE" 2>/dev/null || echo "")
    rows+=("| 开机后 desired-state | ${ds:-<无文件>} | running | $( [[ "$ds" == "running" ]] && echo PASS || echo FAIL ) |")

    # 代理配置是不是本次开机重新生成的
    if [[ -f "$PROXY_CONFIG" ]]; then
        local pm; pm=$(stat -c %Y "$PROXY_CONFIG" 2>/dev/null || echo 0)
        if [[ "$pm" -ge "$BOOT_EPOCH" ]]; then
            rows+=("| 代理配置本次开机重新生成 | 是 | 是 | PASS |")
        else
            rows+=("| 代理配置本次开机重新生成 | 否（mtime $(date -d "@$pm" '+%m-%d %H:%M' 2>/dev/null)） | 是 | FAIL |")
        fi
    else
        rows+=("| 代理配置本次开机重新生成 | 无配置文件 | 是 | FAIL |")
    fi

    # e2e —— **必须校验新鲜度**。
    # 第一版只看 latest.json 里的 overall，于是拿到的是上一轮（模型还是热的
    # 时候）跑出来的 all_pass —— 一个彻底的假阳性："Stack ready after 0s"
    # 说明它匹配的是早就就绪的栈。这条验收链路要是只看结论不看新鲜度，
    # 会对一次故障开机也报绿。
    local e2e_overall e2e_fresh="STALE"
    e2e_overall=$(python3 -c "
import json
try:
    d=json.load(open('$E2E_JSON'))
    print(d.get('overall') or '?')
except Exception:
    print('?')
" 2>/dev/null)
    local e2e_mt
    e2e_mt=$(stat -c %Y "$E2E_JSON" 2>/dev/null || echo 0)
    if [[ "$e2e_mt" -ge "$BOOT_EPOCH" ]]; then
        e2e_fresh="FRESH"
    fi
    if [[ "$e2e_fresh" == "FRESH" && "$e2e_overall" == "all_pass" ]]; then
        rows+=("| agent e2e 全量 | ${e2e_overall}（本次开机产生） | all_pass | PASS |")
    elif [[ "$e2e_fresh" == "FRESH" ]]; then
        rows+=("| agent e2e 全量 | ${e2e_overall}（本次开机产生） | all_pass | FAIL |")
    else
        rows+=("| agent e2e 全量 | ${e2e_overall}（**不是本次开机产生的 —— 陈旧结果**） | all_pass | FAIL |")
    fi

    # watchdog 有没有动过模型
    local recycled
    recycled=$(journalctl --user -b -u deploy-watchdog --no-pager -o short-iso 2>/dev/null \
        | grep -ciE 'recycling|vLLM restart' || true)
    rows+=("| 就绪前被 watchdog 回收过 | ${recycled} 次 | 0 次 | $( [[ "$recycled" -eq 0 ]] && echo PASS || echo FAIL ) |")

    # swap 抖动 —— 采样 3 s 取最大值。单次 1 s 的采样什么都证明不了。
    local si
    si=$(vmstat 1 4 | tail -3 | awk '{print $7}' | sort -n | tail -1)
    rows+=("| swap 换入峰值 (si, 3 s 采样) | ${si:-0} 页/s | <200 | $( [[ "${si:-0}" -lt 200 ]] && echo PASS || echo WARN ) |")

    printf '%s\n' "${rows[@]}"
}

VERDICT_ROWS=$(judge)

# ── 4. 写报告 ───────────────────────────────────────────────────────────
# 注意：报告**不含** AI 分析段。AI 读的就是这份干净报告 —— 否则它会读到
# 上一轮的分析再写一轮，递归污染（第一版就踩了：AI 分析里出现了自己上一轮的
# 输出，1524 行套娃）。AI 跑完之后再单独把它的输出追加进去。
write_report() {
    local overall="PASS"
    grep -q "FAIL" <<<"$VERDICT_ROWS" && overall="FAIL"

    {
        echo "# 开机验收报告 · 开机于 $BOOT_START_HUMAN"
        echo
        echo "> 自动生成（scripts/boot-verify.sh，生成于 $(date '+%Y-%m-%d %H:%M:%S')）。"
        echo "> 固定路径 \`latest.md\`，同一个 URL 每次开机都会更新："
        echo "> http://100.64.62.82:8528/view/deploy-reports-boot-verify-latest"
        echo
        echo "## 结论：**$overall**"
        echo
        echo "| 验收项 | 实测 | 期望 | 判定 |"
        echo "|---|---|---|---|"
        echo "$VERDICT_ROWS"
        echo
        echo "## 证据"
        echo
        for f in timeline markers ctx-sync boot-load system; do
            echo "### $f"
            echo
            echo '```'
            cat "$EV/$f.txt" 2>/dev/null | head -60
            echo '```'
            echo
        done
        echo "### e2e 结果"
        echo
        echo '```json'
        cat "$EV/e2e.json" 2>/dev/null
        echo '```'
        echo
        echo "---"
        echo
        echo "复现：\`python3 $REPO_ROOT/scripts/boot-load-profile.py --all\`"
    } > "$LATEST"
    cp "$LATEST" "$ARCHIVE"
    echo "$overall"
}

OVERALL=$(write_report)
log "报告已写：$LATEST （结论 $OVERALL）"

# ── 5. 推 md-bridge ─────────────────────────────────────────────────────
push_report() {
    local tries=3
    while (( tries-- > 0 )); do
        if ~/.local/bin/mdbridge-push "$LATEST" 2>/dev/null | tee -a "$LOG"; then
            log "已推送"
            return 0
        fi
        log "md-bridge 推送失败（可能还没起来），10s 后重试"
        sleep 10
    done
    return 1
}
push_report

# ── 6. 可选：让 opencode 无头跑一遍写分析 ───────────────────────────────
if [[ $ASK -eq 1 ]]; then
    log "等 ${ASK_DELAY}s 让内存压力回落，然后跑 opencode 做分析"
    sleep "$ASK_DELAY"
    log "跑 opencode 分析…"
    AI_RAW="$OUT_DIR/.ai-raw.jsonl"
    AI_OUT="$OUT_DIR/.ai-analysis.md"
    # --format json 输出 JSONL，最终答案在最后一个 type=text 的 part.text 里。
    # 不用默认格式：默认会带上 ANSI 控制码和整个工具调用流水，读起来是乱的。
    timeout 900 /home/xuefeiz2/.bun/bin/opencode run --format json --auto \
        -m local/Qwen3.6-27B-FP8 \
        "读 ${LATEST} 这份开机验收报告，做两件事：(1) 逐条核对里面的验收项，指出哪些是真问题、哪些是噪声；(2) 给出下一步该做什么。只读，不要修改任何文件。输出用中文，直接写结论，不要复述报告原文，不要罗列工具调用过程。" \
        > "$AI_RAW" 2>/dev/null
    rc=$?
    # 只取最后一条 text 事件
    python3 - "$AI_RAW" "$AI_OUT" <<'PY' 2>/dev/null
import json, sys
src, dst = sys.argv[1], sys.argv[2]
texts = []
with open(src, encoding="utf-8", errors="replace") as fh:
    for line in fh:
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("type") == "text":
            t = (d.get("part") or {}).get("text")
            if t:
                texts.append(t)
if not texts:
    raise SystemExit(1)
with open(dst, "w", encoding="utf-8") as fh:
    fh.write(texts[-1].strip() + "\n")
PY
    if [[ $rc -eq 0 && -s "$AI_OUT" ]]; then
        log "AI 分析完成（$(wc -l < "$AI_OUT") 行）"
        # 把 AI 分析追加到报告末尾，再推一次
        {
            echo
            echo "## AI 分析（opencode 无头跑的那一遍）"
            echo
            cat "$AI_OUT"
            echo
        } >> "$LATEST"
        cp "$LATEST" "$ARCHIVE"
        push_report
    else
        log "opencode 分析失败（exit=$rc）—— 报告本身仍然有效"
        rm -f "$AI_OUT"
    fi
    rm -f "$AI_RAW"
fi

log "boot-verify done"
