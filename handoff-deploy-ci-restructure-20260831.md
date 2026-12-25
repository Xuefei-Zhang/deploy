# Handoff — deploy project: CI restructure (paused mid-surgery) + root disk 100% full

- **Date:** 2026-08-31 · **Machine:** xuefeiz2-server (Ubuntu 24.04, Arrow Lake, RTX PRO 6000 Blackwell)
- **Cwd of source session:** `/home/xuefeiz2/deploy` (session `e5148373-98fe-4dc9-86a0-44d4897b823c`)
- **Two workstreams:** (A) CI restructure + glossary — paused mid-surgery, all state verified and consistent; (B) root disk at 100% — diagnosed, no runaway file, cleanup is a user decision.

---

## Safety-critical rules (DO NOT violate)

1. **Never touch vLLM.** No start/stop/restart/kill. Serves port 9070, served name `Qwen3.6-27B-FP8` (weights = `Qwen3.8-27B-FP8`). Boot: `vllm-qwen38-fp8.service` → `~/deploy/qwen38-fp8-prod/start.sh` (legacy `vllm-prod/` + `vllm-fp8.service` are disabled). `--attention-backend TRITON_ATTN` — never install flash-attn.
2. **Frozen worktree:** `/home/xuefeiz2/deploy-refactor` (branch `refactor/deploy-2026` @ `af3deac`) — frozen, do not use.
3. **Frozen/skipped areas** (per project memory `deploy-project-frozen-areas.md`): NVFP4, DeepSeek, vLLM next/nightly. Untracked nvfp4 files in the repo — leave untouched.
4. **GitHub workflows:** `demo-hello.yml` (id 320795645) must stay active/untouched. `daily-triage.yml` (id 318200463) is pre-existing `disabled_manually` — leave it.
5. **git push to GitHub** requires proxy env unset: `env -u HTTPS_PROXY -u HTTP_PROXY -u https_proxy -u http_proxy git push ...`

---

## Workstream A — CI restructure (resume point)

### Verified current state (all checked 2026-08-30/31)

| Item | State |
|---|---|
| Tag `pre-ci-refactor` | → `06d4b1b88709a1a83fa8f96a828bb525232d1cb8`, **pushed** ✓ |
| `stash@{0}` | `ci-refactor-glossary` on `fix/issue-11-streaming-break` (contains the new `CONTEXT.md` glossary) ✓ |
| Repo HEAD | `fix/issue-11-streaming-break` @ `bb6dcb4fd930efc1cad633dee5880c5c7c49d3bd` (58 CI-refactor commits) |
| `main` | still @ `06d4b1b` — **not yet fast-forwarded** |
| GitHub workflows to disable | `chain-test.yml` id **316828435**, `e2e-test.yml` id **311272304**, `proxy-ci.yml` id **311272305** — all still `active` |
| Workflow run `wf_0b35de2d-94b` | Halted cleanly at surgery step 3 (fail-safe returned `{failed:'surgery'}`). Phases were: Surgery → Docs∥Code → CIFiles → Ship. Only the surgery agent ran. |

The surgery agent's full report is at:
`/home/xuefeiz2/.claude/projects/-home-xuefeiz2-deploy/e5148373-98fe-4dc9-86a0-44d4897b823c/subagents/workflows/wf_0b35de2d-94b/journal.jsonl`
(its transcript: `agent-a7ca2eb65da738d17.jsonl` in the same dir)

### Blocker: workflow-disable endpoint returns 404

Both `POST .../actions/workflows/{path}/disable` and `POST .../actions/workflows/{numeric_id}/disable` return HTTP 404, while `GET .../actions/workflows` (list) works fine with the same PAT. **Prime suspect: fine-grained gh token with Actions:read only** (fine-grained tokens return 404, not 403, on write endpoints they lack). Diagnose:
1. `gh auth status` — check token type + scopes.
2. If read-only: either user re-auths with Actions:write, or **user disables the 3 workflows manually in the GitHub UI** (Settings → Actions → General → Disabled, or per-workflow pages `github.com/Xuefei-Zhang/deploy/actions/workflows/<name>.yml`).

