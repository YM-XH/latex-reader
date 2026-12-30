# Agent 安装与升级指南

适用于 **Antigravity**、**ChatGPT / Codex** 及其他可执行本地命令的 Agent。安装与覆盖升级过程不修改客户端安装包、不发送模型请求，也**不会强制关闭正在运行的客户端**。

## 一、一键安装（从 GitHub）

1. 将仓库 `https://github.com/YM-XH/latex-reader` 克隆到本地目录（或下载源码/便携压缩包并解压）。
2. 在仓库根目录执行对应平台的安装脚本：
   - **Windows（Antigravity + 可选 Codex）**：
     ```powershell
     powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
     ```
     如需同时注册 ChatGPT / Codex 桌面端，可运行 `.\desktop\register.ps1`，或运行 `.\scripts\update.ps1 -Target All -SkipPull -NoPause`。
   - **macOS / Linux**：
     ```sh
     bash ./install.sh
     ```
   - 如本机未安装 Python，安装脚本会自动通过 `uv` 引导独立运行环境，无需手工装 Python。
3. 校验安装结果：读取 `~/.gemini/config/plugins/latex-reader/plugin.json`（及 Codex 端 `~/.codex/plugins/cache/latex-reader-local/latex-reader/<version>/.codex-plugin/plugin.json`）确认 `version` 字段与仓库根目录 `plugin.json` 一致。

## 二、就地覆盖升级（保留全部历史记录与批注）

1. 若本机已有本地仓库克隆，直接运行统一双端更新脚本（会自动 `git pull --ff-only` 并就地同步 Antigravity 和 Codex）：
   - **Windows**：
     ```powershell
     powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\update.ps1 -NoPause
     ```
     （也可双击仓库根目录的 `Update-Reader.cmd`。）
   - **macOS / Linux**：
     ```sh
     bash ./scripts/update.sh
     ```
2. 升级完成后，**Antigravity 侧边栏与 Codex 桌面端阅读器服务会自动检测后端与前端变更并在数秒内完成无感热重启**，无需强制退出客户端；若本次更新涉及 **MCP 服务端代码或工具定义变更**（或首次安装），请刷新 MCP 服务或按需重启客户端以加载新的 MCP 进程。
3. 所有修订基线、历史记录与共享数据均存放在 `~/.local/share/latex-reader/`，论文批注存放在各论文目录的 `.latex-reader-comments.json`，覆盖升级不会丢失任何数据。

## 三、可直接复制给 Agent 的安装 / 升级提示词

- **首次安装**：
  > 请帮我安装 LaTeX Reader 插件：https://github.com/YM-XH/latex-reader 。先阅读仓库里的 docs/INSTALL_AGENT.md，使用项目自带的安装脚本自动配置环境并安装，保留我已有的其他插件、设置和聊天记录，不要强制退出当前客户端；完成后核对版本号并告诉我结果。
- **覆盖升级**：
  > 请帮我把已安装的 LaTeX Reader 插件升级到最新版本（仓库：https://github.com/YM-XH/latex-reader ）。请先阅读 docs/INSTALL_AGENT.md，拉取最新代码并运行 scripts/update.ps1（或 scripts/update.sh）完成就地覆盖升级，保留已有数据、修订记录和批注，不要强制关闭当前客户端；完成后核对版本号并告诉我结果。
