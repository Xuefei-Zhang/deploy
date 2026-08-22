# Deploy-TUI — archived topology-feature notes (dead comments removed from model-deploy/deploy-tui.py)

_Extracted from deploy-tui.py lines 1672-1821 (2026-07-07 refactor). Was a commented-out test_
_topology.py + a stale changelog pasted at the bottom of the source file._

# ==============================================================================
# TOPOLOGY FEATURE — TEST CODE (commit: 2025-07-20)
#
# Save as test_topology.py and run: python3 test_topology.py
#
# import sys
# sys.path.insert(0, 'model-deploy')
# exec(open('model-deploy/deploy-tui.py').read().split('if __name__')[0])
#
# print('='*60)
# print('TOPOLOGY FEATURE TEST SUITE')
# print('='*60)
#
# # Test 1: HTTP health check - basic endpoint
# print('\n[TEST 1] check_http_health - basic endpoint')
# ok, data, err = check_http_health('http://localhost:9070/v1/models')
# assert ok == True, f'Expected ok=True, got {ok}'
# assert data is not None, 'Expected data dict'
# print(f'  PASS: vLLM /v1/models reachable')
#
# # Test 2: HTTP health check - auth header
# print('\n[TEST 2] check_http_health - auth header')
# ok, data, err = check_http_health('http://localhost:15721/health', headers=LITELLM_HEADERS)
# assert ok == True
# print(f'  PASS: LiteLLM /health with auth')
#
# # Test 3: check_agent_status
# print('\n[TEST 3] check_agent_status')
# a = check_agent_status('Claude Code', 'claude --dangerously-skip-permissions', '/home/xuefeiz2/.local/bin/claude')
# assert 'name' in a and 'running' in a and 'installed' in a
# print(f'  PASS: Claude Code running={a["running"]}')
#
# # Test 4: check_litellm_health
# print('\n[TEST 4] check_litellm_health')
# ll = check_litellm_health()
# assert ll['ok'] == True and len(ll['models']) > 0
# print(f'  PASS: LiteLLM ok={ll["ok"]}, models={ll["models"]}')
#
# # Test 5: check_vllm_health
# print('\n[TEST 5] check_vllm_health')
# vv = check_vllm_health()
# assert vv['ok'] == True and 'vLLM serving' in vv['detail']
# print(f'  PASS: vLLM ok={vv["ok"]}, detail={vv["detail"]}')
#
# # Test 6: check_cc_switch_proxy
# print('\n[TEST 6] check_cc_switch_proxy')
# cs = check_cc_switch_proxy()
# assert cs['ok'] == True and 'PID' in cs['detail']
# print(f'  PASS: cc-switch ok={cs["ok"]}, detail={cs["detail"]}')
#
# # Test 7: gather_topology
# print('\n[TEST 7] gather_topology')
# t = gather_topology()
# assert t['chain_ok'] == True
# assert len(t['agents']) == 4
# print(f'  PASS: topology complete, chain_ok={t["chain_ok"]}')
#
# print('\n' + '='*60)
# print('ALL TESTS PASSED')
# print('='*60)
#
# ==============================================================================
# TOPOLOGY FEATURE — MARKDOWN ANALYSIS REPORT
#
# # Deploy-TUI Topology View Feature - Analysis Report
#
# ## Overview
#
# Added a real-time topology view to deploy-tui.py that visualizes the complete
# proxy chain: Agents -> LiteLLM (:15721) -> vLLM Backend (:9070).
#
# ## Architecture
#
#   [Agents Layer]
#     Claude Code (Me) | OpenCode | Grok | Claude Code 3
#           |              |        |          |
#           └──────────────┴────────┴──────────┘
#                        |
#   [Proxy Layer :15721] |
#     LiteLLM Proxy      |
#     cc-switch Proxy    |
#                        |
#   [Inference Backend]  |
#     vLLM (:9070)       |
#
# ## Components
#
# ### Agent Layer (4 Agents Monitored)
#
# - Claude Code (Me): pgrep=`claude --dangerously-skip-permissions`, binary=~/.local/bin/claude
# - OpenCode: pgrep=`opencode`, binary=~/.bun/bin/opencode
# - Grok: pgrep=`xai-grok-pager`, binary=N/A (alias)
# - Claude Code 3: pgrep=`claude.*--continue`, binary=~/.local/bin/claude
#
# ### Proxy Layer (:15721)
# - LiteLLM - Serves on port 15721, health-checked via /health (auth required)
# - cc-switch - Proxy logic running as part of the LiteLLM process
#
# ### Inference Backend (:9070)
# - vLLM - Serves models on port 9070, health-checked via /v1/models
#
# ## Health Check Functions
#
# - check_http_health(url, timeout, headers) -> (ok, data, error)
# - check_agent_status(name, pgrep, binary) -> {name, installed, running, pid, detail}
# - check_litellm_health() -> {ok, detail, models, error}
# - check_vllm_health() -> {ok, detail, models, error}
# - check_cc_switch_proxy() -> {ok, detail, error}
# - gather_topology() -> complete topology dict
#
# ## Interaction
#
# - Press S (Shift+s) to show topology view
# - Press Esc, S, or q to return to main view
# - Topology renders with color coding:
#   - Green (OK) - component healthy
#   - Red (FAIL) - component unhealthy
#   - Yellow (idle) - component idle/off
#
# ## Test Results (2025-07-20)
#
# All 8 tests passed:
# 1. HTTP health check - vLLM /v1/models reachable
# 2. HTTP health check - LiteLLM /health with auth
# 3. Agent status detection (Claude Code, OpenCode)
# 4. LiteLLM health check - models detected
# 5. vLLM health check - model name in detail string
# 6. cc-switch proxy detection - PID verified
# 7. Full topology gather - chain_ok=True
# 8. Render topology - 5 key sections generated
#
# ## File Changes
#
# - model-deploy/deploy-tui.py:
#   - Added import json, urllib.request, urllib.error
#   - Added constants: LITELLM_PORT, VLLM_PORT, LITELLM_API_KEY, LITELLM_HEADERS, AGENTS
#   - Added functions: check_http_health, check_agent_status, check_litellm_health,
#     check_vllm_health, check_cc_switch_proxy, gather_topology, render_topology
#   - Updated footer to include [S] topology
#   - Added S key handler in main loop
#   - Fixed stop_profile timeout handling (60s + force-kill fallback)
#   - Fixed endwin() double-call issue
#
# ## Notes
#
# - cc-switch-proxy runs as part of the LiteLLM process on port 15721 (not standalone)
# - LiteLLM /health requires Bearer sk-litellm-proxy auth header
# - Agent detection uses pgrep patterns; binary path check for installed status
# - Topology renders within curses window (no endwin needed)
# ==============================================================================
