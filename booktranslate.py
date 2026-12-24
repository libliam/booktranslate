#!/usr/bin/env python3
"""booktranslate - 扫描书籍双语对照翻译工具

链路：PDF 分片 -> DeepSeek OCR API -> 版面后处理 -> deepseek-flash 文学翻译
      -> 逐段对照 Markdown / 纯译文 Markdown / 左右双栏对照 PDF

依赖：pypdf, requests, reportlab, pypdfium2(可选，用于密排页切片兜底)
配置：--config 指向每本书的 JSON（术语表、页眉规则、文风等），不填则用内置默认值
密钥：DEEPSEEK_API_KEY 环境变量或 --api-key 参数，绝不写入配置文件与缓存

用法：
    export DEEPSEEK_API_KEY=sk-xxxx
    python booktranslate.py -i book.pdf -o out/book
    python booktranslate.py -i book.pdf --pages 205-214 --config configs/example.book.json
    python booktranslate.py -i book.pdf --stage ocr          # 只跑 OCR + 版面整理
    python booktranslate.py -i book.pdf --stage translate    # 只跑翻译（复用缓存）
    python booktranslate.py -i book.pdf --stage export       # 只重新导出产物
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------- #
# 默认配置（每本书可用 --config 覆盖）
# --------------------------------------------------------------------------- #

DEFAULT_CONFIG: dict[str, Any] = {
    "model": "deepseek-flash",
    "base_url": "https://api.deepseek.com",
    "chunk_pages": 25,              # 单次 OCR 提交的页数（180s 时限，建议 20-30）
    "max_chars_per_request": 1800,  # 单次翻译请求字符上限
    "concurrency": 3,               # 翻译并发
    "temperature": 0.3,
    "timeout": 120,
    "max_retries": 4,
    "retry_backoff": 1.5,
    "style": "nonfiction",          # novel / essay / biography / nonfiction
    "glossary": {},                 # {"MAP Report": "MAP 报告", ...}
    "header_patterns": [],          # 额外要剔除的页眉页脚正则
    "use_context": True,            # 翻译时附带前一段末尾作为语境
    "source_lang": "en",            # 原文语种（用于过滤 OCR 幻觉出的异语段落）
    "output": {
        "bilingual_md": False,      # 逐段对照 Markdown（可选，默认关闭，只出 PDF）
        "translation_md": False,    # 纯译文 Markdown（可选）
        "dual_pdf": True,           # 左右双栏对照 PDF（默认唯一产物）
    },
}

STYLE_PROMPTS = {
    "novel": "你是一位资深文学翻译家，译文须保留叙事节奏、人物口吻与对话自然度，避免翻译腔。",
    "essay": "你是一位资深散文翻译家，译文须保留作者的思辨语气、修辞与文字质感，文气贯通。",
    "biography": "你是一位资深传记翻译家，译文须准确传达事实与人物性格，叙述平实有分寸。",
    "nonfiction": "你是一位资深非虚构作品翻译家，译文须准确、流畅、可读，保留 original 的论述层次与语气。",
}

SYSTEM_TAIL = """
1. 只输出译文，不要输出原文、注释、解释或任何额外标记。
2. 保留原文段落划分；人名、地名、机构名与专有称谓全篇一致。
3. 引号、破折号、斜体强调按中文出版习惯自然处理；不增删事实。
4. 若原文存在明显残缺或无法辨认之处，不要凭空补写。
{glossary}
"""

END_PUNCT = tuple('.!?"”’』」?!。！？；;:：)）]】')


# --------------------------------------------------------------------------- #
# 工具函数
# --------------------------------------------------------------------------- #

def load_config(path: Path | None) -> dict[str, Any]:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if path:
        user = json.loads(path.read_text(encoding="utf-8"))
        for k, v in user.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    return cfg


def norm_header(s: str) -> str:
    """归一化页眉页脚以便跨页比对。"""
    s = re.sub(r"[*_\s\-–—·.,:;'\"()\[\]{}]", "", s.lower())
    s = re.sub(r"\d+", "", s)
    return s


def is_page_number(line: str) -> bool:
    return bool(re.fullmatch(r"\d{1,4}", line.strip()))


def strip_ocr_marks(text: str) -> str:
    """兼容带 <｜ref｜>/<｜box｜> 坐标标记的 OCR 返回。"""
    text = re.sub(r"<｜box｜>.*?<｜/box｜>", "", text, flags=re.S)
    text = re.sub(r"<｜ref｜>(.*?)<｜/ref｜>", r"\1", text, flags=re.S)
    return text


def split_long_paragraph(text: str, max_chars: int = 1800) -> list[str]:
    if len(text) <= max_chars:
        return [text]
    parts, buf = [], ""
    # 先按句切，长句再按逗号切
    sentences = re.split(r"(?<=[.!?])\s+", text)
    for sent in sentences:
        units = [sent] if len(sent) <= max_chars else re.split(r"(?<=[,;—])\s*", sent)
        for u in units:
            if buf and len(buf) + len(u) + 1 > max_chars:
                parts.append(buf)
                buf = u.strip()
            else:
                buf = (buf + " " + u).strip()
    if buf:
        parts.append(buf)
    return parts


def join_hyphenated(prev: str, nxt: str) -> str:
    """合并跨页/跨行连字符断词。"""
    if prev.endswith("-") and re.match(r"^[a-z]", nxt):
        return prev[:-1] + nxt
    return prev.rstrip() + " " + nxt.lstrip()


# --------------------------------------------------------------------------- #
# 1. OCR 阶段：分片 + DeepSeek OCR API
# --------------------------------------------------------------------------- #

def ocr_single_page_by_slices(pdf_path: Path, page_no: int, cfg: dict,
                              api_key: str, depth: int = 0) -> dict:
    """单页即触发 length 截断时的兜底：渲染为图片后纵向切片分别识别再拼接。"""
    import io

    import pypdfium2 as pdfium
    import requests

    url = cfg["base_url"].rstrip("/") + "/v1/tools/ocr"
    headers = {"Authorization": f"Bearer {api_key}"}
    doc = pdfium.PdfDocument(str(pdf_path))
    img = doc[page_no - 1].render(scale=2.0).to_pil().convert("RGB")
    n = 2 ** (depth + 1)
    h = img.height
    overlap = int(h * 0.02)
    texts: list[list[str]] = []
    any_length = False
    for k in range(n):
        y0 = max(0, int(h * k / n) - (overlap if k else 0))
        y1 = min(h, int(h * (k + 1) / n) + (overlap if k < n - 1 else 0))
        buf = io.BytesIO()
        img.crop((0, y0, img.width, y1)).save(buf, format="PNG")
        resp = requests.post(
            url, headers=headers,
            files={"file": (f"p{page_no}_{k}.png", buf.getvalue(), "image/png")},
            data={"purpose": "text_recognition"},
            timeout=(15, 170),
        )
        data = json.loads(resp.text.lstrip("\n"))
        if "error" in data or resp.status_code >= 400:
            raise RuntimeError(str(data.get("error", {"message": resp.text[:150]})))
        pg = (data.get("pages") or [{}])[0]
        if pg.get("finish_reason") == "length":
            any_length = True
        texts.append([ln.strip() for ln in strip_ocr_marks(pg.get("text", "")).splitlines() if ln.strip()])
    if any_length and depth < 2:
        return ocr_single_page_by_slices(pdf_path, page_no, cfg, api_key, depth + 1)
    # 去除切片重叠带来的重复行
    merged: list[str] = []
    for lines in texts:
        for ln in lines:
            if merged and merged[-1] == ln:
                continue
            merged.append(ln)
    print(f"  [OCR] 第 {page_no} 页触发长度上限，已按 {n} 片图像兜底识别", flush=True)
    return {"index": page_no - 1, "pdf_page": page_no, "text": "\n".join(merged),
            "finish_reason": "stop", "sliced": True}


def ocr_one_chunk(pdf_path: Path, start: int, end: int, cfg: dict,
                  api_key: str, cache_dir: Path, force: bool = False) -> dict:
    """对 1-based 页码 [start, end] 调用一次 OCR API，带缓存与重试。"""
    import requests
    from pypdf import PdfReader, PdfWriter

    cache = cache_dir / f"ocr_{start:04d}_{end:04d}.json"
    if cache.exists() and not force:
        return json.loads(cache.read_text(encoding="utf-8"))

    reader = PdfReader(str(pdf_path))
    writer = PdfWriter()
    for i in range(start - 1, min(end, len(reader.pages))):
        writer.add_page(reader.pages[i])
    tmp_pdf = cache_dir / f"_chunk_{start:04d}_{end:04d}.pdf"
    with open(tmp_pdf, "wb") as f:
        writer.write(f)

    url = cfg["base_url"].rstrip("/") + "/v1/tools/ocr"
    headers = {"Authorization": f"Bearer {api_key}"}
    last_err = ""
    for attempt in range(1, cfg["max_retries"] + 1):
        try:
            with open(tmp_pdf, "rb") as f:
                resp = requests.post(
                    url, headers=headers,
                    files={"file": (tmp_pdf.name, f, "application/pdf")},
                    data={"purpose": "text_recognition"},
                    timeout=(15, 170),
                )
            body = resp.text.lstrip("\n")
            try:
                data = json.loads(body)
            except json.JSONDecodeError:
                raise RuntimeError(f"OCR 返回非 JSON: {body[:200]}")
            if "error" in data or resp.status_code >= 400:
                raise RuntimeError(str(data.get("error", {"message": body[:200]})))
            # 若某页被截断，拆半重跑，避免静默丢文本
            if any(pg.get("finish_reason") == "length" for pg in data.get("pages", [])):
                if end > start:
                    mid = (start + end) // 2
                    print(f"  [OCR] {start}-{end} 存在 length 截断，拆分为 {start}-{mid} / {mid+1}-{end}", flush=True)
                    left = ocr_one_chunk(pdf_path, start, mid, cfg, api_key, cache_dir, force=True)
                    right = ocr_one_chunk(pdf_path, mid + 1, end, cfg, api_key, cache_dir, force=True)
                    merged = {"pages": left["pages"] + right["pages"], "page_count": len(left["pages"]) + len(right["pages"])}
                    cache.write_text(json.dumps(merged, ensure_ascii=False), encoding="utf-8")
                    tmp_pdf.unlink(missing_ok=True)
                    return merged
                data["pages"] = [ocr_single_page_by_slices(pdf_path, start, cfg, api_key)]
                data["page_count"] = 1
            for pg in data["pages"]:
                # 切片兜底页已自带正确的 pdf_page（index 是整本书页码），不能再按分片起点二次偏移
                if not pg.get("pdf_page"):
                    pg["pdf_page"] = start + pg["index"]
                pg["text"] = strip_ocr_marks(pg["text"])
            cache.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp_pdf.unlink(missing_ok=True)
            return data
        except Exception as e:
            last_err = str(e)
            if "password-protected" in last_err or "could not be parsed" in last_err or "more than 1000 pages" in last_err:
                break
            if attempt < cfg["max_retries"]:
                wait = cfg["retry_backoff"] * attempt
                print(f"  [OCR] {start}-{end} 第 {attempt} 次失败({last_err[:80]})，{wait}s 后重试", flush=True)
                time.sleep(wait)
    tmp_pdf.unlink(missing_ok=True)
    raise RuntimeError(f"OCR 分片 {start}-{end} 失败：{last_err}")


def run_ocr(pdf_path: Path, page_start: int, page_end: int, cfg: dict,
            api_key: str, work_dir: Path, force: bool = False,
            progress_cb=None) -> list[dict]:
    cache_dir = work_dir / "ocr"
    cache_dir.mkdir(parents=True, exist_ok=True)
    chunk_size = max(1, int(cfg["chunk_pages"]))
    ranges = []
    s = page_start
    while s <= page_end:
        e = min(s + chunk_size - 1, page_end)
        ranges.append((s, e))
        s = e + 1
    pages: list[dict] = []
    done_ranges = 0
    for s, e in ranges:
        print(f"[OCR] 处理 PDF 第 {s}-{e} 页...", flush=True)
        if progress_cb:
            progress_cb("ocr", done=done_ranges, total=len(ranges), detail=f"第 {s}-{e} 页")
        data = ocr_one_chunk(pdf_path, s, e, cfg, api_key, cache_dir, force=force)
        pages.extend(data["pages"])
        done_ranges += 1
        print(f"      完成 {len(data['pages'])} 页", flush=True)
        if progress_cb:
            progress_cb("ocr", done=done_ranges, total=len(ranges), detail=f"第 {s}-{e} 页完成")
    return pages


# --------------------------------------------------------------------------- #
# 2. 版面后处理：页眉页脚剔除、标题识别、跨页续段合并
# --------------------------------------------------------------------------- #

def postprocess_pages(pages: list[dict], cfg: dict) -> list[dict]:
    # 统计跨页重复出现的页首/页尾短行 -> 页眉页脚
    freq: dict[str, int] = {}
    for pg in pages:
        lines = [ln.strip() for ln in pg["text"].splitlines() if ln.strip()]
        edge = lines[:3] + lines[-3:]
        seen = set()
        for ln in edge:
            if is_page_number(ln) or (len(ln.split()) <= 10 and len(ln) <= 80):
                key = norm_header(ln)
                if key and key not in seen:
                    freq[key] = freq.get(key, 0) + 1
                    seen.add(key)
    repeated = {k for k, v in freq.items() if v >= 2}
    for pat in cfg.get("header_patterns", []):
        repeated.add(norm_header(pat))
    # 常见书眉关键词（单页也可能出现）
    if not repeated:
        repeated.add("appendixb")

    extra_pats = [re.compile(p, re.I) for p in cfg.get("header_patterns", []) if p]

    def is_header(line: str, pos: int, total: int) -> bool:
        s = line.strip()
        if is_page_number(s):
            return True
        if any(p.search(s) for p in extra_pats):
            return True
        if pos <= 3 or pos >= total - 4:
            key = norm_header(s)
            if key and key in repeated and len(s.split()) <= 10:
                return True
        return False

    def is_heading(line: str) -> bool:
        s = line.strip()
        if not s or len(s) > 85 or len(s.split()) > 11:
            return False
        if s.startswith(('"', "“", "'", "‘")):
            return False
        if s.rstrip().endswith(END_PUNCT):
            return False
        if "/" in s or "—" in s and len(s) > 40:
            return False
        # 斜体 short line 或标题式大小写短行
        return True

    all_paras: list[dict] = []
    for pg in pages:
        raw_lines = [ln.strip() for ln in pg["text"].splitlines()]
        lines = [(i, ln) for i, ln in enumerate(raw_lines) if ln]
        total = len(lines)
        buf: list[str] = []

        def flush() -> None:
            if buf:
                txt = " ".join(buf).strip()
                if txt:
                    all_paras.append({"page": pg["pdf_page"], "kind": "text", "text": txt})
                buf.clear()

        prev_idx: int | None = None
        for pos, (idx, ln) in enumerate(lines):
            if prev_idx is not None and idx > prev_idx + 1:
                flush()   # OCR 输出中的空行即段落边界
            prev_idx = idx
            if is_header(ln, pos, total):
                continue
            if is_heading(ln):
                flush()
                clean = re.sub(r"^#{1,6}\s*", "", ln.strip("*").strip()).strip()
                all_paras.append({"page": pg["pdf_page"], "kind": "heading", "text": clean})
                continue
            buf.append(ln)
        flush()

    # 先过滤 OCR 垃圾块（空白页被幻觉出的成片 • 符号或空表格标记）与异语幻觉段，
    # 再做跨页续段合并：否则空白页的垃圾行会以「未以句末标点结尾」为由粘上下页正文，逃过检测
    src_lang = str(cfg.get("source_lang") or "en").lower()
    filtered = [p for p in all_paras
                if not is_ocr_garbage(p["text"]) and not is_wrong_language(p["text"], src_lang)]

    # 跨页续段合并：上一页末段未以句末标点结束 -> 与下一页首段合并
    merged: list[dict] = []
    for para in filtered:
        if merged and merged[-1]["kind"] == "text" and merged[-1]["page"] != para["page"] \
                and para["kind"] == "text" \
                and not merged[-1]["text"].rstrip().endswith(END_PUNCT):
            merged[-1]["text"] = join_hyphenated(merged[-1]["text"], para["text"])
            merged[-1]["cross_page"] = True
        else:
            merged.append(dict(para))
    # 相邻短标题行合并为一处标题（封面/扉页折行书名、署名行），整段作为一句翻译
    cleaned = merge_adjacent_headings(merged)
    # 丢弃与正文重复的大字强调语碎片；把折成多行的同一句合并为整句
    cleaned = drop_duplicate_callouts(cleaned)
    return merge_wrapped_lines(cleaned)


def is_ocr_garbage(text: str) -> bool:
    """判断 OCR 输出是否为无意义垃圾（空白页幻觉、空表格标记等）。"""
    s = (text or "").strip()
    if not s:
        return True
    if re.fullmatch(r"[\s•·\-–—*_.]+", s):
        return True
    if len(s) >= 200:
        bullets = s.count("•") + s.count("·")
        if bullets >= 20 and bullets * 6 >= len(s):
            return True
        if s.count("<td") >= 10 or s.count("<table") >= 2:
            return True
    return False


CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_CAMEL_RE = re.compile(r"(?<=[a-z])(?=[A-Z])")
_TOC_ITEM_RE = re.compile(r"^\d+[.)]\s*")
_TOC_END_DIGIT_RE = re.compile(r"\d\s*$")
_BULLET_PREFIXES = ("•", "·", "-", "–", "—", "_", "*", "|", "●", "▪")
_TERMINAL_PUNCT = tuple(".!?")
_DANGLING_WORDS = {"and", "or", "of", "the", "a", "an", "to", "in", "with",
                   "for", "that", "but", "as", "from", "by", "on", "at"}


def is_wrong_language(text: str, source_lang: str = "en") -> bool:
    """原文为拉丁语系时，整段几乎全是中文属 OCR 幻觉（常出现在空白页/图片页）。"""
    if not source_lang.startswith(("en", "fr", "de", "es", "it", "pt", "la")):
        return False
    s = re.sub(r"\s+", "", text or "")
    if not s:
        return False
    cjk = len(CJK_RE.findall(s))
    return cjk >= 8 and cjk / len(s) >= 0.5


def _split_camel(s: str) -> str:
    """OCR 把封面大写标题粘连成 'WhyYou'/'WanttoBe' 时，还原词间空格。"""
    if " " in s or len(s) > 40:
        return s
    return _CAMEL_RE.sub(" ", s)


def merge_adjacent_headings(paras: list[dict], max_lines: int = 4, max_chars: int = 100) -> list[dict]:
    """把同一页内相邻的短标题行合并为一处标题，整体作为一句翻译。

    OCR 会把封面书名、署名、头衔折成多行；若逐行当标题翻译会拆成语义破碎的碎片
    （如 'Why You' / "Can't Be" 各自成条）。合并规则：
    - 只合并同一页内紧邻的 heading；
    - 目录条目（行尾带页码、行首带序号）不参与合并，避免把整页目录并成一块；
    - 单组不超过 max_lines 行，合并后不超过 max_chars 字符。
    """
    out: list[dict] = []
    run: list[dict] = []

    def flush() -> None:
        if not run:
            return
        if len(run) == 1:
            out.append(run[0])
        else:
            texts = [_split_camel(p["text"]) for p in run]
            merged = dict(run[0])
            merged["text"] = re.sub(r"\s+", " ", " ".join(texts)).strip()
            merged["merged_heading"] = True
            out.append(merged)
        run.clear()

    for p in paras:
        if p["kind"] != "heading":
            flush()
            out.append(p)
            continue
        txt = p["text"].strip()
        if _TOC_END_DIGIT_RE.search(txt) or _TOC_ITEM_RE.match(txt):
            flush()
            out.append(p)
            continue
        if run and (run[-1]["page"] != p["page"]
                    or len(run) >= max_lines
                    or len(" ".join(x["text"] for x in run)) + 1 + len(txt) > max_chars):
            flush()
        run.append(p)
    flush()
    return out


def _is_short_fragment(p: dict) -> bool:
    """可参与「折行整句」判断的短块：短、非项目符号、非目录条目、非未识别标记。"""
    t = p["text"].strip()
    if not t or len(t) > 90 or t.startswith("[OCR 未识别"):
        return False
    if t.startswith(_BULLET_PREFIXES):
        return False
    if _TOC_END_DIGIT_RE.search(t) or _TOC_ITEM_RE.match(t):
        return False
    return True


def _has_inner_dash(t: str) -> bool:
    """行内（非行尾）含破折号，通常是 'A—B' 式并列条目的标志。"""
    return bool(re.search(r"[—–]", t.rstrip("—–-")))


def _norm_alnum(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def drop_duplicate_callouts(paras: list[dict], min_chars: int = 15, max_chars: int = 500) -> list[dict]:
    """丢弃与同页正文完全重复的短行连排（大字强调语/引文）。

    书里会把正文中的一句话用大字号再排一遍，OCR 输出成一串独立短行；这类重复
    段若逐行翻译，既重复又语义破碎。判据：连续短行拼起来的文本能在同页某段
    完整正文（≥90 字符）中找到（去标点空格后做子串匹配）。
    """
    page_bodies: dict[int, list[str]] = {}
    for p in paras:
        if p["kind"] == "text" and len(p["text"]) >= 90 and not p["text"].startswith("[OCR 未识别"):
            page_bodies.setdefault(p["page"], []).append(_norm_alnum(p["text"]))
    drop: set[int] = set()
    run: list[int] = []

    def flush() -> None:
        if len(run) >= 2:
            n = _norm_alnum(" ".join(paras[i]["text"] for i in run))
            bodies = page_bodies.get(paras[run[0]]["page"], [])
            if min_chars <= len(n) <= max_chars and any(n in b for b in bodies):
                drop.update(run)
        run.clear()

    for i, p in enumerate(paras):
        if _is_short_fragment(p):
            if run and paras[run[-1]]["page"] != p["page"]:
                flush()
            run.append(i)
        else:
            flush()
    flush()
    return [p for i, p in enumerate(paras) if i not in drop]


def merge_wrapped_lines(paras: list[dict]) -> list[dict]:
    """把同一句被版面折成多行的短行合并为一个整句块（大字引文/强调语等）。

    续行判定（只作用于短行，目录条目与项目符号不参与）：
    - 下一行以小写字母或开引号/括号起始，且上一行不是以冒号/分号收尾的引导句；
    - 上一行已以句末标点时不再续行，除非上一行以逗号/破折号/悬空连接词收尾；
    - 收尾行带句末标点时，要求前面已积累至少一行或上一行显式续行。
    合并后整块交给常规句子翻译，不再拆成碎片。
    """
    def cont_start(t: str) -> bool:
        return t[:1].islower() or t[:1] in '"“\'‘(['

    out: list[dict] = []
    i, n = 0, len(paras)
    while i < n:
        p = paras[i]
        if not _is_short_fragment(p):
            out.append(p)
            i += 1
            continue
        run = [p]
        j = i + 1
        while j < n:
            nxt = paras[j]
            if nxt["page"] != p["page"] or not _is_short_fragment(nxt):
                break
            prev_t, nxt_t = run[-1]["text"].strip(), nxt["text"].strip()
            if not cont_start(nxt_t) or prev_t.endswith((":", ";")):
                break
            # 两行都带句中破折号（如 "employers—Spark..."、"educators—Inspire..."）属并列条目，不合并
            if _has_inner_dash(prev_t) and _has_inner_dash(nxt_t):
                break
            last_word = re.findall(r"[A-Za-z]+$", prev_t)
            dangling = bool(last_word) and last_word[0].lower() in _DANGLING_WORDS
            hard_cont = prev_t.endswith((",", "—", "–", "-")) or dangling
            if prev_t.endswith(_TERMINAL_PUNCT) and not hard_cont:
                break
            if nxt_t.endswith(_TERMINAL_PUNCT) and not hard_cont and len(run) < 2:
                break
            run.append(nxt)
            j += 1
            if nxt_t.endswith(_TERMINAL_PUNCT):
                break
        if len(run) >= 2:
            merged = dict(run[0])
            merged["text"] = re.sub(r"\s+", " ", " ".join(x["text"].strip() for x in run)).strip()
            merged["kind"] = "text" if any(x["kind"] == "text" for x in run) else "heading"
            merged["merged_wrapped"] = True
            out.append(merged)
        else:
            out.append(p)
        i = j
    return out


# --------------------------------------------------------------------------- #
# 3. 翻译阶段：deepseek-flash，禁用思考模式，逐块缓存
# --------------------------------------------------------------------------- #

def make_system_prompt(cfg: dict) -> str:
    style = cfg.get("style", "nonfiction")
    style_prompt = STYLE_PROMPTS.get(style, STYLE_PROMPTS["nonfiction"])
    glossary = cfg.get("glossary") or {}
    g = "术语表（必须严格遵循）：" + "; ".join(f"{k} -> {v}" for k, v in glossary.items()) if glossary else ""
    return style_prompt + SYSTEM_TAIL.format(glossary=g)


def call_chat(url: str, headers: dict, payload: dict, cfg: dict) -> str:
    import requests

    last_err = ""
    for attempt in range(1, cfg["max_retries"] + 1):
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=cfg["timeout"])
            if resp.status_code == 200:
                data = resp.json()
                return data["choices"][0]["message"]["content"].strip()
            last_err = f"HTTP {resp.status_code}: {resp.text[:180]}"
            if resp.status_code in (400, 401, 402, 403):
                break
        except Exception as e:
            last_err = str(e)
        if attempt < cfg["max_retries"]:
            wait = cfg["retry_backoff"] * attempt
            print(f"    [翻译] 第 {attempt} 次失败({last_err[:80]})，{wait}s 后重试", flush=True)
            time.sleep(wait)
    raise RuntimeError(f"翻译请求失败：{last_err}")


def trans_key(kind: str, text: str) -> str:
    """按原文内容生成译文缓存键，段落顺序变化时已译内容仍可复用。"""
    return f"{kind}:{hashlib.sha1(text.encode('utf-8')).hexdigest()[:20]}"


def translate_paragraphs(paras: list[dict], cfg: dict, api_key: str,
                         cache_path: Path, progress_cb=None) -> list[str]:
    """按原文内容哈希缓存译文子块，支持中断续传。"""
    cache: dict[str, str] = {}
    if cache_path.exists():
        cache = json.loads(cache_path.read_text(encoding="utf-8"))

    url = cfg["base_url"].rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
    system = make_system_prompt(cfg)
    max_chars = int(cfg["max_chars_per_request"])

    jobs: list[tuple[str, str, str]] = []
    for i, p in enumerate(paras):
        if p["kind"] == "heading":
            key = trans_key("h", p["text"])
            if key in cache and cache[key]:
                continue
            payload = {
                "model": cfg["model"],
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": "（以下是一处书名/标题或署名，请把它作为完整的一句话翻译，保持语义连贯，不要拆成碎片）" + p["text"]},
                ],
                "temperature": cfg["temperature"],
                "stream": False,
                "thinking": {"type": "disabled"},
            }
            jobs.append((key, p["text"], json.dumps(payload, ensure_ascii=False)))
            continue
        if p["kind"] != "text":
            continue
        if p["text"].startswith("[OCR 未识别"):
            continue
        pieces = split_long_paragraph(p["text"], max_chars)
        for j, piece in enumerate(pieces):
            key = trans_key("t", piece)
            if key in cache and cache[key]:
                continue
            context = ""
            if cfg.get("use_context") and i > 0 and paras[i - 1]["kind"] == "text":
                context = paras[i - 1]["text"][-120:]
            # 语境单独作为一轮对话给出，避免模型把语境也翻译/复述进译文
            msgs: list[dict] = [{"role": "system", "content": system}]
            if context:
                msgs += [
                    {"role": "user", "content": "以下是上文语境，仅用于理解人称与指代，不要翻译、不要复述，也不要输出这一段：\n" + context},
                    {"role": "assistant", "content": "明白，请给出需要翻译的正文。"},
                ]
            msgs.append({"role": "user", "content": piece})
            payload = {
                "model": cfg["model"],
                "messages": msgs,
                "temperature": cfg["temperature"],
                "stream": False,
                "thinking": {"type": "disabled"},   # 关键：默认思考模式 high 既慢又贵
            }
            jobs.append((key, piece, json.dumps(payload, ensure_ascii=False)))

    print(f"[翻译] 共 {len(jobs)} 个待译块（已缓存 {len(cache)} 块）", flush=True)
    if jobs:
        done = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=int(cfg["concurrency"])) as ex:
            futs = {ex.submit(call_chat, url, headers, json.loads(raw), cfg): key
                    for key, _, raw in jobs}
            for fut in concurrent.futures.as_completed(futs):
                key = futs[fut]
                try:
                    cache[key] = fut.result()
                except Exception as e:
                    print(f"  [翻译] 块 {key} 失败：{e}", flush=True)
                    raise
                done += 1
                if done % 10 == 0 or done == len(jobs):
                    cache_path.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
                    print(f"      进度 {done}/{len(jobs)}", flush=True)
                    if progress_cb:
                        progress_cb("translate", done=done, total=len(jobs))
        cache_path.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")

    out: list[str] = []
    for i, p in enumerate(paras):
        if p["kind"] == "heading":
            out.append(cache.get(trans_key("h", p["text"]), ""))
            continue
        if p["kind"] != "text" or p["text"].startswith("[OCR 未识别"):
            out.append("")
            continue
        out.append("\n".join(cache.get(trans_key("t", piece), "")
                             for piece in split_long_paragraph(p["text"], max_chars)))
    return out


# --------------------------------------------------------------------------- #
# 4. 导出：对照 Markdown + 纯译文 + 左右双栏 PDF
# --------------------------------------------------------------------------- #

def heading_display(s: str) -> str:
    """去掉 OCR 输出自带的一级/多级 # 标记，避免渲染时出现 '## ## ' 或 PDF 中残留井号。"""
    return re.sub(r"^#{1,6}\s*", "", (s or "").strip())


