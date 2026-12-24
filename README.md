# booktranslate

把**扫描版外文书籍 PDF** 一键变成**中文双语对照读物**：命令行工具 + 本地网页界面。

[![tests](https://github.com/libliam/booktranslate/actions/workflows/ci.yml/badge.svg)](https://github.com/libliam/booktranslate/actions/workflows/ci.yml)
[![license](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![python](https://img.shields.io/badge/python-3.10%2B-brightgreen.svg)](https://www.python.org/)

```
PDF 分片 → DeepSeek OCR → 版面后处理 → deepseek-flash 逐段翻译
        → 左右双栏对照 PDF / 逐段对照 Markdown / 纯中文译文
```

不需要本地 GPU，也不需要自己部署 OCR 模型：识别与翻译都调用 DeepSeek 远程 API，本机只做排版后处理与产物渲染。

![双栏对照 PDF 预览](examples/demo/preview.png)

> 上图由 `examples/make_demo.py` 离线生成：原文为公有领域作品《Alice's Adventures in Wonderland》(1865) 开篇三段，中文译文为仓库自译，仅展示排版效果。**仓库不包含任何真实书籍内容。**

---

## 三步开始

```bash
# 1. 克隆并安装依赖（Python 3.10+）
git clone https://github.com/libliam/booktranslate.git
cd booktranslate
pip install -r requirements.txt

# 2. 设置 DeepSeek API Key（在 https://platform.deepseek.com/api_keys 创建）
export DEEPSEEK_API_KEY=sk-xxxx          # Windows PowerShell: $env:DEEPSEEK_API_KEY = "sk-xxxx"

# 3. 翻译整本书，产物默认输出到 PDF 同目录的 book_translated/
python booktranslate.py -i book.pdf
```

打开 `book_translated/bilingual_dual.pdf` 即是左右双栏对照成品。想先看效果不花钱：运行 `python examples/make_demo.py`，产物在 `examples/demo/`。

## 环境要求

| 项目 | 要求 |
| --- | --- |
| Python | 3.10 及以上（CI 覆盖 3.10 / 3.12 / 3.13） |
| 系统 | Windows / Linux / macOS |
| 网络 | 可访问 `https://api.deepseek.com` |
| 账号 | DeepSeek API Key（按量计费，需有余额） |
| 硬件 | 无 GPU 要求，普通电脑即可（主要耗时在网络请求） |

> 建议使用虚拟环境隔离依赖：`python -m venv .venv`，激活后（Windows：`.venv\Scripts\activate`；macOS/Linux：`source .venv/bin/activate`）再执行 `pip install -r requirements.txt`。国内网络可加 `-i https://pypi.tuna.tsinghua.edu.cn/simple`。

## 快速开始

### 1. 获取 DeepSeek API Key

1. 登录 [DeepSeek 开放平台](https://platform.deepseek.com/)，进入 **API keys** 页面创建新 Key。
2. 账户需有可用余额（本工具按调用量计费，整本 260 页书籍约 1–2 元，见[费用参考](#费用与耗时参考)）。
3. Key 只从环境变量或 `--api-key` 参数读取，**不会**写入任何配置文件或缓存。

设置环境变量（任选其一）：

```bash
# macOS / Linux（当前终端有效；持久化写入 ~/.bashrc 或 ~/.zshrc）
export DEEPSEEK_API_KEY=sk-xxxx

# Windows PowerShell（当前窗口有效；持久化用 setx DEEPSEEK_API_KEY "sk-xxxx" 后重开终端）
$env:DEEPSEEK_API_KEY = "sk-xxxx"

# Windows CMD
set DEEPSEEK_API_KEY=sk-xxxx
```

### 2. 安装与自检

```bash
git clone https://github.com/libliam/booktranslate.git
cd booktranslate
pip install -r requirements.txt

python booktranslate.py --help       # 能看到参数说明即安装成功
```

依赖说明：

- `pypdf`、`requests`、`reportlab`：必需。
- `pypdfium2`：用于少数密排页触发 OCR 长度上限时的切片兜底；不装也能用，只是遇到这类页面时可能提示失败。

### 3. 翻译一本书

```bash
python booktranslate.py -i /path/to/your_book.pdf
```

- 不指定 `-o` 时，产物输出到 PDF 同目录下的 `<文件名>_translated/`。
- 首次可先试译 10 页确认效果，再续跑全书（OCR 结果已缓存，不会重复处理）：

```bash
python booktranslate.py -i book.pdf --pages 205-214 -o out/book    # 先试译 10 页
python booktranslate.py -i book.pdf -o out/book                    # 满意后跑全书，续传复用缓存
```

### 4. 产物说明

```
out/book/
├── bilingual_dual.pdf      # A4 横向左右双栏对照：左原文、右译文，按句对齐分块，避免跨页大片留白
├── bilingual.md            # 逐段对照 Markdown（原文 / 译文交替），适合审校、导入笔记软件
├── translation.md          # 纯中文译文 Markdown
└── work/                   # 缓存目录：ocr/ 分片结果、ocr_pages_*.json、paragraphs_v2_*.json、translations_v2_*.json
```

`work/` 既是缓存也是断点续传的依据：任务中断后，**重跑同一条命令**即可，只会补缺失的翻译；`--stage` 可分阶段执行：

```bash
python booktranslate.py -i book.pdf -o out/book --stage ocr        # 只跑 OCR + 版面整理（可先检查质量）
python booktranslate.py -i book.pdf -o out/book --stage translate  # 复用 OCR 缓存，只翻译
python booktranslate.py -i book.pdf -o out/book --stage export     # 用已有译文重新渲染产物（不调 API）
```

## 命令参数

| 参数 | 说明 |
| --- | --- |
| `-i, --input` | 输入 PDF 路径（必填） |
| `-o, --out` | 输出目录，默认 `<PDF 所在目录>/<PDF 文件名>_translated` |
| `-c, --config` | 本书配置 JSON，只写要覆盖的项（见[配置项](#配置项)） |
| `--pages` | 页码范围，如 `205-214`，默认全书 |
| `--stage` | `all`（默认）/ `ocr` / `translate` / `export` |
| `--api-key` | 直接传 Key（不推荐，会留在命令历史；建议环境变量） |
| `--force-ocr` | 忽略 OCR 分片缓存重新识别（会重新计费） |

带配置与术语表的完整示例：

```bash
python booktranslate.py -i book.pdf -o out/book --config configs/example.book.json
```

## 配置项

配置文件为 JSON，只需写要改的键（嵌套字典按键合并）。完整示例见 [`configs/example.book.json`](configs/example.book.json)。

| 键 | 默认值 | 说明 |
| --- | --- | --- |
| `model` | `deepseek-flash` | 翻译模型 |
| `base_url` | `https://api.deepseek.com` | API 基地址，可换成兼容接口 |
| `chunk_pages` | `25` | 单次 OCR 提交页数（OCR 单次请求 180s 时限，建议 20–30） |
| `max_chars_per_request` | `1800` | 单次翻译请求字符上限；超长段落自动按句切分 |
| `concurrency` | `3` | 翻译并发数 |
| `temperature` | `0.3` | 翻译温度（配合禁用思考模式生效） |
| `timeout` | `120` | 单次翻译请求超时（秒） |
| `max_retries` / `retry_backoff` | `4` / `1.5` | 重试次数与线性退避基数（秒） |
| `style` | `nonfiction` | 文风：`novel` 小说 / `essay` 散文 / `biography` 传记 / `nonfiction` 非虚构 |
| `glossary` | `{}` | 术语表 `{"原文": "译文"}`，翻译时强制统一译名 |
| `header_patterns` | `[]` | 额外的页眉/页脚正则，命中即整行剔除（自动识别之外的补充） |
| `use_context` | `true` | 翻译时附带前段末尾作为语境，改善指代 |
| `output.bilingual_md` | `true` | 输出逐段对照 Markdown |
| `output.translation_md` | `true` | 输出纯译文 Markdown |
| `output.dual_pdf` | `true` | 输出左右双栏对照 PDF |

常用场景：

| 需求 | 做法 |
| --- | --- |
| 统一人名/术语译名 | 在 `glossary` 中列出，如 `"Attachment": "依恋"` |
| 翻译小说 | `"style": "novel"` |
| 某行页眉总是被翻译进正文 | 把该行写进 `header_patterns`（正则） |
| 只要 Markdown 不要 PDF | `"output": {"dual_pdf": false}` |
| 网络慢、想少并发 | `"concurrency": 2`；想更快可调到 `5`（注意接口限流） |

## Web 界面（可选）

不想敲命令可以用自带的本地网页版，零前端构建、零额外依赖：

```bash
python web/server.py                      # 默认 http://127.0.0.1:8000
HOST=0.0.0.0 PORT=8080 python web/server.py
```

浏览器打开后：上传 PDF → 填 DeepSeek API Key → 选页码范围/文风/术语表 → 点「开始翻译」→ 看实时进度 → 下载三种产物。

- API Key 只保存在进程内存的当前任务里，任务结束或失败即清除，不写文件、不写日志、不落浏览器存储。
- 服务默认只监听 `127.0.0.1`；没有登录鉴权，若改用 `0.0.0.0` 请放在可信内网或反向代理之后。
- 上传与生成文件落在 `web/data/`（已在 `.gitignore` 中，不随仓库分发）；任务状态在内存中，**重启服务后历史任务无法下载**，请及时取走产物；`web/data/` 不会自动清理。

| 接口 | 说明 |
| --- | --- |
| `POST /api/upload?name=book.pdf` | 请求体为 PDF 二进制，返回 `job_id`、页数、大小 |
| `POST /api/start` | JSON：`job_id`、`api_key`、`pages`、`style`、`glossary_text`、`chunk_pages`、`concurrency` |
| `GET /api/status/<job_id>` | 阶段、百分比、错误信息、可下载文件列表 |
| `GET /api/download/<job_id>/<文件名>` | 下载 `bilingual_dual.pdf` / `bilingual.md` / `translation.md` |

## 工作流程

```mermaid
flowchart LR
    A[扫描版 PDF] --> B[按页分片]
    B --> C[DeepSeek OCR API]
    C -->|finish_reason=length| C1[拆半重试 / 渲染切片兜底]
    C --> D[版面后处理<br/>去页眉页码 · 空行分段 · 跨页合并 · 小标题识别]
    D --> E[deepseek-flash 逐段翻译<br/>术语表 · 文风 · 前段语境]
    E --> F1[对照 Markdown]
    E --> F2[纯译文 Markdown]
    E --> F3[双栏对照 PDF]
    D -. 落盘 .-> W[(work/ 缓存)]
    E -. 落盘 .-> W
```

几个实现要点：

- **OCR 容错**：某分片出现 `finish_reason=length` 时自动拆半重试；单页仍超限时渲染为图、纵向切片分别识别再拼接去重。
- **版面后处理**：自动统计跨页重复的页首/页尾短行作为页眉页脚剔除；纯数字页码剔除；**OCR 输出中的空行视为段落边界**；上一页末尾无句末标点且下一页开头为正文时合并为跨页续段，并还原行尾连字符断词；满足「不含句末标点 + 不超过 85 字符 + 不超过 11 词」的短行识别为小标题。
- **翻译**：逐段（超长段按句切分）请求，显式传 `thinking: disabled` 关闭思考模式，并附带上段末尾 120 字符作为语境；译文按段落索引缓存，支持中断续传。
- **双栏 PDF**：按句数/字符比例切分长段，使左右两栏逐块对齐，避免整段被推到下一页造成大片留白。

## 费用与耗时参考

2026-12 实测数据，仅作量级参考（请以 DeepSeek 官方最新定价为准）：

- **OCR**：约 1.5 元 / 1000 页；10 页约 4.7 秒，260 页全书约 0.39 元。
- **翻译**：`deepseek-flash` 空闲时段约 输入 1 元 / 输出 4 元 每百万 token，260 页全书约 0.6–1.2 元；默认关闭思考模式是低成本的关键。
- 整体：一本 260 页扫描书全流程约 1–2 元。10 页试译一般 1–2 分钟。

## 常见问题与排障

**提示「缺少 API Key」**
环境变量只在设置它的终端窗口有效。确认 `echo $DEEPSEEK_API_KEY`（PowerShell：`$env:DEEPSEEK_API_KEY`）有值，或在设置后重开终端；也可临时用 `--api-key sk-xxxx`。

**提示「HTTP 401 / 402 / 403」**
401 = Key 无效或复制不完整；402 = 账户余额不足，请到 DeepSeek 平台充值；403 = 无权限或账号受限。

**提示「缺少依赖，请先执行 pip install -r requirements.txt」**
依赖装到了别的 Python 环境，确认 `python -c "import sys; print(sys.executable)"` 与执行 `pip install` 的是同一解释器；建议使用虚拟环境。

**OCR 报大小/页数超限**
单次 OCR 请求有 100 MiB / 1000 页上限，本工具按 `chunk_pages` 自动分片，正常书籍无需手动拆；若网页版上传超过 200 MiB 会被本地服务直接拒绝，可先用 PDF 工具压缩。

**某页文字被截断或整页缺失**
通常是密排页触发了 OCR 长度上限。确认已安装 `pypdfium2`（会自动切片兜底）；仍不理想时，用 `--pages` 单独处理该页并调小 `chunk_pages`。

**翻译到一半中断了**
重跑同一条命令即可，已完成的片段有缓存。想完全重来：删掉 `out/book/work/`（全重跑）；只想重做 OCR：加 `--force-ocr`；只换导出格式：改配置后 `--stage export`。

**PDF 里中文显示为方块/乱码**
双栏 PDF 会自动探测 Windows / Linux / macOS 常见中英文字体；全部缺失时回退到 reportlab 内置 `STSong-Light`。若阅读器不显示，请安装任意中文字体（如 Noto Sans CJK / 微软雅黑 / 黑体）后重新 `--stage export`。

**进度太慢 / 耗时远超预期**
确认处在空闲计费时段；可适当提高 `concurrency`（默认 3，建议不超过 6，过高会被限流重试反而更慢）；OCR 阶段耗时主要取决于 DeepSeek 服务端。

**支持 Word / EPUB 吗？**
当前产物只有 Markdown 与 PDF；Markdown 可用 Pandoc 等工具自行转 Word/EPUB。

**升级后旧缓存还能用吗？**
缓存文件名带格式版本号（当前 `v2`，空行即段落边界）。旧版 `paragraphs_*.json` / `translations_*.json` 不会被混用；重跑 `--stage ocr` 会复用 `work/ocr/` 分片缓存，不重复计费。

## 已知限制

- **标题识别是启发式**：纯小说中独立的短句可能被误判为小标题；本工具更擅长带大量小标题的非虚构/报告类书籍。
- **仅面向扫描书籍**：原生带文字层的 PDF 也会按图片方式重新 OCR，不做原位回填。
- **OCR 质量取决于扫描件**：模糊、倾斜严重处可能残留 `[OCR 未识别]` 占位并跳过翻译，不会凭空补写。
- **`thinking: disabled` 为 DeepSeek 专有字段**：若把 `base_url` 换成其他兼容接口，请确认对方接受该字段。
- 单文件工具 `booktranslate.py` 约 800 行，暂未提供 pip 包 / `pyproject.toml`。

## 项目结构

```
booktranslate/
├── booktranslate.py           # 核心库 + CLI：OCR 分片、版面后处理、翻译、导出
├── configs/
│   └── example.book.json      # 每本书配置示例（术语表、页眉正则、文风）
├── web/
│   ├── server.py              # 标准库 HTTP 服务（上传 / 任务 / 进度 / 下载）
│   ├── index.html             # 原生 JS 单页前端（无构建步骤）
│   └── requirements.txt       # 引用根 requirements.txt
├── examples/
│   ├── make_demo.py           # 离线生成演示产物（无需 API Key）
│   └── demo/                  # 演示用双语 Markdown / 双栏 PDF / 预览图
├── tests/
│   └── test_booktranslate.py  # 22 个离线单元测试（unittest，无网络依赖）
├── .github/workflows/ci.yml   # GitHub Actions：3.10 / 3.12 / 3.13 跑测试
├── requirements.txt
├── LICENSE                    # MIT
└── README.md
```

## 开发与测试

```bash
python -m unittest discover -s tests -v     # 22 个离线测试，不调用任何 API
python examples/make_demo.py                # 重新生成 examples/demo/ 下的示例产物
```

测试覆盖：配置合并、页眉页码剔除、空行分段、跨页续段与连字符还原、小标题识别、提示词与术语表、译文对齐切分、Markdown/PDF 渲染、无字体环境回退、`stage=export` 离线导出、旧版段落缓存拒绝。CI 会在每次 push / PR 时于 Python 3.10、3.12、3.13 上运行同一套测试。

## Roadmap

- [ ] `pyproject.toml` 打包与 `booktranslate` 命令入口
- [ ] DOCX / EPUB 产物
- [ ] 小标题识别阈值可配置，适配纯小说
- [ ] 术语表自动抽取与复用
- [ ] Web 版任务持久化与自动清理

## 隐私与合规

- 使用本工具即意味着**将 PDF 文件及识别文本上传至 DeepSeek API** 进行 OCR 与翻译，请自行确认内容不涉密、不违反所在地区法规与平台条款。
- 请仅翻译你合法持有或已获授权的书籍；请勿将受版权保护的作品译文公开分发或用于商业用途。
- 本仓库不包含任何真实书籍原文、译文或扫描件，`examples/` 仅含公有领域短文与自译示例。

## License

[MIT](LICENSE)

## English summary

**booktranslate** turns scanned foreign-language book PDFs into Chinese bilingual editions. Pipeline: PDF chunking → DeepSeek OCR API → layout post-processing (running header/footer & page-number removal, blank-line paragraph splitting, cross-page paragraph merging, hyphen rejoin, heading detection) → paragraph-by-paragraph translation with `deepseek-flash` (glossary, style presets, context window, resume-safe cache) → side-by-side dual-column PDF plus bilingual and translated Markdown. A zero-dependency local web UI lives in `web/`. Requirements: Python 3.10+, `pip install -r requirements.txt`, a DeepSeek API key in `DEEPSEEK_API_KEY`, then `python booktranslate.py -i your_book.pdf`. No book content is bundled; only a public-domain demo excerpt (Alice in Wonderland, 1865) is included for preview.
