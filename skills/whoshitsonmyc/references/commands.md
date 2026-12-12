# `wsmc` 协议信封、关键字段与错误码速查

全部子命令语法、选项与设置项定义请直接通过内置 `wsmc help <命令>`、`wsmc help config set` 或 `wsmc config schema --json` 查询。

## 1. 统一 JSON 返回信封

- 成功（退出码 `0`）：`{"ok": true, "data": ...}`
- 失败（退出码 `1`）：`{"ok": false, "error": {"code": "...", "message": "...", "details?": ...}}`

## 2. 关键返回字段释义

- **体积与统计口径**（`snap list` / `diff open`）：
  - `total_size`：文件逻辑大小之和；`actual_size_total`：实际簇占用之和（压缩文件、稀疏文件或云占位文件可能显著小于 `total_size`）。
  - `display_size`：按当前展示设置选用的权威体积字段。
  - `actual_size_recorded` / `actual_size_unrecorded`：快照是否记录真实簇占用及未能读取簇占用的条目数。
  - `size_source` / `size_fallback` / `fallback_reason`：本次对比选用 `"actual"` 还是回落 `"logical"`，及回落原因（`""` / `"version"` / `"unrecorded"`）。
- **对比差异与完整度**（`diff open` / `diff ls` / `snap list`）：
  - `kind`：节点变动类型（`grew` / `shrank` / `added` / `removed` / `unchanged` / `incomparable`）；`incomparable` 表示一侧可读而另一侧无权限或被跳过，无法可靠核算增减。
  - `skipped_count`：因权限不足或被跳过未统计的目录数；两侧差异较大时须对比该字段避免误判增长。
  - `trigger_kind`：快照触发来源（`""` 手动 / `"time"` 定时 / `"free_below"` 低空间）。
- **链接与迁移询问**（`diff` 节点 / `status`）：
  - `link_kind` / `has_link` / `link_target`：标识 NTFS 目录联接（界面称「目录链接」）及符号链接（`""` / `"junction"` / `"symlink"` / `"reparse"`）与指向目标。
  - `pending_ask`：目录迁移因占用暂停时的挂起询问详情，含 `ask_id`（回复所需编号）、`kind`（暂停阶段：`locks` / `loop` / `switch` / `nowatch`）与占用进程列表 `procs`。

## 3. 常见错误码与处理方式

| 错误码 | 含义 | 处理方式 |
| --- | --- | --- |
| `EXE_NOT_FOUND` | 未找到便携主程序（`.exe`）位置，或显式 `--exe` 路径不存在 | 询问用户已有路径并用 `--exe` 连通；未获取则给主页与发布页 |
| `BACKEND_OFFLINE` | 指定了 `--no-start` 且后台服务当前未运行 | 去掉 `--no-start` 重跑命令自动拉起，或确认软件状态 |
| `BACKEND_KILLED_BY_HOST` | 刚自动拉起的后台在命令结束后被终端宿主强杀，已熔断防反复弹窗 | **立即停手严禁重试**；请用户在桌面手动打开软件或开启自启 |
| `ADMIN_REQUIRED` | 运行中的后台为普通权限，但请求了管理员能力且指定 `--no-start` | 征得用户同意后去掉 `--no-start` 并按需带 `--elevate` 重试 |
| `ELEVATION_CANCELLED` | 用户取消了 UAC 提权弹窗或提权启动失败 | 立即停止提权；视需要改用普通权限子目录或 `--no-mft` 方案 |
| `BUSY` | 后台正有活跃长任务，无法并发启动新任务、关机或提权交接 | 先查 `wsmc status --json`，待当前任务完成或经同意取消 |
| `USER_CANCELLED` | 用户在单次高危操作桌面确认窗点击了取消（软件仍在运行） | 本次未执行；重新确认用户意图或继续只读排查 |
| `CONFIRM_TIMEOUT` | 单次高危操作桌面确认窗默认 180 秒超时（可在设置中调整）并取消本次操作（软件仍在运行） | 本次未执行；向用户说明超时后等待重新确认 |
| `SAFETY_RISK_REJECTED` / `SAFETY_RISK_TIMEOUT` | 用户拒绝或默认 180 秒超时未确认软件级数据安全风险提示（软件已退出） | **立即停手严禁自行重试**；待用户重开同意或明确要求再试 |
| `FORBIDDEN` | 越权操作被拦截（如尝试绕过或修改安全策略） | 立即停手，严禁绕过限制 |
| `BACKEND_DISCONNECTED` | 与后台连接在执行中途断开 | 先 `wsmc --no-start status` 核对；确认需继续再重跑拉起 |
| `GUI_UNAVAILABLE` | 桌面主窗口未连接或等待界面响应超时 | 检查桌面窗口状态或按需重试唤起（详见 [gui.md](gui.md)） |
| `GUI_INTERRUPTED` | 用户按 Esc 或移动/滚动物理鼠标主动接手，GUI 动作已立即中止 | **立即停手严禁重试**，等待用户新指示 |
| `GUI_DISCONNECTED` | 用户点击底部浮标「停止操作」主动断开 AI 控制 | **立即停手严禁重试**，等待用户新指示或允许恢复 |
| `GUI_PAUSED_BY_USER` | 用户在界面播控条暂停或回看步骤细看，已暂缓等待进一步动作 | **暂停继续下发后续动作**，待用户看完或明确指示后再续播 |
| `GUI_STEP_FAILED` | 界面动作步骤被弹窗拦截、目标不可见/禁用或未找到目标控件 | 重跑 `wsmc gui snapshot --json` 核对界面或弹窗后调整 |
| `REQUEST_TIMEOUT` | 等待后台响应超时 | 先 `wsmc --no-start status` 核对当前任务进度 |
| `TASK_CANCELLED` | 流式长任务被 `wsmc cancel` 或客户端断连取消 | 核对结果并向用户确认是否重新发起 |
| `STREAM_INTERRUPTED` | 实时进度流在收到任务终态前中断 | 先 `wsmc --no-start status` 核对后台任务实际状态 |
| `ASK_EXPIRED` | 目录迁移暂停询问已超时过期或询问编号不匹配 | 重新核对占用程序后重新发起迁移或检查未完成记录 |
| `NO_ACTIVE_COMPARE` | 调用 `diff ls` / `diff search` / `diff preheat` 时无活跃对比会话 | 重新执行一次 `wsmc diff open` 恢复会话后再下钻 |
| `DUPLICATE_SCHEDULE` | 同一路径下已存在相同的定时或阈值规则 | 列出已有自动扫描任务供用户查看或调整 |
| `STORAGE_READ_ERROR` | 定时规则文件损坏或不可读，已中止写入防止覆盖原有规则 | 提醒用户核对数据目录权限或备份检查 |
| `NOT_ADMIN` / `VERIFY_FAILED` | 注册开机计划任务缺少管理员权限，或写入后回查未通过 | 征得同意带 `--elevate` 执行或在桌面设置中开启开机自启 |
| `blacklist` / `outside` / `root` / `drive_root` | 目标路径触发了后台删除安全保护机制 | 向用户说明安全限制，严禁继续尝试删除受保护路径 |
| `recycle_unavailable` | 目标卷或系统策略不支持安全移入回收站，已拦截静默硬删 | 严禁静默硬删；须用户明确知晓不可恢复后再按需加 `--permanent` |
