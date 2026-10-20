#!/usr/bin/env python3
"""`ctx_plan.py` 的回归网：离线矩阵必须和 sync 用同一套算法。

矩阵的全部价值在于"切过去之前就知道会变成什么"，所以：
  · 目标值必须等于 ctx_sync.target_window 的结果（不是另算一遍）
  · 越界计数必须按「窗口 + 输出预留 > 服务端」算（和 check 的判定线一致）
  · profile 读不到窗口键时，如实显示 —，不能假装 0
"""
import sys
from pathlib import Path

MODEL_DEPLOY = Path(__file__).resolve().parents[1] / "model-deploy"
if str(MODEL_DEPLOY) not in sys.path:
    sys.path.insert(0, str(MODEL_DEPLOY))

import ctx_check as cc          # noqa: E402
import ctx_plan as cpl          # noqa: E402
import ctx_profiles as cp       # noqa: E402
import ctx_sync as cs           # noqa: E402


def reading(agent, window, output=32_768):
    return cc.Reading(agent, agent, Path(f"/tmp/{agent}"),
                      window=window, output=output)


def profile(pid, ctx, cap=cc.INTERACTIVE_CAP, source="default"):
    return cp.Profile(pid, Path(f"/tmp/{pid}.yaml"), "sglang",
                      server_ctx=ctx, agent_cap=cap, cap_source=source)


class TestBuild:

    def test_target_matches_sync_algorithm(self):
        rows = cpl.build({"a": profile("a", 262_144)}, [reading("grok", 200_000)])
        assert rows[0]["targets"]["grok"] == cs.target_window(262_144, 32_768)

    def test_over_counts_current_config_against_that_profile(self):
        rows = cpl.build(
            {"big": profile("big", 1_048_576), "small": profile("small", 200_000)},
            [reading("grok", 200_000)])
        by = {r["profile"].id: r for r in rows}
        assert by["big"]["over"] == []           # 232K < 1M
        assert by["small"]["over"] == ["grok"]   # 232K > 200K ⇒ 切过去就 400

    def test_sorted_by_window_desc(self):
        rows = cpl.build({"s": profile("s", 131_072), "b": profile("b", 1_048_576)},
                         [reading("grok", 1_000)])
        assert [r["profile"].id for r in rows] == ["b", "s"]

    def test_unknown_window_is_not_faked(self):
        rows = cpl.build({"x": profile("x", None)}, [reading("grok", 200_000)])
        assert rows[0]["targets"]["grok"] is None
        assert rows[0]["over"] == []

    def test_cap_is_respected(self):
        rows = cpl.build({"a": profile("a", 1_048_576, cap=131_072, source="yaml")},
                         [reading("grok", 100_000)])
        assert rows[0]["targets"]["grok"] == 131_072

    def test_per_agent_output_reserve_shows_up(self):
        rows = cpl.build({"a": profile("a", 262_144)},
                         [reading("grok", 200_000), reading("jcode", 200_000, 8_192)])
        assert rows[0]["targets"]["jcode"] != rows[0]["targets"]["grok"]


class TestRender:

    def test_table_mentions_every_profile(self):
        rows = cpl.build({"alpha": profile("alpha", 262_144),
                          "beta": profile("beta", 1_048_576)},
                         [reading("grok", 200_000)])
        out = cpl.render(rows, [reading("grok", 200_000)])
        assert "alpha" in out and "beta" in out
        assert "196,608" in out and "262,144" in out

    def test_marks_running_profile(self):
        rows = cpl.build({"a": profile("a", 262_144)}, [reading("grok", 1)], running="a")
        assert "正在跑" in cpl.render(rows, [reading("grok", 1)])

    def test_overflow_column(self):
        rows = cpl.build({"a": profile("a", 131_072)}, [reading("grok", 200_000)])
        assert "1/1" in cpl.render(rows, [reading("grok", 200_000)])


class TestMain:

    def test_offline_on_real_profiles(self, tmp_path):
        # 用真实 models/（不联网）：能出表就算过
        rc = cpl.main(["--home", str(tmp_path)])
        assert rc == 0