_SUP_MAP = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")
_FOOTNOTE_RE = re.compile(r"\\\(\s*\^\s*(?:\{([^{}]+)\}|([^\s{}]))\s*\\\)")


def pretty_footnotes(s: str) -> str:
    """把 OCR/模型残留的 LaTeX 脚注标记 \\(^6\\) / \\( ^{12} \\) / \\(^®\\) 渲染成上标。"""
    def repl(m: re.Match) -> str:
        body = (m.group(1) or m.group(2) or "").strip()
        return body.translate(_SUP_MAP) if body.isdigit() else body
    return _FOOTNOTE_RE.sub(repl, s or "")


def translations_from_cache(paras: list[dict], cfg: dict, cache_path: Path) -> list[str]:
    """仅从译文缓存装配结果，不调用接口（供 --stage export 复用）。"""
    cache: dict[str, str] = {}
    if cache_path.exists():
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    max_chars = int(cfg["max_chars_per_request"])
    out: list[str] = []
    for p in paras:
        if p["kind"] == "heading":
            out.append(cache.get(trans_key("h", p["text"]), ""))
            continue
        if p["kind"] != "text" or p["text"].startswith("[OCR 未识别"):
            out.append("")
            continue
        out.append("\n".join(cache.get(trans_key("t", piece), "")
                             for piece in split_long_paragraph(p["text"], max_chars)))
    return out


