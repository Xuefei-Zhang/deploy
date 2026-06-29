# Qwopus3.6-27B-v2: Enable Vision & MTP Support

## Current State

- **Model path**: `~/models/Qwopus3.6-27B-v2-FP8` — 7 safetensors shards + `mtp.safetensors` (~477MB)
- **Vision weights**: ✅ Present — `model.visual.*` tensors (27 blocks), `model.visual.merger.*`, `model.visual.patch_embed.*`, and `model.visual.pos_embed` in the index
- **MTP weights**: ✅ Present — `mtp.safetensors` standalone file + MTP keys in main index (29 mtp.* tensors)
- **Processor config**: ✅ `processor_config.json` exists with `Qwen2VLImageProcessorFast` + `Qwen3VLVideoProcessor` baked in
- **vLLM version**: 0.21.0
- **Current start**: `start.sh` → pure text-only serve, no vision or MTP flags

## Phase 1: Vision Support (cursor testing flow)

### Step 1: Try multimodal API call first (no restart)
- Send a curl POST to `http://localhost:9070/v1/chat/completions` with a base64-encoded image in the messages array
- **Expected**: If vLLM auto-detected the vision module, it works immediately
- **If it errors**: vLLM needs explicit flags → restart with `--vision` or whatever vLLM 0.21.0 requires

### Step 2: If restart needed, add minimal flags to start.sh
- Add only the vision-enabling flag(s) to the vllm serve command
- No config.json edits, no weight file changes — just CLI flags

### Step 3: Cursor-style iteration
- Test → see error → adjust → restart → test
- Keep going until the curl call returns a text response describing the image

## Phase 2: MTP / Speculative Decoding

### Step 1: Check vLLM 0.21.0 MTP support
- Verify if vLLM 0.21.0 auto-loads MTP heads from `mtp.safetensors` (the safetensors.index.json doesn't list MTP keys — they're in the separate `mtp.safetensors` file)
- Try adding MTP-related flags (e.g., `--speculative-model` or `--num-speculative-tokens`)

### Step 2: If vLLM doesn't support Qwen MTP natively yet
- MTP will remain dormant for now — it's not blocking. Vision is the priority.
- Note: original Qwen3.6-27B-FP8 has no MTP at all, so MTP is a "nice to have" bonus

## Key Observations from Research Findings

- The model index (`model.safetensors.index.json`) does **NOT** list MTP keys — they are in `mtp.safetensors` as a separate file. vLLM may need explicit flag to load it.
- `mtp.safetensors` contains: MTP layer 0 (self_attn, mlp, norms) + embedding projections + layer norms
- Vision uses Qwen2VL-style architecture: 27 visual blocks + merger + patch_embed + pos_embed
- processor_config.json supports both image (Qwen2VLImageProcessorFast) and video (Qwen3VLVideoProcessor)

## GenAI Principles Applied

- **Verify first**: Test curl call BEFORE touching start.sh
- **Iterative**: One flag at a time, restart, test
- **Surgical**: Add ONLY what's needed
- **Nothing speculative**: Don't pre-add "useful" flags
