# PaddleOCR-VL-1.6 独立部署与 Mac mini 使用手册

> 生成日期: 2026-11-12
> 部署形态: **独立 vLLM 实例**, 不进入 deploy 体系, 不影响生产 Coder 模型
> 服务端: 本机 100.64.62.82 (Tailscale) : 9080
> 客户端: Mac mini (Tailscale 同一 mesh)

---

## 1. 这套东西是什么

- 模型: `PaddlePaddle/PaddleOCR-VL-1.6` (0.9B, BF16, 权重 1.8 GB)
  路径: `/home/xuefeiz2/models/PaddleOCR-VL-1.6`
- 引擎: 独立的 vLLM 0.21.0 进程 (venv: `~/deploy/vllm-prod/.venv`)
- 显存: 只占空闲显存的 ~15% (约 14.7 GB 上限, 实际常驻 3-5 GB),
  生产 sglang Coder (73.8 GB) 完全不受影响
- 接口: 标准 OpenAI Chat Completions 协议 (`/v1/chat/completions`),
  图片以 base64 data-URL 形式塞进 `image_url`
- 与 DeepSeek OCR 的关系: 同样是"图片进、文本出"的 VLM 推理,
  但 PaddleOCR-VL 用任务词区分 6 种模式, 精度更高, 且原生支持
  表格 (HTML 输出) / 公式 (LaTeX 输出) / 印章 / 版面定位

---

## 2. 服务端: 启动 / 停止 / 验证

### 2.1 启动 (一条命令)

```bash
nohup ~/deploy/vllm-prod/.venv/bin/vllm serve /home/xuefeiz2/models/PaddleOCR-VL-1.6 \
  --served-model-name PaddleOCR-VL-1.6 \
  --host 0.0.0.0 \
  --port 9080 \
  --max-model-len 32768 \
  --gpu-memory-utilization 0.15 \
  --limit-mm-per-prompt '{"image": 4}' \
  > /home/xuefeiz2/logs/paddleocr-vllm.log 2>&1 &
```

参数要点:

| 参数 | 值 | 为什么 |
|---|---|---|
| `--gpu-memory-utilization` | 0.15 | 按总显存 97.9 GB 的 15% 划给本实例, 落在空闲的 ~24 GB 里, **绝不挤生产**。千万别用默认 0.9 |
| `--max-model-len` | 32768 | OCR 输入是图+短 prompt, 不需要长上下文, KV cache 占用小 |
| `--limit-mm-per-prompt` | image: 4 | 单次请求最多 4 张图, 防单请求占满显存 |
| `--port` | 9080 | 空闲端口, 不与生产 9070 / litellm 15721 冲突 |

### 2.2 验证启动成功

```bash
# 等日志出现 "Application startup complete" (首次加载约 1-2 分钟)
tail -f /home/xuefeiz2/logs/paddleocr-vllm.log

curl -s http://127.0.0.1:9080/v1/models
# 期望: {"object":"list","data":[{"id":"PaddleOCR-VL-1.6",...}]}
```

### 2.3 停止

```bash
pkill -f "vllm serve /home/xuefeiz2/models/PaddleOCR-VL-1.6"
```

注意: 这是 nohup 裸进程, **机器重启后不会自启**, 需要重新跑 2.1 的命令。
(将来想进 deploy 体系再加 `paddleocr-vl-prod.yaml`, 现在不动。)

---

## 3. Mac mini 端: 用什么软件

**只需要两样: 终端 + Python 3** (不需要装 GUI 软件, 不需要 brew)。

准备 (一次性):

```bash
# Mac 终端里执行
mkdir -p ~/ocr-client && cd ~/ocr-client
pip3 install requests PyMuPDF
# 把第 4 节的 ocr.py 存到 ~/ocr-client/ocr.py
```

- `requests`: 发 HTTP 请求到 vLLM 的 OpenAI 端点
- `PyMuPDF` (import 名 `fitz`): 把 PDF 每一页渲染成 PNG 图片,
  因为 vLLM 的多模态输入只吃图片, 不吃 PDF 字节流

> 如果 Mac 上的 Python 报 pip 权限问题, 用 `pip3 install --user`
> 或者先建个 venv: `python3 -m venv venv && ./venv/bin/pip install requests PyMuPDF`

