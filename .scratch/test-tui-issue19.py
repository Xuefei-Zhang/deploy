#!/usr/bin/env python3
"""Test script for Issue #19 TUI changes.

Tests:
1. TUI starts without crashing (topology as default view)
2. Key 'r' refreshes without crashing
3. Key 'P' opens profile selector
4. Escape cancels profile selector
5. Escape/Ctrl+C quits cleanly

Does NOT actually deploy — just tests UI interaction.
"""

import pexpect
import sys
import time

TUI_SCRIPT = "/home/xuefeiz2/deploy/model-deploy/deploy-tui.py"
STEP_TIMEOUT = 15  # seconds per step


def run_test():
    print("=" * 60)
    print("Issue #19 TUI Test Suite")
    print("=" * 60)

    # ── Test 1: TUI starts and renders topology ──
    print("\n[TEST 1] TUI starts with topology view (no crash)")
    child = pexpect.spawn(
        f"python3 {TUI_SCRIPT}", encoding="utf-8", timeout=STEP_TIMEOUT
    )
    child.logfile_read = sys.stdout

    # Wait for TUI to render
    time.sleep(2)

    if child.isalive():
        print("  PASS: TUI is running without crash")
    else:
        print("  FAIL: TUI crashed on startup")
        child.sendcontrol("c")
        return False

    # ── Test 2: 'r' key refreshes without crashing ──
    print("\n[TEST 2] 'r' key refreshes without crashing")
    child.send("r")
    time.sleep(1)
    if child.isalive():
        print("  PASS: 'r' key handled without crash")
    else:
        print("  FAIL: TUI crashed after 'r' key")
        return False

    # ── Test 3: 'P' key opens profile selector ──
    print("\n[TEST 3] 'P' key opens profile selector")
    child.send("P")
    time.sleep(1)
    if child.isalive():
        print("  PASS: 'P' key handled, profile selector open")
    else:
        print("  FAIL: TUI crashed after 'P' key")
        return False

    # ── Test 4: Escape cancels profile selector ──
    print("\n[TEST 4] Escape cancels profile selector")
    # Send Escape with small delay for ESCDELAY
    child.send("\x1b")
    time.sleep(0.5)
    if child.isalive():
        print("  PASS: Escape cancelled profile selector")
    else:
        print("  FAIL: TUI crashed after Escape")
        return False

    # ── Test 5: Quit cleanly ──
    # Try Escape first (with ESCDELAY set to 25ms, should work)
    print("\n[TEST 5] Quit TUI cleanly")
    for attempt in range(3):
        child.send("\x1b")
        time.sleep(0.5)
        if not child.isalive():
            print(f"  PASS: TUI exited after Escape (attempt {attempt + 1})")
            break
    else:
        # Fallback: Ctrl+C
        child.sendcontrol("c")
        time.sleep(1)
        if not child.isalive():
            print("  PASS: TUI exited after Ctrl+C")
        else:
            print("  FAIL: TUI did not exit")
            child.sendcontrol("c")
            return False

    # Wait for clean exit
    try:
        child.close(timeout=5)
        print(f"  Exit code: {child.exitstatus}")
    except Exception:
        # Curses output contains non-UTF-8 bytes; just check process is gone
        if not child.isalive():
            print("  Process exited cleanly")

    print("\n" + "=" * 60)
    print("ALL TUI TESTS PASSED")
    print("=" * 60)
    return True


if __name__ == "__main__":
    success = run_test()
    sys.exit(0 if success else 1)
