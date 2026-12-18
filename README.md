# doc-forge-verifier

> **零幻觉逐页伴读文档流水线 · 防幻觉质量门禁 · 零 CDN 可检索静态知识站生成器**  
> 纯 Python 3.10+ 标准库实现（PDF 提取可选依赖 `pypdf`），MIT License © 2026 苏炜炜。

---

## 经实战验证的来源（Layer-3 Distillation）

本项目从大规模工程资料整理实践中提炼蒸馏而来，原流水线已完成实测验证：

| 验证维度 | 实测结果 |
| :--- | ---: |
| 源 PDF 规模 | **47 份 PDF / 3,299 页 / 3,043,701 字符** |
| 严格顺序页码核验 | **1,493 / 1,493 页（`1..N` 无缺页、无重页、无乱序）** |
| 大部头参考书索引 | **3 份 / 1,806 页** |
| 提取错误 / 硬错误 / 断链 | **0 / 0 / 0** |
| 核心资料非低文本页词元召回率 | **`>=90%` 占比 99.5%** |

`doc-forge-verifier` 将上述专用脚本通用化、模块化为可直接复用的 CLI 工具与 Python 库，并新增 **Markdown/TXT 切分**、**SHA-256 哈希缓存**、**页眉页脚去噪与版本 diff**、**PR 级 JSON/Markdown 门禁报告** 以及 **零 CDN 离线可检索静态 HTML 站点生成**。

---

## 流水线架构

```mermaid
flowchart LR
    A["源文档<br/>PDF / Markdown / TXT"] --> B["extractor.py<br/>逐页切分 + 低文本/图示检测<br/>+ SHA-256 哈希缓存"]
    B --> C["=== PAGE N === 语料<br/>+ manifest.json"]
    C --> D["companion_builder.py<br/>逐页伴读骨架 + 可插拔精讲钩子<br/>+ 页眉页脚清洗/Diff"]
    D --> E["伴读 Markdown 库<br/>+ 00_总索引.md + _assets/"]
    C --> F["quality_gate.py<br/>防幻觉质量门禁"]
    E --> F
    F -->|"FAIL: 阻断发布"| G["PR 门禁报告<br/>JSON + Markdown"]
    F -->|"PASS: 0 硬错误"| H["site_builder.py<br/>零 CDN / XSS 安全<br/>离线检索静态知识站"]
    H --> I["HTML 站点<br/>侧边栏目录 · 即时搜索 · 明暗主题 · 打印样式"]
```

---

## 核心模块

| 模块 | 职责与亮点 |
| :--- | :--- |
| `docforge/extractor.py` | 逐页提取 PDF（可选 `pypdf`，含 XObject 图像计数与书签 TOC）及 Markdown/TXT（围栏感知切分）；内置**纯 Python 合成 PDF 生成器**与 **PNG 示意图生成器**（零版权依赖）；自动识别 `<30` 字符低文本/扫描页与 `SHA-256` 增量缓存。 |
| `docforge/companion_builder.py` | 生成结构化逐页伴读文档（`## 第 N 页` + `> 原文：` + `- **精讲**：` 可插拔 `annotator` 钩子 + `## 本篇速查表` + 相对路径 `[返回总索引]`）；内置长文本页眉页脚滑动窗口清洗器与统一 diff 对比器。 |
| `docforge/quality_gate.py` | **核心王牌**：① Manifest ↔ 总索引一致性；② 严格顺序页码 `1..N`（缺页/重页/越界/乱序）；③ CommonMark 代码块围栏平衡（支持列表缩进与引用块嵌套 `> \`\`\``，引用退出未闭合即报错）；④ 严格 UTF-8、零 `\ufffd`、零 `\x00`、零裸露 `TODO/FIXME/TBD/PLACEHOLDER`（忽略代码与行内代码）；⑤ 相对路径与 `file://` 链接解析；⑥ 图片完整性（Pillow 或纯 stdlib 魔数校验）与零孤儿资源；⑦ 原文→伴读**词元召回率审计**（英文/数字标识符 + CJK 二元组），输出 PR 就绪 JSON 与 Markdown 报告。 |
| `docforge/site_builder.py` | 零外部 CDN 静态 HTML 站点生成器：纯 Python XSS 安全 Markdown 渲染器（全量转义 + URL 协议白名单 + `</` 注入防护）、侧边栏与页内 TOC、基于 `assets/search_index.js` 的 **`file://` 离线即时检索**、明暗主题切换、每文档质量门禁徽章与 `@media print` 打印 CSS。 |
| `docforge/cli.py` | 提供 `extract`、`scaffold`、`verify`、`build-site`、`demo` 五个子命令。 |

