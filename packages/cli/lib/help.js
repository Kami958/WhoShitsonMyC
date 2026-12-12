/**
 * wsmc 多级内置帮助系统（零第三方依赖，支持中英文双语与 JSON 输出）。
 *
 * 设计原则：
 * - 所有本地命令、子命令、选项、枚举值与示例内置于本模块，纯本地毫秒级返回。
 * - 查看 config / config set / config schema 帮助时，若本机后台已在线则动态拼接
 *   后端 settings.schema 的实时设置项清单；后台离线时绝不自动拉起进程，正常返回本地帮助。
 */

function t(lang, zh, en) {
  return lang === "en" ? en : zh;
}

const EN_PLACEHOLDERS = [
  ["全局选项", "global options"],
  ["子命令", "subcommand"],
  ["参数", "args"],
  ["选项", "options"],
  ["扫描根路径", "scan-root"],
  ["扫描路径", "scan-path"],
  ["相对路径1", "rel-path1"],
  ["相对路径2", "rel-path2"],
  ["相对路径", "rel-path"],
  ["旧快照", "old-snapshot"],
  ["新快照", "new-snapshot"],
  ["快照路径", "snapshot-path"],
  ["快照1", "snapshot1"],
  ["快照2", "snapshot2"],
  ["旧分组名", "old-folder"],
  ["新分组名", "new-folder"],
  ["分组名", "folder"],
  ["分组", "category"],
  ["备注内容", "note"],
  ["备注", "note"],
  ["程序名", "process-name"],
  ["日期或时间戳", "date-or-ts"],
  ["时间片段", "time-text"],
  ["关键词", "query"],
  ["源目录", "source-dir"],
  ["新目标目录", "new-dest-dir"],
  ["目标目录", "dest-dir"],
  ["目标路径", "target-path"],
  ["软链路径", "link-path"],
  ["记录ID", "entry-id"],
  ["规则ID", "rule-id"],
  ["询问ID", "ask-id"],
  ["旧数据目录", "legacy-dir"],
  ["盘符根", "drive-root"],
  ["步骤JSON", "steps-json"],
  ["目标元素编号", "target-ref"],
  ["目标元素ID", "target-id"],
  ["目标选择器", "target-selector"],
  ["落点位置", "position"],
  ["排序方式", "sort-mode"],
  ["元素编号", "ref"],
  ["元素ID", "element-id"],
  ["选择器", "selector"],
  ["目录", "dir"],
  ["路径", "path"],
  ["文本", "text"],
  ["文案", "label"],
  ["区域", "area"],
  ["策略", "policy"],
  ["规则", "sort"],
  ["毫秒", "ms"],
  ["像素", "px"],
  ["旧", "old"],
  ["新", "new"],
];

function locTemplate(str, lang) {
  let out = String(str ?? "");
  if (lang !== "en") return out;
  for (const [zh, en] of EN_PLACEHOLDERS) {
    out = out.replaceAll(zh, en);
  }
  return out;
}

export function displayWidth(str) {
  let w = 0;
  for (const ch of String(str ?? "")) {
    const code = ch.codePointAt(0) || 0;
    w += code > 0x7f ? 2 : 1;
  }
  return w;
}

export function padDisplay(str, targetWidth) {
  const s = String(str ?? "");
  const pad = Math.max(0, targetWidth - displayWidth(s));
  return s + " ".repeat(pad);
}

function formatPairs(rows, indent = "  ", gap = 2) {
  if (!rows.length) return [];
  const maxLeft = Math.max(...rows.map(([left]) => displayWidth(left)));
  return rows.map(([left, right]) => `${indent}${padDisplay(left, maxLeft)}${" ".repeat(gap)}${right}`);
}

const TOP_ALIASES = {
  snapshot: "snap",
  compare: "diff",
  settings: "config",
  schedules: "schedule",
  dirwatch: "watch",
};

const SUB_ALIASES = {
  snap: { rm: "delete" },
  diff: { children: "ls", delete: "rm" },
  schedule: { rm: "delete" },
  watch: { rm: "delete" },
};

const GLOBAL_OPTIONS = [
  ["--json", { zh: "以严格 JSON 结构输出结果", en: "Output structured JSON" }],
  ["--lang <zh|en>", { zh: "指定响应文案与帮助语言，默认 zh", en: "Response and help language, default zh" }],
  ["--exe <路径>", { zh: "显式指定主程序路径", en: "Explicitly specify the main executable path" }],
  ["--elevate", { zh: "按需请求 UAC 提权拉起或接管管理员后台", en: "Request UAC elevation to start or take over admin backend" }],
  ["--no-start", { zh: "后台离线时不自动拉起，直接返回错误", en: "Do not auto-start backend when offline" }],
  ["-h, --help", { zh: "显示当前命令帮助", en: "Show help for the current command" }],
  ["-v, --version", { zh: "显示命令行工具版本号", en: "Show CLI version" }],
];

const TOP_GROUPS = [
  {
    title: { zh: "核心排查与迁移命令（CLI 后台直调）", en: "Core Analysis & Migration (CLI Backend)" },
    commands: ["scan", "snap", "diff", "migrate", "link"],
  },
  {
    title: { zh: "桌面界面操控命令（可视化补充通道）", en: "Desktop GUI Control (Visual Co-op)" },
    commands: ["gui"],
  },
  {
    title: { zh: "自动化、配置与测速命令", en: "Automation, Config & Benchmark Commands" },
    commands: ["schedule", "watch", "config", "perf", "task"],
  },
  {
    title: { zh: "服务管理与诊断命令", en: "Service & Diagnostics Commands" },
    commands: ["status", "health", "open-gui", "cancel", "shutdown", "log", "uninstall", "raw"],
  },
];

