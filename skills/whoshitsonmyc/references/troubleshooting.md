# 异常排障与边界场景处理手册

## 1. 便携主程序（`.exe`）定位与升级换名

WhoShitsOnMyC 的便携主程序（`.exe`）与 npm 客户端 `whoshitsonmyc`（仅含 `wsmc` 与本技能）分开发布（官网 `https://whoshitsonmyc.com`，高速直链 `https://whoshitsonmyc.com/download/wsmc-latest.exe`，备用 GitHub 发布页 `https://github.com/Kami958/WhoShitsonMyC/releases`）。两者通过当前生效数据目录内（默认 `%LOCALAPPDATA%\WhoShitsOnMyC\`，若切换过数据目录则按 `%LOCALAPPDATA%\WhoShitsOnMyC.data-dir` 指针定位）的两个状态文件对接：

- `runtime.json`：运行中后台的端口、PID、实例标识、版本与权限状态（退出时移除）。
- `install.json`：便携主程序（`.exe`）路径记录，启动时自动刷新（供离线时由 `wsmc` 自动拉起，卸载并清空数据时清理）。

**遇到 `EXE_NOT_FOUND` 或主程序版本更换时的处理步骤：**
1. 询问用户是否已获取便携主程序（`.exe`）及存放路径；征得同意前不扫描硬盘，仅在用户尚未获取时提供上述主页与发布页地址（单文件放任意目录即可）。
2. 拿到路径后由助手直接执行引导连通（仅在系统托盘静默启动后台，不弹主界面）：
   ```powershell
   wsmc --exe "<程序路径>" status --json
   ```
   后台启动并刷新路径记录后，后续所有命令均可自动连通。
3. 若升级换名了新版主程序（例如 `wsmc-vX.Y.Z.exe`）并删掉旧文件，按同上步骤引导一次即可在旧后台空闲时自动接管。同时运行 `wsmc task status --json` 检查 `path_mismatch`，为 `true` 时提醒用户在桌面端设置页更新，或经用户同意后由助手执行 `wsmc task register --json` 更新开机计划任务。

## 2. 沙箱限制、权限边界与提权策略

- **Agent 沙箱或终端限制与防护拦截**：`wsmc` 需访问 `127.0.0.1:<动态端口>` 并在离线时拉起本地进程；如运行在受限的 Agent 沙箱/终端环境（或被防护软件拦截），向用户说明这是当前环境限制所致，需先申请放行回环网络与进程启动权限，或请用户在桌面手动打开软件（缩到托盘即可）并在设置中开启「开机自动启动」。
- **权限分级与免 UAC 计划任务**：普通权限支持全部查询对比、常规目录扫描、用户目录删改与目录迁移（Windows 创建 NTFS 目录联接（界面称「目录链接」）无需提权）及快照反查链接；整盘根目录 NTFS `$MFT` 扫描、登记开机计划任务以及删改系统受保护目录（如 `C:\Program Files`、`C:\ProgramData`）需要管理员权限。
  - 若需常用整盘 MFT 秒扫，可在管理员权限下登记一次开机计划任务（桌面设置中开启或执行 `wsmc task register --json`），此后普通权限终端执行 `wsmc scan C:\` 时可静默借用该计划任务拉起管理员后台，免弹 UAC。
  - 系统受保护目录报权限不足时，先 `wsmc --no-start status` 核对 `admin` 状态，征得用户同意后带 `--elevate` 提权重试；遇 `ELEVATION_CANCELLED` 或无管理员权限立即停止提权。
- **无管理员权限降级（`--no-mft`）**：无法提权时可改扫具体子目录或附带 `--no-mft`，但须提前说明常规遍历速度明显更慢、会跳过无权限系统目录且不记录实际簇占用（对比回落逻辑大小）。
- **提权切换遇到 `BUSY`**：普通权限后台正在执行长任务而新命令要求提权时返回 `BUSY`。运行 `wsmc status --json` 查看当前任务，等待结束或经用户同意后执行 `wsmc cancel`。
- **后台被终端环境强杀与反复弹窗（`BACKEND_KILLED_BY_HOST`）**：部分 AI 工具或受限终端在单条命令结束时会清理命令派生的子进程，导致由命令行刚拉起的后台随之退出，同意状态与对比会话丢失。命令行已改为无 PowerShell 的原生脱离链路（优先唤起路径一致的开机计划任务；未开自启时直接启动主程序，由主程序内部通过系统原生接口脱离终端作业对象或弹出系统提权窗，并配合短时间窗强杀熔断止损）。遇到该错误时**禁止重试命令行**，应直接请用户在桌面手动双击打开一次主程序（关闭主窗口缩到系统托盘即可，此后全程复用不再被杀），并建议在设置中开启「开机自动启动」，由系统计划任务稳定唤起，可同时避开终端托管和防护软件干扰；若升级主程序后计划任务路径过期，同步引导用户在设置中更新自启路径即可恢复。
- **CLI 对比会话 30 分钟空闲自动关闭**：由命令行打开的对比会话默认在 **30 分钟**无后续对比操作（如翻目录、搜索、删除等）后自动关闭并释放内存与解压缓存（桌面端手动打开或同步接管的会话不受此限制）。如排查间隔较久后再调用 `wsmc diff ls` / `wsmc diff search` 遇到 `NO_ACTIVE_COMPARE`，直接重新执行一次 `wsmc diff open` 即可恢复。

## 3. 目录迁移暂停与中断恢复

目录迁移在复制、校验、备份原目录与建联接过程中实时监测源目录占用。

- **占用挂起暂停**：遇到文件锁定（`locks`）、持续写入（`loop`）、切联接前新写入（`switch`）或监测启动失败（`nowatch`）时，任务暂停并最长等待 **180 秒**。
  - 桌面主窗口开启时会在界面弹窗；命令行运行 `wsmc migrate start` / `remigrate` 时实时向 `stderr` 输出提示，也可通过 `wsmc --no-start status --json` 读取 `pending_ask`。
  - 确认用户关闭占用程序并给出指示后，执行 `wsmc migrate reply <ask_id> <continue|force|cancel>`：`cancel` 直接安全中止；`continue` 经过高危确认守卫；`force` 仅在 `switch` 阶段可用且强制弹出不可跳过的桌面确认窗。超时返回 `ASK_EXPIRED`，需重新核对后发起。
- **断电或崩溃恢复**：调用 `wsmc migrate incomplete --json` 查看未完成记录，二选一恢复：
  - `wsmc migrate recover "<entry-id>" --action restore --json`：将备份目录还原至原路径（原路径非空时安全拒绝，不覆盖）。
  - `wsmc migrate recover "<entry-id>" --action keep --json`：清除记录并完整保留磁盘上的原目录备份。

## 4. 体积差异、不可比节点与回收站保护

- **两次扫描差额异常**：核对两侧 `skipped_count` 及是否混用了管理员 MFT 扫描与普通权限 `--no-mft` 扫描；仅一侧可读的受限目录会标记为 `kind: "incomparable"`，不计入净增减。
- **实际占用与逻辑大小差距**：NTFS 压缩、OneDrive 云占位、WSL 虚拟磁盘与稀疏文件的逻辑大小与实占差距显著，解读结果前核对 `summary.size_source` 与 `summary.size_fallback`。
- **目录链接防误判**：清理前先看 `wsmc link list --json` 与节点 `link_kind` / `link_target`；删目录链接仅拆联接点，直接清目标目录会影响原路径访问。
- **回收站不可用拦截（`recycle_unavailable`）**：可移动盘、网络共享、目录挂载卷或禁用了回收站的分区上，软件拒绝静默硬删；仅当用户明确知晓不可恢复并要求永久删除时，才附加 `--permanent`。