def render_markdown(paras: list[dict], trans: list[str], title: str, source: str) -> str:
    lines = ["# " + title, "", f"- 段落数：{len(paras)}", f"- 译文来源：{source}", "", "---", ""]
    for p, t in zip(paras, trans):
        if p["kind"] == "heading":
            lines += [f"## {heading_display(p['text'])}", ""]
        elif p["text"].startswith("[OCR 未识别"):
            lines += [f"> {p['text']}", ""]
        else:
            lines += ["**原文**", "", pretty_footnotes(p["text"]), "", "**译文**", "", pretty_footnotes(t or "（待译）"), "", "---", ""]
    return "\n".join(lines)


def render_translation_md(paras: list[dict], trans: list[str], title: str) -> str:
    lines = ["# " + title + "（中文译文）", ""]
    for p, t in zip(paras, trans):
        if p["kind"] == "heading":
            lines += [f"## {heading_display(t or p['text'])}", ""]
        elif t:
            lines += [t, ""]
    return "\n".join(lines)


def _split_aligned(en: str, zh: str, max_chars: int = 560) -> list[tuple[str, str]]:
    if len(en) <= max_chars and len(zh) <= max_chars * 1.6:
        return [(en, zh)]
    sents = re.split(r"(?<=[.!?])\s+", en)
    raw_parts, buf = [], ""
    for s in sents:
        if buf and len(buf) + len(s) + 1 > max_chars:
            raw_parts.append(buf)
            buf = s
        else:
            buf = (buf + " " + s).strip()
    if buf:
        raw_parts.append(buf)
    # 无标点的超长块（OCR 连排、列表）再按词/字符硬切，避免单行表格高过一页
    en_parts: list[str] = []
    for part in raw_parts:
        while len(part) > max_chars:
            cut = part.rfind(" ", 0, max_chars)
            if cut < max_chars // 2:
                cut = max_chars
            en_parts.append(part[:cut].strip())
            part = part[cut:].strip()
        if part:
            en_parts.append(part)
    n = len(en_parts)
    acc, zh_parts, start = 0, [], 0
    for part in en_parts[:-1]:
        acc += len(part)
        cut = min(len(zh), max(start, round(len(zh) * acc / max(1, len(en)))))
        zh_parts.append(zh[start:cut])
        start = cut
    zh_parts.append(zh[start:])
    return list(zip(en_parts, zh_parts))


