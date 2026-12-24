# booktranslate

把**扫描版外文书籍 PDF** 变成**中文双语对照读物**的命令行工具与网页界面。

```
PDF 分片 → DeepSeek OCR API → 版面后处理 → deepseek-flash 逐段翻译
        → 左右双栏对照 PDF / 逐段对照 Markdown / 纯中文译文
```

不需要本地 GPU、不需要自己装 OCR 模型：OCR 与翻译都走 DeepSeek 远程 API，本地只负责排版后处理与产物渲染。

![双栏对照 PDF 预览](examples/demo/preview.png)

> 上图由 `examples/make_demo.py` 离线生成：原文取自公有领域作品《Alice's Adventures in Wonderland》(1865) 开篇三段，中文为仓库自译，仅用于展示输出排版。

---

## 特性

- **扫描件直接可用**：按页数分片调用 DeepSeek OCR，保留段落、粗斜体、标点；少数密排页触发长度上限时自动拆半重试，单页超长时用 `pypdfium2` 渲染切片兜底，避免静默丢字。
- **版面后处理**：跨页重复页眉/页脚自动识别剔除、页码剔除、空行分段、跨页续段合并、行尾连字符断词还原、短行小标题识别（保留原文字体强调）。
- **术语一致**：支持每本书单独的术语表（glossary），全篇强制统一译名。
- **文风可选**：`novel` / `essay` / `biography` / `nonfiction` 四套提示词；翻译时附带前段末尾作为语境，改善指代。
- **三种产物**：左右双栏对照 PDF（按句对齐切分，避免跨页大片留白）、逐段对照 Markdown、纯中文译文 Markdown。
- **断点续传**：OCR 分片、译文逐块落盘缓存，中断后重跑只补缺失部分；`--stage ocr|translate|export` 可分阶段执行。
- **低成本**：关闭思考模式（`thinking: disabled`）后 `deepseek-flash` 翻译整本 260 页约 0.6–1.2 元，OCR 约 0.39 元（以官方定价为准）。
- **附带 Web 版**：`web/` 提供零第三方框架的本地网页界面（Python 标准库 HTTP 服务 + 原生 JS）。

## 工作流程

```mermaid
flowchart LR
    A[扫描版 PDF] --> B[分片 n 页/片]
    B --> C[DeepSeek OCR API]
    C -->|finish_reason=length| C1[拆半 / 切片重试]
    C --> D[版面后处理<br/>去页眉页码 · 空行分段 · 跨页合并 · 标题识别]
    D --> E[deepseek-flash 逐段翻译<br/>术语表 · 文风 · 前段语境]
    E --> F1[对照 Markdown]
    E --> F2[纯译文 Markdown]
    E --> F3[双栏对照 PDF]
    D -. 缓存 .-> W[(work/)]
    E -. 缓存 .-> W
```

## 快速开始

### 1. 安装

需要 Python 3.10+。

```bash
git clone https://github.com/<your-name>/booktranslate.git
cd booktranslate
pip install -r requirements.txt
```

### 2. 设置 API Key

```bash
# Linux / macOS
export DEEPSEEK_API_KEY=sk-xxxx
# Windows PowerShell
$env:DEEPSEEK_API_KEY = "sk-xxxx"
```

密钥只从环境变量或 `--api-key` 读取，不写入任何配置文件与缓存。

### 3. 翻译一本书

```bash
# 全书（产物默认输出到 book_translated/）
python booktranslate.py -i book.pdf

# 指定输出目录、页码范围与本书配置
python booktranslate.py -i book.pdf -o out/book --pages 205-214 --config configs/example.book.json
```

常用参数：

| 参数 | 说明 |
| --- | --- |
| `-i, --input` | 输入 PDF 路径（必填） |
| `-o, --out` | 输出目录，默认 `<PDF 所在目录>/<PDF 文件名>_translated` |
| `-c, --config` | 本书配置 JSON，局部覆盖内置默认值 |
| `--pages` | 页码范围，如 `205-214`，默认全书 |
| `--stage` | `all`（默认）/ `ocr` / `translate` / `export` |
| `--api-key` | DeepSeek API Key，建议改用环境变量 |
| `--force-ocr` | 忽略 OCR 分片缓存重新识别 |

分阶段执行（便于先确认 OCR 质量再花钱翻译）：

