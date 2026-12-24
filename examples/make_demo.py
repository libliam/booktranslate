#!/usr/bin/env python3
"""离线生成示例产物（不调用任何 API）。

内容取自公有领域作品《Alice's Adventures in Wonderland》(1865) 开篇数段，
中文译文为本仓库自译，仅用于展示输出格式。

用法：
    python examples/make_demo.py            # 在 examples/demo/ 下生成 markdown / PDF / 预览图
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import booktranslate as bt  # noqa: E402

DEMO_DIR = ROOT / "examples" / "demo"

TITLE = "Alice's Adventures in Wonderland (excerpt)"
SOURCE = "demo（公有领域原文 + 自译示例）"

PARAS = [
    {"page": 1, "kind": "heading", "text": "CHAPTER I. Down the Rabbit-Hole"},
    {
        "page": 1,
        "kind": "text",
        "text": (
            "Alice was beginning to get very tired of sitting by her sister on the bank, and of having "
            "nothing to do: once or twice she had peeped into the book her sister was reading, but it "
            "had no pictures or conversations in it, \"and what is the use of a book,\" thought Alice, "
            "\"without pictures or conversations?\""
        ),
    },
    {
        "page": 1,
        "kind": "text",
        "text": (
            "So she was considering in her own mind (as well as she could, for the hot day made her "
            "feel very sleepy and stupid), whether the pleasure of making a daisy-chain would be worth "
            "the trouble of getting up and picking the daisies, when suddenly a White Rabbit with pink "
            "eyes ran close by her."
        ),
    },
    {
        "page": 1,
        "kind": "text",
        "text": (
            "There was nothing so very remarkable in that; nor did Alice think it so very much out of "
            "the way to hear the Rabbit say to itself, \"Oh dear! Oh dear! I shall be late!\" But when "
            "the Rabbit actually took a watch out of its waistcoat-pocket, and looked at it, and then "
            "hurried on, Alice started to her feet, for it flashed across her mind that she had never "
            "before seen a rabbit with either a waistcoat-pocket, or a watch to take out of it, and "
            "burning with curiosity, she ran across the field after it."
        ),
    },
]

TRANS = [
    "第一章　掉进兔子洞",
    (
        "爱丽丝挨着姐姐坐在河岸边，开始觉得无聊透顶：没什么事可做。她朝姐姐读的那本书里瞟了一两眼，"
        "可书上既没有插图，也没有对话。“一本书里要是一没有插图、二没有对话，”爱丽丝心想，"
        "“那它还有什么用呢？”"
    ),
    (
        "于是她在心里盘算着（也只能勉强算一算，因为天太热，她困得发昏，脑子也钝了）："
        "编个雏菊花环的乐趣，值不值得费劲站起来去采花呢？就在这时，一只长着粉红眼睛的白兔从她身边跑了过去。"
    ),
    (
        "这事本来没什么稀奇，听到兔子自言自语“哎呀！哎呀！我要迟到了！”，爱丽丝也不觉得有多离奇。"
        "可当那只兔子真的从背心口袋里掏出一块表来看了一眼，又匆匆赶路时，爱丽丝一下子跳起身来——"
        "她猛然想到，自己从没见过哪只兔子有背心口袋，更没见过它能从里面掏出表来。"
        "她满怀好奇，穿过田野追了上去。"
    ),
]


def main() -> int:
    DEMO_DIR.mkdir(parents=True, exist_ok=True)
    (DEMO_DIR / "bilingual.md").write_text(
        bt.render_markdown(PARAS, TRANS, TITLE, SOURCE), encoding="utf-8")
    (DEMO_DIR / "translation.md").write_text(
        bt.render_translation_md(PARAS, TRANS, TITLE), encoding="utf-8")
    bt.render_dual_pdf(PARAS, TRANS, DEMO_DIR / "bilingual_dual.pdf", TITLE)

    try:
        import pypdfium2 as pdfium

        pdf = pdfium.PdfDocument(str(DEMO_DIR / "bilingual_dual.pdf"))
        img = pdf[0].render(scale=2.0).to_pil()
        img.save(DEMO_DIR / "preview.png")
    except ImportError:
        print("未安装 pypdfium2，跳过预览图生成")

    print("demo 已生成：", sorted(p.name for p in DEMO_DIR.iterdir()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