# Windows / Linux / macOS 常见字体候选，按顺序探测；全部缺失时回退 STSong-Light
FONT_CANDIDATES: dict[str, list[tuple[str, int]]] = {
    "en": [
        (r"C:\Windows\Fonts\times.ttf", 0),
        ("/usr/share/fonts/truetype/liberation/LiberationSerif-Regular.ttf", 0),
        ("/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf", 0),
        ("/System/Library/Fonts/Supplemental/Times New Roman.ttf", 0),
    ],
    "en_italic": [
        (r"C:\Windows\Fonts\timesi.ttf", 0),
        ("/usr/share/fonts/truetype/liberation/LiberationSerif-Italic.ttf", 0),
        ("/usr/share/fonts/truetype/dejavu/DejaVuSerif-Italic.ttf", 0),
        ("/System/Library/Fonts/Supplemental/Times New Roman Italic.ttf", 0),
    ],
    "zh": [
        (r"C:\Windows\Fonts\simhei.ttf", 0),
        ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 0),
        ("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc", 0),
        ("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", 0),
        ("/System/Library/Fonts/STHeiti Medium.ttc", 0),
    ],
    "zh_bold": [
        (r"C:\Windows\Fonts\msyhbd.ttc", 0),
        ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", 0),
        ("/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc", 0),
        ("/System/Library/Fonts/STHeiti Medium.ttc", 0),
    ],
}


