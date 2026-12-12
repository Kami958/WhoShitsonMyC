<div align="center">
  <img src="logo.png" width="84" alt="WhoShitsOnMyC" />
  <h1>WhoShitsOnMyC</h1>
  <p><strong>Windows disk growth inspector and manager: compare two snapshots to pinpoint what grew.</strong></p>

  <p>
    <a href="https://whoshitsonmyc.com">Website</a> &nbsp;|&nbsp;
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

Cleaning your C drive buys you a few quiet days, until a chunk of free space vanishes again with no obvious culprit. Opening a traditional cleaner only shows another list of "maybe safe to delete" items—**you never know who silently shat on your C drive since the last cleanup 💩.**

> **What changed since last time?**

Instead of guessing every time, take a disk snapshot when things look normal, scan again after disk usage grows, and diff the two snapshots. Whatever grew or appeared stands out immediately—**that is exactly what WhoShitsOnMyC is built for.**

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/media/01-compare-and-clean-en-dark.gif" />
    <source media="(prefers-color-scheme: light)" srcset="assets/media/01-compare-and-clean-en-light.gif" />
    <img src="assets/media/01-compare-and-clean-en-light.gif" alt="Snapshot comparison and cleanup demo" width="900" />
  </picture>
</p>

---

## Features

- **Snapshot Diff & Batch Cleanup**: Sorts the diff tree by size delta with a toggle between allocated size and logical size. Right-click items into the pending delete list, review, and batch remove with built-in system path protection and deletion history.
- **Folder Migration**: Moves large non-system directories to another drive and creates a Windows Directory Junction at the original path so existing apps keep working transparently. Keeps a backup during migration and lets you inspect links, clean backups, or restore in one click from the Migration List.
- **AI Collaboration**: Ships with the `wsmc` CLI and a standard [Skill](skills/whoshitsonmyc/SKILL.md) for assistants such as Claude Code, WorkBuddy, and Pi. Supports both headless inspection and guided desktop GUI control with a virtual cursor; irreversible actions such as deletion and migration require desktop confirmation by default.
- **Directory Watch & Scheduled Scans**: Watch specific directories in real time to catch background writers, and schedule automatic snapshots by interval or low-space threshold.
- **Single-File Portable**: Runs from a single `.exe` with built-in uninstall support.

---

## Download & Setup

- **Portable Desktop App**: Download the `.exe` from [whoshitsonmyc.com](https://whoshitsonmyc.com) or [GitHub Releases](https://github.com/Kami958/WhoShitsonMyC/releases) and run it directly.
- **Auto-Setup via AI Assistant**: Send this prompt to any AI assistant with terminal or Skill support:
  ```text
  Please run `npm install -g whoshitsonmyc`, install the bundled Skill, and follow its instructions to complete setup for me.
  ```
- **CLI & Skill (optional, requires Node.js >= 18)**:
  ```bash
  npm install -g whoshitsonmyc
  ```

Requirements: Windows 10 / 11 and [Microsoft Edge WebView2](https://developer.microsoft.com/microsoft-edge/webview2/) (preinstalled on Windows 11 and most Windows 10 systems).

---

## Quick Start

1. **Running as Administrator is recommended** to enable MFT scan acceleration and read protected directories.
2. Click **+ New Scan** and capture a baseline snapshot of `C:\` or a target folder.
3. After disk usage noticeably increases, scan the same path again to create a current snapshot.
4. Select the baseline and current snapshots and click **Compare**. Review the delta tree and decide whether to delete, migrate, or watch any directory.

---

## Notes & Uninstall

- **Consistent Privileges**: Comparing a standard scan with an elevated scan can skew deltas because the visible directories differ.
- **Incomparable Paths**: Entries marked as incomparable could not be fully read in one of the snapshots due to permissions or access restrictions.
- **Folder Migration**: Close any applications using the target directory before migrating, and never migrate Windows core system or driver directories.
- **Data Location & Uninstall**: Settings, deletion logs, and default snapshots are stored in `%LOCALAPPDATA%\WhoShitsOnMyC`. To uninstall, use **Settings → General → Uninstall** to wipe app data and remove the startup scheduled task, manually remove any custom snapshot folders if needed, then delete the `.exe`.

---

## License & Links

- License: [GNU GPLv3](LICENSE)
- Community: [LINUX DO](https://linux.do/)