```bash
python booktranslate.py -i book.pdf --stage ocr        # 只做 OCR + 版面整理
python booktranslate.py -i book.pdf --stage translate  # 复用 OCR 缓存，只翻译
python booktranslate.py -i book.pdf --stage export     # 用已有译文重新渲染产物
```

### 4. 查看产物

输出目录下：

| 文件 | 内容 |
| --- | --- |
| `bilingual_dual.pdf` | A4 横向左右双栏对照，左原文右译文，按句对齐分块 |
| `bilingual.md` | 逐段对照 Markdown，适合审校、导入笔记软件 |
| `translation.md` | 纯中文译文 Markdown |
| `work/` | 缓存：`ocr/` 分片识别结果、`ocr_pages_*.json`、`paragraphs_v2_*.json`、`translations_v2_*.json` |

> `work/` 既是缓存也是断点续传的依据，翻译中断后直接重跑同一命令即可。缓存文件名带格式版本号（当前 `v2`，空行即段落边界）；旧版 `paragraphs_*.json` / `translations_*.json` 不会被混用，重跑 `--stage ocr` 会复用 `work/ocr/` 分片缓存，不重复计费。

## 配置项

配置文件是 JSON，键可只写需要覆盖的部分（嵌套字典按键合并）。完整示例见 [`configs/example.book.json`](configs/example.book.json)。

| 键 | 默认值 | 说明 |
| --- | --- | --- |
| `model` | `deepseek-flash` | 翻译模型 |
| `base_url` | `https://api.deepseek.com` | API 基地址，可换成兼容接口 |
| `chunk_pages` | `25` | 单次 OCR 提交页数（OCR 接口单次 180s 时限，建议 20–30） |
| `max_chars_per_request` | `1800` | 单次翻译请求的字符上限，超长段落按句切分 |
| `concurrency` | `3` | 翻译并发数 |
| `temperature` | `0.3` | 翻译温度（配合 `thinking: disabled` 生效） |
| `timeout` | `120` | 单次翻译请求超时（秒） |
| `max_retries` / `retry_backoff` | `4` / `1.5` | 重试次数与线性退避基数（秒） |
| `style` | `nonfiction` | 文风：`novel` / `essay` / `biography` / `nonfiction` |
| `glossary` | `{}` | 术语表 `{"原文": "译文"}`，翻译时强制遵循 |
| `header_patterns` | `[]` | 额外的页眉/页脚正则（命中即整行剔除） |
| `use_context` | `true` | 翻译时附带前段末尾作为语境 |
| `output.bilingual_md` | `true` | 是否输出逐段对照 Markdown |
| `output.translation_md` | `true` | 是否输出纯译文 Markdown |
| `output.dual_pdf` | `true` | 是否输出左右双栏对照 PDF |

## Web 界面

```bash
python web/server.py                 # 默认 http://127.0.0.1:8000
HOST=0.0.0.0 PORT=8080 python web/server.py
```

- 上传 PDF（≤ 200 MiB，受 DeepSeek OCR 限制实际为 100 MiB / 1000 页内）、填写 Key、选页码范围/文风/术语表，实时进度条，完成后下载三种产物。
- Key 只保存在进程内存的当前任务里，任务结束或失败即清除，不写文件、不写日志、不落浏览器。
- 服务默认只监听 `127.0.0.1`；没有鉴权，若绑定 `0.0.0.0` 请自行放在可信内网或反代之后。
- 任务状态在内存中，上传与结果文件落在 `web/data/`（已在 `.gitignore` 中），**重启后历史任务不可下载**，请及时取走产物；`web/data/` 不会自动清理。

HTTP 接口：

| 方法与路径 | 说明 |
| --- | --- |
| `POST /api/upload?name=book.pdf` | 请求体为 PDF 二进制，返回 `job_id`、页数、大小 |
| `POST /api/start` | JSON：`job_id` `api_key` `pages` `style` `glossary_text` `chunk_pages` `concurrency` |
| `GET /api/status/<job_id>` | 阶段、百分比、错误信息、可下载文件列表 |
| `GET /api/download/<job_id>/<文件名>` | 下载 `bilingual_dual.pdf` / `bilingual.md` / `translation.md` |

## 成本与耗时参考

2026-12 实测（以 DeepSeek 官方最新价格为准）：

