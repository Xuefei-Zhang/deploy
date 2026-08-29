# GPU 故障诊断报告

**日期**: 2026-08-24  
**机器**: xuefeiz2-server (Ubuntu 24.04, Arrow Lake Ultra 9 285K)  
**GPU**: NVIDIA RTX PRO 6000 Blackwell (sm_120), PCI `0000:02:00.0`  
**驱动**: NVIDIA 595.71.05, CUDA 13.2

---

## 诊断结论

**GPU 已从 PCI 总线上脱落 (Xid 79)，驱动已放弃软件恢复，需要重启机器。**

---

## 关键证据

### 1. nvidia-smi 失败

```
$ nvidia-smi
No devices were found
Unable to determine the device handle for GPU0: 0000:02:00.0: Unknown Error
```

### 2. PCI 总线识别（硬件仍在）

```
$ lspci | grep -i nvidia
02:00.0 VGA compatible controller: NVIDIA Corporation Device 2bb1 (rev a1)
02:00.1 Audio device: NVIDIA Corporation Device 22e8 (rev a1)
```

### 3. 内核模块已加载

```
nvidia_uvm    2052096  0
nvidia_drm     139264  0
nvidia_modeset 1744896  2 nvidia_drm
nvidia        14798848  7 nvidia_uvm,nvidia_modeset
```

### 4. 设备节点存在

```
/dev/nvidia0, /dev/nvidiactl, /dev/nvidia-modeset,
/dev/nvidia-uvm, /dev/nvidia-uvm-tools
/dev/nvidia-caps/nvidia-cap1, nvidia-cap2
```

### 5. GPU 电源状态异常

```
D3hot   ← GPU 当前处于低功耗/离线状态
D0      ← 正常运行应为 D0
```

### 6. 内核日志 — Xid 79 + GSP 通信全断

```
Aug 24 22:11:41 kernel: NVRM: Xid (PCI:0000:02:00): 79, GPU has fallen off the bus.
Aug 24 22:11:41 kernel: NVRM: Xid (PCI:0000:02:00): 154, GPU recovery action changed from
                         0x0 (None) to 0x2 (Node Reboot Required)
```

GSP (GPU System Processor) RPC 全部失败：

```
NVRM: GPU0 _issueRpcAndWait: rpcSendMessage failed with status 0x0000000f
NVRM: GPU0 rpcRmApiFree_GSP: GspRmFree failed: status=0x0000000f
NVRM: GPU0 nvCheckOkFailedNoLog: Check failed: GPU lost from the bus
         [NV_ERR_GPU_IS_LOST] (0x0000000F)
```

DRM 显示管线也超时：

```
[drm:nv_drm_atomic_commit [nvidia_drm]] *ERROR* Flip event timeout on head 0
(repeated 5 times)
```

### 7. 无软件恢复可能

驱动判定恢复策略为 `Node Reboot Required`（0x2），表示软件重置已不可能，必须重启整机。

---

## 可能原因

| 原因 | 可能性 | 说明 |
|------|--------|------|
| GPU 过载/过热 | 高 | 之前跑 vLLM 27B FP8 长时间推理，可能触发热保护 |
| 供电不足 | 中 | RTX PRO 6000 功耗高，PSU 或 PCIe 供电可能不稳 |
| PCIe 总线不稳定 | 中 | 主板 PCIe 插槽信号问题 |
| GPU 硬件故障 | 低 | Blackwell 新卡可能有缺陷 |

---

## 修复步骤

### 第一步：重启机器

```bash
sudo reboot
```

### 第二步：重启后验证

```bash
nvidia-smi                              # 应显示 GPU 信息
nvidia-smi --query-gpu=temperature.gpu,utilization.gpu,memory.used \
           --format=csv                  # 温度/利用率/显存
curl -s http://localhost:9070/v1/models  # vLLM 服务恢复
```

### 第三步：如果重启后仍然故障

1. **关机断电**，打开机箱
2. **重新插拔 GPU** — 清理金手指，确认 PCIe 供电线缆牢固
3. **换一个 PCIe 插槽**测试
4. 如果仍然不识别 → **联系 NVIDIA RMA**

---

## 影响范围

- ❌ 所有 vLLM/SGLang 推理服务不可用（依赖 GPU）
- ❌ Claude Code 后端 (`cc-switch-proxy → vLLM → GPU`) 中断
- ❌ Loop 自动化管线将无法运行（model-ready-check 会失败）
- ✅ 机器本身仍可正常运行（CPU/内存/磁盘不受影响）
