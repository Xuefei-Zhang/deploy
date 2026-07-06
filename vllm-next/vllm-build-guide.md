# vLLM Build Tool Guide

This toolchain manages compiling vLLM from source and deploying it to the `vllm-next` virtual environment.

## Files

| File | Purpose |
|---|---|
| `vllm-build.sh` | Build script (daemon + manual modes) |
| `vllm-build.zsh` | zsh commands (source from ~/.zshrc) |
| `vllm-build-complete.html` | Full build record (2026-07-06) |
| `HANDOFF.md` | Build completion status |
| `domain-model.md` | Build artifacts and dependencies |

## Setup (one-time)

Add the zsh commands to your shell:

```bash
# Add to ~/.zshrc:
echo 'source ~/deploy/vllm-next/vllm-build.zsh' >> ~/.zshrc
source ~/.zshrc
```

After this, you have these commands available in any terminal:

| Command | Description |
|---|---|
| `vllm-build-start` | Start background daemon (auto-continues from state) |
| `vllm-build-stop` | Stop the daemon |
| `vllm-build-status` | Show current build state |
| `vllm-build-logs` | Follow build log in real-time |
| `vllm-build-step N` | Run step N in foreground (N = 2..5) |
| `vllm-build-from N` | Run steps N through 5 in foreground |
| `vllm-build-rebuild` | Reset to step 2 and restart |
| `vllm-build-verify` | Verify .so files and Python imports |
| `vllm-build-reset` | Reset state file to step 2 |
| `vllm-build-steps` | Show step reference |

## Build Pipeline (5 steps)

| Step | What it does | Time |
|---|---|---|
| 2 | `cmake --preset release` — configure | ~3 min |
| 3 | `cmake --build --target install -j2` — compile ALL targets | ~55 min |
| 4 | `pip install -r requirements/` — Python runtime deps | ~10 min |
| 5 | `.pth` setup + verify | ~1 sec |

Step 3 compiles all 16 .so files (flash-attn, qutlass, deep-gemm, flashmla, etc.) in a single pass.

## Incremental Build (most common)

After modifying `.cu` or `.cpp` files in the vLLM source tree:

```bash
cd ~/3rd/llm_inference/vllm
cmake --build cmake-build-release --target install -j2
```

This takes 2-5 minutes. CMake+Ninja only recompiles changed files.

## Full Rebuild (CMakeLists changed)

```bash
cd ~/3rd/llm_inference/vllm
cmake --preset release
cmake --build cmake-build-release --target install -j2
```

Or via zsh:

```bash
vllm-build-rebuild
```

## Verify

```bash
vllm-build-verify
```

This checks that all 16 .so files exist and can be imported from Python.

## Daemon Mode

For unattended builds (e.g., overnight):

```bash
vllm-build-start    # starts from where it left off
vllm-build-logs     # watch progress
vllm-build-status   # check state
```

The daemon reads `~/.local/state/vllm-build/next_step` to resume.

## Manual Mode

For interactive builds where you want to see output:

```bash
vllm-build-step 3     # run just the build step
vllm-build-from 4     # run steps 4-5 (deps + verify)
```

## Architecture

```
~/3rd/llm_inference/vllm/           ← vLLM source
├── cmake-build-release/            ← CMake build dir (DO NOT DELETE)
├── .deps/                          ← pre-downloaded dependencies
├── CMakeUserPresets.json           ← build configuration
├── vllm/                           ← installed .so files
│   ├── _C_stable_libtorch.abi3.so
│   ├── _moe_C_stable_libtorch.abi3.so
│   ├── _qutlass_C.abi3.so
│   ├── vllm_flash_attn/
│   │   ├── _vllm_fa2_C.abi3.so
│   │   └── _vllm_fa3_C.abi3.so
│   └── third_party/deep_gemm/
│       └── _C.cpython-3*.so
└── skill.md                        ← compilation skill

~/deploy/vllm-next/                 ← deployment
├── vllm-build.sh                   ← build script
├── vllm-build.zsh                  ← zsh commands
├── .venv/                          ← Python virtual environment
│   └── lib/python3.12/site-packages/
│       └── vllm.pth                → points to ~/3rd/llm_inference/vllm
└── services/
    └── vllm-builder.service        ← systemd daemon
```

## Why `.pth` instead of `pip install -e .`?

`pip install -e .` hangs on `prepare_metadata_for_build_editable` because
`setup.py` imports torch, which is slow to load (many C++ extensions).

The `.pth` file is a Python standard mechanism: any file named `*.pth` in
`site-packages` with a path inside is added to `sys.path` at startup.
It's zero-overhead and doesn't require setup.py.

## Critical Rules

1. **Never `rm -rf cmake-build-release/`** — deletes 2.7GB of downloaded dependencies
2. **Use `-j2` not `-j6`** — flash-attn compilation peaks at ~8GB RAM, `-j6` will OOM
3. **triton_kernels is Python-only** — don't waste time patching MLIR for it

## State File

`~/.local/state/vllm-build/next_step` contains:
- A number (2-5): the next step to run
- `DONE`: all steps complete

The daemon reads this file to resume after interruption.
