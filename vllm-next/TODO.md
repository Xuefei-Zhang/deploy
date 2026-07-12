# vLLM-Next 测试状态与待办事项

**更新时间**: 2026-07-06 20:15
**当前显存**: ~26GB 可用 (vllm-prod 已切换到 Qwen-35B)

---

## 已完成 ✅

### 1. vLLM 编译与部署
- vLLM `0.23.1rc1.dev774+g2b802ad5b` 编译完成
- 部署环境: `~/deploy/vllm-next/.venv/`
- 源码路径: `~/3rd/llm_inference/vllm/`
- 通过 `.pth` 文件注入 sys.path

### 2. 模型配置修复
所有模型 `config.json` 已修复 `vision_config` 的 `out_hidden_size`:
| 模型 | out_hidden_size |
|------|----------------|
| Qwen3.5-9B | 4096 |
| Qwen3.5-9B-DeepSeek-V4-Flash | 4096 |
| Qwen3.6-27B-NVFP4 | 5120 |
| Qwen3.6-35B-A3B-NVFP4 | 2048 |

### 3. vLLM 补丁
`gpu_model_runner.py` 第 6298-6313 行: 捕获 multimodal profiling 的 `RuntimeError`/`AssertionError`，允许文本-only 推理。

### 4. 已完成测试
| 模型 | 状态 | 参数 |
|------|------|------|
| Qwen3.5-9B-DeepSeek-V4-Flash | ✅ 成功 | gpu_mem=0.22, max_len=1024 |
| Qwen3.5-9B | ✅ 成功 | gpu_mem=0.22, max_len=1024 |

---

## 待办事项 ⏳

### 需要测试的模型
按优先级排序:

| 优先级 | 模型 | 预估显存 | 状态 |
|--------|------|----------|------|
| P1 | Qwen3.6-27B-NVFP4 | ~22GB | 待测 |
| P1 | Qwen3.6-35B-A3B-NVFP4 | ~23GB | 待测 |
| P2 | DeepSeek-R1-Distill-Qwen-32B | ~29GB | 待测 |
| P2 | Qwen-AgentWorld-35B-A3B | ~54GB | 需更多显存 |

### 测试脚本
- 位置: `~/deploy/vllm-next/test_models.py`
- 用法: `python test_models.py` (全部) 或指定模型名
- 输出: 控制台 + `test-results.json`

**注意**: 之前的测试脚本因为 `os.execvp` 和缺少实时输出导致挂起。新脚本已修复:
- 移除了 `os.execvp`，直接在当前环境运行
- 添加了带时间戳的实时输出
- 每个阶段都有进度提示

### 之前的失败原因
1. **Qwen3.6-27B-NVFP4**: NVFP4 权重处理 OOM (`nvfp4_marlin_process_scales` 需要额外 1.19GB)
2. **Qwen3.6-35B-A3B-NVFP4**: 同上
3. **DeepSeek-R1-Distill-Qwen-32B**: 29GB > 23GB 可用
4. **Qwen-AgentWorld-35B-A3B**: 54GB >> 23GB 可用

---

## 环境信息

### GPU
- 型号: NVIDIA RTX PRO 6000 Blackwell (96GB)
- 当前可用: ~26GB (vllm-prod 占 ~70GB)

### vLLM
- 版本: `0.23.1rc1.dev774+g2b802ad5b.d20260706`
- 源码: `/home/xuefeiz2/3rd/llm_inference/vllm/`
- 补丁: `gpu_model_runner.py` multimodal profiling 容错

### vllm-prod
- 位置: `~/deploy/vllm-prod/`
- 当前模型: Qwen-35B (已切换)
- 端口: 9070

### Python
- 版本: 3.12
- venv: `~/deploy/vllm-next/.venv/`
- .pth: `site-packages/vllm.pth` → 指向源码

---

## 运行命令

```bash
# 进入测试环境
cd ~/deploy/vllm-next && source .venv/bin/activate

# 运行测试
python test_models.py

# 或测试指定模型
python test_models.py Qwen3.6-27B-NVFP4 Qwen3.6-35B-A3B-NVFP4

# 查看结果
cat test-results.json
```
