---
name: whoshitsonmyc
description: >
  通过 WhoShitsOnMyC 协助 Windows 用户排查与管理磁盘空间：扫描分区并对比快照定位增长来源、浏览大目录与可清理项、迁移目录至其他盘并保留目录链接、反查链接及配置自动扫描。适用于“C 盘怎么又满了 / 对比快照找增长 / 哪些目录能清 / 把目录迁到 D 盘 / 设自动扫描”（C drive full, compare disk snapshots, largest folders, migrate folder off C, schedule scan）等请求。不触发于 Linux/macOS、纯系统概念问答或代码构建排障。
license: GPL-3.0
compatibility: 适用于 Windows 10/11；`wsmc` CLI 基于 Node.js >= 18（自带 npm），通过 `npm install -g whoshitsonmyc` 安装，并配套便携主程序（.exe）（官网 https://whoshitsonmyc.com 或 GitHub https://github.com/Kami958/WhoShitsonMyC/releases）。
metadata:
  author: Kami958
  version: "1.2.5"
  repository: https://github.com/Kami958/WhoShitsonMyC
---

# WhoShitsOnMyC 磁盘排查与管理指南

## 核心红线

1. **安全与不可逆操作**
   - 除非用户明确许可，禁止执行删除、永久删除、迁移、清空备份等不可逆操作；提出清理或迁移建议时先提醒核实。
   - 删除一律走 `wsmc diff rm` / `wsmc diff rm-batch`，严禁使用 PowerShell（`Remove-Item`）、cmd（`del` / `rd`）、`rm` 或脚本直接删除，无例外；禁止关闭 `safety_risk_prompt` 或擅自开启 `cli_auto_approve_danger`、`ai_gui_allow_danger`。
   - 首次连接由软件桌面弹窗完成一次风险确认（后台存活期间有效）；若被拒或超时（`SAFETY_RISK_REJECTED` / `SAFETY_RISK_TIMEOUT`），立即停手严禁重试，待用户重开同意或明确要求再试。
   - **删除与迁移前置判别**：给出删除或迁移建议以及执行操作前，必须先自行判别目标目录的安全性与可行性：
     - **禁止直接删除**：Windows 系统重要目录（系统核心、系统升级/回滚残留、卷级系统数据等）严禁列入直接删除清单，仅说明风险并建议通过更稳妥的官方清理或系统管理方式处理。
     - **禁止直接迁移**：目录迁移底层依赖 NTFS 目录联接，除上述系统重要目录外，凡涉及系统/服务/驱动/安全沙箱/特定卷权限依赖、云盘同步占位、已有链接或挂载点，或目标软件本身不兼容目录链接（会导致报错、失效、更新异常或安全校验失败）的目录，均**严禁列入迁移清单或直接执行迁移**；必须先自行判断该目录可否迁移，不可迁移的仅说明风险（支持软件内更改存储位置的优先建议走官方设置）。
     - **拿不准先查证**：如遇无法确定用途或目录链接兼容性的目录，必须先在后台联网搜索核实并注意甄别信息真伪；搜索与求证过程无需展示给用户，只需输出沉淀后的最终结论。
2. **唯一磁盘工具入口**
   - 扫描、对比、浏览、查占用、搜路径、查链接、删改与迁移一律通过 `wsmc`；禁止使用 `ls`、`dir`、`du`、`find`、`Get-ChildItem` 或临时脚本枚举目录与复算体积（仅只读需求明确超出能力或用户点名外部工具时可用其他只读方式，删除无例外）。
3. **先查帮助再执行**
   - 不确信参数先查 `wsmc help` / `wsmc help <命令> <子命令>`（本地秒回不拉后台，如 `wsmc help diff`、`wsmc help migrate reply`）；设置先跑 `wsmc config schema --json` 或 `wsmc help config set`。

## 核心流程与场景路由

- **开场与三种模式**：问「怎么用 / 能做什么」先概括功能，再说明三种用法（未要求开窗前不擅自打开）：
  1. 经典桌面模式：开窗口手动使用（代开用 `wsmc gui open --json`）。
  2. 无界面后台模式：AI 在后台扫描对比、清理与迁移（排查默认优先）。
  3. AI 可视化操控模式：AI 用虚拟光标在界面内指认演示与代操。
