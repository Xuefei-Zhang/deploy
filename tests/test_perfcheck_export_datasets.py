"""perfcheck.export_datasets / sitecustomize-longctx 纯单元测试 —— 全程离线。

运行： python3 -m pytest tests/test_perfcheck_export_datasets.py -v

覆盖（对应派工单 T2/T4 验收）：
  * 导出默认保留冻结 token 数（JSONL 转义 ≠ newlines→空格 的 token 漂移）
  * flatten opt-in 时 manifest 记录两个数并显式告警（不许冒充）
  * fork 身份（text_sha256 / 源 token 数）进 manifest
  * sitecustomize 垫片：默认 read_bufsize 被放大（补偿 vllm#39963）、
    显式更大值不被改小、幂等
"""

import importlib.util
import json
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "scripts"))

from perfcheck import export_datasets as EX   # noqa: E402
from perfcheck import bench_serve as B        # noqa: E402
from perfcheck import fixtures as FX          # noqa: E402

SHIM_FILE = os.path.join(B.shim_dir(), "sitecustomize.py")


@pytest.fixture
def fake_fixture(tmp_path, monkeypatch):
    """一份假冻结 fixture（text + manifest），避开真 170K 语料的体积。"""
    d = tmp_path / "fixtures"
    d.mkdir()
    text = ("项目文档正文。\n" * 50) + "中间段落。\n" + ("更多正文。\n" * 50)
    (d / "ctx170k.txt").write_text(text, encoding="utf-8")
    import hashlib
    (d / "ctx170k.manifest.json").write_text(json.dumps(
        {"token_count": 4242, "token_count_verified": True,
         "text_sha256": hashlib.sha256(text.encode()).hexdigest()}),
        encoding="utf-8")

    def fake_load(name="ctx170k", out_dir=None):
        return {"name": name, "text": text,
                "manifest": {"token_count": 4242, "token_count_verified": True},
                "sha256": hashlib.sha256(text.encode()).hexdigest()}
    monkeypatch.setattr(EX.FX, "load", fake_load)
    return text


def verify_offline(expected=4242):
    return lambda text, model, port=9070: {
        "verified": True, "token_count": expected, "method": "offline-test"}


# ───────────────────────── T2 导出器 ─────────────────────────

class TestExport:
    def test_default_export_preserves_token_count(self, fake_fixture, tmp_path):
        """默认导出（保留原换行）回读 token 数必须 = 冻结源（T2 DoD）。

        newlines→空格会掉 2.4% token（2026-10-14 实测 167694→163588），
        所以默认路径**不折叠**，靠 json.dumps 转义保持 JSONL 合法。
        """
        man = EX.export_fixture(out_dir=str(tmp_path / "out"),
                                 verify_fn=verify_offline(4242))
        acc = man["accounting"]
        assert acc["flatten_newlines"] is False
        assert acc["exported_token_count"] == 4242 == acc["source_token_count"]
        assert acc["token_count_delta"] == 0
        assert "WARNING" not in acc

    def test_jsonl_is_one_line_per_row(self, fake_fixture, tmp_path):
        man = EX.export_fixture(out_dir=str(tmp_path / "out"))
        with open(man["jsonl_path"], encoding="utf-8") as f:
            lines = f.read().splitlines()
        assert len(lines) == 1                       # copies=1
        row = json.loads(lines[0])                   # 每行独立合法 JSON
        assert row["prompt"] == fake_fixture
        assert "output_tokens" not in row

    def test_copies_and_output_tokens(self, fake_fixture, tmp_path):
        man = EX.export_fixture(out_dir=str(tmp_path / "out"), copies=3,
                                output_tokens=128, verify=False)
        with open(man["jsonl_path"], encoding="utf-8") as f:
            rows = [json.loads(x) for x in f if x.strip()]
        assert len(rows) == 3 and all(r["output_tokens"] == 128 for r in rows)

    def test_flatten_records_delta_and_warns(self, fake_fixture, tmp_path):
        """flatten 是显式 opt-in，且两个 token 数都必须留在 manifest 里。"""
        man = EX.export_fixture(out_dir=str(tmp_path / "out"),
                                flatten_newlines=True,
                                verify_fn=verify_offline(4000))
        acc = man["accounting"]
        assert acc["flatten_newlines"] is True
        assert acc["source_token_count"] == 4242
        assert acc["exported_token_count"] == 4000
        assert acc["token_count_delta"] == -242
        assert "WARNING" in acc and "4242" in acc["WARNING"]

    def test_manifest_records_fork_identity(self, fake_fixture, tmp_path):
        man = EX.export_fixture(out_dir=str(tmp_path / "out"))
        fork = man["fork_from"]
        assert fork["fixture"] == "ctx170k"
        assert fork["source_token_count"] == 4242
        assert fork["text_sha256"] == man["prompt_sha256"]  # 默认不折叠 → 同文同哈希
        import hashlib
        assert hashlib.sha256(fake_fixture.encode()).hexdigest() == fork["text_sha256"]

    def test_load_export_roundtrip(self, fake_fixture, tmp_path):
        EX.export_fixture(out_dir=str(tmp_path / "out"))
        got = EX.load_export(out_dir=str(tmp_path / "out"))
        assert len(got["rows"]) == 1
        assert got["rows"][0]["prompt"] == fake_fixture
        assert got["manifest"]["format"].startswith("jsonl")

    def test_load_missing_raises(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            EX.load_export(out_dir=str(tmp_path / "nope"))


# ─────────────────── T4 sitecustomize 垫片 ───────────────────

def _load_shim(monkeypatch):
    """把 shim 当 sitecustomize 加载一次（aiohttp 用 stub 替身，全离线）。"""
    class FakeClientSession:
        def __init__(self, *a, read_bufsize=2**16, **kw):
            self.read_bufsize = read_bufsize

    fake = types.ModuleType("aiohttp")
    fake.ClientSession = FakeClientSession
    monkeypatch.setitem(sys.modules, "aiohttp", fake)
    spec = importlib.util.spec_from_file_location("sitecustomize", SHIM_FILE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return FakeClientSession


class TestSiteCustomize:
    def test_default_read_bufsize_gets_enlarged(self, monkeypatch):
        """vllm#39963：默认 64KB 在 50K+ ctx 高并发下是客户端伪影源。"""
        Fake = _load_shim(monkeypatch)
        s = Fake()
        assert s.read_bufsize == 16 * 1024 * 1024

    def test_explicit_larger_value_respected(self, monkeypatch):
        Fake = _load_shim(monkeypatch)
        s = Fake(read_bufsize=32 * 1024 * 1024)
        assert s.read_bufsize == 32 * 1024 * 1024

    def test_shim_is_idempotent(self, monkeypatch):
        """双 import 不该二次包装（sitecustomize 可能被多次触发）。"""
        Fake = _load_shim(monkeypatch)
        first = Fake.__init__
        spec = importlib.util.spec_from_file_location("sitecustomize", SHIM_FILE)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert Fake.__init__ is first

    def test_bench_env_points_at_shim_dir(self):
        env = B.bench_env(long_ctx_shim=True)
        assert env["PYTHONPATH"].split(os.pathsep)[0] == B.shim_dir()
        assert os.path.isfile(os.path.join(B.shim_dir(), "sitecustomize.py"))
