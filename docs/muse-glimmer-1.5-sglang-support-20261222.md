# SGLang 对 Muse Glimmer 1.5 的正式支持状态

调查日期：2026-12-22（北京时间）

## 结论

SGLang 已经能运行 Muse Glimmer 1.5，但截至本次调查，完整的 1.5 支持仍属于上游专用分支 / dev 镜像能力，还没有进入 SGLang 的正式 release。生产部署应继续把它标成 experimental。

## 一手证据

- SGLang 官方 Cookbook 的部署页明确写着 “Muse Glimmer 1.5 support is not in a release yet”，要求从 `sglang#59492` 的分支构建，或使用 `lmsysorg/sglang:dev-muse-glimmer-15`。该页还记录了 RTX PRO 6000 的单卡验证结果。
  <https://docs.sglang.io/cookbook/autoregressive/Meta/MuseGlimmer1.5>
- GitHub PR #59492 显示已经合入 `sgl-project:muse-glimmer-1.5` 分支，但目标分支不是 `main`。
  <https://github.com/sgl-project/sglang/pull/59492>
- GitHub PR #59635 是把 Muse Glimmer 1.5 集成到 `main` 的 tracking PR。页面当前状态为 `Open`，所以不能把它视为已进主干。
  <https://github.com/sgl-project/sglang/pull/59635>
- 官方主干的 `muse_glimmer.py` 当前没有 1.5 专用的 `use_ij_pos_encoding` 和 `video_compression_ratio` 字段。对应字段出现在 `muse-glimmer-1.5` 分支源码中。
  - <https://raw.githubusercontent.com/sgl-project/sglang/main/python/sglang/srt/models/muse_glimmer.py>
  - <https://raw.githubusercontent.com/sgl-project/sglang/muse-glimmer-1.5/python/sglang/srt/models/muse_glimmer.py>
- Meta 官方部署页已经把 SGLang 列为 Muse Glimmer 1.5 的运行时，并要求 NVFP4 使用带 engine patches 的 SGLang。这说明官方运行路径已经存在，但不能等同于补丁已经进入 PyPI release。
  <https://dev.meta.ai/docs/muse-glimmer/deploy>

## 对本机的含义

本机当前生产 venv 中的版本是 `0.0.0.dev1+g0baf6b37b`，实际加载的源码来自 `sglang-qwen4/python`。该源码不包含 `use_ij_pos_encoding` 和 `video_compression_ratio`，因此不能按正式支持判断。

本机的 `sglang-muse-glimmer-1.5-prod` profile 采用独立的上游 `muse-glimmer-1.5` worktree，方向是对的，但它依赖预发布源码和本地依赖覆盖。此前启动已经能加载 NVFP4 权重，但完整生成请求仍未在硬超时内完成，所以当前 profile 继续保持 experimental 是正确的。

## 何时可以改称正式支持

满足以下条件后再改名更稳妥：

1. PR #59635 合入 `main`。
2. 新的 SGLang release 或官方稳定安装路径包含这些 1.5 专用改动。
3. 本机使用该 release 或对应官方稳定镜像完成文本、工具调用和至少一项视觉请求。
4. NVFP4 + DFlash2 在本机完成一次端到端正确性和恢复测试。