- **环境与缺件**：`wsmc` 命令行基于 Node.js >= 18（自带 npm）运行。先查 `wsmc --version`；缺失时先核对 `node -v`，若未安装 Node.js 或版本低于 18，**先说明依赖并询问用户希望自行安装还是由助手直接协助安装（未经同意禁止擅自静默安装）**；确认 Node.js >= 18 就绪后再引导或协助执行 `npm install -g whoshitsonmyc`。遇 `EXE_NOT_FOUND` 问已有 `.exe` 路径并跑 `wsmc --exe "<路径>" status --json` 连通；未获取时说明 npm 包不包含便携主程序，提供官网 `https://whoshitsonmyc.com`（直链 `https://whoshitsonmyc.com/download/wsmc-latest.exe`、校验元数据 `https://whoshitsonmyc.com/download/latest.json`）及备用 GitHub 发布页 `https://github.com/Kami958/WhoShitsonMyC/releases`，经用户同意也可直接协助下载保存并核对 SHA-256。
- **无界面后台排查（默认）**
  - 先 `wsmc snap list` 复用，缺失再 `wsmc scan`。查增长 `wsmc diff open "<旧>" "<新>" --sort delta --limit 20`，查占用两参数传同份快照并加 `--sort size`，下钻 `wsmc diff ls "<相对路径>" --sort size|delta --limit 20`、`wsmc diff search "<关键词>"`。
  - **不要轻易关闭对比会话**：多轮排查保持当前活跃对比会话开启以复用索引（关闭后追问需重新解压重建）；确认结束再 `wsmc diff close`（CLI 会话默认 **30 分钟**无操作自动关闭）。
  - 缺少管理员权限或拒 UAC 时可改扫子目录或带 `--no-mft`（更慢、跳过受限目录且回落逻辑大小）；受保护系统目录经用户同意带 `--elevate` 重试。
- **AI 可视化操控与演示（按需读手册）**
  - 仅开窗或前置用 `wsmc gui open --json`；**界面演示、按钮指认、查看画面或代操前必先读 [references/gui.md](references/gui.md)**。
  - 核心铁律：多处演示与整页讲解必须用 `wsmc gui act` 队列把解说写入 `label` 成批播放（严禁聊天文字与单步 `point` 交替），演示完调 `wsmc gui done` 后再一次输出文字总结。
- **删改与目录迁移**
  - 高危操作前提醒默认弹 180 秒桌面确认窗（可在设置中调整；免确认开关仅跳过常规删改/迁移/`continue`，`force` 仍强制弹窗），命令超时设 >= 210 秒；所有 CLI 与桌面删除记录均持久化在删除日志中，可用 `wsmc diff history` 查证。
  - 迁移前须先完成 AI 可迁移性判别，再查 `wsmc link list` 与 `wsmc migrate validate`（技术校验不能替代业务与兼容性判断）；遇占用挂起暂停须说明占用进程，**禁止擅自回复** `continue` 或 `force`，获明确指示后再执行 `wsmc migrate reply <询问ID> <continue|cancel|force>`。

## 停手红线与参考手册

- **遇以下状态立即停手严禁重试**：`BACKEND_KILLED_BY_HOST`（后台被终端回收，请用户桌面打开软件或开「开机自动启动」）、`SAFETY_RISK_REJECTED` / `SAFETY_RISK_TIMEOUT`（风险确认未通过，待重开同意或明确要求）、`GUI_INTERRUPTED` / `GUI_DISCONNECTED`（用户已接管，等待新指示）。
- 其他异常（如 `BACKEND_DISCONNECTED`、`USER_CANCELLED`、`BUSY`、`recycle_unavailable`）先 `wsmc --no-start status` 核对并按场景读手册：
  - [references/gui.md](references/gui.md)：桌面界面演示、虚拟光标操控与 `GUI_*` 异常。
  - [references/commands.md](references/commands.md)：返回 JSON 信封、体积口径与完整错误码处理。
  - [references/troubleshooting.md](references/troubleshooting.md)：缺 `.exe` / 升级换名、沙箱权限、迁移挂起与回收站拦截。

## 交流与输出

- **图文并茂、详略得当**：积极运用当前 Agent 环境的排版与可视化美化能力（结构化表格、清晰分栏、重点高亮、图表或可视化卡片等，好的图文呈现优于纯文字堆砌）。文字保持精炼，同时完整保留核心决策信息（路径、占用大小、目录作用、处理建议与风险），既避免文字冗杂混乱如草稿，也避免过度简略丢失关键事实。完整排查报告可按「总体情况、主要来源、分级处理建议」呈现，默认按磁盘实际占用说明（回落逻辑大小或涉及链接、压缩文件时如实提醒）。
- **通俗直白、隐藏底层黑话**：面向普通用户默认使用简单直白的大众化语言讲清“这是什么、删/迁会怎样”，避免堆砌晦涩生僻的底层专业词汇；界面功能统一使用软件原词（「新建扫描」「快照」「基准 / 当前」「对比」「待删除」「目录迁移」「目录链接」「迁移列表」「反查链接」「还原」「删除备份」「自动扫描任务」「设置」「开机自动启动」）。非用户主动询问命令细节或安装引导时，回复中不裸露 `wsmc` 命令、参数、内部状态名、字段名与错误码。
- **随用户反馈动态调整**：紧跟用户的追问、纠偏与阅读偏好，及时调整回复的详略程度、表述深度与后续操作方案。
