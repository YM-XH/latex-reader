# LaTeX Reader

在 ChatGPT 桌面端或 Codex 中审阅本地 LaTeX 论文。修改完成后，可以在同一对话查看原文与新文、跳转到对应行，并对选中的文字或公式添加批注。也支持 Antigravity 和独立阅读窗口。

阅读器直接解析 `.tex`、递归引用的子文件、参考文献和插图，使用内置 KaTeX 排版。阅读时无需 TeX 发行版或联网获取字体。自定义宏、浮动体和分页可能与编译结果不同，定稿请检查编译出的 PDF。

## ChatGPT / Codex 桌面插件 · Windows

1. **无需提前安装 Python**，任选以下一种获取方式并完整解压到可写的固定目录：
   - **最省心（离线免装依赖）**：在 [发布版本](https://github.com/YM-XH/latex-reader/releases) 下载 `latex-reader-*-win-x64-portable.zip`（内置官方签名的便携 Python 3.12 与全部依赖）。
   - **源码方式**：下载 Source code (zip) 或执行 `git clone https://github.com/YM-XH/latex-reader.git`。若电脑未安装 Python 3.10+，安装脚本会自动下载单文件便携 `uv` 与独立版 Python 3.12 到 `~/.local/share/latex-reader/`（不修改系统 PATH，无需管理员权限）。
2. 启动支持本地插件的 ChatGPT 或 Codex 桌面端（或使用已加入 PATH 的 Codex CLI）。
3. 在解压目录双击 **Register-ChatGPT.cmd**。看到 `installed and verified` 后，完全退出并重启客户端。注册脚本会自动在客户端外部常驻启动 `127.0.0.1:18765` 本地服务并添加原生开机自启快捷方式（可用 `register.ps1 -NoAutoStart` 跳过），关开 ChatGPT 后旧标签页不会拒连。
4. 在设置的 Hooks 页面核对 LaTeX Reader 的 `SessionStart`、`PreToolUse` 和 `PostToolUse` 钩子。需要自动唤醒与记录编辑时启用这些钩子。插件也支持通过显式快照审阅修改。

也可以在仓库根目录的 PowerShell 或 CMD 中运行以下命令。

```powershell
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File ".\desktop\register.ps1"
```

注册时会生成仅本机使用的 `desktop/plugin/.mcp.json`。请保留完整目录。移动目录后需要重新注册。

### 一键双端更新

后续有新版本时，在目录中直接双击 **`Update-Reader.cmd`**（macOS / Linux 运行 `bash ./scripts/update.sh`）：
- `git clone` 目录会自动 `git pull --ff-only`；zip / 便携包解压目录会自动拉取最新 Release 源码覆盖更新（不删除本地审阅记录与 `.venv`）；
- 自动探测本机已安装的宿主，一次同步更新 **Antigravity** 与 **ChatGPT / Codex**（更新完成后重启对应客户端即可生效）。

### 第一次使用

在论文所在项目中发送以下示例请求，把路径和修改内容换成自己的。

> 用 LaTeX Reader 打开当前项目的 main.tex，列出待处理批注。

> 把摘要第一句中的“本工作”改成“本文”，保存后展示本轮修改。

编辑开始时记录原文，结束时对照最终保存结果。同一轮中多次保存只展示最终差异。若没有本轮快照，界面会明确标出“最近一次保存”。修改全部撤销时不会生成新的对照。对话侧栏需要客户端提供可见的内置浏览器，打开操作由助手发起。纯命令行环境可使用下文的独立窗口。

### 调用权限与数据

- 默认遵循客户端审批设置。插件声明每个工具的实际读写范围。读取批注为只读操作，其余工具会更新本地状态、保存快照或写入批注回复。工具本身不改写论文，正文由编辑器或助手另行修改。
- 希望允许这六项操作时，注册后可选运行 **Approve-Reader.cmd** 并重启。脚本先备份 Codex 用户配置，再写入本插件的六条授权，不会更改其他工具或自动信任钩子。遇到已有自定义策略时停止。撤销时从配置中移除对应的六个工具授权段。客户端或组织策略仍可能要求确认。
- 默认在论文目录的 `.latex-reader-comments.json` 保存批注。论文目录只读时，新增批注保存在 `~/.local/share/latex-reader/local-comments/`。建议在论文仓库中忽略批注文件。
- `~/.local/share/latex-reader/` 是 **ChatGPT / Codex 与 Antigravity 共享的本地数据目录**，保存论文路径、审阅基线、轮次快照与审阅记录，使双端对同一篇 `.tex` 的修改高亮与「已审阅」状态实时互通（可用 `LATEX_READER_DESKTOP_DATA` 覆盖隔离）。请勿公开或随源码上传。工具返回给助手的内容可能包含原文、差异和批注。只在可信项目中启用。
- 阅读服务仅监听本机回环地址，默认在 18765–18772 之间选择端口。可用 `LATEX_READER_DESKTOP_PORT` 指定固定端口。旧标签无法连接时，请让助手重新打开当前论文并使用新返回的页面。

### 验证安装

在仓库根目录用 PowerShell 运行以下测试。测试使用临时论文，不会修改现有论文。

```powershell
$python = "$HOME\.local\share\latex-reader\.venv\Scripts\python.exe"
& $python -X utf8 .\desktop\test_reader.py
& $python -X utf8 .\desktop\test_review.py
```

## 核心特性

- **类 PDF 论文纸张排版（零编译延迟）**：先全量展开 `\input`/`\include` 并原生求值 `\newif` 条件分支，基于模式感知解析器与离线 KaTeX 0.16.22 矢量数学渲染（支持 Computer Modern 衬线排版、单/双栏预览、自定义宏与 `\let`/可选参数宏展开、`tcolorbox` 提示框、`booktabs`/`\multirow` 表格、双风格算法伪代码、代码块、内联 `thebibliography`、脚注与 `.bib` 引用跳转）。
- **TikZ 局部真编译与离线 PDF/SyncTeX 双视图**：遇到 `tikzpicture`/`pgfpicture` 自动沙箱调用本地 TeX 引擎编译并按 SHA-1 缓存；若目录存在已编译 `.pdf`，支持一键切换离线虚拟化 **PDF.js** 校对视图并点击页面经 `synctex` 反跳 `.tex` 源码行。
- **插图即时预览与仅改图热刷新**：支持 PNG / JPG / WebP（大图自动降采样）及 PyMuPDF 栅格化 `.pdf` 矢量插图、多列子图网格；仅替换图片文件（未改动 `.tex`）也能自动识别变更并热刷。
- **行号级审阅批注与单块安全撤销**：划词或分块添加批注并落盘到 `.latex-reader-comments.json`，双端实时互通；支持「自上次审阅」「最近一次修改」「相对 Git HEAD」三基线 Diff 高亮、行内对照以及**按块精准撤销**（保护 UTF-8 / BOM / LF-CRLF）。
- **可调布局与单 Leader 实时同步**：目录栏、批注栏分隔条及正文纸张宽度均可自由拖拽/按钮调节并记忆；目录精准仅变色具体修改小节并支持 KaTeX 公式渲染；跨标签页单 Leader SSE 同步避免多面板连接池耗尽。

---

## 环境要求

- **无需提前安装 Python、Node.js 或 TeX 发行版**：
  - 使用 Release 便携包（`*-win-x64-portable.zip`）时，已内置官方便携 Python 3.12 与全部依赖，**完全离线可用**；
  - 使用源码安装时，若本机已有 Python 3.10+ 或 `uv` 会直接复用；若两者皆无，`install.ps1` / `install.sh` 会自动下载便携 `uv` 与独立版 Python 3.12 到 `~/.local/share/latex-reader/`（零系统污染）。
- 仅 2 个核心运行时依赖：`mcp`、`pymupdf`（仅重新打包前端 `ui/app.html` 时额外需要 `httpx`；仓库已自带预打包离线单文件 `ui/app.html`）。

---

## 其他安装方式

### Antigravity 原生侧边栏插件

#### Windows (PowerShell)

```powershell
git clone https://github.com/YM-XH/latex-reader.git
cd latex-reader
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\install.ps1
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

### 独立窗口 · Windows、macOS 和 Linux

适合在 **Codex Desktop / Codex CLI / Claude Code** 等任意 AI 客户端旁使用，无需折腾宿主沙箱配置：

1. 安装独立虚拟环境：
   ```powershell
   # Windows
   powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\install.ps1 -Mode Standalone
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
├── desktop/                     # ChatGPT / Codex 插件、服务、安装脚本与测试
├── .agents/plugins/             # Codex 本地插件市场清单
├── plugin.json                  # Antigravity 插件元数据
├── mcp_config.json              # FastMCP stdio server 模板
├── hooks.json                   # Antigravity 生命周期 Hook 模板
├── rules/AGENTS.md              # Antigravity 审阅工作流规则
├── codex/
│   ├── AGENTS.md                # Codex / 通用 AI 代理审阅规则
│   └── start_reader.py          # 独立/无边框应用窗启动器
├── hooks/
│   └── track_tex.py             # 追踪 .tex 修改与 Diff 轮次快照
├── assets/                      # 插件图标资源（logo.svg）
├── server/
│   ├── latex_parser.py          # .tex / \input / \newif / .bib 结构化解析器
│   ├── tikz_renderer.py         # 本地 TeX 沙箱 TikZ 编译与 SHA-1 PNG 缓存
│   ├── diff_tracker.py          # 审阅/轮次/Git 基线、仅改图追踪与安全单块撤销
│   ├── comment_store.py         # .latex-reader-comments.json 与状态自动清理
│   ├── mcp_server.py            # FastMCP 工具服务与 Antigravity MCP App 资源
│   └── build_ui.py              # 重新打包离线 app.html 与 pdfjs 资产
├── sidecars/viewer/
│   ├── sidecar.json             # Antigravity Sidecar 清单模板
│   └── sidecar_server.py        # 本地 HTTP 渲染、SSE 与工具服务
├── ui/
│   ├── app_template.html        # 前端源码
│   ├── app.html                 # 预打包离线单文件（KaTeX 0.16.22 + ext-apps）
│   └── pdfjs/                   # 离线 PDF.js 4.10.38（核心与 Worker）
├── install.ps1                  # Windows 一键安装脚本
├── install.sh                   # macOS / Linux 一键安装脚本
└── requirements.txt             # Python 依赖
```

---

## 开发者构建与打包

- **重新构建前端离线页**：修改 `ui/app_template.html` 后，运行：
  ```bash
  python -X utf8 server/build_ui.py
  ```
- **本地构建 Windows 离线便携包**：在 Windows PowerShell 中运行以下命令，会在 `dist/` 生成免 Python 便携压缩包与 SHA256 校验文件，并在零 Python 隔离环境中跑完回归测试：
  ```powershell
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\build_portable_release.ps1 -RunTests
  ```
- 推送 `v*` 标签（或手动触发 `.github/workflows/release-portable.yml`）时，GitHub Actions 会自动构建并将便携包上传到对应 Release。

---

## 致谢与许可

- 本项目以 [MIT License](LICENSE) 开源。
- 预打包离线页面 `ui/app.html` 内联了 [KaTeX](https://katex.org/) v0.16.22（MIT License）。