---

## 4. Mac 端调用脚本 `ocr.py` (完整代码, 存成文件直接用)

这个脚本解决三个问题: ① 单张照片/多张照片; ② PDF 整份文件;
③ 6 种任务模式。用法:

```
python3 ocr.py <图片.pdf 或 图片.jpg ...> [--task ocr|table|chart|formula|spotting|seal] [--out 结果.txt]
```

```python
#!/usr/bin/env python3
"""PaddleOCR-VL-1.6 客户端 — 把照片/PDF 发给本机 vLLM 服务做 OCR.

用法:
  python3 ocr.py photo.jpg
  python3 ocr.py doc.pdf --task table          # 表格 -> HTML
  python3 ocr.py scan.pdf -o result.txt        # 结果写文件
  python3 ocr.py a.jpg b.jpg c.jpg --task formula
"""
import argparse, base64, sys

import requests
try:
    import fitz  # PyMuPDF
except ImportError:
    fitz = None

API = "http://100.64.62.82:9080/v1/chat/completions"
MODEL = "PaddleOCR-VL-1.6"

TASK_PROMPTS = {
    "ocr":      "OCR this image",
    "table":    "Parse the table in this image and output the full content as HTML",
    "chart":    "Describe the data in this chart and output the values as a list",
    "formula":  "Recognize the mathematical formula in this image as LaTeX",
    "spotting": "Locate the texts in this image and output their positions",
    "seal":     "Recognize the seal/stamp in this image and transcribe its text",
}


def b64_png(data: bytes) -> str:
    return base64.b64encode(data).decode()


def pdf_pages(path: str, dpi: int = 200):
    """PDF -> 逐页 PNG bytes. 需要 PyMuPDF."""
    if fitz is None:
        sys.exit("PDF 输入需要 PyMuPDF: pip3 install PyMuPDF")
    doc = fitz.open(path)
    try:
        for i, page in enumerate(doc):
            pix = page.get_pixmap(dpi=dpi)
            yield f"{path} 第{i + 1}页 (共{len(doc)}页)", pix.tobytes("png")
    finally:
        doc.close()


def ask(messages: list) -> str:
    r = requests.post(API, json={"model": MODEL, "messages": messages,
                                 "max_tokens": 8192, "temperature": 0},
                      timeout=600)
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("files", nargs="+", help="照片 (.jpg/.png/.bmp...) 或 PDF")
    ap.add_argument("--task", default="ocr", choices=sorted(TASK_PROMPTS))
    ap.add_argument("-o", "--out", help="把结果写到文件, 默认打印到终端")
    args = ap.parse_args()

    # 把 PDF 展开成逐页图片, 普通图片原样
    images = []          # [(说明, base64), ...]
    for p in args.files:
        if p.lower().endswith(".pdf"):
            images += pdf_pages(p)
        else:
            images.append((p, b64_png(open(p, "rb").read())))

    # 每次请求最多 4 张图 (服务端 --limit-mm-per-prompt 限制), 分批
    results = []
    for i in range(0, len(images), 4):
        chunk = images[i:i + 4]
        content = [{"type": "image_url",
                    "image_url": {"url": f"data:image/png;base64,{b64}"}}
                   for _, b64 in chunk]
        content.append({"type": "text", "text": TASK_PROMPTS[args.task]})
        print(f"→ 发送 {len(chunk)} 张: {[n for n, _ in chunk]}", file=sys.stderr)
        results.append(ask([{"role": "user", "content": content}]))

    text = "\n\n" + "=" * 60 + "\n\n".join(results)
    if args.out:
        open(args.out, "w").write(text)
        print(f"已写入 {args.out}", file=sys.stderr)
    else:
        print(text)


if __name__ == "__main__":
    main()
```

> 说明: 多张图时模型会把结果连在一起返回, 需要逐张精确定位时
> 建议一次只发一张 (`python3 ocr.py 一张图.jpg`)。脚本里分批只是
> 让你可以批量跑, 输出按返回顺序排列。

---

## 5. 怎么传照片 / PDF — 具体流程

