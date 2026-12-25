# SGLang Venv Compatibility & Consolidation Report (`Qwen4-35B-A3B-NVFP4` vs `Qwen3.8-27B-Coder390`)

**Date:** 2026-12-09  
**Host:** NVIDIA RTX PRO 6000 Blackwell Workstation Edition (96 GiB VRAM, SM120, CUDA 13.2), Intel Core Ultra 9 285K, 30 GiB System RAM + 15 GiB Swap  
**Active Alias Preserved:** `Qwen3.6-27B-FP8` (`:9070` direct SGLang → `:15721` LiteLLM `cc-switch-proxy` → `:8787` `headroom-proxy`)

---

## 1. Executive Summary

Both **`Qwen4-35B-A3B-NVFP4` + `DFlash2`** and the existing boot-default production model **`Qwen3.8-27B-Coder390` (NVFP4 W4A4-W8A8) + `DFlash2-FP8`** were verified end-to-end on the new dedicated SGLang venv (`/home/xuefeiz2/deploy/sglang-qwen4-nvfp4-prod/.venv`, SGLang PR #55182 `0baf6b37b4`, `torch 2.14.1+cu130`).

- **Qwen4-35B-A3B-NVFP4 + DFlash2:** **PASS** on all endpoints (`:9070`, `:15721`, `:8787`), OpenAI + Anthropic `/v1/messages`, thinking, tool calling, multimodal warmup, **319.5 tok/s e2e / 328.3 tok/s decode** (thinking+answer), VRAM `87.2 GiB / 95.6 GiB` (PLE resident in VRAM via `--no-ple-offload-embedding`), RAM `12 GiB / 30 GiB` (no swap thrash).
- **Boot-default `Qwen3.8-27B-Coder390` + `DFlash2-FP8` on new venv:** **PASS** on all endpoints (`:9070`, `:15721`, `:8787`), zero CLI flag changes required (only `CUDA_HOME=/usr/local/cuda` + `LIBRARY_PATH=/usr/local/cuda/lib64` env vars needed for JIT linking), warm-JIT startup `106s`, **187.9 tok/s e2e / 190.9 tok/s decode** (`spec_accept_length=5.32`), VRAM `75.9 GiB` (slightly lower than old venv baseline `76.1 GiB`), RAM `11 GiB / 30 GiB`.
- **Critical Infrastructure Finding:** The legacy `/home/xuefeiz2/.venv` (`19 GiB`) is **not** SGLang-only — it also runs `cc-switch-proxy.service` (`litellm 1.89.3`), `headroom-proxy.service` (`headroom-ai 0.27.0`), `deploy-watchdog.service`, `agent-e2e-boot.service`, `deploy-loop-harness.service`, and `kittylitter.service`. Deleting `~/.venv` directly would break the proxy layer.

---

## 2. Old Venv vs New Venv Comparison

### Disk & Git Footprint

| Artifact | Path | Size | Git Ref / Notes |
|---|---|---:|---|
| Legacy shared venv | `/home/xuefeiz2/.venv` | **19 GiB** | Shared by old SGLang, LiteLLM (`:15721`), Headroom (`:8787`), watchdog, broken `vllm 0.21.0` |
| Legacy SGLang repo | `/home/xuefeiz2/3rd/llm_inference/sglang` | **2.7 GiB** | Detached at `v0.5.21` (`e00930c54`, 2026-09-29); 1 local dirty patch (`anthropic/serving.py`) |
| New Qwen4 venv | `/home/xuefeiz2/deploy/sglang-qwen4-nvfp4-prod/.venv` | **9.1 GiB** | Dedicated SGLang-only venv (no LiteLLM/Headroom/vLLM) |
| New SGLang worktree | `/home/xuefeiz2/3rd/llm_inference/sglang-qwen4` | **256 MiB** | Git worktree on PR #55182 (`0baf6b37b4`), clean working tree |
| Disk headroom | `/` (`/dev/nvme0n1p4`, 1.4 TB) | **152 GiB free** | 89% used after adding new venv + JIT caches |

### Key Package Versions

| Package | Old Venv (`~/.venv`) | New Venv (`sglang-qwen4-nvfp4-prod/.venv`) | Impact |
|---|---|---|---|
| `sglang` | `0.0.0.dev100+gace731417` (`v0.5.21` tree) | `0.0.0.dev1+g0baf6b37b` (PR #55182) | Adds `qwen4_moe`, SM120 QSA/NVFP4 kernels, `qwen4` parsers, Qwen4 DFlash2 taps |
| `torch` | `2.13.0` | `2.14.1` (+cu130) | Required by PR #55182; ABI bump vs old `vllm 0.21.0` (already broken in old venv) |
| `triton` | `3.7.1` | `3.8.0` | Compatible with both Qwen4 and Coder390 |
| `sglang-kernel` | `0.4.7` | `0.4.11` | Required for Qwen4 / SM120 ops |
| `flashinfer-python` | `0.6.18` | `0.7.4` | Separate JIT cache under `~/.cache/sglang/.cache/flashinfer/0.7.4/120f/` (now warm for both models) |
| `transformers` | `5.12.1` | `5.19.0` | Supports Qwen4 tokenizer/processor cleanly |
| `tiktoken` | `0.12.0` | `0.14.0` | Required for Qwen4 BPE tokenizer (`--trust-remote-code`) |
| `tilelang` | `0.1.11` | `0.1.12` | Used for QSA FP8 indexer GEMMs on SM120 |
| `nvidia-cutlass-dsl` | `4.6.2` | `4.8.0` | Blackwell FP4/FP8 CUTLASS ops |
| `sgl-deep-gemm` / `sgl-deep-ep` | `0.1.5.post3` / `0.1.0` | `0.2.9` / `0.1.3` | Updated kernels |
| `quack-kernels` / `humming-kernels` | `0.6.4` / `0.1.10` | `0.6.5` / `0.1.18` | Updated kernels |
| `litellm` / `headroom-ai` | `1.89.3` / `0.27.0` | *(not installed)* | Still served from `~/.venv` by `cc-switch-proxy` & `headroom-proxy` |

---

## 3. Stage 1 Verification: `Qwen4-35B-A3B-NVFP4` + `DFlash2` (New Venv)

- **Deployment:** `/home/xuefeiz2/deploy/sglang-qwen4-nvfp4-prod/{start.sh,sglang_qwen4_nvfp4,services/sglang-qwen4-nvfp4.service}`
- **Warm-JIT Startup:** **`149s`** (weight load ~93s + warm CUDA graph capture ~56s; cold first-compile was ~19m including SM120 Marlin/FlashInfer JIT build)
- **Key Flags:** `--no-ple-offload-embedding`, `--qsa-indexer-dtype fp8_e4m3`, `--linear-attn-prefill-backend flashinfer`, `--linear-attn-decode-backend flashinfer`, `--mamba-ssm-dtype bfloat16`, `--reasoning-parser qwen4`, `--tool-call-parser qwen4`, `--mem-fraction-static 0.85`, `--context-length 262144`, `--max-running-requests 8`, `--cuda-graph-max-bs-decode 8`, `--disable-prefill-cuda-graph`, `--disable-flashinfer-autotune`, `--speculative-algorithm DFLASH`, `--speculative-draft-model-path /home/xuefeiz2/models/Qwen4-35B-A3B-Dflash2`, `--speculative-dflash-block-size 8`, `--speculative-draft-kv-cache-dtype bf16`, `--speculative-use-block-verification`, `--served-model-name Qwen3.6-27B-FP8`.
- **Functional Results (all PASS):**
  - `GET /v1/models` on `:9070` and `:15721` → `Qwen3.6-27B-FP8` (`max_model_len: 262144`); `:8787 /health` → `ready: true`.
  - OpenAI `/v1/chat/completions` non-stream & stream (`:9070`, `:15721`): HTTP 200, clean `[DONE]` & `finish_reason=stop`.
  - Anthropic `/v1/messages` non-stream & stream (`:9070`, `:15721` with `Qwen3.6-27B-FP8` & `claude-sonnet-4-5`, `:8787`): HTTP 200, `message_start=1` / `message_stop=1` (no duplicate SSE events).
  - Reasoning: OpenAI `reasoning_content` and Anthropic `thinking` blocks parse cleanly with zero leaked `<think>`/`</think>` tags; `enable_thinking: false` toggle verified.
  - Tool calling: OpenAI `tools` (non-stream & stream on `:9070`, `:15721`) and Anthropic `tool_use` (`:9070`, `:15721`, `:8787`) returned valid structured JSON arguments.
  - Multimodal: Vision encoder loaded natively; startup image warmup returned HTTP 200.
- **Performance & Resources:**
  - Direct `:9070`: **263.3 tok/s e2e / 282.7 tok/s decode** (272-tok non-thinking, TTFT 74 ms); **319.5 tok/s e2e / 328.3 tok/s decode** (867-tok thinking+answer, TTFT 76 ms); **274.7 tok/s e2e / 288.6 tok/s decode** (512-tok).
  - Via LiteLLM `:15721`: **231.9 tok/s e2e / 240.2 tok/s decode** (512-tok).
  - Speculative DFlash2: `spec_accept_length=4.625` on initial prompt, `2.425` on long prose.
  - GPU VRAM: `85,054 MiB` idle → `87,238 MiB / 97,887 MiB` under load (`10,013 MiB` free, 31°C; 42.41 GiB target + 1.26 GiB draft + 1.14M KV token pool + 20B FP8 PLE resident in VRAM).
  - System RAM/Swap: `12 GiB used / 30 GiB` (`17 GiB` available), Swap `7.7 GiB / 15 GiB` (vs baseline `7.6 GiB`; `vmstat si=4, so=0`, zero swap thrashing).

---

## 4. Stage 2 Verification: Boot-Default `Qwen3.8-27B-Coder390` + `DFlash2-FP8` (New Venv)

- **Boot-enabled production unit:** `sglang-coder390-mixed.service` (`enabled` in `systemctl --user list-unit-files --state=enabled`).
- **Test method:** Non-destructive transient unit (`sglang-coder390-newvenv-test.service`) launched with `/home/xuefeiz2/deploy/sglang-qwen4-nvfp4-prod/.venv/bin/sglang` and the **exact CLI flags** from `/home/xuefeiz2/deploy/sglang-coder390-mixed-prod/start.sh`. Neither `~/.venv`, `/home/xuefeiz2/3rd/llm_inference/sglang`, nor `sglang-coder390-mixed-prod/` was modified.
- **Startup & Flags:**
  - **Zero CLI flag changes or deprecations** (`ServerArgs` validated cleanly on first try).
  - Cold first-compile startup: `1106s` (53.8s target weight load `21.40 GB` + 4.1s DFlash2-FP8 draft `2.34 GB` + ~12m one-time FlashInfer 0.7.4 `fp4_gemm_cutlass_sm120` JIT compilation).
  - Warm-JIT restart: **`106s`** (420,890 KV tokens allocated).
- **Functional Results (all PASS):**
  - Direct `:9070`, LiteLLM `:15721`, Headroom `:8787`: all HTTP 200 (`Qwen3.6-27B-FP8`, `max_model_len: 262144`).
  - OpenAI `/v1/chat/completions` non-stream, stream, thinking (`reasoning_content`, zero leaked `<think>` tags), and tool calling (`finish_reason=tool_calls`, valid JSON args): all PASS.
  - Anthropic `/v1/messages` non-stream, stream (`message_start=1` / `message_stop=1`), `claude-sonnet-4-5` alias, thinking (`thinking` + `text`), and tool calling (`stop_reason=tool_use`): all PASS across `:9070`, `:15721`, `:8787`.
- **Performance & Resources:**
  - Direct `:9070`: **187.9 tok/s e2e / 190.9 tok/s decode** (TTFT 131 ms, 1500-tok thinking-on; DFlash2-FP8 `spec_accept_length=5.32`, `spec_accept_rate=0.618`).
  - Via LiteLLM `:15721`: **133.6 tok/s e2e / 137.9 tok/s decode** (512-tok); aggregate `sglang:gen_throughput` peaked at **316.6 tok/s** while handling concurrent background Hermes traffic.
  - GPU VRAM: `75,624 MiB` idle → `75,926 MiB / 97,887 MiB` under load (`21,325 MiB` free — **slightly lower** than old venv baseline `76,104 MiB`).
  - System RAM/Swap: `11 GiB used / 30 GiB` (`18 GiB` available), Swap `7.9 GiB / 15 GiB`; zero runtime errors/tracebacks in `/tmp/coder390-newvenv-test.log`.

---

## 5. Caveats & Migration Checklist

1. **`CUDA_HOME` / `LIBRARY_PATH` required for SGLang JIT linking in the new venv:**
   - Because `nvidia-cuda-nvcc==13.5.79` installs `.venv/bin/nvcc`, SGLang's JIT builder derives `CUDA_HOME=<venv>` and passes `-L<venv>/lib64 -lcudart`, which fails with `cannot find -lcudart` unless `CUDA_HOME=/usr/local/cuda` and `LIBRARY_PATH=/usr/local/cuda/lib64` are exported. Both are already set in `sglang-qwen4-nvfp4-prod/start.sh` and `sglang-qwen4-nvfp4.service`, and would need to be added to any other service migrated to the new venv.
2. **Local `anthropic/serving.py` patch (`+23/-4` in `/home/xuefeiz2/3rd/llm_inference/sglang`):**
   - Old repo patched `python/sglang/srt/entrypoints/anthropic/serving.py` to replace `image` and `document` items inside Anthropic `tool_result` with text placeholders (originally added when text-only `Coder390` threw 500 on image `tool_result`).
   - **Live test result on unpatched PR #55182:**
     - `tool_result` + `image`: **HTTP 200** on both `Qwen4` and `Coder390` (`Coder390` actually described the 1×1 red PNG natively!). The image-omission workaround is **no longer needed** and should NOT be ported (it would cripple Qwen4's native multimodal vision!).
     - `tool_result` + `document` (`text/plain`): **HTTP 400** (`invalid_request_error` from Pydantic `ToolResultBlock` schema validation — clean 400, not 500). Only port a `document`-to-placeholder branch if an agent actively sends Anthropic `document` blocks in `tool_result`.
3. **Non-SGLang consumers of `/home/xuefeiz2/.venv`:**
   - `cc-switch-proxy.service` (`litellm`), `headroom-proxy.service`, `deploy-watchdog.service`, `agent-e2e-boot.service`, `deploy-loop-harness.service`, `kittylitter.service`, and optional `sglang-coder390-embed.service` (`Qwen3-Embedding-8B`) currently point to `~/.venv`.
   - Note: `sglang-coder390-embed.service` (port `9075`) was not tested on the new venv yet.
4. **Boot default & `deploy-watchdog`:**
   - Currently `sglang-coder390-mixed.service` is still the `enabled` boot unit, while `sglang-qwen4-nvfp4.service` is running live and `/tmp/.deploy-desired-state` is `stopped` (so `deploy-watchdog` won't override it).
   - Before enabling `sglang-qwen4-nvfp4.service` as the new boot default, update `model-deploy/models/` + `model-deploy/config.yaml` + `scripts/watchdog.sh` (`model_unit_loading()`, `DEFAULT_MODEL`) so `deploy-watchdog` and `deploy-tui` recognize `sglang_qwen4_nvfp4`.

---

## 6. Consolidation & Rollback Options (Recommendation)

### Option 1 — Keep Dual Venvs for Now (**Recommended Short-Term**)
- **What:** Keep `/home/xuefeiz2/deploy/sglang-qwen4-nvfp4-prod/.venv` (`9.1 GiB`) for Qwen4 and leave `/home/xuefeiz2/.venv` (`19 GiB`) untouched for proxies (`cc-switch-proxy`, `headroom-proxy`, `deploy-watchdog`) and instant rollback to `sglang-coder390-mixed-prod`.
- **Pros:** Zero risk to proxy services; instant 1-command rollback; 152 GiB disk still free; PR #55182 is still an open upstream PR (expect to rebase onto an official SGLang release tag once merged).
- **Cons:** ~9.4 GiB extra disk (`9.1 GiB` venv + `256 MiB` worktree).

### Option 2 — Point SGLang Deployments to One Dedicated SGLang Venv, Slim Down `~/.venv` Later (**Recommended Medium-Term**)
- **What:** Once PR #55182 merges into an official SGLang release, create a clean shared SGLang venv (e.g., `~/deploy/sglang-venv`) used by both `sglang-qwen4-nvfp4-prod` and `sglang-coder390-mixed-prod` (after adding `CUDA_HOME=/usr/local/cuda` and `LIBRARY_PATH=/usr/local/cuda/lib64` to `coder390`'s service, and verifying `sglang-coder390-embed`). Keep `~/.venv` strictly for lightweight proxies/tooling (`litellm`, `headroom`, scripts) — optionally uninstalling old `torch`/`sglang`/`vllm` from `~/.venv` to reclaim ~15+ GiB.
- **Pros:** Decouples inference engine upgrades from LiteLLM/Headroom proxy stability; eliminates duplicate 9–15 GiB CUDA/PyTorch stacks.

### Option 3 — Upgrade `~/.venv` In-Place (Not Recommended Yet)
- **What:** Checkout PR #55182 in `/home/xuefeiz2/3rd/llm_inference/sglang` and upgrade `~/.venv` in-place to `torch==2.14.1` + `transformers==5.19.0` + `sglang-kernel==0.4.11`.
- **Cons:** Risks dependency conflicts with `litellm 1.89.3` / `headroom-ai 0.27.0` / `openai 2.8.0` / `pydantic 2.14.4` in `~/.venv`; eliminates instant rollback to `v0.5.21`.

### Quick Rollback / Switch Commands
```bash
# Switch live serving back to Coder390 (old venv, untouched):
sglang_qwen4_nvfp4 stop && sglang_coder390_mixed start

# Switch live serving back to Qwen4-35B-A3B-NVFP4 (new venv):
sglang_coder390_mixed stop && sglang_qwen4_nvfp4 start

# Make Qwen4 the boot default (when user is ready):
systemctl --user disable sglang-coder390-mixed.service
systemctl --user enable sglang-qwen4-nvfp4.service
```
