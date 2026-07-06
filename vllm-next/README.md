# vllm-next — vLLM 源码编译与部署管理
**编译构建**: [vllm-build-guide.md](vllm-build-guide.md) — 完整编译工具链使用指南
**编译实录**: [vllm-build-complete.html](vllm-build-complete.html) — 2026-07-06 首次编译完整记录

## 快速开始

```bash
# 1. 安装依赖（首次需要 CUDA 编译，耗时较长）
cd ~/deploy/vllm-next
uv sync

# 2. 激活环境
source .venv/bin/activate

# 3. 部署模型
bash start.sh
```

## 项目结构

```
~/deploy/vllm-next/
├── pyproject.toml          # 项目定义 + 依赖
├── start.sh                # 启动脚本（端口 9070）
├── services/
│   └── vllm-next.service   # systemd 服务文件
├── .venv/                  # 隔离的 Python 虚拟环境
└── README.md
```

## 与现有部署的区别

| 特性 | vllm-prod (0.21.0) | vllm-next (0.24.0) |
|------|-------------------|-------------------|
| vLLM 版本 | 0.21.0 (固定) | 0.24.0 (最新) |
| 虚拟环境 | `~/deploy/vllm-prod/.venv` | `~/deploy/vllm-next/.venv` |
| 端口 | 9070 | 9070 (互斥) |
| CUDA 编译 | 已预先编译 | 首次安装需编译 |

## 安装说明

首次安装 vLLM 0.24.0 需要 CUDA 编译（约 10-30 分钟，取决于 GPU 和网络）：

```bash
# 后台安装
cd ~/deploy/vllm-next
nohup uv sync > /tmp/vllm-next-install.log 2>&1 &

# 查看进度
tail -f /tmp/vllm-next-install.log
```

### 如果安装失败

1. 确保 CUDA 12.8+ 和 driver 570+ 已安装
2. 检查 Python 3.12 兼容性
3. 尝试：`uv sync --reinstall`
4. 如果某些 CUDA kernel 编译失败，可能是 Blackwell (sm_120) 新架构问题，需等 vLLM 上游修复

## 部署

### 手动启动

编辑 `start.sh`，取消注释你想部署的模型路径，然后：

```bash
bash start.sh
```

### 作为 systemd 服务

```bash
ln -sf ~/deploy/vllm-next/services/vllm-next.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable vllm-next
systemctl --user start vllm-next
```

### 通过 E2E 测试框架

```bash
cd ~/deploy/model-deploy
python3 e2e-test.py --profile vllm-next --skip-hardware
```

## E2E 测试

```bash
# 完整测试
python3 ~/deploy/model-deploy/e2e-test.py --profile vllm-next --skip-hardware

# 仅测试（不 offload，方便调试）
python3 ~/deploy/model-deploy/e2e-test.py --profile vllm-next --skip-hardware --steps 1-2

# JSON 报告
python3 ~/deploy/model-deploy/e2e-test.py --profile vllm-next --skip-hardware --json report.json
```

## 模型路径

所有模型文件放在 `~/models/` 下：

```
~/models/
├── Qwen3.6-27B-FP8/                # FP8 量化
├── Qwen3.6-27B-NVFP4/              # NVFP4 量化
├── Qwen3.5-9B/                     # Qwen3.5-9B (BF16)
├── Qwen2.5-14B-Instruct-1M/        # Qwen2.5-14B-1M
├── Qwopus3.6-27B-v2-FP8/           # Qwopus FP8
└── Qwen3.5-9B-DeepSeek-V4-Flash/   # DeepSeek V4 Flash
```
