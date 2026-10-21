"""嵌入冒烟脚本的契约测试 —— 绝大部分离线（起个假后端就能测），另有一段活体。

分两层：
  · **离线**：证明 `scripts/embed-smoke.py` 的判定**会失败**。一个只会打印
    PASS 的冒烟脚本比没有还糟 —— 它给的是假信心（AGENTS.md 里「全绿但坏」
    那类事故的通用形态）。所以这里用假后端构造三种坏法，断言它必须抓到：
      1. 服务端口没人听        → exit 3（NO-DATA，绝不算通过）
      2. 维度与 profile 不符    → exit 1
      3. 向量正确维度但全一样   → exit 1（语义排序判据）
    并用「把 profile 的 embedding_dim 改掉」证明维度不是写死的魔数。

  · **活体**：9075 在跑时，把真正的冒烟跑一遍（GPU 上真算）。没在跑就 skip ——
    它不参与 CI 的离线回归，但部署后跑一次测试就能顺带验证嵌入链路。

运行： python3 -m pytest tests/test_embedding_smoke.py -v
"""

import importlib.util
import json
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS_DIR)
SMOKE_PATH = os.path.join(ROOT, "scripts", "embed-smoke.py")
MODELS_DIR = os.path.join(ROOT, "model-deploy", "models")
EMBED_ID = "sglang-coder390-embed-prod"