const COMMANDS = {
  status: {
    usage: "wsmc status [全局选项]",
    summary: { zh: "查看后台忙碌状态、活跃任务、活跃对比与运行信息", en: "Show backend busy state, active task, active diff, and runtime info" },
    examples: ["wsmc status", "wsmc status --json"],
  },
  health: {
    usage: "wsmc health [全局选项]",
    summary: { zh: "查看后台健康状态、监听端口与版本号", en: "Check backend health, listening port, and version" },
    examples: ["wsmc health --json"],
  },
  "open-gui": {
    usage: "wsmc open-gui [全局选项]",
    summary: { zh: "直接启动桌面主窗口或前置已打开的主窗口（等价于 wsmc gui open）", en: "Launch the desktop GUI window or bring an existing window to front (alias of wsmc gui open)" },
    examples: ["wsmc open-gui --json"],
  },
  cancel: {
    usage: "wsmc cancel [task-id] [全局选项]",
    summary: { zh: "取消当前运行中的长任务或中断对比搜索", en: "Cancel the active long-running task or search" },
    notes: {
      zh: ["传入 task-id 时后台会精准核对编号防止误杀其他任务。"],
      en: ["Passing task-id verifies the exact task ID before cancelling."],
    },
    examples: ["wsmc cancel --json", "wsmc cancel task_123 --json"],
  },
  shutdown: {
    usage: "wsmc shutdown [全局选项]",
    summary: { zh: "安全关闭常驻后台服务", en: "Safely shut down the resident backend service" },
    notes: {
      zh: ["存在运行中的长任务时会返回 BUSY 而不强行中止。"],
      en: ["Returns BUSY if a long-running task is active."],
    },
    examples: ["wsmc shutdown --json"],
  },
  scan: {
    usage: "wsmc scan <路径> [选项]",
    summary: { zh: "扫描盘符或目录并生成磁盘空间快照", en: "Scan a drive or directory and create a snapshot" },
    options: [
      ["--no-mft", { zh: "强制走多线程目录遍历，不尝试 NTFS MFT，普通权限即可运行", en: "Force multithreaded directory walk instead of NTFS MFT" }],
      ["--follow-symlinks", { zh: "遍历时跟随符号链接，默认关闭以防循环引用与重复统计", en: "Follow symlinks during traversal, disabled by default" }],
      ["--compress", { zh: "覆盖设置，本次快照压缩保存为 .dbz", en: "Compress this snapshot into .dbz" }],
      ["--no-compress", { zh: "覆盖设置，本次快照保留未压缩 .db", en: "Keep this snapshot uncompressed as .db" }],
      ["--workers <N>", { zh: "覆盖本次目录遍历线程数", en: "Override directory walk worker threads" }],
      ["--mft-procs <N>", { zh: "覆盖本次 MFT 解析并发进程数", en: "Override MFT parser worker processes" }],
      ["--mft-read <N>", { zh: "覆盖本次 MFT 读取线程数", en: "Override MFT reader threads" }],
      ["--out-dir <目录>", { zh: "指定本次快照的输出目录", en: "Override output snapshot directory" }],
    ],
    notes: {
      zh: [
        "对盘符根目录扫描且未传 --no-mft 时会自动按需请求管理员权限以启用 MFT 极速扫描。",
        "命令通过实时事件流汇报进度，中断连接时后台会自动按任务编号取消扫描并清理暂存文件。",
      ],
      en: [
        "Scanning a drive root without --no-mft automatically requests admin privileges for NTFS MFT.",
        "Interrupting the stream cancels the active scan cleanly on the backend.",
      ],
    },
    examples: [
      "wsmc scan C:\\ --json",
      "wsmc scan \"C:\\Users\\Alice\" --no-mft --json",
      "wsmc scan D:\\ --workers 8 --no-compress --json",
    ],
  },
  snap: {
    aliases: ["snapshot"],
    usage: "wsmc snap <子命令> [参数] [选项]",
    summary: { zh: "管理快照列表、元信息、备注、置顶、排序顺序与分组", en: "Manage snapshots, metadata, notes, pins, sort order, and folders" },
    notes: {
      zh: ["删除快照或分组仅操作快照记录文件，永不触碰真实磁盘上的业务文件。"],
      en: ["Deleting snapshots or folders only affects snapshot index files, never user files on disk."],
    },
    subcommands: {
      list: {
        usage: "wsmc snap list [全局选项]",
        summary: { zh: "列出全部历史快照及其时间、体积与触发来源", en: "List all snapshots with timestamps, sizes, and trigger source" },
        examples: ["wsmc snap list --json"],
      },
      info: {
        usage: "wsmc snap info <快照1> [快照2 ...]",
        summary: { zh: "读取一个或多个快照文件的详细元信息", en: "Read detailed metadata for one or more snapshot files" },
        examples: ["wsmc snap info \"C:\\snaps\\a.dbz\" --json"],
      },
      note: {
        usage: "wsmc snap note <快照路径> [备注内容]",
        summary: { zh: "为指定快照写入或清空备注", en: "Set or clear the note attached to a snapshot" },
        examples: [
          "wsmc snap note \"C:\\snaps\\a.dbz\" \"baseline\" --json",
          "wsmc snap note \"C:\\snaps\\a.dbz\" --json",
        ],
      },
      pin: {
        usage: "wsmc snap pin <快照路径> [--unpin]",
        summary: { zh: "置顶或取消置顶指定快照", en: "Pin or unpin a snapshot" },
        options: [
          ["--unpin", { zh: "从置顶列表移除该快照", en: "Remove the snapshot from pinned list" }],
        ],
        examples: ["wsmc snap pin \"C:\\snaps\\a.dbz\" --json", "wsmc snap pin \"C:\\snaps\\a.dbz\" --unpin --json"],
      },
      sort: {
        usage: "wsmc snap sort <time-desc|time-asc|name-asc|name-desc|manual>",
        summary: { zh: "设置侧栏快照列表排序方式并持久化保存", en: "Set and persist sidebar snapshot sort mode" },
        examples: [
          "wsmc snap sort manual --json",
          "wsmc snap sort time-desc --json",
        ],
      },
      order: {
        usage: "wsmc snap order <快照1> [快照2 ...] [--mode <排序方式>] | wsmc snap order --clear [--mode <排序方式>]",
        summary: { zh: "设置或清空快照手动排列顺序（默认自动切为 manual 并持久化）", en: "Set or clear custom snapshot order (switches to manual sort by default)" },
        options: [
          ["--clear", { zh: "清空已保存的自定义快照顺序", en: "Clear saved custom snapshot order" }],
          ["--mode <排序方式>", { zh: "同步指定排序模式：time-desc / time-asc / name-asc / name-desc / manual", en: "Also set snapshot sort mode: time-desc, time-asc, name-asc, name-desc, or manual" }],
        ],
        examples: [
          "wsmc snap order \"C:\\snaps\\a.dbz\" \"C:\\snaps\\b.dbz\" --json",
          "wsmc snap order --clear --mode time-desc --json",
        ],
      },
      delete: {
        aliases: ["rm"],
        usage: "wsmc snap delete <快照路径> [--permanent]",
        summary: { zh: "删除指定快照记录文件，默认移入回收站", en: "Delete a snapshot record file, moving to Recycle Bin by default" },
        options: [
          ["--permanent", { zh: "彻底删除快照文件而不进回收站", en: "Permanently delete snapshot file instead of Recycle Bin" }],
        ],
        examples: ["wsmc snap delete \"C:\\snaps\\old.dbz\" --json"],
      },
      folder: {
        usage: "wsmc snap folder <list|create|rename|move|delete> [参数]",
        summary: { zh: "管理快照分组文件夹", en: "Manage snapshot folders" },
        subcommands: {
          list: {
            usage: "wsmc snap folder list",
            summary: { zh: "列出全部快照分组", en: "List snapshot folders" },
          },
          create: {
            usage: "wsmc snap folder create <分组名>",
            summary: { zh: "创建新的快照分组", en: "Create a snapshot folder" },
          },
          rename: {
            usage: "wsmc snap folder rename <旧分组名> <新分组名>",
            summary: { zh: "重命名已有快照分组", en: "Rename an existing snapshot folder" },
          },
          move: {
            usage: "wsmc snap folder move <快照路径> [分组名]",
            summary: { zh: "移动快照到指定分组，省略分组名则移回根目录", en: "Move a snapshot into a folder, or back to root if omitted" },
          },
          delete: {
            usage: "wsmc snap folder delete <分组名> [--force] [--move-out] [--permanent]",
            summary: { zh: "删除快照分组", en: "Delete a snapshot folder" },
            options: [
              ["--force", { zh: "允许删除非空分组", en: "Allow deleting non-empty folders" }],
              ["--move-out", { zh: "删除分组前把内部快照移回根目录", en: "Move snapshots inside back to root before deleting" }],
              ["--permanent", { zh: "连同分组内快照一起彻底删除", en: "Permanently delete snapshots inside the folder" }],
            ],
          },
        },
        examples: [
          "wsmc snap folder list --json",
          "wsmc snap folder create \"Baseline\" --json",
          "wsmc snap folder move \"C:\\snaps\\a.dbz\" \"Baseline\" --json",
        ],
      },
    },
    examples: ["wsmc snap list --json", "wsmc snap folder list --json"],
  },
  diff: {
    aliases: ["compare"],
    usage: "wsmc diff <子命令> [参数] [选项]",
    summary: { zh: "对比快照差异、按当前占用浏览目录与文件、搜索路径与安全删除", en: "Compare snapshot diffs, browse current folder/file sizes, search paths, and safely delete" },
    notes: {
      zh: [
        "查净增长：对旧/新两份快照使用 diff open / diff ls 搭配 --sort delta。",
        "查当前各目录占用或找垃圾：在已有对比中改用 --sort size，或把同一份最新快照同时传作旧/新路径给 diff open 进入单快照占用浏览。",
        "diff ls 与 diff search 默认复用当前活跃对比会话；请勿在多轮追问中途轻易关闭对比会话，否则关闭会清掉内存索引与解压缓存，后续续查必须重新加载并重新定位目录。CLI 会话默认 30 分钟无操作自动关闭，仅在确定不再需要或需解除文件占用时运行 wsmc diff close。",
        "diff open 会创建或切换全局唯一后台对比会话并同步通知已开启的桌面界面；若仅需查看软件当前画面或纯界面演示引导，可直接调用 wsmc gui。",
      ],
      en: [
        "Find growth: use diff open / diff ls with --sort delta on old and new snapshots.",
        "Inspect current folder sizes or junk files: switch to --sort size in an active diff, or pass the same latest snapshot twice to diff open for single-snapshot browsing.",
        "diff ls and diff search reuse the active session by default; avoid closing it between follow-up queries because reloading and re-navigating snapshots is costly. CLI-opened sessions auto-close after 30 minutes of idle time, so only run wsmc diff close when truly finished or releasing file locks.",
        "diff open opens or switches the single shared backend diff session and notifies the open desktop window; for reading live screen state or UI walkthroughs, call wsmc gui directly.",
      ],
    },
    subcommands: {
      open: {
        usage: "wsmc diff open <旧快照> <新快照> [--marks] [--sort delta|size|name] [--limit N]",
        summary: { zh: "打开全局唯一对比会话并返回汇总与顶层节点；两侧传同一快照路径可进入单快照占用浏览", en: "Open the active compare session and return summary plus top-level nodes; pass the same snapshot twice for single-snapshot size browsing" },
        options: [
          ["--marks", { zh: "预计算目录增减状态标记", en: "Compute change mark flags on directories" }],
          ["--sort <delta|size|name>", { zh: "排序方式：delta 按净变化绝对值降序，size 按当前体积降序，name 按路径字母序", en: "Sort by delta, size, or name" }],
          ["--limit <N>", { zh: "限制返回的节点条数", en: "Limit number of returned nodes" }],
        ],
        examples: [
          "wsmc diff open \"old.dbz\" \"new.dbz\" --sort delta --limit 20 --json",
          "wsmc diff open \"latest.dbz\" \"latest.dbz\" --sort size --limit 20 --json",
        ],
      },
      ls: {
        aliases: ["children"],
        usage: "wsmc diff ls [相对路径] [--old <旧>] [--new <新>] [--sort delta|size|name] [--limit N]",
        summary: { zh: "查看某目录的子项差异或当前占用，默认复用当前活跃对比会话", en: "List child diff or current-size nodes under a relative path, reusing the active session by default" },
        options: [
          ["--old <路径>", { zh: "显式指定旧快照路径", en: "Explicit old snapshot path" }],
          ["--new <路径>", { zh: "显式指定新快照路径", en: "Explicit new snapshot path" }],
          ["--sort <delta|size|name>", { zh: "排序方式：delta、size 或 name", en: "Sort by delta, size, or name" }],
          ["--limit <N>", { zh: "限制返回的节点条数", en: "Limit number of returned nodes" }],
        ],
        examples: [
          "wsmc diff ls \"Users\\Alice\\AppData\" --sort delta --limit 20 --json",
          "wsmc diff ls \"Users\\Alice\\AppData\\Local\" --sort size --limit 20 --json",
        ],
      },
      search: {
        usage: "wsmc diff search <关键词> [--old <旧>] [--new <新>] [--limit N] [--offset N] [--sort <规则>] [--case-sensitive] [--exact] [--include-unchanged]",
        summary: { zh: "按文件名或路径片段检索两侧快照节点（对比模式默认仅返回变化量 != 0 项）", en: "Search nodes across both snapshots by name or path fragment (excludes delta == 0 in diff mode by default)" },
        options: [
          ["--old <路径>", { zh: "显式指定旧快照路径", en: "Explicit old snapshot path" }],
          ["--new <路径>", { zh: "显式指定新快照路径", en: "Explicit new snapshot path" }],
          ["--limit <N>", { zh: "返回条数上限，默认 50", en: "Maximum results, default 50" }],
          ["--offset <N>", { zh: "分页偏移量，默认 0", en: "Pagination offset, default 0" }],
          ["--sort <规则>", { zh: "支持 delta-desc、size-desc、pct-desc、name-asc、name-desc、mtime-desc，默认 delta-desc", en: "Sort order: delta-desc, size-desc, pct-desc, name-asc, name-desc, mtime-desc" }],
          ["--case-sensitive", { zh: "区分大小写匹配", en: "Case-sensitive match" }],
          ["--exact", { zh: "要求精确完整匹配", en: "Exact match only" }],
          ["--include-unchanged", { zh: "对比模式下包含大小无变化（delta == 0）的条目；单快照浏览模式始终返回全部匹配项", en: "Include unchanged (delta == 0) entries in diff mode; browse mode always returns all matches" }],
        ],
        examples: ["wsmc diff search \"Cache\" --sort delta-desc --limit 30 --json"],
      },
      status: {
        usage: "wsmc diff status [--old <旧>] [--new <新>]",
        summary: { zh: "查询压缩快照解压缓存状态", en: "Check decompressed snapshot cache status" },
        options: [
          ["--old <路径>", { zh: "显式指定旧快照路径", en: "Explicit old snapshot path" }],
          ["--new <路径>", { zh: "显式指定新快照路径", en: "Explicit new snapshot path" }],
        ],
      },
      preheat: {
        usage: "wsmc diff preheat [--old <旧>] [--new <新>] [--status]",
        summary: { zh: "启动或查询搜索内存索引预热状态", en: "Start or query search memory index preheating" },
        options: [
          ["--old <路径>", { zh: "显式指定旧快照路径", en: "Explicit old snapshot path" }],
          ["--new <路径>", { zh: "显式指定新快照路径", en: "Explicit new snapshot path" }],
          ["--status", { zh: "仅查询当前预热进度而不触发新预热", en: "Query preheat status without starting a new job" }],
        ],
      },
      close: {
        usage: "wsmc diff close",
        summary: {
          zh: "关闭活跃对比会话并释放文件句柄与缓存（慎重使用：后续续查需重加载与重定位；CLI 会话默认 30 分钟无操作会自动关闭）",
          en: "Close the active compare session and release handles/cache (avoid closing prematurely since reloading is costly; CLI sessions auto-close after 30m idle)",
        },
      },
      rm: {
        aliases: ["delete"],
        usage: "wsmc diff rm <扫描根路径> <相对路径> [--permanent]",
        summary: { zh: "高危操作：删除磁盘上的单个路径，默认移入回收站并弹桌面确认窗", en: "High-risk: delete a path on disk, Recycle Bin by default with desktop confirmation" },
        options: [
          ["--permanent", { zh: "彻底永久删除而不移入回收站", en: "Permanently delete instead of Recycle Bin" }],
        ],
        notes: {
          zh: ["后台强制校验路径位于扫描根内并核对删除保护白名单，回收站不可用时绝不静默硬删。"],
          en: ["Backend enforces root bounds, delete protection whitelist, and refuses silent hard-delete when Recycle Bin is unavailable."],
        },
        examples: ["wsmc diff rm \"C:\\\" \"Users\\Alice\\AppData\\Local\\Temp\\old.log\" --json"],
      },
      "rm-batch": {
        usage: "wsmc diff rm-batch <扫描根路径> <相对路径1> [相对路径2 ...] [--permanent]",
        summary: { zh: "高危操作：批量删除多个磁盘路径，默认移入回收站并弹桌面确认窗", en: "High-risk: batch delete multiple paths on disk with desktop confirmation" },
        options: [
          ["--permanent", { zh: "彻底永久删除而不移入回收站", en: "Permanently delete instead of Recycle Bin" }],
        ],
        examples: ["wsmc diff rm-batch \"C:\\\" \"Temp\\a\" \"Temp\\b\" --json"],
      },
      history: {
        aliases: ["log", "logs"],
        usage: "wsmc diff history [query] [--limit <N>] [--status ok|failed] [--mode recycle|permanent] [--source cli|gui] [--query <text>]",
        summary: { zh: "查看持久化保存在数据文件夹（delete_history.json）的删除日志", en: "View persistent delete log entries stored in delete_history.json" },
        options: [
          ["--limit <N>", { zh: "最多返回条数（默认 200，上限 1000）", en: "Maximum entries to return (default 200, max 1000)" }],
          ["--status <val>", { zh: "按结果筛选：ok（已删除）或 failed（失败）", en: "Filter by status: ok or failed" }],
          ["--mode <val>", { zh: "按方式筛选：recycle（回收站）或 permanent（彻底删除）", en: "Filter by mode: recycle or permanent" }],
          ["--source <val>", { zh: "按来源筛选：cli 或 gui", en: "Filter by source: cli or gui" }],
          ["--query <text>", { zh: "按路径、错误码或失败原因关键词筛选", en: "Filter by path, error code, or error text" }],
        ],
        examples: [
          "wsmc diff history --limit 50 --json",
          "wsmc diff history --status failed --source cli",
        ],
      },
      "clear-history": {
        aliases: ["clear-log"],
        usage: "wsmc diff clear-history",
        summary: { zh: "高危操作：清空持久化删除日志记录（需桌面确认，不会恢复已删文件）", en: "High-risk: clear persistent delete log entries (requires desktop confirmation)" },
        examples: ["wsmc diff clear-history --json"],
      },
    },
    examples: [
      "wsmc diff open \"old.dbz\" \"new.dbz\" --sort delta --limit 20 --json",
      "wsmc diff ls \"Users\" --limit 20 --json",
      "wsmc diff close --json",
    ],
  },
  migrate: {
    usage: "wsmc migrate <子命令> [参数] [选项]",
    summary: { zh: "通过 NTFS 目录联接安全迁移、二次迁移、还原大目录及恢复中断任务", en: "Safely migrate, remigrate, restore directories via NTFS junctions, and recover incomplete runs" },
    notes: {
      zh: [
        "迁移途中若检测到目录被程序占用或持续写入（waiting_ask），可通过桌面弹窗或另一个终端的 wsmc migrate reply 回复；运行 wsmc --no-start status 可查看待确认询问编号与占用进程。",
      ],
      en: [
        "If migration pauses due to active locks or writes (waiting_ask), reply via the desktop prompt or 'wsmc migrate reply'; run 'wsmc --no-start status' to inspect the pending prompt ID and processes.",
      ],
    },
    subcommands: {
      validate: {
        usage: "wsmc migrate validate <源目录> <目标目录>",
        summary: { zh: "初次迁移前校验路径合法性、文件系统与目标盘剩余空间", en: "Validate paths, filesystem, and free space before migration" },
        examples: ["wsmc migrate validate \"C:\\Games\\Big\" \"D:\\Moved\\Big\" --json"],
      },
      "validate-remigrate": {
        usage: "wsmc migrate validate-remigrate <软链路径> <新目标目录>",
        summary: { zh: "二次迁移前校验已有联接与新目标目录条件", en: "Validate remigration from an existing junction to a new target" },
      },
      start: {
        usage: "wsmc migrate start <源目录> <目标目录> [--backup keep|recycle|purge]",
        summary: { zh: "高危操作：执行初次目录迁移并建立目录联接，默认弹桌面确认窗", en: "High-risk: migrate directory and create NTFS junction with desktop confirmation" },
        options: [
          ["--backup <策略>", { zh: "原目录备份处理方式：keep 保留备份，recycle 移入回收站，purge 彻底删除，默认 keep，兼容 trash 与 permanent 别名", en: "Backup handling: keep, recycle, or purge, default keep" }],
        ],
        examples: ["wsmc migrate start \"C:\\Data\\Model\" \"D:\\Data\\Model\" --backup keep --json"],
      },
      remigrate: {
        usage: "wsmc migrate remigrate <软链路径> <新目标目录> [--old-target keep|recycle|purge]",
        summary: { zh: "高危操作：将已迁移的目录联接迁往新目标路径，默认弹桌面确认窗", en: "High-risk: move an existing migrated target to a new destination with desktop confirmation" },
        options: [
          ["--old-target <策略>", { zh: "旧目标目录处理方式：keep、recycle 或 purge，默认 keep，兼容 trash 与 permanent 别名", en: "Old target handling: keep, recycle, or purge, default keep" }],
        ],
      },
      restore: {
        usage: "wsmc migrate restore <软链路径> [--permanent]",
        summary: { zh: "高危操作：拆掉目录联接并将数据迁回原路径，默认弹桌面确认窗", en: "High-risk: remove junction and restore data back to original location with desktop confirmation" },
        options: [
          ["--permanent", { zh: "还原完成后彻底删除远端目标目录而不是移入回收站", en: "Permanently delete remote target after restore" }],
        ],
      },
      incomplete: {
        usage: "wsmc migrate incomplete",
        summary: { zh: "查看曾因断电或异常中断的未完成迁移日志记录", en: "List incomplete migration journal entries" },
      },
      recover: {
        usage: "wsmc migrate recover <记录ID> [--action restore|keep]",
        summary: { zh: "恢复或清理未完成的迁移记录", en: "Recover or clear an incomplete migration journal entry" },
        options: [
          ["--action <restore|keep>", { zh: "restore 把备份改回原路径，keep 仅清除未完成记录并保留磁盘备份，默认 restore", en: "restore moves backup back to source; keep clears record while preserving backup on disk" }],
        ],
      },
      reply: {
        aliases: ["answer"],
        usage: "wsmc migrate reply <询问ID> <continue|force|cancel>",
        summary: { zh: "回复因目录被占用或持续写入而挂起的迁移询问（waiting_ask）", en: "Reply to a paused migration prompt (waiting_ask) caused by active locks or writes" },
        notes: {
          zh: [
            "cancel 可安全中止；continue 在高危模式下弹出独立桌面确认窗。",
            "force 仅在切换联接前（switch）可用，始终强制弹出高危桌面确认窗，不可被免确认开关跳过。",
          ],
          en: [
            "'cancel' safely aborts without confirmation; 'continue' requests desktop confirmation when danger confirm is enabled.",
            "'force' is only valid at switch stage and always enforces manual desktop confirmation (never bypassed).",
          ],
        },
        examples: [
          "wsmc migrate reply 1 continue --json",
          "wsmc migrate reply 1 cancel --json",
        ],
      },
    },
    examples: [
      "wsmc migrate validate \"C:\\BigDir\" \"D:\\BigDir\" --json",
      "wsmc migrate incomplete --json",
    ],
  },
  link: {
    usage: "wsmc link <子命令> [参数] [选项]",
    summary: { zh: "管理已登记的目录联接台账、迁移历史与全盘反查软链", en: "Manage junction registry, migration history, and reverse symlink lookup" },
    subcommands: {
      list: {
        usage: "wsmc link list",
        summary: { zh: "列出当前台账中登记的全部目录联接及备份状态", en: "List all registered links and backup status" },
      },
      history: {
        usage: "wsmc link history",
        summary: { zh: "查看历史迁移操作记录", en: "List migration operation history" },
      },
      "clear-history": {
        usage: "wsmc link clear-history",
        summary: { zh: "清空历史迁移操作记录", en: "Clear migration history log" },
      },
      import: {
        usage: "wsmc link import <软链路径> [目标路径]",
        summary: { zh: "将外部已有目录联接或符号链接导入台账管理", en: "Import an existing junction or symlink into the registry" },
      },
      "remove-record": {
        usage: "wsmc link remove-record <软链路径>",
        summary: { zh: "仅从台账移除记录，不触碰磁盘上的联接或文件", en: "Remove registry entry only without touching files on disk" },
      },
      delete: {
        usage: "wsmc link delete <软链路径>",
        summary: { zh: "高危操作：拆除目录联接本身并移出台账，不动目标数据，默认弹桌面确认窗", en: "High-risk: remove the junction point itself and unregister it" },
      },
      "delete-old-target": {
        usage: "wsmc link delete-old-target <软链路径> [--permanent]",
        summary: { zh: "高危操作：删除二次迁移遗留的旧目标目录，默认弹桌面确认窗", en: "High-risk: delete leftover old target from remigration" },
        options: [["--permanent", { zh: "彻底删除而不是移入回收站", en: "Permanently delete instead of Recycle Bin" }]],
      },
      "delete-backup": {
        usage: "wsmc link delete-backup <软链路径> [--permanent]",
        summary: { zh: "高危操作：删除初次迁移保留的原目录备份，默认弹桌面确认窗", en: "High-risk: delete original backup directory kept after initial migration" },
        options: [["--permanent", { zh: "彻底删除而不是移入回收站", en: "Permanently delete instead of Recycle Bin" }]],
      },
      find: {
        usage: "wsmc link find <drives|start|status|result> [参数]",
        summary: { zh: "全盘扫描或从快照反查指向指定目标目录的所有符号链接与目录联接", en: "Find symlinks and junctions pointing to a target path" },
        subcommands: {
          drives: { usage: "wsmc link find drives", summary: { zh: "列出可供反查扫描的固定盘符", en: "List fixed drives available for link search" } },
          start: {
            usage: "wsmc link find start <目标路径> [--mode scan|snapshot] [--drives C,D] [--snapshot <快照路径>]",
            summary: { zh: "启动反查任务并等待结果", en: "Start reverse link lookup task" },
            options: [
              ["--mode <scan|snapshot>", { zh: "scan 实时扫盘，snapshot 从指定快照检索，默认 scan", en: "Lookup mode: scan or snapshot, default scan" }],
              ["--drives <C,D>", { zh: "限定扫描盘符列表，逗号分隔", en: "Comma-separated drive letters to scan" }],
              ["--snapshot <路径>", { zh: "当 mode 为 snapshot 时指定快照文件路径", en: "Snapshot file path when mode is snapshot" }],
            ],
          },
          status: { usage: "wsmc link find status", summary: { zh: "查询当前反查任务进度状态", en: "Check current link lookup status" } },
          result: { usage: "wsmc link find result", summary: { zh: "读取最近一次反查结果", en: "Read latest link lookup results" } },
        },
      },
    },
    examples: ["wsmc link list --json", "wsmc link find start \"D:\\Moved\\App\" --drives C,D --json"],
  },
  watch: {
    aliases: ["dirwatch"],
    usage: "wsmc watch <子命令> [参数] [选项]",
    summary: { zh: "管理后台目录监控规则与查看超阈值增长记录及写入进程", en: "Manage background folder watch rules and growth event history" },
    subcommands: {
      status: {
        usage: "wsmc watch status",
        summary: { zh: "查看目录监控当前模式、活跃规则与未读记录数", en: "Show dir watch mode, active rules, and unread count" },
      },
      list: {
        usage: "wsmc watch list",
        summary: { zh: "列出全部目录监控规则", en: "List all watched folder rules" },
      },
      add: {
        usage: "wsmc watch add <目录路径> [--threshold-mb <N>] [--note <备注>] [--notify|--no-notify] [--disabled]",
        summary: { zh: "新增一条目录监控规则", en: "Add a directory watch rule" },
        options: [
          ["--threshold-mb <N>", { zh: "记录阈值（MB），单次静默周期净增达到该值时记入增长记录", en: "Record threshold in MB; logs an event once net growth reaches this value" }],
          ["--note <备注>", { zh: "自定义规则备注", en: "Custom note for the watch rule" }],
          ["--notify / --no-notify", { zh: "记录增长时是否发送桌面通知，默认开启", en: "Enable or disable desktop notifications on growth events, enabled by default" }],
          ["--disabled", { zh: "创建后默认保持暂停状态", en: "Create the rule in paused state" }],
        ],
      },
      update: {
        usage: "wsmc watch update <id> [--path <目录>] [--threshold-mb <N>] [--note <备注>] [--notify|--no-notify] [--enable|--disable]",
        summary: { zh: "更新已有目录监控规则", en: "Update an existing directory watch rule" },
        options: [
          ["--path <目录>", { zh: "修改监控目标目录路径", en: "Change target watched directory path" }],
          ["--threshold-mb <N>", { zh: "修改记录阈值（MB）", en: "Update record threshold in MB" }],
          ["--note <备注>", { zh: "修改规则备注", en: "Update rule note" }],
          ["--notify / --no-notify", { zh: "开启或关闭增长通知", en: "Enable or disable notifications" }],
          ["--enable / --disable", { zh: "启用或暂停该监控规则", en: "Enable or pause the watch rule" }],
        ],
      },
      toggle: {
        usage: "wsmc watch toggle <id> [--enable|--disable]",
        summary: { zh: "启用或暂停指定目录监控规则", en: "Enable or pause a watch rule" },
        options: [
          ["--enable", { zh: "启用该规则（默认）", en: "Enable the rule (default)" }],
          ["--disable", { zh: "暂停该规则", en: "Pause the rule" }],
        ],
      },
      delete: {
        aliases: ["rm"],
        usage: "wsmc watch delete <id>",
        summary: { zh: "删除指定目录监控规则", en: "Delete a watch rule" },
      },
      events: {
        usage: "wsmc watch events [--rule-id <id>] [--process <程序名>] [--since <日期或时间戳>] [--until <日期或时间戳>] [--time-query <时间片段>] [--limit <N>]",
        summary: { zh: "查询目录增长记录与归因写入进程", en: "List folder growth events and writing processes" },
        options: [
          ["--rule-id <id>", { zh: "仅筛选指定规则的增长记录", en: "Filter events by rule ID" }],
          ["--process <程序名>", { zh: "按写入进程名筛选", en: "Filter events by writing process name" }],
          ["--since <日期或时间戳>", { zh: "起始时间（支持 YYYY-MM-DD、YYYY-MM-DD HH:MM:SS 或 Unix 时间戳），兼容 --since-ts", en: "Start bound (YYYY-MM-DD, YYYY-MM-DD HH:MM:SS, or Unix timestamp); also accepts --since-ts" }],
          ["--until <日期或时间戳>", { zh: "结束时间（仅传日期时包含当天末尾），兼容 --until-ts", en: "End bound (date-only includes end of day); also accepts --until-ts" }],
          ["--time-query <时间片段>", { zh: "按本地时间字符串子串筛选，例如 2026-12 或 14:30", en: "Filter by local timestamp substring, e.g. 2026-12 or 14:30" }],
          ["--limit <N>", { zh: "限制返回的记录条数", en: "Limit number of returned events" }],
        ],
      },
      clear: {
        usage: "wsmc watch clear [--rule-id <id>] [--mode <all|older_than_days|date_range|keep_latest>] [--days <N>] [--since <日期或时间戳>] [--until <日期或时间戳>] [--keep <N>] [--dry-run]",
        summary: { zh: "按条件清理目录增长历史记录", en: "Clear directory growth event history" },
        options: [
          ["--rule-id <id>", { zh: "仅清理指定规则的历史记录", en: "Limit cleanup to a specific rule ID" }],
          ["--mode <all|older_than_days|date_range|keep_latest>", { zh: "清理策略：all 清空、older_than_days 按天数、date_range 按时间范围、keep_latest 保留最新 N 条", en: "Cleanup mode: all, older_than_days, date_range, or keep_latest" }],
          ["--days <N>", { zh: "配合 older_than_days 使用，删除早于 N 天前的记录", en: "Used with older_than_days to prune events older than N days" }],
          ["--since <日期或时间戳>", { zh: "配合 date_range 使用，清理起始时间，兼容 --since-ts", en: "Start bound for date_range cleanup; also accepts --since-ts" }],
          ["--until <日期或时间戳>", { zh: "配合 date_range 使用，清理结束时间（仅传日期时包含当天末尾），兼容 --until-ts", en: "End bound for date_range cleanup (date-only includes end of day); also accepts --until-ts" }],
          ["--keep <N>", { zh: "配合 keep_latest 使用，按时间倒序保留最新 N 条，兼容 --keep-count", en: "Used with keep_latest to keep the latest N events; also accepts --keep-count" }],
          ["--dry-run", { zh: "仅预览将被删除与保留的条数，不实际删除", en: "Preview counts without deleting records" }],
        ],
      },
      "mark-read": {
        usage: "wsmc watch mark-read",
        summary: { zh: "清除目录监控未读红点计数", en: "Mark directory watch events as read" },
      },
    },
    examples: [
      "wsmc watch status --json",
      "wsmc watch add \"C:\\Users\\Me\\Downloads\" --threshold-mb 100 --json",
      "wsmc watch events --limit 20 --json",
    ],
  },
  schedule: {
    aliases: ["schedules"],
    usage: "wsmc schedule <子命令> [参数] [选项]",
    summary: { zh: "配置后台常驻的定时扫描与低剩余空间自动扫描规则", en: "Manage scheduled and low-free-space automatic scan rules" },
    notes: {
      zh: ["同一路径下不允许添加完全相同的规则，同一盘符可配置多个不同的低空间阈值。"],
      en: ["Duplicate rules on the same path are rejected; multiple distinct thresholds on one drive are allowed."],
    },
    subcommands: {
      list: {
        usage: "wsmc schedule list",
        summary: { zh: "列出全部自动扫描规则与启停状态", en: "List all automatic scan rules" },
      },
      add: {
        usage: "wsmc schedule add <扫描路径> --type <time|free_below> [选项]",
        summary: { zh: "新增一条定时扫描或低空间触发扫描规则", en: "Add a scheduled or low-free-space scan rule" },
        options: [
          ["--type <time|free_below>", { zh: "规则类型：time 定时周期触发，free_below 剩余空间低于阈值触发，兼容 --kind", en: "Rule type: time or free_below" }],
          ["--mode <interval|daily|weekly>", { zh: "定时模式：interval 按间隔，daily 每天，weekly 每周", en: "Time schedule mode: interval, daily, or weekly" }],
          ["--unit <minute|hour|day>", { zh: "interval 模式的时间单位：minute 范围 5..1440，hour 范围 1..168，day 范围 1..365", en: "Interval unit: minute 5..1440, hour 1..168, day 1..365" }],
          ["--every <N>", { zh: "interval 模式的间隔数值，亦兼容 --hours <N>", en: "Interval count; --hours <N> is also accepted" }],
          ["--time <HH:MM>", { zh: "daily 或 weekly 模式的触发时刻，范围 00:00..23:59", en: "Trigger time in HH:MM for daily or weekly mode" }],
          ["--weekday <0..6>", { zh: "weekly 模式的星期几，0 表示周一，6 表示周日", en: "Day of week for weekly mode: 0=Mon .. 6=Sun" }],
          ["--threshold-gb <N>", { zh: "free_below 模式的剩余空间阈值，单位 GB；低于阈值触发一次，空间回升后自动复位", en: "Free-space threshold in GB for free_below mode; fires once until space recovers" }],
          ["--disabled", { zh: "创建后默认保持停用状态", en: "Create the rule in disabled state" }],
        ],
        examples: [
          "wsmc schedule add C:\\ --type time --mode interval --unit hour --every 6 --json",
          "wsmc schedule add C:\\ --type time --mode daily --time 03:00 --json",
          "wsmc schedule add C:\\ --type free_below --threshold-gb 10 --json",
        ],
      },
      update: {
        usage: "wsmc schedule update <规则ID> [--root <路径>] [--type ...] [--mode ...] [--enable|--disable]",
        summary: { zh: "修改已有自动扫描规则的参数或启停状态", en: "Update parameters or enabled state of an existing rule" },
        options: [
          ["--root <路径>", { zh: "修改规则对应的扫描路径", en: "Change target scan path" }],
          ["--enable / --disable", { zh: "启用或停用该规则", en: "Enable or disable the rule" }],
        ],
        notes: {
          zh: ["其余周期、时刻、星期与低空间阈值选项与 schedule add 完全一致。"],
          en: ["All interval, time, weekday, and threshold options match schedule add."],
        },
      },
      toggle: {
        usage: "wsmc schedule toggle <规则ID> <--enable|--disable>",
        summary: { zh: "快速启用或停用指定规则", en: "Enable or disable a rule by ID" },
        options: [
          ["--enable", { zh: "启用该规则", en: "Enable rule" }],
          ["--disable", { zh: "停用该规则", en: "Disable rule" }],
        ],
      },
      delete: {
        aliases: ["rm"],
        usage: "wsmc schedule delete <规则ID>",
        summary: { zh: "删除指定的自动扫描规则", en: "Delete an automatic scan rule" },
      },
    },
    examples: [
      "wsmc schedule list --json",
      "wsmc schedule add C:\\ --type free_below --threshold-gb 15 --json",
    ],
  },
  config: {
    aliases: ["settings"],
    usage: "wsmc config <子命令> [参数] [选项]",
    summary: { zh: "读写软件设置项、查询设置项说明、切换快照或数据目录及导入旧版数据", en: "Inspect and update settings, query setting schema, switch storage folders, and import legacy data" },
    notes: {
      zh: ["查看帮助时可附加 --all 显示包含桌面界面细节的全部设置项，或附加 --category <分组> 按分组筛选。"],
      en: ["Pass --all with config help to include desktop UI settings, or --category <category> to filter."],
    },
    subcommands: {
      get: {
        usage: "wsmc config get",
        summary: { zh: "读取当前生效的全部软件设置与环境信息", en: "Read all active settings and environment info" },
      },
      set: {
        usage: "wsmc config set <key=value> [key2=value2 ...]",
        summary: { zh: "修改一项或多项软件设置并落盘保存", en: "Update one or more settings and persist them" },
        notes: {
          zh: [
            "数值、布尔值 true/false 与 JSON 数组对象会自动按对应类型解析。",
            "通过 config set snapshot_dir=<目录> 修改且路径变化时，后台会自动把旧目录中的已有快照异步迁往新目录并立即返回；若只需修改后续新快照存放位置而不搬运旧快照，应使用 config set-snapshot-dir。",
            "查看本命令帮助时可附加 --category <分组> 按分组筛选设置项，或附加 --no-ui 隐藏桌面界面细节项。",
          ],
          en: [
            "Numbers, booleans, and JSON arrays/objects are parsed automatically.",
            "Changing snapshot_dir via config set migrates existing snapshots asynchronously and returns immediately; use config set-snapshot-dir to update only future snapshot destination without moving existing files.",
            "Pass --category <category> with help to filter settings, or --no-ui to hide desktop UI items.",
          ],
        },
        examples: [
          "wsmc config set size_source=actual compress_snapshots=true --json",
          "wsmc config set log_level=DEBUG --json",
        ],
      },
      schema: {
        usage: "wsmc config schema [--category <分组>] [--no-ui]",
        summary: { zh: "连接本机后台查询当前版本全部可配置设置项的名称、类型、默认值、范围与说明", en: "Query the backend for all configurable settings, types, defaults, ranges, and descriptions" },
        options: [
          ["--category <分组>", { zh: "仅筛选指定分组：scan、compare、safety、storage、general、diagnostics、ui", en: "Filter by category: scan, compare, safety, storage, general, diagnostics, ui" }],
          ["--no-ui", { zh: "省略桌面界面细节项，仅显示核心业务设置", en: "Exclude desktop UI appearance items" }],
        ],
        examples: ["wsmc config schema", "wsmc config schema --category scan --json"],
      },
      reset: {
        usage: "wsmc config reset",
        summary: { zh: "将全部设置恢复为内置默认值，不删除已有快照文件", en: "Reset all settings to defaults without deleting snapshots" },
      },
      storage: {
        usage: "wsmc config storage",
        summary: { zh: "查看当前生效数据根目录、快照目录、运行账户与可写状态", en: "Inspect active data root, snapshot folder, account, and writability" },
      },
      "probe-dir": {
        usage: "wsmc config probe-dir <目录>",
        summary: { zh: "检测指定目录是否可作为快照存放目录写入", en: "Check whether a folder is writable as a snapshot directory" },
      },
      "set-snapshot-dir": {
        usage: "wsmc config set-snapshot-dir [目录]",
        summary: { zh: "仅更改后续新快照的默认存放目录，不迁移旧目录已有快照", en: "Change the target folder for future snapshots only without migrating existing files" },
        notes: {
          zh: [
            "省略目录或传空串恢复内置默认目录。",
            "本命令不会搬运原目录中的历史快照；若需要把已有快照一并迁往新位置，请使用 wsmc config set snapshot_dir=\"<目录>\"。",
          ],
          en: [
            "Omit the path or pass an empty string to restore the built-in folder.",
            "This command does not move existing snapshots; use wsmc config set snapshot_dir=\"<dir>\" to migrate existing snapshots as well.",
          ],
        },
      },
      "switch-data-root": {
        usage: "wsmc config switch-data-root <目录>",
        summary: { zh: "切换应用数据根目录并迁移现有设置、台账与快照", en: "Switch app data root folder and migrate existing data" },
      },
      "legacy-list": {
        usage: "wsmc config legacy-list",
        summary: { zh: "检测其他 Windows 账户下可导入的旧版数据目录", en: "List legacy data directories detected under other Windows accounts" },
      },
      "legacy-conflicts": {
        usage: "wsmc config legacy-conflicts <旧数据目录>",
        summary: { zh: "扫描导入旧数据目录时与当前目录同名的冲突文件", en: "Scan filename conflicts before importing legacy data" },
      },
      "legacy-import": {
        usage: "wsmc config legacy-import <旧数据目录> [--choices '<json>']",
        summary: { zh: "从旧版数据目录复制设置与快照到当前数据目录，不修改原目录", en: "Copy settings and snapshots from a legacy data directory" },
        options: [
          ["--choices <json>", { zh: "冲突文件保留策略 JSON，键为相对路径，值为 current 或 legacy", en: "Conflict resolution JSON mapping relative paths to current or legacy" }],
        ],
      },
    },
    examples: [
      "wsmc config get --json",
      "wsmc config schema",
      "wsmc config set compress_snapshots=true --json",
    ],
  },
  perf: {
    usage: "wsmc perf <drives|run> [参数] [选项]",
    summary: { zh: "检测各固定盘符性能并优化扫描并发参数", en: "Benchmark fixed drives to tune scan concurrency" },
    subcommands: {
      drives: {
        usage: "wsmc perf drives",
        summary: { zh: "列出本机固定盘符及当前生效的扫描并发参数", en: "List fixed drives and effective concurrency parameters" },
      },
      run: {
        usage: "wsmc perf run <盘符根> [--mode all|mft|threads] [--no-save]",
        summary: { zh: "对指定盘符执行扫描性能测速", en: "Run a scan performance benchmark on a drive" },
        options: [
          ["--mode <all|mft|threads>", { zh: "测试范围：all 全部，mft 仅 MFT，threads 仅目录遍历，默认 all，兼容 procs 与 walk 别名", en: "Benchmark mode: all, mft, or threads, default all" }],
          ["--no-save", { zh: "仅输出测速结果，不写回配置文件", en: "Do not persist benchmark results into settings" }],
        ],
        examples: ["wsmc perf run C:\\ --mode all --json"],
      },
    },
    examples: ["wsmc perf drives --json", "wsmc perf run C:\\ --mode threads --json"],
  },
  task: {
    usage: "wsmc task <status|register|unregister>",
    summary: { zh: "管理免 UAC 最高权限开机自启计划任务", en: "Manage elevated auto-start scheduled task for UAC-free MFT scans" },
    subcommands: {
      status: {
        usage: "wsmc task status",
        summary: { zh: "查询开机计划任务安装状态及主程序路径是否变动", en: "Query auto-start task status and path mismatch check" },
      },
      register: {
        usage: "wsmc task register",
        summary: { zh: "注册最高权限开机自启计划任务并自动回查验真，自动按需提权", en: "Register elevated auto-start task with post-write verification" },
      },
      unregister: {
        usage: "wsmc task unregister",
        summary: { zh: "移除开机自启计划任务，自动按需提权", en: "Remove the auto-start scheduled task" },
      },
    },
    examples: ["wsmc task status --json", "wsmc task register --json"],
  },
  log: {
    usage: "wsmc log <get|clear> [选项]",
    summary: { zh: "查看或清空后台运行内存日志", en: "Read or clear backend runtime logs" },
    subcommands: {
      get: {
        usage: "wsmc log get [--limit N]",
        summary: { zh: "获取最近的后台运行日志条目", en: "Fetch recent runtime log entries" },
        options: [["--limit <N>", { zh: "最多返回的日志条数，默认 200", en: "Maximum log entries to return, default 200" }]],
      },
      clear: {
        usage: "wsmc log clear",
        summary: { zh: "清空当前会话内存日志", en: "Clear in-memory runtime logs" },
      },
    },
    examples: ["wsmc log get --limit 100 --json"],
  },
  uninstall: {
    usage: "wsmc uninstall wipe [--keep-data]",
    summary: { zh: "卸载清理软件配置、快照记录与开机计划任务", en: "Clean up app config, snapshot records, and scheduled task" },
    subcommands: {
      wipe: {
        usage: "wsmc uninstall wipe [--keep-data]",
        summary: { zh: "高危操作：清空软件数据目录并移除开机计划任务，不动用户业务文件，默认弹桌面确认窗", en: "High-risk: wipe app data and remove auto-start task with desktop confirmation" },
        options: [
          ["--keep-data", { zh: "仅移除计划任务与运行状态，保留快照和设置数据", en: "Keep snapshot and settings data while removing task/state" }],
        ],
      },
    },
    examples: ["wsmc uninstall wipe --keep-data --json"],
  },
  raw: {
    usage: "wsmc raw <module.action> ['{\"key\":\"value\"}']",
    summary: { zh: "通用直通调用后台注册的任意动作接口", en: "Invoke any registered backend module.action directly" },
    examples: [
      "wsmc raw compare.cache_status '{}' --json",
      "wsmc raw app.health '{}' --json",
    ],
  },
  gui: {
    usage: "wsmc gui <子命令> [参数] [选项]",
    summary: { zh: "感知桌面主界面实时语义状态，并用不抢鼠标的 AI 虚拟光标协同操控界面", en: "Inspect live desktop GUI state and collaborate with a non-intrusive virtual AI cursor" },
    notes: {
      zh: [
        "作为按需启用的可视化补充通道，常规扫描、对比找增长与批量操作默认走 CLI 后台直调；仅当需要桌面界面引导、查看眼前状态或可视化代操时使用本命令组。",
        "多控件演示或逐项讲解整个页面（如介绍设置项）时，把每项简明解说直接写入各步 label（气泡支持多行自动换行，鼠标悬停可暂停淡出）并用 wsmc gui act 按页/按批一次下发（单次最多 20 步，单批总停留建议不超过 40 秒，超时自动随队列总时长放宽），不要拆成多次单步 point 与聊天文字交替导致频繁停顿；需切页继续讲解时可在队尾追加 click 切页并直接复用返回的最新快照；整轮演示结束执行 wsmc gui done 后再在对话中一次汇总文字说明。",
        "纯界面引导或查看用户眼前画面时直接从 wsmc gui snapshot 起手，避免改动唯一后台对比会话；讲解气泡需要更长阅读时间时可通过 --wait <毫秒> 控制（支持 0~30000，教学建议 2500~6000）。",
        "高危最终确认按钮默认受前端护栏保护，对受保护目标调用 click / right_click / input / drag 仅以警示色高亮指认并返回 requires_user_confirm: true 须由用户亲自点击；若用户已在设置页手动开启「允许 AI 操控界面执行危险操作」（ai_gui_allow_danger），会放行业务级高危按钮，但安全策略开关自身、安全风险弹窗、新版自绘标题栏窗口控制按钮（最小化/最大化/关闭，且不出现在快照中）与系统原生文件框始终锁定且严禁 AI 自行开启。",
        "若用户在操作期间点击底部常驻控制条「停止操作」会断开控制（GUI_DISCONNECTED），按 Esc 或动鼠标/滚轮接手会立刻中止并返回 GUI_INTERRUPTED；整轮演示结束请执行 wsmc gui done。",
      ],
      en: [
        "Serves as an on-demand visual companion channel (bulk scans and queries default to direct CLI backend commands); use when guiding UI features, reading live screen state, or co-operating visually.",
        "For multi-control tours or page-by-page walkthroughs (e.g., explaining settings), put each concise explanation directly in step label (bubbles wrap across lines and pause fade-out on mouse hover) and send batches per page via wsmc gui act (up to 20 steps per call, recommended total hold <= 40s per batch, timeouts auto-scaled); avoid alternating single point calls with chat text. Append a trailing click to switch tabs and reuse the returned snapshot for the next batch, then run wsmc gui done before summarizing in chat.",
        "For pure UI guidance or inspecting what is currently on screen, start directly with wsmc gui snapshot without switching the backend diff session; use --wait <ms> (0~30000, 2500~6000 recommended for teaching) when users need longer reading time.",
        "High-risk confirms are guarded by default: click, right_click, input, or drag on protected targets highlights them and returns requires_user_confirm: true for manual confirmation. Enabling ai_gui_allow_danger in Settings unlocks action buttons, while safety toggles, risk dialogs, custom titlebar window buttons (minimize/maximize/close, also hidden from snapshots), and the native path picker remain locked.",
        "Clicking Stop on the bottom bar disconnects AI control (GUI_DISCONNECTED), and Esc or physical mouse input aborts with GUI_INTERRUPTED; run wsmc gui done when finished.",
      ],
    },
    subcommands: {
      open: {
        usage: "wsmc gui open [全局选项]",
        summary: {
          zh: "直接启动桌面主窗口或前置已打开的主窗口（后台离线自动拉起，不进入 AI 操控态）",
          en: "Launch the desktop GUI window or bring an existing window to front without entering AI control mode",
        },
        examples: ["wsmc gui open --json"],
      },
      snapshot: {
        usage: "wsmc gui snapshot [--no-open] [--max-elements N]",
        summary: { zh: "读取当前桌面界面上下文、用户勾选与可见控件编号清单（含区域分隔条，未开主窗口默认自动唤起）", en: "Read live desktop GUI context, user selections, and visible element refs (including pane resizers)" },
        options: [
          ["--no-open", { zh: "若主窗口未打开则直接报错而不自动唤起", en: "Fail instead of opening the desktop window automatically" }],
          ["--max-elements <N>", { zh: "限制采集的可见元素数量上限，默认 160", en: "Max collected visible elements, default 160" }],
        ],
        examples: ["wsmc gui snapshot --json"],
      },
      act: {
        usage: "wsmc gui act <步骤JSON> [--no-open] [--no-snapshot]",
        summary: { zh: "一次性下发多条虚拟光标动作队列（最多 20 步），按顺序逐步依据每步指定或默认时长执行", en: "Send a queue of up to 20 GUI cursor actions and execute them step by step with per-step or default timing" },
        options: [
          ["--no-open", { zh: "主窗口未打开时不自动唤起", en: "Do not auto-open the desktop window" }],
          ["--no-snapshot", { zh: "动作完成后不再附带最新界面快照", en: "Omit trailing GUI snapshot after steps complete" }],
        ],
        notes: {
          zh: [
            "队列支持混排 point / click / right_click / input / scroll / drag；每步可单独传 wait_ms（0~30000，留空时 point 按气泡文字长度自动适配停留时间，其他动作走默认节奏）。",
            "整页或多项导览（如逐项讲解设置项）请勿与单步 point 及聊天文字穿插回复导致频繁卡顿：先将每项简明解说写入 point 的 label（支持多行换行与鼠标悬停暂停）并配 wait_ms（建议 2500~4500，单批总停留控制在 40 秒内）成批连续播放，队尾可追加 click 切页并直接基于返回的最新快照续播下一批；全部演示完并调用 wsmc gui done 后，再在对话里一次输出完整文字总结。",
            "执行途中任一步失败、触发 requires_user_confirm 保护或用户按 Esc / 动鼠标接手会立即在当前步停止并回传进度。",
          ],
          en: [
            "Each queue supports point, click, right_click, input, scroll, and drag steps; specify wait_ms (0~30000) per step or omit it to use auto-scaled point timing / default delays.",
            "For page-by-page or multi-item walkthroughs (e.g., explaining settings), put each concise explanation in step label (supports multi-line wrap and pause-on-hover) with wait_ms (recommended 2500~4500, total hold <= 40s per batch) instead of interleaving single point calls with chat replies; optionally end the batch with a click to switch tabs and use the returned trailing snapshot for the next batch, then run wsmc gui done before summarizing in chat.",
            "Stops safely at the current step if any step fails, hits requires_user_confirm, or the user interrupts with Esc / mouse.",
          ],
        },
        examples: [
          "wsmc gui act '[{\"action\":\"click\",\"ref\":\"e4\",\"wait_ms\":400},{\"action\":\"point\",\"ref\":\"e8\",\"label\":\"Sort menu\",\"wait_ms\":3500}]' --json",
          "wsmc gui act '[{\"action\":\"point\",\"ref\":\"e2\",\"label\":\"Compress snapshots: reduces snapshot size by ~70%\",\"wait_ms\":3500},{\"action\":\"point\",\"ref\":\"e3\",\"label\":\"Actual disk usage: shows real cluster footprint\",\"wait_ms\":3500},{\"action\":\"click\",\"ref\":\"e12\",\"wait_ms\":300}]' --json",
        ],
      },
      point: {
        usage: "wsmc gui point [元素编号] [--path <相对路径>] [--selector <选择器>] [--label <文案>] [--danger] [--wait <毫秒>]",
        summary: {
          zh: "将 AI 虚拟光标滑到单个目标控件并高亮气泡指认（只指不点；多处连续讲解请用 act 队列）",
          en: "Move virtual AI cursor to highlight a single target without clicking (use act queue for multi-item tours)",
        },
        options: [
          ["--path <相对路径>", { zh: "按对比树相对路径定位（未展开时自动逐级展开定位）", en: "Locate compare tree row by relative path (auto-expands parents)" }],
          ["--selector <选择器>", { zh: "按 CSS 选择器定位控件", en: "Target element by CSS selector" }],
          ["--label <文案>", { zh: "自定义光标气泡提示文字", en: "Custom bubble label text" }],
          ["--danger", { zh: "使用警示红高亮边框与光标", en: "Use warning highlight styling" }],
          ["--wait <毫秒>", { zh: "悬停展示时长（毫秒，0~30000，教学讲解建议 2500~6000；省略按气泡字数自动适配）", en: "Hold duration in ms (0~30000, 2500~6000 recommended for teaching; auto-scales by label length if omitted)" }],
        ],
      },
      click: {
        usage: "wsmc gui click [元素编号] [--path <相对路径>] [--selector <选择器>] [--id <元素ID>] [--select] [--range] [--add-pending] [--label <文案>] [--wait <毫秒>]",
        summary: { zh: "用虚拟光标指认并点击真实控件、切换页签或勾选对比树行", en: "Point and click a GUI control, switch tab, or toggle tree selection" },
        options: [
          ["--path <相对路径>", { zh: "按对比树相对路径定位并点击（未展开自动展开）", en: "Locate compare tree row by relative path" }],
          ["--selector <选择器>", { zh: "按 CSS 选择器定位控件", en: "Target element by CSS selector" }],
          ["--id <元素ID>", { zh: "按 DOM 元素 ID 定位控件", en: "Target element by DOM element ID" }],
          ["--select", { zh: "在对比树行上切换多选勾选态", en: "Toggle multi-select state on tree row" }],
          ["--range", { zh: "配合 --select 对同层对比树节点执行连续区间勾选", en: "Range-select sibling compare tree rows together with --select" }],
          ["--add-pending", { zh: "将对比树行加入右侧「待删除」列表", en: "Add compare tree row to pending delete list" }],
          ["--label <文案>", { zh: "自定义光标气泡提示文字", en: "Custom bubble label text" }],
          ["--wait <毫秒>", { zh: "悬停展示时长（毫秒，0~30000）", en: "Hold duration in ms (0~30000)" }],
        ],
      },
      "right-click": {
        usage: "wsmc gui right-click [元素编号] [--path <相对路径>] [--selector <选择器>] [--id <元素ID>] [--label <文案>] [--wait <毫秒>]",
        summary: { zh: "在目标控件或树节点上触发右键菜单（返回快照将列出可见菜单项）", en: "Trigger a context menu on a target control or tree row (returned snapshot lists visible menu items)" },
        options: [
          ["--path <相对路径>", { zh: "按对比树相对路径定位并触发右键菜单", en: "Target compare tree row by relative path" }],
          ["--selector <选择器>", { zh: "按 CSS 选择器定位控件", en: "Target element by CSS selector" }],
          ["--id <元素ID>", { zh: "按 DOM 元素 ID 定位控件", en: "Target element by DOM element ID" }],
          ["--label <文案>", { zh: "自定义光标气泡提示文字", en: "Custom bubble label text" }],
          ["--wait <毫秒>", { zh: "悬停展示时长（毫秒，0~30000）", en: "Hold duration in ms (0~30000)" }],
        ],
      },
      input: {
        usage: "wsmc gui input [元素编号] [文本] [--selector <选择器>] [--path <相对路径>] [--id <元素ID>] [--text <文本>] [--enter] [--label <文案>]",
        summary: { zh: "聚焦输入框并写入文本内容（支持搜索框与表单输入）", en: "Focus an input control and type text" },
        options: [
          ["--selector <选择器>", { zh: "按 CSS 选择器定位输入控件", en: "Target input control by CSS selector" }],
          ["--path <相对路径>", { zh: "按对比树相对路径定位目标控件", en: "Target row by compare tree relative path" }],
          ["--id <元素ID>", { zh: "按 DOM 元素 ID 定位输入控件", en: "Target input control by DOM element ID" }],
          ["--text <文本>", { zh: "写入输入框的文本内容", en: "Text string to enter into the input control" }],
          ["--enter", { zh: "输入完成后触发回车按键事件", en: "Dispatch Enter key event after input" }],
          ["--label <文案>", { zh: "自定义光标气泡提示文字", en: "Custom bubble label text" }],
        ],
      },
      scroll: {
        usage: "wsmc gui scroll [--ref <元素编号>] [--path <相对路径>] [--area <区域>] [--delta-y <像素>]",
        summary: { zh: "滚动指定区域或把对比树定位到目标路径（area: tree|sidebar|toolpanel|search）", en: "Scroll a region or reveal a path (area: tree|sidebar|toolpanel|search)" },
        options: [
          ["--area <区域>", { zh: "目标滚动区域：tree、sidebar、toolpanel 或 search", en: "Scroll area: tree, sidebar, toolpanel, or search" }],
          ["--delta-y <像素>", { zh: "纵向滚动像素偏移（正数向下，负数向上）", en: "Vertical scroll offset in pixels" }],
          ["--path <相对路径>", { zh: "滚动展开对比树直至目标路径可见", en: "Expand and scroll compare tree to target path" }],
        ],
      },
      drag: {
        usage: "wsmc gui drag [元素编号] [--path <快照路径>] [--id <元素ID>] [--selector <选择器>] [--to-ref <目标元素编号>|--to-path <目标路径>|--to-folder <分组名>|--to-id <目标元素ID>|--to-selector <目标选择器>] [--position <before|after|inside>] [--dx <像素>] [--dy <像素>] [--label <文案>] [--wait <毫秒>]",
        summary: { zh: "平滑拖拽目标：支持区域分隔条像素拖宽，也支持新版快照卡片按落点或偏移拖放重排与跨文件夹拖入", en: "Smoothly drag a target: resize panes by pixel offsets or reorder/move v2 snapshot cards by drop target or offset" },
        options: [
          ["--path <快照路径>", { zh: "按快照文件路径定位侧栏可拖拽快照卡片", en: "Target a draggable sidebar snapshot card by snapshot file path" }],
          ["--id <元素ID>", { zh: "按 DOM 元素 ID 定位目标（如 sidebarResizer / searchPanelResizer / toolPanelResizer）", en: "Target element by DOM element ID" }],
          ["--selector <选择器>", { zh: "按 CSS 选择器定位目标元素", en: "Target element by CSS selector" }],
          ["--to-ref <目标元素编号>", { zh: "指定拖放目标的元素编号（如另一张快照卡片）", en: "Target drop element ref (e.g., another snapshot card)" }],
          ["--to-path <目标路径>", { zh: "按目标快照路径定位落点卡片", en: "Target drop snapshot card by file path" }],
          ["--to-folder <分组名>", { zh: "拖入指定快照分组文件夹，传空串 \"\" 表示拖回未归类", en: "Drop into a snapshot folder; pass empty string \"\" for unfiled" }],
          ["--to-id <目标元素ID>", { zh: "按 DOM 元素 ID 指定拖放落点目标", en: "Target drop element by DOM ID" }],
          ["--to-selector <目标选择器>", { zh: "按 CSS 选择器指定拖放落点目标", en: "Target drop element by CSS selector" }],
          ["--position <before|after|inside>", { zh: "相对落点目标的投放位置：before 上方插入、after 下方插入、inside 放入容器", en: "Drop position relative to target: before, after, or inside" }],
          ["--dx <像素>", { zh: "横向拖拽偏移像素（正数向右，负数向左）", en: "Horizontal drag offset in pixels" }],
          ["--dy <像素>", { zh: "纵向拖拽偏移像素（正数向下，负数向上）", en: "Vertical drag offset in pixels" }],
          ["--label <文案>", { zh: "自定义光标气泡提示文字", en: "Custom bubble label text" }],
          ["--wait <毫秒>", { zh: "拖拽完成后停留展示时长（毫秒，0~30000）", en: "Hold duration after drag in ms (0~30000)" }],
        ],
        examples: [
          "wsmc gui drag --id sidebarResizer --dx 80 --json",
          "wsmc gui drag e4 --to-ref e6 --position after --json",
          "wsmc gui drag --path \"C:\\snaps\\a.dbz\" --to-folder \"Baseline\" --json",
        ],
      },
      done: {
        usage: "wsmc gui done [文案] [--summary <文案>]",
        summary: { zh: "标记本轮 GUI 界面操控已结束，将底部常驻条切为完成态并提醒用户返回对话", en: "Mark this GUI control round as finished and prompt the user to return to chat" },
        options: [
          ["--summary <文案>", { zh: "可选：展示在完成态控制条上的简短总结", en: "Optional short completion note shown on the bottom bar" }],
        ],
        examples: ["wsmc gui done --summary \"Opened settings dialog\" --json"],
      },
      stop: {
        usage: "wsmc gui stop",
        summary: { zh: "立即中止当前正在执行的 AI 界面操控动作并隐藏浮层", en: "Immediately abort any running AI GUI action and hide the overlay" },
      },
    },
    examples: [
      "wsmc gui open --json",
      "wsmc gui snapshot --json",
      "wsmc gui point --selector \"#scheduleBtn\" --label \"Schedule\" --json",
      "wsmc gui click --path \"Users\\\\Alice\\\\Cache\" --add-pending --json",
      "wsmc gui done --json",
    ],
  },
};

