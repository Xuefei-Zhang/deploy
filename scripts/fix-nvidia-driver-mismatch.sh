#!/usr/bin/env bash
#
# fix-nvidia-driver-mismatch.sh
#
# 症状
#   1) nvidia-smi: "Failed to initialize NVML: Driver/library version mismatch"
#   2) ~/deploy 下的模型（vLLM/SGLang）起不来
#
# 根因（2026-10-10 事件）
#   内核模块 = 595.71.05  ← 2026-05-14 用 NVIDIA runfile 以 --dkms 装的，apt 不管理
#   用户态库 = 595.91.07  ← 2026-10-10 09:15 apt 升级 libnvidia-compute-595-server 带来的
#   后果 A: NVML API mismatch               → nvidia-smi 报错
#   后果 B: /lib/firmware/nvidia/595.71.05/ 随 nvidia-firmware-595-server-595.71.05 被删除
#           → 老模块捞不到 GSP 固件, dmesg 里 "RmInitAdapter failed"
#           → GPU 从没初始化成功, 所以模型部署必然失败
#
# 修复思路
#   把内核模块升到 595.91.07（open kernel module，Blackwell 必须要 open），
#   并改成 apt/DKMS 管理，这样以后 apt upgrade 会同步升级模块和用户态库，
#   不会再出现混装错配。
#
# 用法
#   sudo bash ~/deploy/scripts/fix-nvidia-driver-mismatch.sh
#
# 说明
#   - 脚本只动 NVIDIA 驱动相关的东西，不碰 vLLM/SGLang 进程。
#   - 会先检查有没有进程占用 GPU，有就直接退出。
#   - 全过程输出同时写进 /var/log/nvidia-driver-fix-*.log
#
set -uo pipefail

TARGET_VER="595.91.07"
TARGET_PKG="595.91.07-0ubuntu0.24.04.1"
OLD_DKMS_VER="595.71.05"
KVER="$(uname -r)"
LOG="/var/log/nvidia-driver-fix-$(date +%Y%m%d-%H%M%S).log"

die()  { echo; echo "FATAL: $*" >&2; exit 1; }
step() { printf '\n===== %s =====\n' "$*"; }

[ "$(id -u)" -eq 0 ] || die "需要 root，请用: sudo bash $0"

exec > >(tee -a "$LOG") 2>&1
echo "日志: $LOG"
echo "内核: $KVER    目标驱动版本: $TARGET_VER"

step "0. 修复前状态"
echo "--- dkms status ---"
dkms status || true
echo "--- 磁盘上的 nvidia.ko 版本 (/lib/modules/$KVER/updates/dkms/) ---"
modinfo -F version "/lib/modules/$KVER/updates/dkms/nvidia.ko.zst" 2>/dev/null || echo "(无)"
echo "--- 已加载内核模块版本 ---"
cat /proc/driver/nvidia/version 2>/dev/null || echo "(未加载)"
echo "--- 用户态 NVML 库 ---"
readlink -f /usr/lib/x86_64-linux-gnu/libnvidia-ml.so.1 2>/dev/null || echo "(无)"
echo "--- nvidia-smi ---"
nvidia-smi 2>&1 | head -3 || true

step "1. 检查是否有别的进程占用 GPU"
# 注意:
#  - nvidia-persistenced 本来就常驻持有 /dev/nvidia*, 属于驱动栈, 下一步会自己停, 这里排除。
#  - 只匹配 /dev/nvidia 设备节点, 否则日志文件名里的 nvidia 会被误判成占用。
#  - 先查后停: vLLM 还在跑时脚本会在这里直接退出, 不会先把 persistenced 停掉又不干活。
HOLDERS=""
for p in /proc/[0-9]*; do
    pid="${p#/proc/}"
    comm="$(cat "$p/comm" 2>/dev/null)"
    case "$comm" in nvidia-persiste*) continue ;; esac
    if ls -l "$p/fd" 2>/dev/null | grep -q '/dev/nvidia'; then
        HOLDERS="$HOLDERS $pid($comm)"
    fi
done
if [ -n "$HOLDERS" ]; then
    die "以下进程还占着 GPU，先停掉它们再跑本脚本:$HOLDERS"
fi
echo "没有其它进程占用 /dev/nvidia* ✔"

step "2. 停掉 nvidia-persistenced（它常驻持有 /dev/nvidia*，属于驱动栈）"
# 用 systemctl 判状态: 进程名 nvidia-persistenced 有 19 个字符, 超过内核 comm 的 15 字符上限,
# pgrep -x 永远匹配不到, 那段守卫会是死代码。
systemctl stop nvidia-persistenced 2>/dev/null || true
for _ in $(seq 1 10); do
    systemctl is-active --quiet nvidia-persistenced || break
    sleep 1
done
systemctl is-active --quiet nvidia-persistenced && die "nvidia-persistenced 仍在运行，请手动处理"
echo "已停止 ✔"

step "3. 移除 runfile 遗留的 DKMS 模块 (nvidia/$OLD_DKMS_VER)"
# 注意: 不用 `dkms status | grep -q` —— pipefail 下 grep 提前退出会让 dkms 收到 SIGPIPE,
# 管道整体返回 141, 条件会被判成 false。改用纯 shell 的模式匹配。
DKMS_STATUS="$(dkms status 2>/dev/null || true)"
case "$DKMS_STATUS" in
*"nvidia/$OLD_DKMS_VER"*) HAVE_OLD=yes ;;
*) HAVE_OLD=no ;;
esac
if [ "$HAVE_OLD" = yes ]; then
    dkms remove -m nvidia -v "$OLD_DKMS_VER" --all || die "dkms remove 失败"
