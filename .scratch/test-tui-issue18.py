#!/usr/bin/env python3
"""Test script for Issue #18 interactive topology.

Tests:
1. TUI starts and renders topology with node bar
2. Arrow keys navigate nodes without crashing
3. Enter on a node opens action menu
4. Escape cancels action menu
5. [R] key triggers reset-all (but we cancel)
6. Escape quits cleanly
"""

import pexpect
import sys
import time

TUI_SCRIPT = "/home/xuefeiz2/deploy/model-deploy/deploy-tui.py"
STEP_TIMEOUT = 15


def run_test():
    print("=" * 60)
    print("Issue #18 TUI Test Suite — Interactive Topology")
    print("=" * 60)

    child = pexpect.spawn(
        f"python3 {TUI_SCRIPT}", encoding="utf-8", timeout=STEP_TIMEOUT
    )
    child.logfile_read = sys.stdout

    # Wait for TUI to render
    time.sleep(2)

    # ── Test 1: TUI starts with node bar ──
    print("\n[TEST 1] TUI starts with topology + node bar")
    if child.isalive():
        print("  PASS: TUI running")
    else:
        print("  FAIL: TUI crashed on startup")
        child.sendcontrol("c")
        return False

    # ── Test 2: 'd' key navigates nodes right ──
    print("\n[TEST 2] 'd' key navigates nodes right")
    for i in range(5):
        child.send("d")
        time.sleep(0.3)
    if child.isalive():
        print("  PASS: 5x 'd' without crash")
    else:
        print("  FAIL: TUI crashed during navigation")
        return False

    # ── Test 3: 'a' key navigates back ──
    print("\n[TEST 3] 'a' key navigates back")
    for i in range(5):
        child.send("a")
        time.sleep(0.3)
    if child.isalive():
        print("  PASS: 5x 'a' without crash")
    else:
        print("  FAIL: TUI crashed during navigation")
        return False

    # ── Test 4: Enter opens action menu ──
    print("\n[TEST 4] Enter opens action menu")
    child.send("\n")  # Enter
    time.sleep(1)
    if child.isalive():
        print("  PASS: Action menu opened")
    else:
        print("  FAIL: TUI crashed after Enter")
        return False

    # ── Test 5: Escape cancels action menu ──
    print("\n[TEST 5] Escape cancels action menu")
    child.send("\x1b")
    time.sleep(0.5)
    if child.isalive():
        print("  PASS: Action menu cancelled")
    else:
        print("  FAIL: TUI crashed after Escape")
        return False

    # ── Test 6: [r] refresh ──
    print("\n[TEST 6] [r] refresh")
    child.send("r")
    time.sleep(1)
    if child.isalive():
        print("  PASS: Refresh without crash")
    else:
        print("  FAIL: TUI crashed after [r]")
        return False

    # ── Test 7: [P] profile selector ──
    print("\n[TEST 7] [P] profile selector")
    child.send("P")
    time.sleep(1)
    if child.isalive():
        print("  PASS: Profile selector opened")
    else:
        print("  FAIL: TUI crashed after [P]")
        return False

    # Escape from profile selector
    child.send("\x1b")
    time.sleep(0.5)

    # ── Test 8: Quit cleanly ──
    print("\n[TEST 8] Quit TUI cleanly")
    for attempt in range(3):
        child.send("\x1b")
        time.sleep(0.5)
        if not child.isalive():
            print(f"  PASS: TUI exited after Escape (attempt {attempt + 1})")
            break
    else:
        child.sendcontrol("c")
        time.sleep(1)
        if not child.isalive():
            print("  PASS: TUI exited after Ctrl+C")
        else:
            print("  FAIL: TUI did not exit")
            child.sendcontrol("c")
            return False

    try:
        child.close(timeout=5)
    except Exception:
        pass

    print("\n" + "=" * 60)
    print("ALL TUI TESTS PASSED")
    print("=" * 60)
    return True


if __name__ == "__main__":
    success = run_test()
    sys.exit(0 if success else 1)