export function resolveHelpTarget(rawTokens = [], { allowTrailingArgs = false } = {}) {
  const cleaned = rawTokens.map((x) => String(x || "").trim().toLowerCase()).filter(Boolean);
  if (!cleaned.length) {
    return { found: true, kind: "root", path: "", tokens: [] };
  }

  const topKey = TOP_ALIASES[cleaned[0]] || cleaned[0];
  const topDef = COMMANDS[topKey];
  if (!topDef) {
    return { found: false, requested: cleaned.join(" ") };
  }
  if (cleaned.length === 1 || (!topDef.subcommands && allowTrailingArgs)) {
    return { found: true, kind: "command", path: topKey, tokens: [topKey], def: topDef };
  }

  const subMap = topDef.subcommands;
  if (!subMap) {
    return { found: false, requested: cleaned.join(" ") };
  }
  const subKey = (SUB_ALIASES[topKey] && SUB_ALIASES[topKey][cleaned[1]]) || cleaned[1];
  const subDef = subMap[subKey];
  if (!subDef) {
    return { found: false, requested: cleaned.join(" ") };
  }
  if (cleaned.length === 2 || (!subDef.subcommands && allowTrailingArgs)) {
    return {
      found: true,
      kind: "subcommand",
      path: `${topKey} ${subKey}`,
      tokens: [topKey, subKey],
      parent: topKey,
      def: subDef,
    };
  }

  if (subDef.subcommands && cleaned.length >= 3) {
    const leafKey = cleaned[2];
    const leafDef = subDef.subcommands[leafKey];
    if (leafDef && (cleaned.length === 3 || allowTrailingArgs)) {
      return {
        found: true,
        kind: "subcommand",
        path: `${topKey} ${subKey} ${leafKey}`,
        tokens: [topKey, subKey, leafKey],
        parent: `${topKey} ${subKey}`,
        def: leafDef,
      };
    }
  }

  return { found: false, requested: cleaned.join(" ") };
}