### Remaining surgery steps (once disable works)

1. Disable the 3 workflows above (by id or UI); verify all 3 `disabled_manually`.
2. `git checkout main && git merge --ff-only fix/issue-11-streaming-break && env -u HTTPS_PROXY -u HTTP_PROXY -u https_proxy -u http_proxy git push origin main` → verify `main` == `bb6dcb4`.
3. `git checkout -b ci-restructure && git stash pop` → verify `CONTEXT.md` glossary restored in working tree.
4. **Re-launch workflow `wf_0b35de2d-94b`**, but first edit its script: replace the Surgery phase agent with a **verify-only idempotent step** (assert: main==bb6dcb4 on origin, HEAD on `ci-restructure`, CONTEXT.md present, 3 workflows disabled; report ok). Then the Docs∥Code → CIFiles → Ship phases run as designed.
   - Script source: persisted scriptPath from the original Workflow tool result (in the session transcript `.../e5148373-....jsonl` — grep `export const meta`), or resume via `Workflow({scriptPath, resumeFromRunId: 'wf_0b35de2d-94b'})` after editing the surgery prompt (edited prompt = cache miss = re-runs; later unchanged phases run live since they never completed).

### Related artifacts (reference, don't duplicate)

- `docs/adr/ADR-008-deploy-refactor-lessons.md` (on main) — 6 root causes driving this restructure
- `docs/project-map.md` — canonical module map
- `docs/deployment.md`, `docs/vllm.md` — rewritten to reference project-map
- Project memory: `~/.claude/projects/-home-xuefeiz2-deploy/memory/`

---

## Workstream B — root disk 100% full

- `/dev/nvme0n1p4` is **one filesystem for `/`, `/home`, `/tmp`** — 1.4T, ~1.3T used, free oscillating **22M–261M** (something small is continuously writing/freeing).
- **No runaway file.** Top consumers (full scan saved at `/home/xuefeiz2/tmpdiag2.txt`):
  - `/home/xuefeiz2/models/` **687G** (production LLM weights — DO NOT TOUCH)
  - `/home/xuefeiz2/3rd/` **280G** (200+ cloned repos)
  - `/usr` 51G · `chromium/` 38G · `.bun` 28G · `.local` 26G · `.codegraph` 24G · `deploy/` 17G · `.cache` 12G · `/var` 12G (incl. journal 2.2G) · `.venv` 11G · `projects/` 11G · `.unsloth` 7.2G
- **Conclusion: full of legitimate user data → meaningful cleanup is a user decision** (which repos/models to prune). Small safe wins only: `journalctl --vacuum-size=1G` (~1-2G), npm/pip/uv cache clean. Ask the user before deleting anything.
- While disk stays at 100%: Bash tool captures (on `/tmp`) may fail with ENOSPC and report "failed" even when the command's side effects succeeded. Workaround that proved reliable: `env -i /bin/sh -c '{ ...; } > /home/xuefeiz2/tmpdiagN.txt 2>&1'` then Read the file. Note `env -i` clears `HOME` → use absolute paths.

---

## Environment quirks learned (cost real time)

- **zsh:** unquoted `===word===` on a command line triggers `=cmd` expansion → `"(eval):1: ==word=== not found"`. Quote such words.
- `git branch -vv` etc. are all fine; only capture writes to the full fs fail.
- My temp files `/home/xuefeiz2/tmpdiag.txt`, `tmpdiag2.txt` are scratch — delete when done.

---

## Suggested skills for the next agent

- **Immediate next steps (disk cleanup + surgery completion): no skill needed** — plain Bash + `Workflow` tool. Do NOT invoke build/test/plan skills for this.
- If the CI restructure lands on main: `code-review` (or `oh-my-claudecode:code-reviewer`) over the new `.github/workflows/` diff; optionally `security-review` for the CI YAML.
- If context runs low again mid-work: `/handoff` (this doc's format).
- If the user asks to prune `~/3rd` (280G) or other repos: no skill — `du` + user decision, one-by-one confirmation.