def register_pdf_fonts() -> dict[str, str]:
    """按平台探测可用字体注册到 reportlab；缺失项统一回退内置 CJK 字体 STSong-Light。"""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfbase.ttfonts import TTFont

    names: dict[str, str] = {}
    for key, candidates in FONT_CANDIDATES.items():
        for path, idx in candidates:
            if not Path(path).is_file():
                continue
            name = f"BT_{key}"
            try:
                pdfmetrics.registerFont(TTFont(name, path, subfontIndex=idx))
                names[key] = name
                break
            except Exception:
                continue
    if len(names) < len(FONT_CANDIDATES):
        pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
        for key in FONT_CANDIDATES:
            names.setdefault(key, "STSong-Light")
    return names


def render_dual_pdf(paras: list[dict], trans: list[str], out_path: Path, title: str) -> None:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import HRFlowable, Paragraph, SimpleDocTemplate, Table, TableStyle

    fonts = register_pdf_fonts()
    en_style = ParagraphStyle("en", fontName=fonts["en"], fontSize=9.5, leading=14,
                              alignment=TA_LEFT, textColor=colors.HexColor("#24292f"))
    head_style = ParagraphStyle("head", fontName=fonts["en_italic"], fontSize=12, leading=17,
                                textColor=colors.HexColor("#111827"), spaceBefore=6, spaceAfter=3)
    zh_head_style = ParagraphStyle("zhhead", fontName=fonts["zh_bold"], fontSize=11.5, leading=17,
                                   textColor=colors.HexColor("#111827"), spaceBefore=6, spaceAfter=3)
    zh_style = ParagraphStyle("zh", fontName=fonts["zh"], fontSize=9.5, leading=15.5,
                              alignment=TA_LEFT, textColor=colors.HexColor("#1f2937"))
    mark_style = ParagraphStyle("mark", fontName=fonts["zh"], fontSize=9, leading=14,
                                textColor=colors.HexColor("#b45309"))

    _sup_run = re.compile(r"[⁰¹²³⁴⁵⁶⁷⁸⁹]+")
    _sup_to_ascii = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹", "0123456789")

    def _fn_markup(m: re.Match) -> str:
        body = (m.group(1) or m.group(2) or "").strip()
        return f"<super>{body}</super>" if body.isdigit() else body

    def esc(s: str) -> str:
        s = s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        # 中文字体缺少 ⁶ 等上标字形，统一改用排版上标，避免显示成方框
        s = _FOOTNOTE_RE.sub(_fn_markup, s)
        s = _sup_run.sub(lambda m: f"<super>{m.group(0).translate(_sup_to_ascii)}</super>", s)
        return s

    w, _ = landscape(A4)
    col_w = (w - 56) / 2 - 8
    tbl_style = TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ("LINEBEFORE", (1, 0), (1, -1), 0.5, colors.HexColor("#d1d5db")),
    ])
    story = []
    for p, t in zip(paras, trans):
        if p["kind"] == "heading":
            pairs = [(Paragraph(esc(heading_display(p["text"])), head_style),
                      Paragraph(esc(heading_display(t) or "（标题待译）"), zh_head_style))]
        elif p["text"].startswith("[OCR 未识别"):
            pairs = [(Paragraph(esc(p["text"]), mark_style),
                      Paragraph("（原文模糊，跳过翻译）", mark_style))]
        else:
            pairs = [(Paragraph(esc(a), en_style), Paragraph(esc(b), zh_style))
                     for a, b in _split_aligned(p["text"], t or "（待译）")]
        for left, right in pairs:
            tbl = Table([[left, right]], colWidths=[col_w, col_w], hAlign="LEFT")
            tbl.setStyle(tbl_style)
            story.append(tbl)
        story.append(HRFlowable(width="100%", thickness=0.4,
                                color=colors.HexColor("#e5e7eb"), spaceBefore=4, spaceAfter=5))
    doc = SimpleDocTemplate(
        str(out_path), pagesize=landscape(A4),
        leftMargin=28, rightMargin=28, topMargin=26, bottomMargin=26,
        title=title,
    )
    doc.build(story)