export function shouldFetchSettingsSchema(target) {
  if (!target || !target.found) return false;
  return target.path === "config" || target.path === "config set" || target.path === "config schema";
}

function formatSchemaValue(val) {
  if (val === undefined) return "-";
  if (val === "") return '""';
  if (typeof val === "boolean" || typeof val === "number") return String(val);
  if (typeof val === "string") return val;
  try {
    return JSON.stringify(val);
  } catch {
    return String(val);
  }
}

function formatSchemaCurrent(val) {
  const s = formatSchemaValue(val);
  return s.length > 24 ? `${s.slice(0, 21)}...` : s;
}

function formatSchemaConstraint(item, lang) {
  if (Array.isArray(item.choices) && item.choices.length) {
    return item.choices.join(" | ");
  }
  if (item.min !== undefined || item.max !== undefined) {
    return `${item.min ?? ""}..${item.max ?? ""}`;
  }
  if (item.type === "bool") return "true | false";
  if (item.type === "path") return t(lang, "目录路径", "directory path");
  if (item.type === "json_array") return "JSON []";
  if (item.type === "json_object") return "JSON {}";
  return item.type || "-";
}

export function formatSettingsSchemaText(schemaData, { lang = "zh", showAllHint = false } = {}) {
  const items = Array.isArray(schemaData && schemaData.items) ? schemaData.items : [];
  if (!items.length) {
    return t(lang, "暂无匹配的设置项。", "No matching settings found.");
  }

  const versionTag = schemaData && schemaData.version ? ` v${schemaData.version}` : "";
  const lines = [
    t(
      lang,
      `可配置设置项（共 ${items.length} 项，来自本机后台${versionTag}）`,
      `Configurable Settings (${items.length} items, from local backend${versionTag})`
    ),
  ];

  const grouped = new Map();
  for (const item of items) {
    const cid = item.category || "other";
    if (!grouped.has(cid)) {
      grouped.set(cid, { label: item.category_label || cid, items: [] });
    }
    grouped.get(cid).items.push(item);
  }

  const hasCurrent = items.some((it) => Object.prototype.hasOwnProperty.call(it, "current"));
  const colKey = t(lang, "设置项", "Key");
  const colRange = t(lang, "取值范围", "Values");
  const colDef = t(lang, "默认值", "Default");
  const colCur = t(lang, "当前值", "Current");
  const colDesc = t(lang, "说明", "Description");

  for (const group of grouped.values()) {
    lines.push("");
    lines.push(`[${group.label}]`);
    const rows = group.items.map((it) => {
      const base = [
        it.key,
        formatSchemaConstraint(it, lang),
        formatSchemaValue(it.default),
      ];
      if (hasCurrent) {
        base.push(
          Object.prototype.hasOwnProperty.call(it, "current") ? formatSchemaCurrent(it.current) : "-"
        );
      }
      base.push(it.description || "");
      return base;
    });
    const w0 = Math.max(displayWidth(colKey), ...rows.map((r) => displayWidth(r[0])));
    const w1 = Math.max(displayWidth(colRange), ...rows.map((r) => displayWidth(r[1])));
    const w2 = Math.max(displayWidth(colDef), ...rows.map((r) => displayWidth(r[2])));
    if (hasCurrent) {
      const w3 = Math.max(displayWidth(colCur), ...rows.map((r) => displayWidth(r[3])));
      lines.push(
        `  ${padDisplay(colKey, w0)}  ${padDisplay(colRange, w1)}  ${padDisplay(colDef, w2)}  ${padDisplay(colCur, w3)}  ${colDesc}`
      );
      lines.push(
        `  ${"-".repeat(w0)}  ${"-".repeat(w1)}  ${"-".repeat(w2)}  ${"-".repeat(w3)}  ${"-".repeat(displayWidth(colDesc))}`
      );
      for (const r of rows) {
        lines.push(
          `  ${padDisplay(r[0], w0)}  ${padDisplay(r[1], w1)}  ${padDisplay(r[2], w2)}  ${padDisplay(r[3], w3)}  ${r[4]}`
        );
      }
    } else {
      lines.push(`  ${padDisplay(colKey, w0)}  ${padDisplay(colRange, w1)}  ${padDisplay(colDef, w2)}  ${colDesc}`);
      lines.push(`  ${"-".repeat(w0)}  ${"-".repeat(w1)}  ${"-".repeat(w2)}  ${"-".repeat(displayWidth(colDesc))}`);
      for (const r of rows) {
        lines.push(`  ${padDisplay(r[0], w0)}  ${padDisplay(r[1], w1)}  ${padDisplay(r[2], w2)}  ${r[3]}`);
      }
    }
  }

  if (showAllHint) {
    lines.push("");
    lines.push(
      t(
        lang,
        "提示: 运行 'wsmc help config set' 或 'wsmc config schema' 可查看包含桌面界面细节在内的全部设置项。",
        "Tip: Run 'wsmc help config set' or 'wsmc config schema' to see all settings including desktop UI options."
      )
    );
  }
  return lines.join("\n");
}

