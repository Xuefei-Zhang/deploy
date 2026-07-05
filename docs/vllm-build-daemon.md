# vLLM 编译工具 `vllm-build-*` 使用文档

> 生成日期: 2026-07-05
> 源码: `~/3rd/llm_inference/vllm/`
> 目标: `~/deploy/vllm-next/.venv/`

---

## 1. 一句话

**`vllm-build` 不是单个命令，而是 8 个 shell 函数。** 已注册到 `~/.zshrc`，所有新 terminal 自动生效。

它们管理一个 **vLLM 增量编译后台进程**（systemd user service），把源代码从 CMake 配置到 pip install 分成 7 步，自动跑完。断网自动重试，断点续传，非网络错误（OOM / 语法错）自动退出等人工排查。

---

## 2. 命令速查

### 后台模式（全自动）

| 命令 | 作用 | 例子 |
|------|------|------|
| `vllm-build-start` | 启动 daemon。从 state 文件记录的下一步继续 | 断点续传 |
| `vllm-build-stop` | 停掉 daemon。下次 start 继续 | 关机前用 |
| `vllm-build-restart` | 停 + 启 | 改配置后 |
| `vllm-build-status` | 看当前进展（到第几步了 + log 末尾） | 主要监控命令 |
| `vllm-build-logs` | 实时 tail build.log（按 Ctrl+C 退出） | |

### 前台模式（手动一一步步跑）

| 命令 | 作用 | 例子 |
|------|------|------|
| `vllm-build-step 3` | 只跑 Step 3（前台，实时输出） | 知道哪步 crash | 
| `vllm-build-from 2` | 从 Step 2 跑到 Step 8（前台） | 从头编译 |
| `vllm-build-steps` | 列出所有 7 个步骤的说明 | |

### 管理命令

| 命令 | 作用 |
|------|------|
| `vllm-build-rebuild` | 停止 daemon → 重置到 Step 2 → 重新启动 |
| `vllm-build-reset` | 仅重置状态到 Step 2（不启动） |
| `vllm-build-clear` | 清理 build.log（保留末尾 200 行） |

---

## 3. 7 个编译步骤

| 步 | 命令 | 耗时 | 说明 | 可能失败原因 |
|----|------|------|------|------------|
| 2 | cmake --preset release | ~1 min | CMake 配置，FetchContent 下载 cutlass 等依赖 | **网络** — daemon 自动重试 |
| 3 | cmake --build _C -j2 | **15-30 min** | 编译核心 C++ 库，最慢 | **OOM** — 本机 2 核并发，内存 ~4-6 GB |
| 4 | cmake --build _C_stable_libtorch -j2 | ~5 min | 稳定版 libtorch | OOM（极少见） |
| 5 | cmake --build _moe_C -j2 | ~5 min | MoE kernel（NVFP4 需要） | 显存 / 内存不足 |
| 6 | cmake --build cumem_allocator -j2 | ~2 min | CUDA memory allocator | — |
| 7 | cmake --build --target install -j2 | ~3 min | 安装编译产物到源码目录 | — |
| 8 | pip install -e . --no-build-isolation | ~1 min | 安装到 vllm-next/.venv | 依赖冲突 |

**Step 3 最易 OOM**（需要编译大量 C++ 模板）。本机 `MAX_JOBS=2` 限制下，内存约 4-6 GB，正常。

---

## 4. 状态与断点

所有状态存在 `~/.local/state/vllm-build/`：

```
~/.local/state/vllm-build/
├── next_step    # 下一步要跑哪个 step (2~8), 或 "DONE"
└── build.log    # 完整编译日志
```

- 任何时候 `vllm-build-stop` 停掉 daemon，`next_step` 保持不变
- 下次 `vllm-build-start` 自动从断点继续
- 全部完成则 `next_step = "DONE"`，daemon 自动退出（不循环）
- 要重头编译：`vllm-build-rebuild`

---

## 5. 网络容错

| 错误类型 | 处理方式 |
|----------|----------|
| gnutls_handshake failed | 指数退避重试（2s → 4s → 8s → ... → 300s 上限） |
| FetchContent 失败 | 同上 |
| Connection timed out | 同上 |
| 其他网络错误 | 同上 |
| OOM / 编译语法错 | 非网络错误 → exit 2 → systemd Restart=on-failure |

网络错误重试不会退出进程；非网络错误退出后 systemd 会在 60 秒后重启一次，连续 5 次失败则不再自动重启。

---

## 6. ccache 集成

本机已安装 `ccache 4.9.1`（5 GB 缓存）。CMake 编译自动使用它：

- 第二次编译同一文件时直接从缓存读取，无需重新编译
- `git pull` 新代码后，ccache 只重新编译变动的文件，通常 5-10 min 即可完成
- 缓存满了用 `ccache --show-stats` 查看，`ccache --clear` 清理

---

## 7. 升级 vLLM 源码后重建流程

```
1. cd ~/3rd/llm_inference/vllm
2. git pull                    # 拉取新代码
3. vllm-build-rebuild          # 重置状态 + 启动 daemon
4. vllm-build-status           # 查看进展
```

ccache 会缓存大部分 `.o` 文件，只重新编译有改动的文件。`--rebuild` 比从头编译快很多。

---

## 8. 文件清单

| 文件 | 作用 |
|------|------|
| `~/deploy/vllm-next/vllm-build.sh` | 主脚本（daemon + per-step 模式） |
| `~/deploy/vllm-next/vllm-build.zsh` | 注册到 shell 的 8 个函数 |
| `~/.config/systemd/user/vllm-builder.service` | systemd unit（自动启动 / 崩溃重启） |
| `~/.local/state/vllm-build/next_step` | 断点状态 |
| `~/.local/state/vllm-build/build.log` | 编译日志 |
| `~/.zshrc` | `source ~/deploy/vllm-next/vllm-build.zsh` 已写入 |
| `3rd/llm_inference/vllm/` | 源码树 |
| `deploy/vllm-next/.venv/` | 安装目标 |

---

## 9. 故障排查

```bash
# 1. Daemon 是否在跑？
systemctl --user status vllm-builder.service --no-pager

# 2. 日志最近错误
tail -n 50 ~/.local/state/vllm-build/build.log | grep -iE 'error|fatal|oom|OOM'

# 3. State 文件
cat ~/.local/state/vllm-build/next_step

# 4. 手动跑一步看实时输出
vllm-build-step 3

# 5. 完全重来
vllm-build-rebuild
```

### 常见问题

| 问题 | 解决 |
|------|------|
| `l'vllm-build-*' command not found` | `source ~/.zshrc` 或重启 terminal |
| `daemon 一直 DONE 不动` | 已经编完了。用 `vllm-build-status` 确认 |
| `Step 3 跑了好久` | 正常的，_C 库约 15-30 min。用 `vllm-build-logs` 看当前编译到哪个文件 |
| `git pull 后 rebuild 很慢` | ccache 缓存还在吗？`ccache --show-stats` |
| `想换个源码目录编译` | `export VLLM_SRC_DIR=/path/to/other/vllm` 再 start |
