"""booktranslate 离线单元测试（不调用任何外部 API）。

运行：python -m unittest discover -s tests -v
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import booktranslate as bt  # noqa: E402

HAS_REPORTLAB = importlib.util.find_spec("reportlab") is not None
HAS_NET_DEPS = all(importlib.util.find_spec(m) is not None for m in ("requests", "pypdf"))


class TestConfig(unittest.TestCase):
    def test_defaults(self):
        cfg = bt.load_config(None)
        self.assertEqual(cfg["model"], "deepseek-flash")
        self.assertEqual(cfg["style"], "nonfiction")
        self.assertEqual(cfg["source_lang"], "en")
        # 默认只输出双栏 PDF；Markdown 产物需显式开启
        self.assertTrue(cfg["output"]["dual_pdf"])
        self.assertFalse(cfg["output"]["bilingual_md"])
        self.assertFalse(cfg["output"]["translation_md"])

    def test_merge_user_config_keeps_other_defaults(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "book.json"
            p.write_text(json.dumps({
                "style": "novel",
                "glossary": {"Foo": "福"},
                "output": {"bilingual_md": True},
            }), encoding="utf-8")
            cfg = bt.load_config(p)
        self.assertEqual(cfg["style"], "novel")
        self.assertEqual(cfg["glossary"], {"Foo": "福"})
        # 局部覆盖 output，其余键保留默认值
        self.assertTrue(cfg["output"]["bilingual_md"])
        self.assertFalse(cfg["output"]["translation_md"])
        self.assertTrue(cfg["output"]["dual_pdf"])
        self.assertEqual(cfg["chunk_pages"], 25)


class TestTextHelpers(unittest.TestCase):
    def test_norm_header(self):
        self.assertEqual(bt.norm_header("MAP Report — 12"), "mapreport")
        self.assertEqual(bt.norm_header("  Chapter 3 "), "chapter")

    def test_is_page_number(self):
        self.assertTrue(bt.is_page_number("12"))
        self.assertTrue(bt.is_page_number(" 304 "))
        self.assertFalse(bt.is_page_number("xii"))
        self.assertFalse(bt.is_page_number("12a"))

    def test_split_long_paragraph_short(self):
        self.assertEqual(bt.split_long_paragraph("short text", 100), ["short text"])

    def test_split_long_paragraph_long(self):
        text = " ".join(f"Sentence number {i} is here." for i in range(40))
        parts = bt.split_long_paragraph(text, 120)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(p) <= 120 for p in parts))
        self.assertEqual(" ".join(parts).split(), text.split())

    def test_join_hyphenated(self):
        self.assertEqual(bt.join_hyphenated("exam-", "ple"), "example")
        self.assertEqual(bt.join_hyphenated("hello", "world"), "hello world")
        # 大写开头不视为断词
        self.assertEqual(bt.join_hyphenated("well-", "Known"), "well- Known")

    def test_strip_ocr_marks(self):
        s = "before<｜ref｜>kept<｜/ref｜><｜box｜>x1,y1<｜/box｜>after"
        self.assertEqual(bt.strip_ocr_marks(s), "beforekeptafter")

    def test_heading_display_strips_hash_marks(self):
        self.assertEqual(bt.heading_display("## Chapter One"), "Chapter One")
        self.assertEqual(bt.heading_display("### A ###"), "A ###")
        self.assertEqual(bt.heading_display("Chapter One"), "Chapter One")

    def test_pretty_footnotes(self):
        s = r"Text\(^6\) more \( ^{12} \) and \(^®\) end"
        self.assertEqual(bt.pretty_footnotes(s), "Text⁶ more ¹² and ® end")

    def test_trans_key_is_content_based(self):
        a = bt.trans_key("t", "Hello world.")
        self.assertEqual(a, bt.trans_key("t", "Hello world."))
        self.assertNotEqual(a, bt.trans_key("t", "Hello world!"))
        self.assertNotEqual(a, bt.trans_key("h", "Hello world."))
        self.assertTrue(a.startswith("t:"))
        self.assertEqual(len(a), 2 + 20)


class TestLayoutCleanup(unittest.TestCase):
    """OCR 垃圾过滤、异语幻觉过滤、标题合并、强调语去重、折行整句合并。"""

    def test_is_ocr_garbage(self):
        self.assertTrue(bt.is_ocr_garbage(""))
        self.assertTrue(bt.is_ocr_garbage("• • · — - _ "))
        self.assertTrue(bt.is_ocr_garbage("•" * 60 + " " + "• " * 10))
        self.assertTrue(bt.is_ocr_garbage("Paragraph text here. " * 10 + "<td>1</td>" * 12))
        self.assertFalse(bt.is_ocr_garbage("This is a normal paragraph about the subject."))

    def test_is_wrong_language(self):
        zh = "这是一段几乎全部由中文组成的段落，显然不像是英文原书里的正文内容。"
        self.assertTrue(bt.is_wrong_language(zh, "en"))
        self.assertFalse(bt.is_wrong_language(zh, "zh"))
        self.assertFalse(bt.is_wrong_language("Short 中文", "en"))
        self.assertFalse(bt.is_wrong_language("This is a normal English paragraph.", "en"))

    def test_postprocess_filters_garbage_and_wrong_language(self):
        pages = [
            {"pdf_page": 1, "text": "• • • • • • • • • • • • • • • • • • • • • • • • • • • • • • • • • • • • • • • • • • • • • • • • • •"},
            {"pdf_page": 2, "text": "这是一整段被幻觉出来的中文内容，用来检验异语过滤是否生效，应该被整段丢弃掉。\n\nThis is the real English paragraph of the page."},
        ]
        paras = bt.postprocess_pages(pages, {"header_patterns": [], "source_lang": "en"})
        self.assertEqual([p["text"] for p in paras], ["This is the real English paragraph of the page."])

    def test_merge_adjacent_headings_and_camel_split(self):
        paras = [
            {"page": 1, "kind": "heading", "text": "WhyYou"},
            {"page": 1, "kind": "heading", "text": "Can't Be"},
            {"page": 1, "kind": "heading", "text": "Anything You"},
            {"page": 1, "kind": "heading", "text": "Want to Be"},
            {"page": 1, "kind": "text", "text": "Body paragraph."},
        ]
        merged = bt.merge_adjacent_headings(paras)
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0]["text"], "Why You Can't Be Anything You Want to Be")
        self.assertTrue(merged[0].get("merged_heading"))

    def test_merge_adjacent_headings_skips_toc(self):
        paras = [
            {"page": 1, "kind": "heading", "text": "Chapter One"},
            {"page": 1, "kind": "heading", "text": "1. Introduction 12"},
            {"page": 1, "kind": "heading", "text": "Chapter Two"},
        ]
        merged = bt.merge_adjacent_headings(paras)
        self.assertEqual([p["text"] for p in merged],
                         ["Chapter One", "1. Introduction 12", "Chapter Two"])

    def test_drop_duplicate_callouts(self):
        body = ("The quick brown fox jumps over the lazy dog while the curious cat watches "
                "from the windowsill and wonders about the nature of the afternoon light.")
        paras = [
            {"page": 1, "kind": "text", "text": body},
            {"page": 1, "kind": "text", "text": "The quick brown fox jumps"},
            {"page": 1, "kind": "text", "text": "over the lazy dog"},
        ]
        kept = bt.drop_duplicate_callouts(paras)
        self.assertEqual([p["text"] for p in kept], [body])

    def test_merge_wrapped_lines(self):
        paras = [
            {"page": 1, "kind": "text", "text": "“We hold these truths to be"},
            {"page": 1, "kind": "text", "text": "self-evident, that all men are created"},
            {"page": 1, "kind": "text", "text": "equal.”"},
            {"page": 1, "kind": "heading", "text": "Plan, Strategize"},
            {"page": 1, "kind": "heading", "text": "Control, Manage"},
        ]
        merged = bt.merge_wrapped_lines(paras)
        texts = [p["text"] for p in merged]
        self.assertIn("“We hold these truths to be self-evident, that all men are created equal.”", texts)
        self.assertTrue(any(p.get("merged_wrapped") for p in merged))
        self.assertIn("Plan, Strategize", texts)
        self.assertIn("Control, Manage", texts)

    def test_merge_wrapped_lines_does_not_merge_two_independent_lines(self):
        paras = [
            {"page": 1, "kind": "text", "text": "This is the first short sentence."},
            {"page": 1, "kind": "text", "text": "And the second one follows here."},
        ]
        merged = bt.merge_wrapped_lines(paras)
        self.assertEqual(len(merged), 2)

    def test_merge_wrapped_lines_keeps_parallel_items(self):
        paras = [
            {"page": 1, "kind": "text", "text": "employers—Spark innovation"},
            {"page": 1, "kind": "text", "text": "educators—Inspire students"},
        ]
        merged = bt.merge_wrapped_lines(paras)
        self.assertEqual([p["text"] for p in merged],
                         ["employers—Spark innovation", "educators—Inspire students"])


class TestPostprocess(unittest.TestCase):
    def _pages(self, p1_lines, p2_lines=None):
        pages = [{"pdf_page": 1, "text": "\n".join(p1_lines)}]
        if p2_lines is not None:
            pages.append({"pdf_page": 2, "text": "\n".join(p2_lines)})
        return pages

    def test_headers_page_numbers_and_cross_page_merge(self):
        pages = self._pages(
            [
                "THE SAMPLE BOOK",
                "12",
                "CHAPTER ONE",
                "This is the first paragraph of the sample book.",
                "",
                "The second paragraph begins here and continues past the bottom of this page into the next page which is very long",
            ],
            [
                "THE SAMPLE BOOK",
                "13",
                "needed here so that the sentence finally comes to its proper and natural ending at last.",
                "",
                "The third paragraph is short and ends here.",
            ],
        )
        paras = bt.postprocess_pages(pages, {"header_patterns": []})
        kinds = [(p["kind"], p["page"]) for p in paras]
        self.assertEqual(kinds, [("heading", 1), ("text", 1), ("text", 1), ("text", 2)])
        self.assertEqual(paras[0]["text"], "CHAPTER ONE")
        self.assertEqual(paras[1]["text"], "This is the first paragraph of the sample book.")
        merged = paras[2]
        self.assertTrue(merged.get("cross_page"))
        self.assertIn("very long needed here", merged["text"])
        self.assertEqual(paras[3]["text"], "The third paragraph is short and ends here.")
        # 页眉与页码不应出现在任何段落中
        joined = "\n".join(p["text"] for p in paras)
        self.assertNotIn("THE SAMPLE BOOK", joined)
        self.assertNotIn("12", joined)

    def test_cross_page_hyphen_rejoin(self):
        pages = self._pages(
            [
                "This very long sentence continues across the page and ends with an inter-",
            ],
            [
                "national agreement that was signed by everyone involved in the meeting that day.",
            ],
        )
        paras = bt.postprocess_pages(pages, {"header_patterns": []})
        self.assertEqual(len(paras), 1)
        self.assertIn("an international agreement", paras[0]["text"])

    def test_header_patterns_config(self):
        pages = self._pages(
            [
                "Sample Running Head",
                "Real content of the paragraph.",
            ],
        )
        paras = bt.postprocess_pages(pages, {"header_patterns": [r"^Sample Running Head$"]})
        self.assertEqual([p["text"] for p in paras], ["Real content of the paragraph."])


class TestPrompts(unittest.TestCase):
    def test_style_and_glossary(self):
        s = bt.make_system_prompt({"style": "novel", "glossary": {"Foo": "福"}})
        self.assertIn("文学翻译家", s)
        self.assertIn("Foo -> 福", s)

    def test_unknown_style_falls_back(self):
        s = bt.make_system_prompt({"style": "unknown", "glossary": {}})
        self.assertIn("非虚构", s)
        self.assertNotIn("术语表", s)


class TestExport(unittest.TestCase):
    PARAS = [
        {"page": 1, "kind": "heading", "text": "Chapter One"},
        {"page": 1, "kind": "text", "text": "Hello world."},
        {"page": 1, "kind": "text", "text": "[OCR 未识别：模糊]"},
        {"page": 2, "kind": "text", "text": "Second paragraph."},
    ]
    TRANS = ["第一章", "你好，世界。", "", "第二段。"]

    def test_render_markdown(self):
        md = bt.render_markdown(self.PARAS, self.TRANS, "T", "src")
        self.assertIn("# T", md)
        self.assertIn("## Chapter One", md)
        self.assertIn("**原文**", md)
        self.assertIn("你好，世界。", md)
        self.assertIn("> [OCR 未识别：模糊]", md)

    def test_render_markdown_strips_existing_heading_marks(self):
        paras = [{"page": 1, "kind": "heading", "text": "## Chapter One"}]
        md = bt.render_markdown(paras, ["第一章"], "T", "src")
        self.assertIn("\n## Chapter One\n", md)
        self.assertNotIn("## ##", md)

    def test_split_aligned_hard_splits_unpunctuated_block(self):
        en = " ".join(f"word{i}" for i in range(120))   # 无句末标点的连排长块
        zh = "无标点超长文本" * 60
        pairs = bt._split_aligned(en, zh, max_chars=200)
        self.assertGreater(len(pairs), 1)
        self.assertTrue(all(len(a) <= 200 for a, _ in pairs))
        self.assertEqual("".join(b for _, b in pairs), zh)

    def test_render_translation_md_skips_empty(self):
        md = bt.render_translation_md(self.PARAS, self.TRANS, "T")
        self.assertIn("## 第一章", md)
        self.assertIn("第二段。", md)
        self.assertNotIn("OCR 未识别", md)

    def test_split_aligned_short(self):
        self.assertEqual(bt._split_aligned("Hello.", "你好。"), [("Hello.", "你好。")])

    def test_split_aligned_long(self):
        en = " ".join(f"English sentence {i} goes here for testing." for i in range(30))
        zh = "".join(f"这是第{i}个用于测试对齐切分的中文句子。" for i in range(30))
        pairs = bt._split_aligned(en, zh, max_chars=200)
        self.assertGreater(len(pairs), 1)
        self.assertEqual("".join(b for _, b in pairs), zh)
        self.assertEqual(" ".join(a for a, _ in pairs).split(), en.split())

    @unittest.skipUnless(HAS_REPORTLAB, "需要 reportlab")
    def test_dual_pdf_windows_fonts_or_any(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "dual.pdf"
            bt.render_dual_pdf(self.PARAS, self.TRANS, out, "T")
            self.assertTrue(out.read_bytes().startswith(b"%PDF"))

    @unittest.skipUnless(HAS_REPORTLAB, "需要 reportlab")
    def test_dual_pdf_fallback_cid_fonts(self):
        missing = {k: [("Z:/definitely/not/a/font.ttf", 0)] for k in bt.FONT_CANDIDATES}
        with mock.patch.dict(bt.FONT_CANDIDATES, missing, clear=True), tempfile.TemporaryDirectory() as td:
            fonts = bt.register_pdf_fonts()
            self.assertEqual(set(fonts.values()), {"STSong-Light"})
            out = Path(td) / "dual.pdf"
            bt.render_dual_pdf(self.PARAS, self.TRANS, out, "T")
            self.assertTrue(out.read_bytes().startswith(b"%PDF"))


@unittest.skipUnless(HAS_NET_DEPS and HAS_REPORTLAB, "需要 requests / pypdf / reportlab")
class TestTranslateBookExportStage(unittest.TestCase):
    """离线验证：给定已有的段落与译文缓存，`stage=export` 不调 API 即可产出成品。"""

    PARAS = [
        {"page": 1, "kind": "heading", "text": "Chapter One"},
        {"page": 1, "kind": "text", "text": "Hello world."},
    ]

    def _prepare(self, td):
        from pypdf import PdfWriter

        pdf = Path(td) / "book.pdf"
        w = PdfWriter()
        w.add_blank_page(width=200, height=200)
        with open(pdf, "wb") as f:
            w.write(f)
        out = Path(td) / "out"
        (out / "work").mkdir(parents=True)
        bt.paras_cache_path(out / "work", "1_1").write_text(
            json.dumps({"version": bt.PARAS_CACHE_VERSION, "paragraphs": self.PARAS}, ensure_ascii=False),
            encoding="utf-8")
        trans = {
            bt.trans_key("h", "Chapter One"): "第一章",
            bt.trans_key("t", "Hello world."): "你好，世界。",
        }
        bt.trans_cache_path(out / "work", "1_1").write_text(
            json.dumps(trans, ensure_ascii=False), encoding="utf-8")
        return pdf, out

    def test_export_default_outputs_only_dual_pdf(self):
        with tempfile.TemporaryDirectory() as td:
            pdf, out = self._prepare(td)
            res = bt.translate_book(pdf, out, api_key="", stage="export")
        self.assertEqual(res["paragraphs"], 2)
        self.assertIn("bilingual_dual.pdf", res)
        self.assertNotIn("bilingual_md", res)
        self.assertNotIn("translation_md", res)

    def test_export_reuses_hash_keyed_translations_for_markdown(self):
        all_outputs = {"output": {"bilingual_md": True, "translation_md": True, "dual_pdf": True}}
        with tempfile.TemporaryDirectory() as td:
            pdf, out = self._prepare(td)
            res = bt.translate_book(pdf, out, api_key="", stage="export",
                                    config_override=all_outputs)
            bilingual = Path(res["bilingual_md"]).read_text(encoding="utf-8")
            translation = Path(res["translation_md"]).read_text(encoding="utf-8")
            self.assertTrue(Path(res["bilingual_dual.pdf"]).read_bytes().startswith(b"%PDF"))
        self.assertEqual(res["paragraphs"], 2)
        self.assertIn("你好，世界。", bilingual)
        self.assertIn("你好，世界。", translation)
        self.assertIn("## 第一章", translation)

    def test_legacy_para_cache_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "paragraphs_1_1.json"
            p.write_text(json.dumps([{"page": 1, "kind": "text", "text": "x"}]), encoding="utf-8")
            with self.assertRaises(RuntimeError):
                bt.load_paras_cache(p)


class TestWebGlossary(unittest.TestCase):
    def test_parse_glossary(self):
        sys.path.insert(0, str(ROOT / "web"))
        try:
            server = importlib.import_module("server")
        finally:
            sys.path.pop(0)
        g = server.parse_glossary(
            "# comment\nAttachment = 依恋\nMindfulness -> 正念\nFoo：福\nBar → 巴\ninvalid line\n"
        )
        self.assertEqual(g, {"Attachment": "依恋", "Mindfulness": "正念", "Foo": "福", "Bar": "巴"})


if __name__ == "__main__":
    unittest.main()
