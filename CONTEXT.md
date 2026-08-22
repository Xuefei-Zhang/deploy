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
A separate draft-model speculative method that vLLM 0.21.0 does support (`method: "dflash"`, `qwen3_dflash.py`). Requires a separately-trained draft checkpoint; distinct from DSpark and from MTP.

**Acceptance rate**:
`Δvllm:spec_decode_num_accepted_tokens / Δvllm:spec_decode_num_draft_tokens` from the vLLM `/metrics` endpoint. The single number that decides whether a speculative method is actually winning on a given model.

### Deployment

**async-scheduling**:
A vLLM scheduler flag (`--async-scheduling`) that overlaps scheduling with execution. In vLLM 0.21.0 it is hard-incompatible with MTP speculative decoding (only EAGLE / NgramGPU / draft_model are allowed), so enabling MTP on a profile requires removing it.

**Restore target**:
The model profile that was running on port 9070 before a test began, and which must be running and routing-verified after the test ends.