else
    echo "没有 nvidia/$OLD_DKMS_VER 的 DKMS 记录，跳过"
fi
rm -rf "/usr/src/nvidia-$OLD_DKMS_VER" "/var/lib/dkms/nvidia/$OLD_DKMS_VER"
echo "已清除 ✔"

step "4. 安装与用户态库匹配的 open 内核模块 + 工具 ($TARGET_VER)"
export DEBIAN_FRONTEND=noninteractive
apt-get install -y --no-install-recommends \
    -o Dpkg::Options::=--force-confold \
    "nvidia-kernel-source-595-server-open=$TARGET_PKG" \
    "nvidia-dkms-595-server-open=$TARGET_PKG" \
    "nvidia-utils-595-server=$TARGET_PKG" \
    "nvidia-compute-utils-595-server=$TARGET_PKG" \
    "libnvidia-common-595-server=$TARGET_PKG" \
    "libnvidia-cfg1-595-server=$TARGET_PKG" \
    || die "apt 安装失败，看上面的报错"
# libnvidia-cfg1 必须装: nvidia-persistenced 依赖 libnvidia-cfg.so.1。
# 另外 nvidia-dkms 包的 preinst 会自动执行 /usr/bin/nvidia-uninstall -s
# （见 /var/log/nvidia-uninstall.log），把 runfile 那套连同 libnvidia-cfg.so.1 一起删掉，
# 所以这里必须由 apt 补回来。

step "5. 确认 DKMS 已构建出 $TARGET_VER 的模块"
dkms status
NEWKO="/lib/modules/$KVER/updates/dkms/nvidia.ko.zst"
[ -f "$NEWKO" ] || die "找不到 $NEWKO，DKMS 没构建成功"
BUILT="$(modinfo -F version "$NEWKO")"
[ "$BUILT" = "$TARGET_VER" ] || die "磁盘上模块版本是 $BUILT，期望 $TARGET_VER"
echo "磁盘上的模块版本: $BUILT ✔"

step "6. 卸载旧模块，加载新模块"
for m in nvidia_drm nvidia_modeset nvidia_uvm nvidia; do
    # 同上: 读 /proc/modules, 避免 pipefail + grep -q 的 SIGPIPE 误判
    if grep -q "^$m " /proc/modules; then
        rmmod "$m" || die "rmmod $m 失败（还有进程在用 GPU？）"
        echo "已卸载 $m"
    fi
done
modprobe nvidia     || die "modprobe nvidia 失败"
modprobe nvidia_uvm || die "modprobe nvidia_uvm 失败"
modprobe nvidia_drm || echo "WARN: modprobe nvidia_drm 失败（不影响 CUDA 计算）"
echo "已加载: $(grep -E '^nvidia' /proc/modules | awk '{print $1}' | tr '\n' ' ')"

# 确认真正换成了新模块（防止 rmmod 被跳过而默默没生效）
NVRM_LINE="$(head -1 /proc/driver/nvidia/version 2>/dev/null)"
LOADED_VER="$(printf '%s\n' "$NVRM_LINE" | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1)"
[ "$LOADED_VER" = "$TARGET_VER" ] \
    || die "加载后的模块还是 ${LOADED_VER:-未知}，期望 $TARGET_VER（rmmod 是否真的执行了？）"
echo "已加载模块版本: $LOADED_VER ✔"

step "7. 内核日志（关注 GSP 固件 / RmInitAdapter）"
journalctl -k --since "-1 min" --no-pager 2>/dev/null \
    | grep -iE "nvrm|nvidia|gsp" | tail -20 || true

step "8. 验证"
cat /proc/driver/nvidia/version
echo
if nvidia-smi; then
    VERDICT="OK"
else
    VERDICT="FAILED"
fi

step "9. 恢复 nvidia-persistenced"
if systemctl start nvidia-persistenced 2>/dev/null; then
    echo "已启动 ✔"
else
    echo "WARN: 启动失败，不影响 CUDA；稍后查 systemctl status nvidia-persistenced"
fi

step "结果"
if [ "$VERDICT" = "OK" ]; then
    cat <<'EOF'
驱动已修复 ✔

内核模块与用户态库现在都是 595.91.07，并且都由 apt/DKMS 管理，
以后 apt upgrade 会同步升级两者，不会再出现这次这种错配。

下一步（模型部署，请你手动执行，脚本不动 vLLM 进程）：
    systemctl --user start vllm-qwen38-fp8   # 或 ~/deploy/qwen38-fp8-prod/start.sh
    curl -s http://localhost:9070/v1/models

如果 nvidia-smi 正常但模型仍起不来，再看 ~/vllm-logs/ 里的日志。

注意：preinst 会自动执行 nvidia-uninstall，把 runfile 那套（含它自带的库）一并删掉。
apt/DKMS 只会给“当前内核 + 最新内核”编译模块，所以如果这台机器还有别的内核要用显卡：
    sudo dkms install -m nvidia -v <驱动版本> -k <内核版本>
EOF
else
    cat <<'EOF'
nvidia-smi 仍然失败 ✘

把本脚本的日志发出来（路径见最上面一行），重点看：
  - DKMS 是否真的构建成功（step 5）
  - rmmod/modprobe 是否报错（step 6）
  - dmesg 里 RmInitAdapter / GSP 固件相关的行（step 7）

如果 GPU 卡在 D3hot 或 dmesg 出现 Xid 79（GPU has fallen off the bus），
那就需要重启机器了，软件层面救不回来。
EOF
fi
echo
echo "结束时间: $(date)"
echo "完整日志: $LOG"