# --------------------------------------------------------------------------- #
# 主入口（也可被 Web / Electron 后端直接调用）
# --------------------------------------------------------------------------- #

# 段落缓存格式版本。v2 起「OCR 输出中的空行 = 段落边界」；v1 会把同页多段合并成一段，
# 译文按段落索引缓存，两种分段的索引不可混用，因此缓存文件名带版本号。
PARAS_CACHE_VERSION = 2


def paras_cache_path(work_dir: Path, tag: str) -> Path:
    return work_dir / f"paragraphs_v{PARAS_CACHE_VERSION}_{tag}.json"


def trans_cache_path(work_dir: Path, tag: str) -> Path:
    return work_dir / f"translations_v{PARAS_CACHE_VERSION}_{tag}.json"


def load_paras_cache(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and data.get("version") == PARAS_CACHE_VERSION:
        return data["paragraphs"]
    raise RuntimeError(
        f"段落缓存 {path.name} 为旧版格式，与当前分段逻辑不兼容（译文索引会错位）。"
        "请重跑 --stage ocr 重新生成段落缓存（OCR 分片缓存可复用，不会重复计费）。"
    )


def translate_book(input_pdf: str | Path, out_dir: str | Path, *,
                   api_key: str | None = None, config_path: str | Path | None = None,
                   pages: str | None = None, stage: str = "all",
                   force_ocr: bool = False, progress_cb=None,
                   config_override: dict[str, Any] | None = None) -> dict[str, Any]:
    try:
        import requests  # noqa: F401
        from pypdf import PdfReader
    except ImportError as e:
        raise RuntimeError("缺少依赖，请先执行：pip install -r requirements.txt") from e

    input_pdf = Path(input_pdf)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    work_dir = out_dir / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    cfg = load_config(Path(config_path) if config_path else None)
    if config_override:
        for k, v in config_override.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    key = api_key or os.environ.get("DEEPSEEK_API_KEY", "")
    if stage in ("ocr", "translate", "all") and not key:
        raise RuntimeError("缺少 API Key：请设置 DEEPSEEK_API_KEY 或传入 --api-key")

    reader = PdfReader(str(input_pdf))
    total_pages = len(reader.pages)
    if pages:
        m = re.fullmatch(r"\s*(\d+)\s*-\s*(\d+)\s*", pages)
        if not m:
            raise ValueError("--pages 格式应为 '205-214'")
        page_start, page_end = int(m.group(1)), int(m.group(2))
    else:
        page_start, page_end = 1, total_pages
    page_start = max(1, page_start)
    page_end = min(total_pages, page_end)
    tag = f"{page_start}_{page_end}"
    print(f"[书籍] {input_pdf.name} | 共 {total_pages} 页 | 本次处理 {page_start}-{page_end} 页", flush=True)

    paras_cache = paras_cache_path(work_dir, tag)
    trans_cache = trans_cache_path(work_dir, tag)

    if stage in ("ocr", "all"):
        ocr_pages = run_ocr(input_pdf, page_start, page_end, cfg, key, work_dir,
                            force=force_ocr, progress_cb=progress_cb)
        (work_dir / f"ocr_pages_{tag}.json").write_text(json.dumps(ocr_pages, ensure_ascii=False), encoding="utf-8")
        paras = postprocess_pages(ocr_pages, cfg)
        paras_cache.write_text(
            json.dumps({"version": PARAS_CACHE_VERSION, "paragraphs": paras}, ensure_ascii=False, indent=1),
            encoding="utf-8",
        )
        print(f"[后处理] {len(paras)} 个结构单元（含跨页续段合并）", flush=True)
        if progress_cb:
            progress_cb("postprocess", paragraphs=len(paras))
        if stage == "ocr":
            return {"paragraphs": len(paras), "out_dir": str(out_dir)}

    if not paras_cache.exists():
        hint = ""
        if (work_dir / f"paragraphs_{tag}.json").exists():
            hint = "（检测到旧版 paragraphs_*.json，分段逻辑已升级，请重跑 --stage ocr 生成新缓存）"
        raise RuntimeError(f"未找到段落缓存 {paras_cache}，请先运行 --stage ocr 或 --stage all{hint}")
    paras = load_paras_cache(paras_cache)

    if stage == "translate":
        trans = translate_paragraphs(paras, cfg, key, trans_cache, progress_cb=progress_cb)
        return {"paragraphs": len(paras), "out_dir": str(out_dir)}

    if stage == "export":
        trans = translations_from_cache(paras, cfg, trans_cache)
    else:
        trans = translate_paragraphs(paras, cfg, key, trans_cache, progress_cb=progress_cb)

    title = input_pdf.stem.strip()
    source = f"DeepSeek OCR API + {cfg['model']}"
    out_cfg = cfg.get("output", {})
    result: dict[str, Any] = {"paragraphs": len(paras), "out_dir": str(out_dir)}
    if out_cfg.get("bilingual_md", True):
        p = out_dir / "bilingual.md"
        p.write_text(render_markdown(paras, trans, title, source), encoding="utf-8")
        result["bilingual_md"] = str(p)
    if out_cfg.get("translation_md", True):
        p = out_dir / "translation.md"
        p.write_text(render_translation_md(paras, trans, title), encoding="utf-8")
        result["translation_md"] = str(p)
    if out_cfg.get("dual_pdf", True):
        p = out_dir / "bilingual_dual.pdf"
        render_dual_pdf(paras, trans, p, title)
        result["bilingual_dual.pdf"] = str(p)
    print("[完成]", {k: v for k, v in result.items() if k != "paragraphs" and k != "out_dir"}, flush=True)
    if progress_cb:
        progress_cb("done", files=result)
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description="扫描书籍双语对照翻译（DeepSeek OCR + flash）")
    ap.add_argument("--input", "-i", required=True, help="输入 PDF 路径")
    ap.add_argument("--out", "-o", default=None, help="输出目录")
    ap.add_argument("--config", "-c", default=None, help="每本书配置文件 JSON")
    ap.add_argument("--pages", default=None, help="页码范围，如 205-214；默认全书")
    ap.add_argument("--stage", choices=["all", "ocr", "translate", "export"], default="all")
    ap.add_argument("--api-key", default=None, help="DeepSeek API Key（建议用环境变量）")
    ap.add_argument("--force-ocr", action="store_true", help="忽略 OCR 缓存重新识别")
    args = ap.parse_args()
    inp = Path(args.input)
    out_dir = Path(args.out) if args.out else inp.parent / (inp.stem + "_translated")
    translate_book(inp, out_dir, api_key=args.api_key, config_path=args.config,
                   pages=args.pages, stage=args.stage, force_ocr=args.force_ocr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
