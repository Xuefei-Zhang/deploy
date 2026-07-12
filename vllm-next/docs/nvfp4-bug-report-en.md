# OOM during model loading: Qwen3.6-27B-NVFP4 crashes at Stage 0 (Marlin repack phase), while FP8 baseline works fine

## Environment

| Field | Value |
|-------|-------|
| **vLLM version** | `0.23.1rc1.dev774+g2b802ad5b.d20260706` (self-compiled from `vllm-next`) |
| **GPU** | NVIDIA RTX PRO 6000 Blackwell, 96 GB VRAM, `sm_120` |
| **CUDA** | 12.x |
| **Model** | Qwen3.6-27B-NVFP4 |
| **Date** | 2026-07-07 |

## Bug Description

Loading `Qwen3.6-27B-NVFP4` with vLLM v0.23.1rc1 dev consistently crashes with an OOM during Stage 0 (model weight loading), even with generous GPU memory fraction (`--gpu-memory-utilization 0.65`). The same hardware loads the FP8 variant (`Qwen3.6-27B-FP8`) without issue in ~121 seconds.

## Reproduction

```bash
# Crashes (OOM at Stage 0 load)
python -m vllm.entrypoints.openai.api_server \
  --model ~/models/Qwen3.6-27B-NVFP4 \
  --gpu-memory-utilization 0.65 \
  --port 8000

# Works (baseline, ~121s to start)
python -m vllm.entrypoints.openai.api_server \
  --model ~/models/Qwen3.6-27B-FP8 \
  --gpu-memory-utilization 0.65 \
  --port 8000
```

Multiple attempts were made over two days (2026-07-06 and 07-07), all reproducing the same failure:

| Date/Time | Model | gpu_mem | Result |
|-----------|-------|---------|--------|
| 07/06 21:29 | Qwen3.6-27B-NVFP4 | 0.65 | OOM (Stage 0) |
| 07/06 21:38 | Qwen3.6-27B-NVFP4 | 0.65 | OOM (Stage 0) |
| 07/06 22:55 | Qwen3.6-27B-NVFP4 | 0.65 | OOM (Stage 0) |
| 07/06 22:55 | Qwen3.6-27B-NVFP4 | 0.65 | OOM (Stage 0) |
| 07/07 | Qwen3.6-27B-FP8 | 0.65 | OK (121s) |

## FP8 Baseline Metrics

The FP8 variant loads and serves normally, confirming the vLLM build and hardware are functional:

| Metric | Value |
|--------|-------|
| VmPeak | 775 GB (virtual memory, expected) |
| VmRSS | 2.9 GB |
| GPU Memory | 63.7 GB / 96 GB |
| Memory Mappings | 3,483 |
| Status | Normal inference |

**Key observation:** The FP8 VmPeak (775 GB) is substantially higher than the NVFP4 crash VmPeak (~238 GB), ruling out virtual memory exhaustion as the root cause.

## Root Cause Hypothesis

The crash most likely occurs in `process_weights_after_loading` — the **Marlin weight repacking phase**, which is unique to the NVFP4 loading path and does not exist for FP8.

The NVFP4 loading pipeline:

1. Read weights into CPU memory
2. Transfer weights to GPU
3. **MarlinNvFp4 repack + workspace allocation** ← *NVFP4-specific, highest risk*
4. Allocate KV Cache
5. Start API server

Step 3 performs per-layer Marlin layout repacking on MLP weights, allocates GPU workspace buffers per layer, and creates intermediate tensors — producing a memory spike that does not occur in the FP8 path.

## Expected Behavior

The NVFP4 model should load successfully on the same hardware where the FP8 variant loads without issue, given that NVFP4 weights are smaller on disk and should require less memory overall.

## Actual Behavior

The process crashes with OOM during Stage 0 weight loading, before the server starts.

## Additional Context

A step-by-step diagnostic script has been written to isolate the exact failing phase by splitting the loading process into 9 observable stages with system snapshots at each checkpoint. The script covers:

| Step | Phase | Risk |
|:----:|-------|------|
| 0 | Import vLLM + CUDA detection | Low |
| 1 | Load model config + tokenizer | Low |
| 2-4 | Load shards 1-3 to CPU | Low |
| 5 | Transfer weights to GPU | Medium |
| **6** | **Marlin repack** | **High** |
| 7 | KV Cache + warmup | Medium |
| 8 | API inference verification | Low |

Happy to provide full logs, snapshots, or run the step-by-step diagnostic to identify the exact failing step.
