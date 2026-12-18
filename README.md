# LaTeX Reader

一个面向 AI 论文写作与审稿工作流的**离线矢量 KaTeX LaTeX 阅读器与行号锚定批注面板**。

不依赖 TeX Live / MiKTeX 编译整篇 PDF，也没有 WASM PDF 浏览器的滚动发糊与卡顿——直接解析 `.tex`（及递归 `\input` / `\include` 子文件、`.bib`、插图）为结构化矢量网页，内置 **AI 修改 Diff 标色追踪**、**划词精确锚定 `.tex` 行号批注**，以及 **Antigravity 原生 Sidecar 插件**与 **Codex / 独立无边框应用窗**两种使用方式。

---

## 核心特性

- **零 PDF 编译延迟**：直接解析 `.tex` 源码，内置离线打包的 KaTeX 0.16.22 矢量数学渲染（支持常用自定义 `\newcommand` 宏展开、方程编号、定理/证明环境、表格、算法伪代码、`.bib` 引用弹窗与跳转）。
- **插图即时预览**：支持 PNG / JPG / WebP，以及通过 PyMuPDF 将 `.pdf` 矢量插图按需高清栅格化并缓存。
- **行号级审阅批注闭环**：在阅读界面选中任意文本或公式块添加批注，自动携带精确 `(file, lineStart, lineEnd, quote)` 落盘到论文目录的 `.latex-reader-comments.json`；一键复制指令发给 Antigravity / Codex，AI 修改 `.tex` 后自动回写回复并标记 `resolved`。
- **增量修改 Diff 标色**：支持「自上次审阅 (`review`)」「最近一次 AI 修改 (`turn`)」「相对 Git HEAD (`git`)」三种对比基线，行内高亮变动词句、支持「对比原文」折叠面板与逐处跳转。
- **目录与正文精准双向同步**：章节目录自动随正文滚动高亮，点击章节顶部对齐并自动消除 `content-visibility: auto` 带来的长距离重排漂移；支持 `Alt+←` 返回跳转前位置。
- **热刷新无感联动**：自动监听主 `.tex`、所有 `\input` 子文件及 `.latex-reader-comments.json` 变更，AI 改完即刷。

---

## 环境要求

- **Python 3.10+**（或 [`uv`](https://docs.astral.sh/uv/)）
- 仅 2 个核心运行时依赖：`mcp`、`pymupdf`（仅在需要重新打包前端 `ui/app.html` 时额外需要 `httpx`；仓库已自带预打包离线单文件 `ui/app.html`，开箱即用，**无需安装 Node.js 或 TeX 发行版**）

---

## 安装与使用

### 方式一：Antigravity 原生侧边栏插件（推荐）

#### Windows (PowerShell)

```powershell
git clone https://github.com/YM-XH/latex-reader.git
cd latex-reader
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

#### macOS / Linux

```bash
git clone https://github.com/YM-XH/latex-reader.git
cd latex-reader
bash ./install.sh
```

安装脚本会自动完成：
1. 在 `~/.local/share/latex-reader/.venv` 创建独立虚拟环境并安装依赖；
2. 将插件文件复制到 `~/.gemini/config/plugins/latex-reader`；
3. 将本机虚拟环境的 Python 路径自动写入 `mcp_config.json`、`hooks.json` 与 `sidecars/viewer/sidecar.json`。

完成后**重启 Antigravity**，即可在右侧辅助栏打开 **LaTeX Reader** 面板；当 AI 编辑 `.tex` 文件时，Hook 会自动记录修改前快照并在回复末尾提供直达胶囊。

---

### 方式二：Codex / 任意 AI 编辑器（独立无边框侧边窗）

适合在 **Codex Desktop / Codex CLI / Claude Code** 等任意 AI 客户端旁使用，无需折腾宿主沙箱配置：

1. 安装独立虚拟环境：
   ```powershell
   # Windows
   powershell -ExecutionPolicy Bypass -File .\install.ps1 -Mode Standalone
   ```
   ```bash
   # macOS / Linux
   bash ./install.sh --mode standalone
   ```

2. 启动固定端口本地服务并拉起无地址栏应用窗（贴在 Codex 窗口右侧并排阅读）：
   ```powershell
   # Windows
   & "$env:USERPROFILE\.local\share\latex-reader\.venv\Scripts\python.exe" -X utf8 .\codex\start_reader.py --tex "path\to\main.tex"
   ```
   ```bash
   # macOS / Linux
   "${HOME}/.local/share/latex-reader/.venv/bin/python" -X utf8 ./codex/start_reader.py --tex path/to/main.tex
   ```
   常用参数：
   - `--port 18765`：自定义本地端口（默认 `18765`，重复运行会自动复用已启动服务）；
   - `--tab`：用普通浏览器标签页打开（默认优先使用 Edge / Chrome `--app` 无边框应用模式）；
   - `--no-browser`：仅启动后台 HTTP 服务。

3. 将 [codex/AGENTS.md](codex/AGENTS.md) 中的 8 行审阅工作流规则合并到你的项目 `AGENTS.md` 或 `~/.codex/AGENTS.md`。之后在阅读器里划词写批注 → 点「复制全部待处理批注指令」发给 Codex → Codex 直接修改 `.tex` 并回写 `.latex-reader-comments.json`，右侧阅读器会自动热刷新。

---

## 目录结构

```text
latex-reader/
├── plugin.json                  # Antigravity 插件元数据
├── mcp_config.json              # FastMCP stdio server 模板
├── hooks.json                   # Antigravity 生命周期 Hook 模板
├── rules/AGENTS.md              # Antigravity 审阅工作流规则
├── codex/
│   ├── AGENTS.md                # Codex / 通用 AI 代理审阅规则
│   └── start_reader.py          # 独立/无边框应用窗启动器
├── hooks/
│   └── track_tex.py             # 追踪 .tex 修改与 Diff 轮次快照
├── server/
│   ├── latex_parser.py          # .tex / \input / .bib 结构化解析器
│   ├── diff_tracker.py          # 审阅/轮次/Git 基线快照与行内 Diff 标色
│   ├── comment_store.py         # .latex-reader-comments.json 与状态存储
│   ├── mcp_server.py            # FastMCP 工具服务（read/reply/set_active）
│   └── build_ui.py              # 从 app_template.html 重新打包离线 app.html
├── sidecars/viewer/
│   ├── sidecar.json             # Antigravity Sidecar 清单模板
│   └── sidecar_server.py        # 本地 HTTP 渲染与工具服务
├── ui/
│   ├── app_template.html        # 前端源码
│   └── app.html                 # 预打包离线单文件（内联 KaTeX 0.16.22）
├── install.ps1                  # Windows 一键安装脚本
├── install.sh                   # macOS / Linux 一键安装脚本
└── requirements.txt             # Python 依赖
```

---

## 开发者重新构建前端 UI

如果你修改了 `ui/app_template.html`，运行以下命令即可重新将 KaTeX 0.16.22 资源内联打包生成 `ui/app.html`：

```bash
python -X utf8 server/build_ui.py
```

---

## 致谢与许可

- 本项目以 [MIT License](LICENSE) 开源。
- 预打包离线页面 `ui/app.html` 内联了 [KaTeX](https://katex.org/) v0.16.22（MIT License）。