export function renderHelp(
  target,
  {
    version = "1.0.0",
    lang = "zh",
    schemaData = null,
    schemaStatus = schemaData ? "online" : "offline",
    backendVersion = "",
    showAllHint = false,
  } = {}
) {
  if (!target || target.kind === "root") {
    const lines = [
      t(lang, `wsmc v${version} - WhoShitsOnMyC 命令行工具`, `wsmc v${version} - WhoShitsOnMyC CLI`),
      "",
      t(lang, "用法: wsmc <命令> [子命令] [参数] [全局选项]", "Usage: wsmc <command> [subcommand] [args] [global options]"),
      "",
      t(lang, "全局选项:", "Global Options:"),
      ...formatPairs(GLOBAL_OPTIONS.map(([flag, desc]) => [locTemplate(flag, lang), t(lang, desc.zh, desc.en)])),
    ];
    for (const group of TOP_GROUPS) {
      lines.push("");
      lines.push(`${t(lang, group.title.zh, group.title.en)}:`);
      const rows = group.commands.map((name) => [name, t(lang, COMMANDS[name].summary.zh, COMMANDS[name].summary.en)]);
      lines.push(...formatPairs(rows));
    }
    lines.push("");
    lines.push(
      t(
        lang,
        "运行 'wsmc help <命令>' 或 'wsmc help <命令> <子命令>' 查看具体参数、取值范围与示例。",
        "Run 'wsmc help <command>' or 'wsmc help <command> <subcommand>' for options, ranges, and examples."
      )
    );
    lines.push("");
    return lines.join("\n");
  }

  const def = target.def;
  const lines = [
    `${target.path} - ${t(lang, def.summary.zh, def.summary.en)}`,
    "",
    `${t(lang, "用法", "Usage")}: ${locTemplate(def.usage, lang)}`,
  ];

  if (Array.isArray(def.aliases) && def.aliases.length) {
    lines.push(`${t(lang, "别名", "Aliases")}: ${def.aliases.join(", ")}`);
  }

  if (def.subcommands) {
    lines.push("");
    lines.push(`${t(lang, "子命令", "Subcommands")}:`);
    const rows = Object.entries(def.subcommands).map(([name, sdef]) => [
      name,
      t(lang, sdef.summary.zh, sdef.summary.en),
    ]);
    lines.push(...formatPairs(rows));
    lines.push("");
    lines.push(
      t(
        lang,
        `运行 'wsmc help ${target.path} <子命令>' 查看该子命令的详细参数与示例。`,
        `Run 'wsmc help ${target.path} <subcommand>' for detailed options and examples.`
      )
    );
  }

  if (Array.isArray(def.options) && def.options.length) {
    lines.push("");
    lines.push(`${t(lang, "选项", "Options")}:`);
    lines.push(...formatPairs(def.options.map(([flag, desc]) => [locTemplate(flag, lang), t(lang, desc.zh, desc.en)])));
  }

  const noteList = def.notes ? (lang === "en" ? def.notes.en : def.notes.zh) : null;
  if (Array.isArray(noteList) && noteList.length) {
    lines.push("");
    lines.push(`${t(lang, "说明", "Notes")}:`);
    for (const n of noteList) {
      lines.push(`  - ${n}`);
    }
  }

  if (Array.isArray(def.examples) && def.examples.length) {
    lines.push("");
    lines.push(`${t(lang, "示例", "Examples")}:`);
    for (const ex of def.examples) {
      lines.push(`  ${ex}`);
    }
  }

  if (shouldFetchSettingsSchema(target)) {
    lines.push("");
    if (schemaStatus === "online" && schemaData && Array.isArray(schemaData.items)) {
      lines.push(formatSettingsSchemaText(schemaData, { lang, showAllHint }));
    } else if (schemaStatus === "pending_risk") {
      lines.push(
        t(
          lang,
          "提示: 本机后台服务在线，但尚未完成数据安全风险确认；查看帮助不会触发弹窗。请先打开软件主界面或运行 'wsmc config schema' 完成确认后再查看全部设置项。",
          "Note: The local backend is running, but data safety risk confirmation is still pending; help never pops up dialogs. Confirm in the desktop app or run 'wsmc config schema' first."
        )
      );
    } else if (schemaStatus === "unsupported") {
      const verSuffix = backendVersion ? ` v${backendVersion} ` : "";
      lines.push(
        t(
          lang,
          `提示: 当前运行中的本机后台版本${verSuffix}暂不支持动态设置项查询，请升级桌面主程序后重试。`,
          `Note: The running local backend${backendVersion ? ` v${backendVersion}` : ""} does not support dynamic settings schema queries; upgrade the desktop app to view all settings.`
        )
      );
    } else if (schemaStatus === "error") {
      lines.push(
        t(
          lang,
          "提示: 本机后台服务当前在线，但读取设置项说明失败，可稍后运行 'wsmc config schema' 重试。",
          "Note: The local backend is running, but reading settings schema failed; run 'wsmc config schema' to retry."
        )
      );
    } else {
      lines.push(
        t(
          lang,
          "提示: 本机后台服务当前未运行，查看帮助不会自动拉起进程。启动软件后或运行 'wsmc config schema' 可查看当前版本支持的全部设置项清单。",
          "Note: Local backend is not running; help never auto-starts it. Start the app or run 'wsmc config schema' to list all supported settings."
        )
      );
    }
  }

  lines.push("");
  return lines.join("\n");
}