def _load_smoke():
    spec = importlib.util.spec_from_file_location("embed_smoke", SMOKE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


smoke = _load_smoke()


# ──────────────────── 假后端 ────────────────────


class FakeEmbeddingBackend:
    """最小可用的 SGLang 兼容假后端。

    mode:
      · "identical" —— 所有输入返回同一个向量（维度对，但不真在算语义）
      · "wrongdim"  —— 返回 8 维
    """

    def __init__(self, mode="identical", dim=4096):
        self.mode = mode
        self.dim = dim
        self.requests = []
        backend = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):  # 静音
                pass

            def _send(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path.endswith("/v1/models"):
                    return self._send(200, {"object": "list", "data": [
                        {"id": "qwen3-embedding-8b", "object": "model"}]})
                self._send(404, {"error": "not found"})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                req = json.loads(self.rfile.read(n) or b"{}")
                backend.requests.append(req)
                texts = req.get("input")
                if isinstance(texts, str):
                    texts = [texts]
                texts = texts or [""]
                if backend.mode == "wrongdim":
                    vec = [0.5] * 8
                    data = [{"object": "embedding", "index": i, "embedding": vec}
                            for i in range(len(texts))]
                else:
                    base = [((i % 7) - 3) / 10.0 for i in range(backend.dim)]
                    data = [{"object": "embedding", "index": i, "embedding": base}
                            for i in range(len(texts))]
                self._send(200, {
                    "object": "list", "model": req.get("model"), "data": data,
                    "usage": {"prompt_tokens": sum(len(t) for t in texts) or 1,
                              "total_tokens": sum(len(t) for t in texts) or 1},
                })

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def backend():
    made = []

    def make(mode="identical", dim=4096):
        b = FakeEmbeddingBackend(mode=mode, dim=dim)
        made.append(b)
        return b

    yield make
    for b in made:
        b.close()


def _run(capsys, *argv):
    code = smoke.main(list(argv))
    out = capsys.readouterr().out
    return code, out


# ──────────────────── 契约本身的守卫 ────────────────────


class TestContract:
    def test_exit_codes_are_documented(self):
        doc = smoke.__doc__
        for token in ("0", "1", "3"):
            assert token in doc
        assert "绝不报通过" in doc or "NO-DATA" in doc or "不出结论" in doc

    def test_proxy_port_derived_not_magic(self):
        """端口事实源是 deploy-lib/litellm-register.sh，不是脚本里的常量。"""
        text = open(os.path.join(ROOT, "deploy-lib", "litellm-register.sh")).read()
        m = re.search(r"^LITELLM_PORT=(\d+)", text, re.M)
        assert m, "litellm-register.sh 里找不到 LITELLM_PORT"
        assert smoke.proxy_port() == int(m.group(1))

    def test_proxy_key_derived_from_generated_config(self):
        cfg_path = os.path.join(ROOT, "proxy-switch", "litellm-proxy-config.yaml")
        if not os.path.exists(cfg_path):
            pytest.skip("no generated proxy config")
        key = yaml.safe_load(open(cfg_path))["general_settings"]["master_key"]
        assert smoke.proxy_key() == key

    def test_profile_dim_is_declared(self):
        prof = yaml.safe_load(open(os.path.join(MODELS_DIR, f"{EMBED_ID}.yaml")))
        assert isinstance(prof["model"].get("embedding_dim"), int)

    def test_pool_comes_from_profile_sglang_block(self):
        """KV 池（= 单请求硬上限）必须从 profile 派生，不能写死。"""
        prof = yaml.safe_load(open(os.path.join(MODELS_DIR, f"{EMBED_ID}.yaml")))
        pool = prof["sglang"]["max_total_tokens"]
        assert smoke.embedding_profiles()[0]["pool"] == pool

    def test_ceiling_probe_is_opt_in(self, capsys, backend):
        """默认跑不该包含「超池挂住」那段（否则每次冒烟都白等一个超时）。"""
        b = backend(mode="identical")
        code, out = _run(capsys, "--direct-only", "--direct-url", b.url,
                         "--concurrency", "1")
        assert "超池探针" not in out
        assert code == smoke.EXIT_FAIL  # 假后端本来就该失败

    def test_cache_hit_speed_is_flagged_not_fatal(self, capsys, backend):
        """假后端是瞬时的 ⇒ 大块速度必然 >10 万 tok/s ⇒ 必须打「疑似缓存」的警告。"""
        b = backend(mode="identical")
        code, out = _run(capsys, "--direct-only", "--direct-url", b.url,
                         "--concurrency", "1")
        assert "疑似缓存命中" in out or "不像命中前缀缓存" in out
        assert code == smoke.EXIT_FAIL

    def test_json_output_is_pure_json(self, capsys, backend):
        """`--json` 的整个 stdout 必须能一次 json.loads —— 人读的表格行一行都不能漏。

        这条是补的：首版把层标题、「余弦：…」、并发明细写成了无条件 print，
        `| tail -5` 看着没问题，但 `json.load(sys.stdin)` 直接炸（0 号真实事故）。
        """
        b = backend(mode="identical")
        code, out = _run(capsys, "--direct-only", "--direct-url", b.url,
                         "--concurrency", "2", "--json")
        payload = json.loads(out)          # 整段，不是最后一行
        assert payload["verdict"] == "FAIL"
        assert payload["layers"][0]["layer"].startswith("直连")
        assert code == smoke.EXIT_FAIL


# ──────────────────── 它会失败：三种坏法 ────────────────────


class TestCatchesBadBackends:
    def test_nothing_listening_is_no_data_not_pass(self, capsys):
        """服务没跑 ⇒ exit 3。绝不能因为「没查到问题」就报通过。"""
        code, out = _run(capsys,
                         "--direct-url", "http://127.0.0.1:59399",
                         "--proxy-url", "http://127.0.0.1:59398",
                         "--json")
        assert code == smoke.EXIT_NO_DATA
        payload = json.loads(out.strip().splitlines()[-1])
        assert payload["verdict"] == "NO-DATA"
        assert "PASS" not in out

    def test_sidecar_down_but_proxy_up_is_no_data(self, capsys, backend):
        """sidecar 是独立单元：没启动 ≠ 坏了。

        9075 没跑但 15721 还活着时，代理那条路由必然连不上后端。这是「没启动」，
        判定必须是 NO-DATA（exit 3）并提示 `qwen3_embed start`，而不是 FAIL ——
        否则「我今天没开 RAG」会被报成「RAG 坏了」。
        """
        proxy = backend(mode="identical")   # 假装代理活着
        code, out = _run(capsys,
                         "--direct-url", "http://127.0.0.1:59399",  # sidecar 没跑
                         "--proxy-url", proxy.url,
                         "--json")
        assert code == smoke.EXIT_NO_DATA, out
        payload = json.loads(out)
        assert payload["verdict"] == "NO-DATA"
        assert "9075" in payload["reason"]

    def test_no_data_hint_tells_you_how_to_start(self, capsys, backend):
        proxy = backend(mode="identical")
        code, out = _run(capsys,
                         "--direct-url", "http://127.0.0.1:59399",
                         "--proxy-url", proxy.url)
        assert code == smoke.EXIT_NO_DATA
        assert "qwen3_embed start" in out

    def test_wrong_dimension_fails(self, capsys, backend):
        b = backend(mode="wrongdim")
        code, out = _run(capsys, "--direct-only", "--direct-url", b.url,
                         "--concurrency", "1")
        assert code == smoke.EXIT_FAIL
        assert "维度" in out

    def test_identical_vectors_fail_semantic_checks(self, capsys, backend):
        """维度对、token 也算了，但所有输入同一个向量 —— 必须抓到。"""
        b = backend(mode="identical")
        code, out = _run(capsys, "--direct-only", "--direct-url", b.url,
                         "--concurrency", "1")
        assert code == smoke.EXIT_FAIL
        assert "同义 > 相关" in out

    def test_dim_comes_from_profile_not_hardcoded(self, capsys, backend, monkeypatch, tmp_path):
        """把 profile 的 embedding_dim 改成 1234，假后端返回 4096 ⇒ 必须按 1234 判失败。"""
        b = backend(mode="identical", dim=4096)
        d = tmp_path / "models"
        d.mkdir()
        prof = yaml.safe_load(open(os.path.join(MODELS_DIR, f"{EMBED_ID}.yaml")))
        prof["model"]["embedding_dim"] = 1234
        (d / f"{EMBED_ID}.yaml").write_text(yaml.safe_dump(prof, allow_unicode=True))
        monkeypatch.setattr(smoke, "MODELS_DIR", d)

        code, out = _run(capsys, "--direct-only", "--direct-url", b.url,
                         "--concurrency", "1")
        assert code == smoke.EXIT_FAIL
        assert "1234" in out, "维度应当来自 profile 的 embedding_dim"

    def test_no_embedding_profile_is_no_data(self, capsys, monkeypatch, tmp_path):
        monkeypatch.setattr(smoke, "MODELS_DIR", tmp_path / "empty")
        code, out = _run(capsys, "--direct-only")
        assert code == smoke.EXIT_NO_DATA


# ──────────────────── 接线：CLI 与链路 wrapper ────────────────────


class TestWiring:
    """工具写好了但没人接得上 = 没人用。这两处入口必须指向唯一实现。"""

    def test_deploy_cli_delegates_to_the_smoke_script(self):
        src = open(os.path.join(ROOT, "model-deploy", "deploy")).read()
        assert "embed-smoke.py" in src
        assert 'add_parser("embed"' in src
        assert 'args.command == "embed"' in src

    def test_chain_wrapper_has_embed_test(self):
        src = open(os.path.join(ROOT, "sglang-coder390-mixed-prod",
                                "sglang_coder390_mixed")).read()
        assert "embed-test)" in src
        assert "embed-smoke.py" in src

    def test_deploy_cli_embed_test_help_runs(self):
        import subprocess
        out = subprocess.run(
            ["python3", os.path.join(ROOT, "model-deploy", "deploy"),
             "embed", "test", "--help"],
            capture_output=True, text=True, timeout=120)
        assert out.returncode == 0, out.stderr
        assert "concurrency" in out.stdout


# ──────────────────── 活体（9075 在跑才跑）────────────────────


def _embed_live():
    import urllib.request
    try:
        with urllib.request.urlopen("http://127.0.0.1:9075/v1/models", timeout=3) as r:
            return r.status == 200
    except Exception:
        return False


@pytest.mark.skipif(not _embed_live(), reason="9075 没在跑（GPU 活体冒烟）")
class TestLive:
    def test_live_smoke_passes(self, capsys):
        """真在 GPU 上算一遍：维度/语义排序/检索 top-1/代理路由全过。"""
        argv = []
        if _proxy_live():
            argv = []
        else:
            argv = ["--direct-only"]
        code, out = _run(capsys, *argv)
        assert code == smoke.EXIT_PASS, out


def _proxy_live():
    import urllib.request
    try:
        with urllib.request.urlopen("http://127.0.0.1:15721/v1/models", timeout=3) as r:
            return r.status == 200
    except Exception:
        return False
