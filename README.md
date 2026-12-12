<div align="center">
  <img src="logo.png" width="84" alt="WhoShitsOnMyC" />
  <h1>WhoShitsOnMyC</h1>
  <p><strong>Windows 磁盘空间增长排查与管理工具：对比两份快照，直接定位新增占用。</strong></p>

  <p>
    <a href="https://whoshitsonmyc.com">官网</a> &nbsp;|&nbsp;
    <a href="https://github.com/Kami958/WhoShitsonMyC/releases">Releases</a> &nbsp;|&nbsp;
    <a href="README.md">中文</a> &nbsp;|&nbsp;
    <a href="README.en.md">English</a>
  </p>

  <p>
    <a href="https://github.com/Kami958/WhoShitsonMyC/releases"><img src="https://img.shields.io/github/v/release/Kami958/WhoShitsonMyC?style=flat-square&label=release&sort=semver" alt="Release" /></a>
    <a href="https://github.com/Kami958/WhoShitsonMyC/stargazers"><img src="https://img.shields.io/github/stars/Kami958/WhoShitsonMyC?style=flat-square&label=stars" alt="Stars" /></a>
    <a href="https://github.com/Kami958/WhoShitsonMyC/blob/master/LICENSE"><img src="https://img.shields.io/github/license/Kami958/WhoShitsonMyC?style=flat-square&label=license" alt="License" /></a>
    <img src="https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-0A7EA4?style=flat-square" alt="Platform" />
  </p>
</div>

---

用清理软件清完 C 盘，通常能安静一阵子。可某天空间突然少了一大截，新垃圾从哪来却完全没头绪。再打开清理软件，还是一堆「也许能删」的项目，只能继续瞎猜——**你永远不知道是谁在上次清理过后偷偷拉💩。**

> **和上次比，谁变了？**

与其每次靠感觉找垃圾，不如通过记录磁盘的快照，等磁盘增长后，通过对比两份快照，谁在涨、谁新冒出来，一眼就能看出来，**WhoShitsOnMyC 正是为此而生。**

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/media/01-compare-and-clean-dark.gif" />
    <source media="(prefers-color-scheme: light)" srcset="assets/media/01-compare-and-clean-light.gif" />
    <img src="assets/media/01-compare-and-clean-light.gif" alt="快照对比与清理演示" width="900" />
  </picture>
</p>

---

## 主要功能

- **双快照对比与批量清理**：对比树按增减量排序，支持切换实际磁盘占用与逻辑大小；右键加入「待删除」列表核对后批量删除，内置系统路径保护并记录删除历史。
- **目录迁移**：将大体积的非系统目录迁至其他分区，并在原路径创建 Windows 目录联接，原软件读写路径保持不变。迁出过程保留备份，支持在「迁移列表」中统一反查链接、清理备份或一键还原。
- **AI 协作**：提供 `wsmc` 命令行工具与标准 [Skill](skills/whoshitsonmyc/SKILL.md)，可接入 Claude Code、WorkBuddy、豆包工作、Pi 等助手。支持无界面后台排查，也支持在桌面窗口内通过虚拟光标可视化带操；删除、迁移等不可逆操作默认触发桌面弹窗确认。
- **后台目录监控与自动扫描**：可对指定目录开启实时写入监控，定位后台写入进程；支持按定时周期或低空间阈值自动生成快照。
- **单文件便携**：单个 `.exe` 直接运行且自带卸载功能。

---

## 下载与安装

- **桌面便携版**：前往官网 [whoshitsonmyc.com](https://whoshitsonmyc.com) 或 [GitHub Releases](https://github.com/Kami958/WhoShitsonMyC/releases) 下载 `.exe` 直接运行。
- **通过 AI 助手自动配置**：直接向支持终端或 Skill 的 AI 助手发送：
  ```text
  请执行 `npm install -g whoshitsonmyc`，安装内部 Skill 并按指引帮我完成配置
  ```
- **命令行工具与 Skill（可选，需 Node.js >= 18）**：
  ```bash
  npm install -g whoshitsonmyc
  ```

运行环境：Windows 10 / 11，桌面界面依赖 [Microsoft Edge WebView2](https://developer.microsoft.com/microsoft-edge/webview2/)（Windows 11 及多数 Windows 10 已预装）。

---

## 基本用法

1. **建议以管理员身份运行**，可启用 MFT 扫描加速并读取受权限保护的目录。
2. 点击 **＋ 新建扫描**，对 `C:\` 或指定目录生成基准快照。
3. 空间明显减少后，对同一目录再次扫描生成当前快照。
4. 选定「基准」与「当前」快照点击 **对比**，对比树会按增减量列出变化目录，确认后再自行决定删除、迁移或开启监控。

---

## 注意事项与卸载

- **权限一致**：两次扫描分别使用普通权限与管理员权限时，可见目录范围不同，可能导致对比差值偏大。
- **不可比较**：对比树中标记「不可比较」的路径，表示其中某次扫描因权限等原因未能完整读取。
- **目录迁移**：迁移前请先退出占用该目录的程序；请勿迁移 Windows 系统核心目录或驱动服务目录。
- **数据位置与卸载**：本机配置、删除记录与默认快照存放在 `%LOCALAPPDATA%\WhoShitsOnMyC`。卸载时在 **设置 → 通用 → 卸载** 中清理数据并移除开机自启计划任务，自定义过的快照目录需手动删除，之后直接删除 `.exe` 即可。

---

## 开源协议与友链

- 许可协议：[GNU GPLv3](LICENSE)
- 友情链接：[LINUX DO](https://linux.do/)