export function buildHelpJson(
  target,
  {
    version = "1.0.0",
    lang = "zh",
    schemaData = null,
    schemaStatus = schemaData ? "online" : "offline",
    backendVersion = "",
  } = {}
) {
  if (!target || target.kind === "root") {
    return {
      version,
      topic: "",
      usage: "wsmc <command> [subcommand] [args] [global options]",
      global_options: GLOBAL_OPTIONS.map(([flag, desc]) => ({
        flag: locTemplate(flag, lang),
        description: t(lang, desc.zh, desc.en),
      })),
      commands: Object.entries(COMMANDS).map(([name, def]) => ({
        name,
        aliases: def.aliases || [],
        usage: locTemplate(def.usage, lang),
        summary: t(lang, def.summary.zh, def.summary.en),
      })),
    };
  }

  const def = target.def;
  const out = {
    version,
    topic: target.path,
    usage: locTemplate(def.usage, lang),
    summary: t(lang, def.summary.zh, def.summary.en),
    aliases: def.aliases || [],
    subcommands: def.subcommands
      ? Object.entries(def.subcommands).map(([name, sdef]) => ({
          name,
          aliases: sdef.aliases || [],
          usage: locTemplate(sdef.usage, lang),
          summary: t(lang, sdef.summary.zh, sdef.summary.en),
        }))
      : [],
    options: (def.options || []).map(([flag, desc]) => ({
      flag: locTemplate(flag, lang),
      description: t(lang, desc.zh, desc.en),
    })),
    notes: def.notes ? (lang === "en" ? def.notes.en : def.notes.zh) || [] : [],
    examples: def.examples || [],
  };
  if (shouldFetchSettingsSchema(target)) {
    out.settings_schema_status = schemaStatus;
    if (backendVersion) {
      out.backend_version = backendVersion;
    }
    out.settings_schema = schemaData || null;
  }
  return out;
}