---

## 快速开始

### 1. 安装（零必需依赖）

```bash
# 仅使用 Markdown/TXT 流水线、质量门禁与静态站点：
pip install -e .

# 需要解析 PDF 时安装可选依赖 pypdf（与 Pillow 深度图片校验）：
pip install -e ".[pdf,image]"
```

### 2. 一键运行端到端演示（合成 PDF → 抓错 FAIL → 修复 PASS → 静态站点）

```bash
PYTHONDONTWRITEBYTECODE=1 python -m docforge.cli demo
```

演示流程会自动完成：
1. 在 `demo_output/` 生成零版权 4 页合成 PDF（含低文本图示页与重复页眉页脚）、多页 Markdown 手册与 PNG 架构图；
2. 执行两轮提取（验证第二轮 `SHA-256` 缓存 100% 命中）与页眉页脚去噪 diff；
3. **缺陷拦截阶段（FAIL）**：向草稿注入 5 类典型缺陷（缺失第 4 页、未闭合引用块代码围栏、断链、第 2 页低召回率截断、`TODO` 占位符），验证 `quality_gate` 精准全部捕获；
4. **修复通过阶段（PASS）**：恢复完整伴读文档，验证 0 错误 / 0 警告 / 100% 页码覆盖；
5. **站点构建阶段**：输出可直接离线打开的 `demo_output/site/index.html`（零 CDN，支持 `/` 或 `Ctrl+K` 即时搜索）。

### 3. 分步 CLI 用法

```bash
# Step 1: 逐页提取源文档 -> extracted/raw/* + extracted/manifest.json
python -m docforge.cli extract --source ./sources --out ./extracted --low-text-threshold 30

# Step 2: 生成伴读 Markdown 骨架与总索引（可加 --clean 去页眉页脚，或 --placeholders 生成 TODO 草稿）
python -m docforge.cli scaffold --manifest ./extracted/manifest.json --out ./docs

# Step 3: 运行防幻觉质量门禁并输出 PR 就绪报告
python -m docforge.cli verify \
  --manifest ./extracted/manifest.json \
  --docs ./docs \
  --json-out ./reports/quality_gate_report.json \
  --md-out ./reports/quality_gate_report.md

# Step 4: 构建零 CDN 离线可检索静态 HTML 知识站
python -m docforge.cli build-site \
  --manifest ./extracted/manifest.json \
  --docs ./docs \
  --report ./reports/quality_gate_report.json \
  --out ./site \
  --title "团队技术知识库"
```

---

## Python API 示例

```python
from docforge import (
    build_static_site,
    build_synthetic_pdf,
    extract_corpus,
    scaffold_companions,
    verify_corpus,
)

build_synthetic_pdf("samples/demo.pdf")
extract_corpus("samples", "extracted")
scaffold_companions(
    "extracted/manifest.json",
    "docs",
    annotator=lambda page_num, text, meta: f"第 {page_num} 页核心要点（原文 {len(text.strip())} 字符）。",
)
report = verify_corpus("extracted/manifest.json", "docs")
assert report.passed, f"Quality gate failed: {report.error_count} errors"
build_static_site("extracted/manifest.json", "docs", "site", quality_report=report)
```

---

## 运行测试

```bash
PYTHONDONTWRITEBYTECODE=1 python -m unittest discover -s tests -p "test_*.py" -v
```

测试套件同时兼容 `unittest` 与 `pytest`，覆盖：合成 PDF 提取与低文本检测、SHA-256 缓存、围栏感知 Markdown 切分、页眉页脚清洗与 Diff、自定义精讲钩子、嵌套引用块代码块解析、CJK/ASCII 词元召回计算、全类型缺陷拦截、XSS 转义与零 CDN 校验，以及端到端 `demo`。

---

## 许可证

[MIT License](LICENSE) © 2026 苏炜炜
