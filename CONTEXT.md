# Deploy Project — Domain Glossary

Local LLM inference infrastructure: one GPU, one exclusive model port (9070), a LiteLLM proxy (15721) in front of it.

## Language

### Speculative decoding

**Speculative decoding**:
A latency/throughput technique where a cheap draft proposes tokens and the target model verifies them in one pass. MTP, DFlash, and EAGLE are all forms of it.
_Avoid_: "drafting", "spec decode" (use the full term in docs)

**MTP (Multi-Token Prediction head)**:
A decoder layer shipped *inside* a model's own weights (`mtp.safetensors` / `mtp.*` tensors) that proposes the next token. In vLLM it is enabled with `--speculative-config '{"method":"mtp","num_speculative_tokens":1}'` and is NOT auto-enabled — the head is dormant until the flag is passed.
_Avoid_: "EAGLE" (EAGLE is a separate, externally-trained draft model), "speculators_config" (a different, unused auto-detect path)

**DSpark**:
DeepSeek's draft-model *training* framework (DeepSpec repo, paper arXiv 2607.05147). It produces new draft checkpoints; it is not an inference flag and is not in vLLM 0.21.0. Not applicable to the current model set (no released checkpoints for our 27B/35B models).
_Avoid_: "Spark" (ambiguous — also the name of the DGX Spark hardware), "DFlash" (a different DeepSpec algorithm)

**DFlash**:
A separate draft-model speculative method that vLLM 0.21.0 does support (`method: "dflash"`, `qwen3_dflash.py`). Requires a separately-trained draft checkpoint (like eagle/eagle3, it builds a draft ModelConfig from the `model` path); distinct from DSpark and from MTP.

**Zero-download speculative methods**:
Speculative methods that need no draft weights at all: `mtp` (the head ships inside the target checkpoint, `mtp.safetensors`), `ngram_gpu` (GPU prompt-lookup over the prompt+generated tokens, `ngram_proposer_gpu.py`), and `suffix` (suffix-tree variant; needs the `arctic_inference` pip package, not a model). The download-requiring ones are dflash/eagle/eagle3/draft_model. Perfcheck catalogs this in `scripts/perfcheck/spec.py::METHODS`.
_Avoid_: "free speculative decoding" (ambiguous about which dependency is free)

**Acceptance rate**:
`Δvllm:spec_decode_num_accepted_tokens / Δvllm:spec_decode_num_draft_tokens` from the vLLM `/metrics` endpoint. The single number that decides whether a speculative method is actually winning on a given model.

### Deployment

**async-scheduling**:
A vLLM scheduler flag (`--async-scheduling`) that overlaps scheduling with execution. In vLLM 0.21.0 the source has **no** MTP-vs-async-scheduling exclusion (`config/speculative.py` lists mtp and dflash inside `EagleModelTypes`; the earlier "hard-incompatible with MTP" claim in this glossary was stale and was corrected 2026-10-13 after source review). If a speculative experiment does fail to initialize, check the vLLM startup log for the spec-decode init line, not this entry.

**Restore target**:
The model profile that was running on port 9070 before a test began, and which must be running and routing-verified after the test ends.

**Production default model**:
The model deployment that boots by default on port 9070 and serves all agents. Currently the Qwen3.8-27B-FP8 deployment (unit `vllm-qwen38-fp8`). Identified by its deployment unit, not by model file — if the default is re-pointed, this term follows.
_2026-10-14: 本条指 **boot default** 未变；当前实际在 9070 服役的是 `sglang-coder390-mixed`（Qwen3.8-27B-Coder390，262,144 硬顶，agent compact 阈值 200K）—— 见 AGENTS.md「当前服役模型与上下文纪律」。_
_Avoid_: "the model" (ambiguous — 14 deployments exist), "Qwen3.6-27B" (that is the serving alias, not the weights)

**Serving alias**:
`Qwen3.6-27B-FP8` — the single fixed public model name in the LiteLLM proxy template. It always means "whatever model is currently loaded on 9070", independent of the actual weights (e.g. it currently fronts Qwen3.8-27B-FP8 weights). Agents call the alias; they never call weight names.

### CI & Testing

**默认测试 (Default test tier)**:
The non-invasive tier in ci.yml that runs on every push/PR to main and on manual dispatch. Two jobs: `validate` (drift gate, syntax checks, pure-unit tests, on a cloud runner) and `prod-chain` (observes the live LiteLLM/vLLM chain via smoke + SSE + e2e_streaming; never swaps models; when production is down it skips with a warning instead of failing).
_Avoid_: "smoke CI" (that is a test inside the tier, not the tier), "block" (legacy wording, do not use)

**常规集 (Regular set)**:
The profile set the daily model-ci schedule (04:00 UTC) runs invasively and serially. Currently exactly qwen38-fp8-prod + vllm-prod.
_Avoid_: conflating with the full matrix or with the default test tier

**全矩阵 (Full matrix)**:
The manually triggered model-ci run (workflow_dispatch, input profiles=all) covering every ci_status=active profile plus the watch profiles, whose failures are non-blocking.

**Watch profile**:
A profile marked ci_status=watch in model-deploy/models/*.yaml — known unstable (may crash the host or hang the agent after deploy). Included in the full matrix, but its failure does not fail the run. Currently qwen35-9b-prod and qwen25-14b-1m-prod.