- OCR：约 1.5 元 / 1000 页，10 页约 4.7 秒；260 页全书约 0.39 元。
- 翻译：`deepseek-flash` 在空闲时段输入 1 元 / 输出 4 元每百万 token，260 页约 0.6–1.2 元。
- 1 个 OCR 分片（25 页）通常数十秒；翻译并发 3 时，10 页样张全流程约 1–2 分钟（含 OCR）。

## 已知限制

- **标题识别是启发式**：不含句末标点、不超过 85 字符且不超过 11 词的短行会被当作小标题。对小标题密集的非虚构/报告类书籍效果好；纯小说可能把独立短句误判为标题，可通过后处理调整 `is_heading` 规则。
- **OCR 质量取决于扫描件**：模糊、倾斜、密排页可能触发长度截断（已有拆半 + 切片兜底），确实辨认不清的残留文字会以 `[OCR 未识别]` 占位并跳过翻译。
- **字体**：双栏 PDF 自动探测 Windows / Linux / macOS 常见中英文字体；全部缺失时回退 reportlab 内置 `STSong-Light`（无需字体文件的 CID 字体，部分阅读器需安装亚洲字体包）。
- **仅面向扫描书籍**：原生带文字层 PDF 未做原位回填，仍按图片/分片方式重新 OCR。
- **`thinking: disabled` 为 DeepSeek 专有字段**：若把 `base_url` 换成其他兼容接口，请确认该字段是否被接受。
- 单文件工具 `booktranslate.py` 约 800 行，尚无 pip 包与 `pyproject.toml`。

## 项目结构

```
booktranslate/
├── booktranslate.py          # 核心库 + CLI：OCR 分片、版面后处理、翻译、渲染
├── configs/
│   └── example.book.json     # 每本书配置示例（术语表、页眉正则、文风）
├── web/
│   ├── server.py             # 标准库 HTTP 服务（上传/任务/进度/下载）
│   ├── index.html            # 原生 JS 前端（单文件，无构建）
│   └── requirements.txt      # 引用根 requirements.txt
├── examples/
│   ├── make_demo.py          # 离线生成 demo 产物（不需 API Key）
│   └── demo/                 # 演示用双语 Markdown / 双栏 PDF / 预览图
├── tests/
│   └── test_booktranslate.py # 离线单元测试（unittest，无网络依赖）
├── .github/workflows/ci.yml  # GitHub Actions：3.10 / 3.12 / 3.13 跑测试
├── requirements.txt
├── LICENSE                   # MIT
└── README.md
```

## 开发与测试

```bash
python -m unittest discover -s tests -v      # 22 个离线测试，不调用任何 API
python examples/make_demo.py                 # 重新生成 examples/demo/ 下的示例产物
```

测试覆盖：配置合并、页眉页码剔除、空行分段、跨页续段与连字符还原、标题识别、提示词与术语表、译文对齐切分、Markdown/PDF 渲染、无字体环境回退、`stage=export` 离线导出、旧版段落缓存拒绝。

## 隐私与合规

- 使用本工具即意味着**将 PDF 文件及识别文本上传至 DeepSeek API** 进行 OCR 与翻译，请自行确认内容不涉密、不违反所在地区法规与平台条款。
- 请仅翻译你合法持有或已获授权的书籍；请勿将受版权保护的作品译文公开分发或用于商业用途。
- 本仓库**不包含任何真实书籍原文、译文或扫描件**，`examples/` 仅含公有领域短文与自译示例。

## Roadmap

- [ ] `pyproject.toml` 打包与 `booktranslate` 命令入口
- [ ] DOCX / EPUB 产物
- [ ] 小标题识别阈值可配置，适配纯小说
- [ ] 术语表自动抽取与复用
- [ ] Web 版任务持久化与自动清理

## License

[MIT](LICENSE)

## English summary

**booktranslate** converts scanned foreign-language book PDFs into Chinese bilingual editions: PDF chunking → DeepSeek OCR API → layout post-processing (header/footer stripping, paragraph & cross-page merging, heading detection) → paragraph-by-paragraph translation with `deepseek-flash` (glossary, style presets, resume-safe cache) → side-by-side dual-column PDF plus bilingual and translated Markdown. A zero-dependency local web UI lives in `web/`. Python 3.10+, `pip install -r requirements.txt`, export `DEEPSEEK_API_KEY`, then `python booktranslate.py -i book.pdf`. No book content is bundled; only public-domain demo text is included.