**照片 (jpg/png/heic 转 jpg):**
```bash
python3 ocr.py 发票.jpg                 # 默认 ocr 模式, 输出纯文本
python3 ocr.py 合同首页.jpg --task table  # 合同里的表格 -> HTML
```

**PDF (整份文件):**
```bash
python3 ocr.py 论文.pdf                 # 逐页 OCR, 全部文字
python3 ocr.py 论文.pdf --task formula -o 公式.txt   # 逐页识别公式 -> LaTeX
python3 ocr.py 扫描件.pdf --task ocr -o 全文.txt
```
PDF 不需要先手动转图片 — 脚本内 PyMuPDF 自动按 200 DPI 渲染每一页
再发给模型。多页 PDF 每 4 页一批请求 (服务端单请求上限 4 图)。

**Mac 上用其他软件?** 不需要。终端 + 上面这一个 `ocr.py` 就是全部。
如果你想在 Finder 里"右键→OCR", 可以以后用 Automator 包一层,
底层还是调这个脚本。

---

## 6. 你会得到什么 (输出形式)

服务端返回的是 OpenAI 标准 JSON, 脚本已经把真正的文本抠出来:

| 任务模式 | 你拿到的东西 | 典型用途 |
|---|---|---|
| `ocr` (默认) | **纯文本**, 版面阅读顺序 | 照片文字提取, 笔记归档 |
| `table` | **HTML 表格** (`<table>...`) | 账单/报表, 可直接存 .html 用浏览器打开, 或再转 Markdown |
| `chart` | 图表数据的**数值列表/描述** | 图表数字化 |
| `formula` | **LaTeX 公式串** | 论文公式, 可直接粘进 Jupyter/LaTeX |
| `spotting` | 文字位置 (坐标) | 版面分析、需要定位到像素的场景 |
| `seal` | 印章内文字 | 公章/骑缝章识别 |

例: `--task formula` 对一张手推公式的照片, 你得到的是
`$ \frac{\partial L}{\partial w} = 2(Xw - y) $` 这样的字符串,
不是图片描述。

---

## 7. 常见问题速查

| 症状 | 原因/处理 |
|---|---|
| `Connection refused` | 服务端没起, 回第 2.1 节启动; 或 Mac 不在 Tailscale mesh |
| Mac 连不上 100.64.62.82 | `ping 100.64.62.82` 不通就是 Tailscale 没连上, 先修 mesh |
| 响应很慢 (几十秒) | 正常。单张图冷启动 + 1.7GB 视觉塔前向, 连续发图会快很多 |
| `HTTP 400` 说 image 超限 | 单请求超过 4 张图, 少发点或调服务端 `--limit-mm-per-prompt` |
| 表格乱序 | 拍照角度/倾斜大, 先裁正再发 |
| 想看服务端日志 | 本机 `tail -f ~/logs/paddleocr-vllm.log` |
| 显存冲突 | `nvidia-smi` 看, OCR 实例上限 14.7 GB, 若生产模型扩容挤到它, 先停 OCR |

---

## 8. 命令速查

```bash
# ── 本机 (服务端) ──
# 启动
nohup ~/deploy/vllm-prod/.venv/bin/vllm serve /home/xuefeiz2/models/PaddleOCR-VL-1.6 \
  --served-model-name PaddleOCR-VL-1.6 --host 0.0.0.0 --port 9080 \
  --max-model-len 32768 --gpu-memory-utilization 0.15 \
  --limit-mm-per-prompt '{"image": 4}' \
  > /home/xuefeiz2/logs/paddleocr-vllm.log 2>&1 &
# 停止
pkill -f "vllm serve /home/xuefeiz2/models/PaddleOCR-VL-1.6"
# 状态
curl -s http://127.0.0.1:9080/v1/models | python3 -m json.tool
# 显存
nvidia-smi --query-gpu=memory.used,memory.total --format=csv

# ── Mac mini (客户端) ──
# 一次性准备
pip3 install requests PyMuPDF        # 存 ocr.py 到 ~/ocr-client/
# 用
python3 ~/ocr-client/ocr.py 照片.jpg
python3 ~/ocr-client/ocr.py 文件.pdf --task table -o 表格.html
```
