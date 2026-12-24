#!/usr/bin/env python3
"""booktranslate Web 服务：上传 PDF + 填写 DeepSeek Key -> 输出双语对照文件。

Key 仅保存在进程内存的当前任务中，不写入任何文件或日志。

用法：
    python web/server.py                    # 默认监听 127.0.0.1:8000
    HOST=0.0.0.0 PORT=8080 python web/server.py
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))   # 复用仓库根目录的 booktranslate.py

import booktranslate as bt  # noqa: E402

DATA = ROOT / "data"
UPLOADS = DATA / "uploads"
RESULTS = DATA / "results"
for d in (UPLOADS, RESULTS):
    d.mkdir(parents=True, exist_ok=True)

JOBS: dict[str, dict] = {}
LOCK = threading.Lock()
MAX_UPLOAD = 200 * 1024 * 1024


def parse_glossary(text: str) -> dict[str, str]:
    out = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.split(r"\s*(?:=|->|：|→)\s*", line, maxsplit=1)
        if len(m) == 2 and m[0] and m[1]:
            out[m[0].strip()] = m[1].strip()
    return out


def run_job(job_id: str, params: dict) -> None:
    job = JOBS[job_id]
    key = params.get("api_key", "").strip()

    def emit(stage: str, **kw) -> None:
        with LOCK:
            j = JOBS[job_id]
            j["stage"] = stage
            j["detail"] = kw.get("detail", "")
            if stage == "ocr" and kw.get("total"):
                j["done"], j["total"] = kw["done"], kw["total"]
                j["percent"] = round(5 + 50 * kw["done"] / kw["total"])
            elif stage == "postprocess":
                j["percent"] = 58
                j["paragraphs"] = kw.get("paragraphs", 0)
            elif stage == "translate" and kw.get("total"):
                j["done"], j["total"] = kw["done"], kw["total"]
                j["percent"] = round(58 + 38 * kw["done"] / kw["total"])
            elif stage == "done":
                j["percent"] = 100
                j["status"] = "done"
                j["files"] = {k: Path(v).name for k, v in kw.get("files", {}).items()
                              if k in ("bilingual_dual.pdf", "bilingual.md", "translation.md")}
                j["api_key"] = ""   # 用完即清除

    try:
        with LOCK:
            job["status"] = "running"
            job["percent"] = 2
            job["message"] = "开始处理"
        cfg_override = {
            "style": params.get("style", "nonfiction"),
            "model": "deepseek-flash",
            "glossary": parse_glossary(params.get("glossary_text", "")),
            "chunk_pages": int(params.get("chunk_pages") or 25),
            "concurrency": int(params.get("concurrency") or 3),
            # 网页端始终提供三种下载产物（核心库默认只出双栏 PDF）
            "output": {"bilingual_md": True, "translation_md": True, "dual_pdf": True},
        }
        bt.translate_book(
            job["pdf_path"], job["out_dir"],
            api_key=key,
            pages=params.get("pages") or None,
            stage="all",
            progress_cb=emit,
            config_override=cfg_override,
        )
    except Exception as e:
        with LOCK:
            job["status"] = "error"
            job["message"] = str(e)
            job["trace"] = traceback.format_exc(limit=4)
            job["api_key"] = ""
        print(f"[JOB {job_id}] FAILED: {e}", flush=True)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print(f"[{self.address_string()}] {fmt % args}", flush=True)

    def _json(self, obj: dict, code: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self, limit: int = MAX_UPLOAD) -> bytes:
        length = int(self.headers.get("Content-Length", "0"))
        if length > limit:
            raise ValueError("文件超过大小限制")
        buf = bytearray()
        while len(buf) < length:
            chunk = self.rfile.read(min(1024 * 1024, length - len(buf)))
            if not chunk:
                break
            buf.extend(chunk)
        return bytes(buf)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            body = (ROOT / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        m = re.fullmatch(r"/api/status/([a-f0-9]+)", path)
        if m:
            job = JOBS.get(m.group(1))
            if not job:
                self._json({"error": "任务不存在"}, 404)
                return
            self._json({k: v for k, v in job.items()
                        if k not in ("pdf_path", "out_dir", "api_key", "trace")})
            return
        m = re.fullmatch(r"/api/download/([a-f0-9]+)/([a-zA-Z0-9_.\-]+)", path)
        if m:
            job = JOBS.get(m.group(1))
            if not job or job.get("status") != "done":
                self._json({"error": "文件尚未生成"}, 404)
                return
            name = m.group(2)
            if name not in ("bilingual_dual.pdf", "bilingual.md", "translation.md"):
                self._json({"error": "不允许的文件"}, 400)
                return
            fp = Path(job["out_dir"]) / name
            if not fp.exists():
                self._json({"error": "文件不存在"}, 404)
                return
            body = fp.read_bytes()
            ctype = "application/pdf" if name.endswith(".pdf") else "text/markdown; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self._json({"error": "未找到"}, 404)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        qs = parse_qs(urlparse(self.path).query)
        try:
            if path == "/api/upload":
                raw = self._read_body()
                if not raw.startswith(b"%PDF"):
                    self._json({"error": "请上传有效的 PDF 文件"}, 400)
                    return
                name = unquote(qs.get("name", ["book.pdf"])[0])[:120]
                name = re.sub(r'[\\/:*?"<>|]', "_", name)
                if not name.lower().endswith(".pdf"):
                    name += ".pdf"
                job_id = uuid.uuid4().hex[:12]
                pdf_path = UPLOADS / f"{job_id}.pdf"
                pdf_path.write_bytes(raw)
                from pypdf import PdfReader
                pages = len(PdfReader(str(pdf_path)).pages)
                out_dir = RESULTS / job_id
                out_dir.mkdir(parents=True, exist_ok=True)
                JOBS[job_id] = {
                    "id": job_id, "filename": name, "pages": pages,
                    "size": len(raw), "pdf_path": str(pdf_path),
                    "out_dir": str(out_dir), "status": "uploaded",
                    "stage": "uploaded", "percent": 0, "done": 0, "total": 0,
                    "files": {}, "api_key": "",
                }
                self._json({"job_id": job_id, "filename": name, "pages": pages,
                            "size": len(raw)})
                return
            if path == "/api/start":
                params = json.loads(self._read_body(1024 * 1024).decode("utf-8"))
                job_id = params.get("job_id", "")
                job = JOBS.get(job_id)
                if not job:
                    self._json({"error": "请先上传 PDF"}, 404)
                    return
                if not params.get("api_key", "").strip():
                    self._json({"error": "请填写 DeepSeek API Key"}, 400)
                    return
                with LOCK:
                    job["api_key"] = params["api_key"].strip()
                    job["status"] = "queued"
                threading.Thread(target=run_job, args=(job_id, params), daemon=True).start()
                self._json({"job_id": job_id, "status": "queued"})
                return
            self._json({"error": "未找到"}, 404)
        except Exception as e:
            self._json({"error": str(e)}, 400)


if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"booktranslate Web listening on http://{host}:{port}", flush=True)
    server.serve_forever()
