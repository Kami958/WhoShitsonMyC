/**
 * wsmc CLI 全量命令路由与参数解析（零第三方依赖）。
 *
 * 全量接入唯一后端所有业务能力：
 * - 服务与系统：status / health / open-gui / shutdown / cancel / task / log
 * - 扫描：scan（流式进度 + Ctrl+C 自动取消）
 * - 快照与分组：snap list|info|note|pin|delete / snap folder ...
 * - 对比与清理：diff open|ls|search|status|preheat|close|rm|rm-batch
 * - 目录迁移与软链：link ... / migrate ...
 * - 定时扫描任务：schedule list|add|update|toggle|delete
 * - 设置、存储、性能探测与卸载：config ... / perf ... / uninstall wipe
 * - 通用直通：raw <module.action> [json-args]
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { BackendClient, BackendHttpError } from "./client.js";
import { DiscoverError, clearCliLaunchState, discoverRunningBackend, ensureBackend } from "./discover.js";
import { formatBytes, formatHumanResult, writeJson } from "./format.js";
import { buildHelpJson, renderHelp, resolveHelpTarget, shouldFetchSettingsSchema } from "./help.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const PKG_VERSION = (() => {
  try {
    return JSON.parse(fs.readFileSync(path.resolve(__dirname, "../package.json"), "utf8")).version || "1.0.0";
  } catch {
    return "1.0.0";
  }
})();

const GLOBAL_VALUE_FLAGS = new Set(["--lang", "--exe"]);
const GLOBAL_BOOL_FLAGS = new Set(["--json", "--elevate", "--no-start", "--help", "-h", "--version", "-v"]);
// 所有无值布尔开关白名单：绝不吞掉紧跟其后的位置参数
const KNOWN_BOOL_FLAGS = new Set([
  "no-mft",
  "follow-symlinks",
  "compress",
  "no-compress",
  "permanent",
  "unpin",
  "force",
  "move-out",
  "marks",
  "case-sensitive",
  "exact",
  "include-unchanged",
  // 注意：--status 默认保留为布尔开关（兼容 diff preheat --status / diff --status preheat）；
  // 仅当已知进入 diff history|log|logs 上下文时，--status 才消费紧随的值参数（ok|failed）。
  "status",
  "enable",
  "enabled",
  "disable",
  "disabled",
  "no-save",
  "keep-data",
  "all",
  "no-ui",
  "no-open",
  "no-snapshot",
  "danger",
  "enter",
  "select",
  "range",
  "add-pending",
  "notify",
  "no-notify",
  "dry-run",
  "clear",
]);

const VALID_SNAP_SORT_MODES = new Set(["time-desc", "time-asc", "name-asc", "name-desc", "manual"]);
const VALID_DRAG_POSITIONS = new Set(["before", "after", "inside"]);

export function parseArgv(argv) {
  const globals = {
    json: false,
    lang: "zh",
    exe: "",
    elevate: false,
    noStart: false,
    help: false,
    version: false,
  };
  const positional = [];
  const flags = {};

  for (let i = 0; i < argv.length; i += 1) {
    const tok = String(argv[i]);
    if (tok === "--") {
      positional.push(...argv.slice(i + 1));
      break;
    }
    if (GLOBAL_BOOL_FLAGS.has(tok)) {
      if (tok === "--json") globals.json = true;
      else if (tok === "--elevate") globals.elevate = true;
      else if (tok === "--no-start") globals.noStart = true;
      else if (tok === "--help" || tok === "-h") globals.help = true;
      else if (tok === "--version" || tok === "-v") globals.version = true;
      continue;
    }
    if (GLOBAL_VALUE_FLAGS.has(tok) && i + 1 < argv.length) {
      const val = String(argv[++i]);
      if (tok === "--lang") globals.lang = val.toLowerCase() === "en" ? "en" : "zh";
      else if (tok === "--exe") globals.exe = val;
      continue;
    }
    if (tok.startsWith("--")) {
      const eq = tok.indexOf("=");
      if (eq !== -1) {
        flags[tok.slice(2, eq)] = tok.slice(eq + 1);
      } else {
        const key = tok.slice(2);
        const cmdTok = positional[0] ? String(positional[0]).toLowerCase() : "";
        const subTok = positional[1] ? String(positional[1]).toLowerCase() : "";
        const statusTakesValue =
          key === "status" &&
          (cmdTok === "diff" || cmdTok === "compare") &&
          (subTok === "history" || subTok === "log" || subTok === "logs");
        if (KNOWN_BOOL_FLAGS.has(key) && !statusTakesValue) {
          flags[key] = true;
          continue;
        }
        const next = argv[i + 1];
        if (next !== undefined && (!String(next).startsWith("-") || /^-\d+(\.\d+)?$/.test(String(next)))) {
          flags[key] = String(next);
          i += 1;
        } else {
          flags[key] = true;
        }
      }
      continue;
    }
    positional.push(tok);
  }
  return { globals, positional, flags };
}

function parseScalar(raw) {
  const s = String(raw ?? "").trim();
  if (s === "true") return true;
  if (s === "false") return false;
  if (s !== "" && !Number.isNaN(Number(s)) && /^-?\d+(\.\d+)?$/.test(s)) {
    return Number(s);
  }
  if ((s.startsWith("{") && s.endsWith("}")) || (s.startsWith("[") && s.endsWith("]"))) {
    try {
      return JSON.parse(s);
    } catch {
      return s;
    }
  }
  return s;
}

async function handleHelp({ topicTokens, allowTrailingArgs = false, globals, flags, stdout, stderr, env, signal }) {
  let cleanTokens = [...topicTokens];
  while (cleanTokens.length && String(cleanTokens[0]).toLowerCase() === "help") {
    cleanTokens = cleanTokens.slice(1);
  }
  const target = resolveHelpTarget(cleanTokens, { allowTrailingArgs });
  if (!target.found) {
    return fail(
      "UNKNOWN_COMMAND",
      globals.lang === "en"
        ? `Unknown help topic: ${target.requested} (run 'wsmc help' to list all commands)`
        : `未知命令: ${target.requested}，运行 wsmc help 查看全部命令`,
      { globals, stdout, stderr }
    );
  }

  let schemaData = null;
  let schemaStatus = "offline";
  let backendVersion = "";
  const catFilter = typeof flags.category === "string" ? flags.category.trim() : "";
  if (shouldFetchSettingsSchema(target)) {
    try {
      const running = await discoverRunningBackend(undefined, { timeoutMs: 800, env });
      if (running && running.port) {
        backendVersion = String(running.app_version || running.version || "").trim();
        const includeUi =
          target.path === "config"
            ? Boolean(flags.all) || (Boolean(catFilter) && !Boolean(flags["no-ui"]))
            : !Boolean(flags["no-ui"]);
        const client = new BackendClient(running.port, {
          lang: globals.lang,
          source: "cli",
          timeoutMs: 1500,
        });
        try {
          const res = await client.cmd(
            "settings.schema",
            {
              category: catFilter,
              include_ui: includeUi,
            },
            { signal, headers: { "X-Wsmc-Help-Probe": "1" } }
          );
          if (res && res.data && Array.isArray(res.data.items)) {
            schemaData = res.data;
            schemaStatus = "online";
          } else {
            schemaStatus = "error";
          }
        } catch (err) {
          if (err instanceof BackendHttpError && err.code === "SAFETY_RISK_REJECTED") {
            schemaStatus = "pending_risk";
          } else if (
            err instanceof BackendHttpError &&
            (err.code === "UNKNOWN_ACTION" ||
              err.status === 404 ||
              /unknown action/i.test(String(err.message || "")))
          ) {
            schemaStatus = "unsupported";
          } else {
            schemaStatus = "error";
          }
          schemaData = null;
        }
      }
    } catch {
      schemaData = null;
      schemaStatus = "offline";
    }
  }

  if (globals.json) {
    writeJson(stdout, {
      ok: true,
      data: buildHelpJson(target, {
        version: PKG_VERSION,
        lang: globals.lang,
        schemaData,
        schemaStatus,
        backendVersion,
      }),
    });
    return 0;
  }

  const showAllHint = target.path === "config" && !flags.all && !catFilter;
  stdout.write(
    renderHelp(target, {
      version: PKG_VERSION,
      lang: globals.lang,
      schemaData,
      schemaStatus,
      backendVersion,
      showAllHint,
    })
  );
  return 0;
}

function fail(code, message, { globals, stdout, stderr, details = null }) {
  if (globals.json) {
    writeJson(stdout, { ok: false, error: { code, message, ...(details ? { details } : {}) } });
  } else {
    stderr.write(`[${code}] ${message}\n`);
  }
  return 1;
}

function succeed(kind, data, { globals, stdout }) {
  if (globals.json) {
    writeJson(stdout, { ok: true, data });
  } else {
    stdout.write(`${formatHumanResult(kind, data, { lang: globals.lang })}\n`);
  }
  return 0;
}

function parseUiNumber(raw, flagName, { min = -Infinity, max = Infinity, integer = false } = {}) {
  if (typeof raw === "boolean" || String(raw ?? "").trim() === "") {
    throw new DiscoverError("INVALID_ARGS", `--${flagName} 参数无效，请输入合法数字: ${raw}`);
  }
  const num = Number(raw);
  if (!Number.isFinite(num) || (integer && !Number.isInteger(num))) {
    throw new DiscoverError("INVALID_ARGS", `--${flagName} 参数无效，请输入合法数字: ${raw}`);
  }
  if (num < min || num > max) {
    throw new DiscoverError("INVALID_ARGS", `--${flagName} 超出有效范围: ${raw}`);
  }
  return num;
}

function parseWatchTimestamp(raw, flagName, { endOfDay = false } = {}) {
  if (typeof raw === "boolean" || String(raw ?? "").trim() === "") {
    throw new DiscoverError("INVALID_ARGS", `--${flagName} 缺少有效日期或时间戳`);
  }
  const text = String(raw).trim();
  if (/^\d+(?:\.\d+)?$/.test(text)) {
    const num = Number(text);
    if (!Number.isFinite(num) || num <= 0) {
      throw new DiscoverError("INVALID_ARGS", `--${flagName} 时间戳无效: ${raw}`);
    }
    return num > 1e12 ? num / 1000 : num;
  }
  const ymd = /^(\d{4})-(\d{2})-(\d{2})$/.exec(text);
  if (ymd) {
    const y = Number(ymd[1]);
    const m = Number(ymd[2]);
    const d = Number(ymd[3]);
    const dt = endOfDay
      ? new Date(y, m - 1, d, 23, 59, 59, 999)
      : new Date(y, m - 1, d, 0, 0, 0, 0);
    if (
      Number.isNaN(dt.getTime()) ||
      dt.getFullYear() !== y ||
      dt.getMonth() !== m - 1 ||
      dt.getDate() !== d
    ) {
      throw new DiscoverError("INVALID_ARGS", `--${flagName} 日期无效: ${raw}`);
    }
    return dt.getTime() / 1000;
  }
  const normalized = /^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?$/.test(text)
    ? text.replace(/\s+/, "T")
    : text;
  const parsed = Date.parse(normalized);
  if (!Number.isFinite(parsed) || parsed <= 0) {
    throw new DiscoverError(
      "INVALID_ARGS",
      `--${flagName} 时间格式无效（支持 YYYY-MM-DD、YYYY-MM-DD HH:MM:SS、ISO 时间或 Unix 时间戳）: ${raw}`
    );
  }
  return parsed / 1000;
}

export function computeGuiActClientTimeoutMs(steps, explicitTimeoutMs = null) {
  if (explicitTimeoutMs != null) {
    return Math.max(explicitTimeoutMs + 2000, explicitTimeoutMs);
  }
  const arr = Array.isArray(steps) ? steps : [];
  let totalWaitMs = 0;
  for (const s of arr) {
    const raw = s && s.wait_ms != null ? Number(s.wait_ms) : NaN;
    const clamped = Number.isFinite(raw) ? Math.max(0, Math.min(30000, Math.trunc(raw))) : 1500;
    totalWaitMs += clamped;
  }
  return Math.max(90000, Math.min(295000, totalWaitMs + arr.length * 2000 + 60000));
}

function requireArg(arr, idx, name) {
  const val = arr[idx];
  if (val === undefined || String(val).trim() === "") {
    throw new DiscoverError("INVALID_ARGS", `缺少必需参数: ${name}`);
  }
  return String(val);
}

function buildSchedulePayload(positional, flags, { isUpdate = false } = {}) {
  const payload = {};
  if (!isUpdate) {
    payload.root = requireArg(positional, 2, "<root>");
  } else {
    payload.id = requireArg(positional, 2, "<id>");
    if (flags.root) payload.root = String(flags.root);
  }
  const kindVal = flags.kind ?? flags.type;
  if (kindVal !== undefined) payload.kind = String(kindVal);
  if (flags.mode !== undefined) payload.mode = String(flags.mode);
  if (flags.hours !== undefined) payload.hours = Number(flags.hours);
  const unitVal = flags.unit ?? flags["interval-unit"];
  if (unitVal !== undefined) payload.interval_unit = String(unitVal).trim().toLowerCase();
  const everyVal = flags.every ?? flags.value ?? flags["interval-value"];
  if (everyVal !== undefined) payload.interval_value = Number(everyVal);
  if (flags.time !== undefined) {
    const m = /^(\d{1,2}):(\d{1,2})$/.exec(String(flags.time).trim());
    if (!m) {
      throw new DiscoverError("INVALID_ARGS", `时间格式无效（需 HH:MM）: ${flags.time}`);
    }
    payload.hour = Number(m[1]);
    payload.minute = Number(m[2]);
  }
  if (flags.hour !== undefined) payload.hour = Number(flags.hour);
  if (flags.minute !== undefined) payload.minute = Number(flags.minute);
  if (flags.weekday !== undefined) payload.weekday = Number(flags.weekday);
  if (flags["threshold-gb"] !== undefined) payload.threshold_gb = Number(flags["threshold-gb"]);
  if (flags.disabled === true || flags.disable === true) payload.enabled = false;
  if (flags.enabled === true || flags.enable === true) payload.enabled = true;
  return payload;
}

function isDriveRootPath(rawPath) {
  return /^[a-zA-Z]:[\\/]?$/.test(String(rawPath || "").trim());
}

function needsAdminForCommand(cmd, sub, positional, flags, globals) {
  if (globals.elevate) return true;
  if (cmd === "task" && (sub === "register" || sub === "unregister")) return true;
  if (cmd === "scan" && !flags["no-mft"] && isDriveRootPath(positional[1])) return true;
  return false;
}

function handleStreamResult(kind, streamRes, ctx) {
  const ev = String((streamRes && streamRes.terminalEvent) || "");
  const data = streamRes ? streamRes.data : null;
  if (!streamRes || streamRes.receivedTerminal === false) {
    return fail("STREAM_INTERRUPTED", "事件流在收到任务终态前中断（后台可能已关闭或重启）；请运行 wsmc --no-start status 核对后台状态，或直接重跑命令自动拉起后台。", { ...ctx, details: data });
  }
  if (ev.endsWith("-cancelled") || ev === "task-cancelled" || (data && data.cancelled === true)) {
    return fail("TASK_CANCELLED", "任务已取消。", { ...ctx, details: data });
  }
  if (
    ev.endsWith("-error") ||
    ev === "task-failed" ||
    (data && typeof data === "object" && (data.ok === false || data.error))
  ) {
    const code = (data && data.code) || "TASK_FAILED";
    const msg = (data && (data.error || data.message)) || "任务执行失败。";
    return fail(String(code), String(msg), { ...ctx, details: data });
  }
  return succeed(kind, data, ctx);
}

function allowedAskActions(kind) {
  const k = String(kind || "").trim().toLowerCase();
  if (k === "switch") return "continue|force|cancel";
  if (k === "locks" || k === "loop") return "continue|cancel";
  if (k === "nowatch" || k === "blocked") return "cancel";
  return "continue|force|cancel";
}

function makeMigrateAskListener({ globals, stderr }) {
  return (ev, data) => {
    if (ev !== "migrate-dir-ask" || !data || typeof data !== "object") return;
    const askId = data.ask_id ?? data.askId ?? "";
    const kind = String(data.kind || "");
    if (globals.json) {
      stderr.write(`${JSON.stringify({ event: "migrate-dir-ask", data })}\n`);
      return;
    }
    const procs = Array.isArray(data.procs) ? data.procs.filter(Boolean) : [];
    const filesTotal = Number(data.filesTotal || (Array.isArray(data.files) ? data.files.length : 0) || 0);
    const avail = allowedAskActions(kind);
    const parts = [`[ASK #${askId}] 迁移因目录占用/写入暂停 (类型: ${kind || "-"})`];
    if (procs.length) parts.push(`占用进程: ${procs.join(", ")}`);
    if (filesTotal > 0) parts.push(`变动文件: ${filesTotal} 个`);
    parts.push(`请运行 wsmc migrate reply ${askId} <${avail}>`);
    stderr.write(`${parts.join("  |  ")}\n`);
  };
}

function sortAndSliceDiffNodes(data, flags) {
  if (!data || !Array.isArray(data.nodes)) return data;
  let nodes = [...data.nodes];
  const sortKey = String(flags.sort || "").trim().toLowerCase();
  const limit = Number(flags.limit || 0);
  // 若后端已按请求排序（带 data.sort）或未指定 sort，则仅作旧版后端兼容兜底
  if (sortKey && !data.sort) {
    if (sortKey === "size" || sortKey === "size-desc") {
      nodes.sort((a, b) => Number(b.new_size ?? b.size ?? 0) - Number(a.new_size ?? a.size ?? 0));
    } else if (sortKey === "name" || sortKey === "name-asc") {
      nodes.sort((a, b) =>
        String(a.path || a.rel_path || a.name || "").localeCompare(String(b.path || b.rel_path || b.name || ""))
      );
    } else if (sortKey === "name-desc") {
      nodes.sort((a, b) =>
        String(b.path || b.rel_path || b.name || "").localeCompare(String(a.path || a.rel_path || a.name || ""))
      );
    } else if (sortKey === "delta" || sortKey === "delta-desc") {
      nodes.sort(
        (a, b) =>
          Math.abs(Number(b.delta ?? b.delta_bytes ?? 0)) -
          Math.abs(Number(a.delta ?? a.delta_bytes ?? 0))
      );
    } else if (sortKey === "mtime" || sortKey === "mtime-desc") {
      nodes.sort((a, b) => Number(b.mtime ?? b.new_mtime ?? 0) - Number(a.mtime ?? a.new_mtime ?? 0));
    }
  }
  if (limit > 0 && nodes.length > limit) {
    nodes = nodes.slice(0, limit);
  }
  return { ...data, nodes };
}

export async function runCli(
  argv,
  { stdout = process.stdout, stderr = process.stderr, env = process.env, signal, discoverHooks } = {}
) {
  const { globals, positional, flags } = parseArgv(argv);

  if (globals.version && positional.length === 0 && !globals.help) {
    if (globals.json) writeJson(stdout, { ok: true, data: { version: PKG_VERSION } });
    else stdout.write(`wsmc ${PKG_VERSION}\n`);
    return 0;
  }
  const firstPos = positional[0] ? String(positional[0]).toLowerCase() : "";
  if (globals.help || positional.length === 0 || firstPos === "help") {
    const topicTokens = firstPos === "help" ? positional.slice(1) : positional;
    const allowTrailingArgs = Boolean(globals.help && firstPos !== "help");
    return await handleHelp({ topicTokens, allowTrailingArgs, globals, flags, stdout, stderr, env, signal });
  }

  const cmd = String(positional[0]).toLowerCase();
  const sub = positional[1] ? String(positional[1]).toLowerCase() : "";

  try {
    // 显式 --elevate、盘符根 MFT 扫描（未带 --no-mft）以及计划任务注册/注销按需提权接管
    const requireAdmin = needsAdminForCommand(cmd, sub, positional, flags, globals);
    const backend = await ensureBackend({
      exeOverride: globals.exe,
      autoStart: !globals.noStart,
      requireAdmin,
      lang: globals.lang,
      env,
      hooks: discoverHooks,
    });
    if (backend.task_path_mismatch && !globals.json) {
      const tip =
        globals.lang === "en"
          ? "[Note] Registered Auto-start task path does not match the current executable; skipped the old task. Please update Auto-start in Settings or run 'wsmc task register'.\n"
          : "[提示] 已登记的开机自动启动任务路径与当前程序位置不一致，已跳过旧任务改用当前程序启动；建议在设置中更新路径或运行 wsmc task register。\n";
      stderr.write(tip);
    }
    const client = new BackendClient(backend.port, { lang: globals.lang, source: "cli" });

    // ---- 1. 服务与系统 ---------------------------------------------------
    if (cmd === "status") {
      const res = await client.getStatus({ signal });
      const rawData = res.data && typeof res.data === "object" ? res.data : {};
      const statusData = {
        ...rawData,
        runtime: {
          app_version: backend.app_version,
          admin: backend.admin,
          port: backend.port,
          pid: backend.pid,
          instance_id: backend.instance_id,
          exe_path: backend.exe_path,
          ...(rawData.runtime && typeof rawData.runtime === "object" ? rawData.runtime : {}),
        },
      };
      return succeed("status", statusData, { globals, stdout });
    }
    if (cmd === "health") {
      const res = await client.getHealth({ signal });
      return succeed("health", res.data, { globals, stdout });
    }
    if (cmd === "open-gui") {
      const res = await client.control("open-gui", {}, { signal });
      return succeed("open-gui", res.data, { globals, stdout });
    }
    if (cmd === "shutdown") {
      const res = await client.control("shutdown", { reason: "cli" }, { signal });
      clearCliLaunchState(undefined, undefined, env);
      return succeed("shutdown", res.data, { globals, stdout });
    }
    if (cmd === "cancel") {
      const tid = positional[1] ? String(positional[1]) : undefined;
      const res = await client.control("cancel", tid ? { task_id: tid } : {}, { signal });
      return succeed("cancel", res.data, { globals, stdout });
    }
    if (cmd === "task") {
      if (sub === "status") {
        const res = await client.cmd("system.task_status", {}, { signal });
        return succeed("task.status", res.data, { globals, stdout });
      }
      if (sub === "register") {
        const res = await client.cmd("system.register_task", {}, { signal });
        return succeed("task.register", res.data, { globals, stdout });
      }
      if (sub === "unregister") {
        const res = await client.cmd("system.unregister_task", {}, { signal });
        return succeed("task.unregister", res.data, { globals, stdout });
      }
      return fail("UNKNOWN_SUBCOMMAND", `未知子命令: task ${sub}`, { globals, stdout, stderr });
    }
    if (cmd === "log") {
      if (sub === "get" || !sub) {
        const limit = flags.limit ? Number(flags.limit) : 200;
        const res = await client.cmd("log.get", { limit }, { signal });
        return succeed("log.get", res.data, { globals, stdout });
      }
      if (sub === "clear") {
        const res = await client.cmd("log.clear", {}, { signal });
        return succeed("log.clear", res.data, { globals, stdout });
      }
      return fail("UNKNOWN_SUBCOMMAND", `未知子命令: log ${sub}`, { globals, stdout, stderr });
    }

    // ---- 2. 流式扫描 -----------------------------------------------------
    if (cmd === "scan") {
      const root = requireArg(positional, 1, "<root>");
      const payload = {
        root,
        no_mft: Boolean(flags["no-mft"]),
        follow_symlinks: Boolean(flags["follow-symlinks"]),
      };
      if (flags["out-dir"]) payload.out_dir = String(flags["out-dir"]);
      if (flags.compress === true) payload.compress = true;
      if (flags["no-compress"] === true) payload.compress = false;
      if (flags.workers) payload.workers = Number(flags.workers);
      if (flags["mft-procs"]) payload.mft_procs = Number(flags["mft-procs"]);
      if (flags["mft-read"]) payload.mft_read = Number(flags["mft-read"]);

      const streamRes = await client.streamPost("/api/stream/scan", payload, {
        signal,
        onEvent: (ev, data) => {
          if (!globals.json && ev === "scan-progress" && data && typeof data === "object") {
            const files = data.files ?? data.count ?? 0;
            const rawCur = String(data.current || "").trim();
            const cur = rawCur.length > 56 ? `...${rawCur.slice(-53)}` : rawCur;
            const suffix = cur ? ` | ${cur}` : "";
            stderr.write(`\r扫描进度: ${files} 项${suffix}   `);
          }
        },
      });
      if (!globals.json) stderr.write("\n");
      return handleStreamResult("scan", streamRes, { globals, stdout, stderr });
    }

    // ---- 3. 快照与分组 ---------------------------------------------------
    if (cmd === "snap" || cmd === "snapshot") {
      if (sub === "list" || !sub) {
        const res = await client.cmd("snapshots.list", {}, { signal });
        return succeed("snap.list", res.data, { globals, stdout });
      }
      if (sub === "info") {
        const paths = positional.slice(2);
        if (!paths.length) throw new DiscoverError("INVALID_ARGS", "请提供至少一个快照路径");
        const res = await client.cmd("snapshots.read_infos", { paths }, { signal });
        return succeed("snap.info", res.data, { globals, stdout });
      }
      if (sub === "note") {
        const target = requireArg(positional, 2, "<path>");
        const note = positional.slice(3).join(" ");
        const res = await client.cmd("snapshots.set_note", { path: target, note }, { signal });
        return succeed("snap.note", res.data, { globals, stdout });
      }
      if (sub === "pin") {
        const target = requireArg(positional, 2, "<path>");
        const cfgRes = await client.cmd("settings.get", {}, { signal });
        const curPinned = Array.isArray(cfgRes.data && cfgRes.data.pinned_snapshots)
          ? cfgRes.data.pinned_snapshots.filter(Boolean)
          : [];
        const norm = (p) => path.resolve(p).toLowerCase();
        const nextPinned = flags.unpin
          ? curPinned.filter((p) => norm(p) !== norm(target))
          : [target, ...curPinned.filter((p) => norm(p) !== norm(target))];
        const res = await client.cmd("snapshots.set_pinned", { paths: nextPinned }, { signal });
        return succeed("snap.pin", res.data, { globals, stdout });
      }
      if (sub === "sort") {
        const rawMode = requireArg(positional, 2, "<time-desc|time-asc|name-asc|name-desc|manual>").trim().toLowerCase();
        if (!VALID_SNAP_SORT_MODES.has(rawMode)) {
          throw new DiscoverError(
            "INVALID_ARGS",
            `无效的快照排序方式（支持 time-desc / time-asc / name-asc / name-desc / manual）: ${rawMode}`
          );
        }
        const res = await client.cmd("snapshots.set_sort", { mode: rawMode }, { signal });
        return succeed("snap.sort", res.data, { globals, stdout });
      }
      if (sub === "order") {
        const rawPaths = positional.slice(2).map((p) => String(p).trim()).filter(Boolean);
        if (flags.clear && rawPaths.length) {
          throw new DiscoverError("INVALID_ARGS", "--clear 与快照路径参数互斥，清空自定义顺序时请勿同时传入路径");
        }
        const paths = flags.clear ? [] : rawPaths;
        if (!flags.clear && !paths.length) {
          throw new DiscoverError("INVALID_ARGS", "请提供至少一个快照路径，或使用 --clear 清空自定义顺序");
        }
        let sortMode = flags.clear ? null : "manual";
        if (flags.mode !== undefined) {
          if (flags.mode === true || String(flags.mode).trim() === "") {
            throw new DiscoverError("INVALID_ARGS", "缺少必需参数: --mode <time-desc|time-asc|name-asc|name-desc|manual>");
          }
          const m = String(flags.mode).trim().toLowerCase();
          if (!VALID_SNAP_SORT_MODES.has(m)) {
            throw new DiscoverError(
              "INVALID_ARGS",
              `无效的快照排序方式（支持 time-desc / time-asc / name-asc / name-desc / manual）: ${m}`
            );
          }
          sortMode = m;
        }
        const res = await client.cmd("snapshots.set_order", { paths, sort_mode: sortMode }, { signal });
        return succeed("snap.order", res.data, { globals, stdout });
      }
      if (sub === "delete" || sub === "rm") {
        const target = requireArg(positional, 2, "<path>");
        const res = await client.cmd(
          "snapshots.delete",
          { path: target, permanent: Boolean(flags.permanent) },
          { signal }
        );
        return succeed("snap.delete", res.data, { globals, stdout });
      }
      if (sub === "folder") {
        const fsub = positional[2] ? String(positional[2]).toLowerCase() : "list";
        if (fsub === "list") {
          const res = await client.cmd("snapshots.list_folders", {}, { signal });
          return succeed("snap.folder.list", res.data, { globals, stdout });
        }
        if (fsub === "create") {
          const name = requireArg(positional, 3, "<name>");
          const res = await client.cmd("snapshots.create_folder", { name }, { signal });
          return succeed("snap.folder.create", res.data, { globals, stdout });
        }
        if (fsub === "rename") {
          const old_name = requireArg(positional, 3, "<old-name>");
          const new_name = requireArg(positional, 4, "<new-name>");
          const res = await client.cmd("snapshots.rename_folder", { old_name, new_name }, { signal });
          return succeed("snap.folder.rename", res.data, { globals, stdout });
        }
        if (fsub === "delete") {
          const name = requireArg(positional, 3, "<name>");
          const res = await client.cmd(
            "snapshots.delete_folder",
            {
              name,
              force: Boolean(flags.force),
              permanent: Boolean(flags.permanent),
              move_out: Boolean(flags["move-out"]),
            },
            { signal }
          );
          return succeed("snap.folder.delete", res.data, { globals, stdout });
        }
        if (fsub === "move") {
          const snapPath = requireArg(positional, 3, "<snap-path>");
          const folder = positional[4] ? String(positional[4]) : "";
          const res = await client.cmd("snapshots.move_to_folder", { path: snapPath, folder }, { signal });
          return succeed("snap.folder.move", res.data, { globals, stdout });
        }
        return fail("UNKNOWN_SUBCOMMAND", `未知子命令: snap folder ${fsub}`, { globals, stdout, stderr });
      }
      return fail("UNKNOWN_SUBCOMMAND", `未知子命令: snap ${sub}`, { globals, stdout, stderr });
    }

    // ---- 4. 对比与清理 ---------------------------------------------------
    if (cmd === "diff" || cmd === "compare") {
      if (sub === "open") {
        const old_path = requireArg(positional, 2, "<old-snapshot>");
        const new_path = requireArg(positional, 3, "<new-snapshot>");
        const payload = { old_path, new_path, need_marks: Boolean(flags.marks) };
        if (flags.sort) payload.sort = String(flags.sort);
        if (flags.limit) payload.limit = Number(flags.limit);
        const res = await client.cmd("compare.open", payload, { signal });
        return succeed("diff.open", sortAndSliceDiffNodes(res.data, flags), { globals, stdout });
      }
      if (sub === "ls" || sub === "children") {
        const parent = positional[2] ? String(positional[2]) : "";
        const payload = { parent };
        if (flags.old) payload.old_path = String(flags.old);
        if (flags.new) payload.new_path = String(flags.new);
        if (flags.sort) payload.sort = String(flags.sort);
        if (flags.limit) payload.limit = Number(flags.limit);
        const res = await client.cmd("compare.children", payload, { signal });
        return succeed("diff.ls", sortAndSliceDiffNodes(res.data, flags), { globals, stdout });
      }
      if (sub === "search") {
        const query = requireArg(positional, 2, "<query>");
        const payload = {
          query,
          limit: flags.limit ? Number(flags.limit) : 50,
          offset: flags.offset ? Number(flags.offset) : 0,
          sort: flags.sort ? String(flags.sort) : "delta-desc",
          case_sensitive: Boolean(flags["case-sensitive"]),
          exact: Boolean(flags.exact),
          include_unchanged: Boolean(flags["include-unchanged"]),
        };
        if (flags.old) payload.old_path = String(flags.old);
        if (flags.new) payload.new_path = String(flags.new);
        const res = await client.cmd("compare.search", payload, { signal });
        return succeed("diff.search", res.data, { globals, stdout });
      }
      if (sub === "status") {
        const payload = {};
        if (flags.old) payload.old_path = String(flags.old);
        if (flags.new) payload.new_path = String(flags.new);
        const res = await client.cmd("compare.cache_status", payload, { signal });
        return succeed("diff.status", res.data, { globals, stdout });
      }
      if (sub === "preheat") {
        const payload = {};
        if (flags.old) payload.old_path = String(flags.old);
        if (flags.new) payload.new_path = String(flags.new);
        const action = flags.status ? "compare.preheat_status" : "compare.start_preheat";
        const res = await client.cmd(action, payload, { signal });
        return succeed("diff.preheat", res.data, { globals, stdout });
      }
      if (sub === "close") {
        const res = await client.cmd("compare.close", {}, { signal });
        return succeed("diff.close", res.data, { globals, stdout });
      }
      if (sub === "rm" || sub === "delete") {
        const root = requireArg(positional, 2, "<root>");
        const rel_path = requireArg(positional, 3, "<rel-path>");
        const res = await client.cmd(
          "compare.delete_path",
          { root, rel_path, permanent: Boolean(flags.permanent) },
          { signal }
        );
        return succeed("diff.rm", res.data, { globals, stdout });
      }
      if (sub === "rm-batch") {
        const root = requireArg(positional, 2, "<root>");
        const rels = positional.slice(3);
        if (!rels.length) throw new DiscoverError("INVALID_ARGS", "请提供至少一个待删除相对路径");
        const streamRes = await client.streamPost(
          "/api/stream/cmd/delete.start_batch",
          {
            root,
            items: rels.map((rel_path) => ({ rel_path })),
            permanent: Boolean(flags.permanent),
          },
          { signal }
        );
        return handleStreamResult("diff.rm-batch", streamRes, { globals, stdout, stderr });
      }
      if (sub === "history" || sub === "log" || sub === "logs") {
        let limit = 200;
        if (flags.limit !== undefined) {
          if (flags.limit === true || String(flags.limit).trim() === "") {
            throw new DiscoverError("INVALID_ARGS", "缺少必需参数: --limit <1-1000>");
          }
          limit = parseUiNumber(flags.limit, "limit", { min: 1, max: 1000, integer: true });
        }

        const parseEnumFlag = (flagName, allowed) => {
          if (flags[flagName] === undefined) return "";
          if (flags[flagName] === true || String(flags[flagName]).trim() === "") {
            throw new DiscoverError("INVALID_ARGS", `缺少必需参数: --${flagName} <${allowed.join("|")}>`);
          }
          const val = String(flags[flagName]).trim().toLowerCase();
          if (val === "all") return "";
          if (!allowed.includes(val)) {
            throw new DiscoverError("INVALID_ARGS", `无效的 --${flagName} 参数（支持 ${allowed.join(" / ")}）: ${flags[flagName]}`);
          }
          return val;
        };

        const statusVal = parseEnumFlag("status", ["ok", "failed"]);
        const modeVal = parseEnumFlag("mode", ["recycle", "permanent"]);
        const sourceVal = parseEnumFlag("source", ["cli", "gui"]);

        let queryVal = "";
        if (flags.query !== undefined) {
          if (flags.query === true) {
            throw new DiscoverError("INVALID_ARGS", "缺少必需参数: --query <关键词>");
          }
          queryVal = String(flags.query);
        } else if (positional[2]) {
          queryVal = String(positional[2]);
        }

        const payload = {
          limit,
          status: statusVal,
          mode: modeVal,
          source: sourceVal,
          query: queryVal,
        };
        const res = await client.cmd("delete.history", payload, { signal });
        return succeed("diff.history", res.data, { globals, stdout });
      }
      if (sub === "clear-history" || sub === "clear-log") {
        const res = await client.cmd("delete.clear_history", {}, { signal });
        return succeed("diff.clear-history", res.data, { globals, stdout });
      }
      return fail("UNKNOWN_SUBCOMMAND", `未知子命令: diff ${sub}`, { globals, stdout, stderr });
    }

    // ---- 5. 软链与目录迁移 -----------------------------------------------
    if (cmd === "link") {
      if (sub === "list" || !sub) {
        const res = await client.cmd("links.list", {}, { signal });
        return succeed("link.list", res.data, { globals, stdout });
      }
      if (sub === "history") {
        const res = await client.cmd("links.history", {}, { signal });
        return succeed("link.history", res.data, { globals, stdout });
      }
      if (sub === "clear-history") {
        const res = await client.cmd("migrate.clear_history", {}, { signal });
        return succeed("link.clear-history", res.data, { globals, stdout });
      }
      if (sub === "import") {
        const link = requireArg(positional, 2, "<link>");
        const target = positional[3] ? String(positional[3]) : "";
        const res = await client.cmd("migrate.import_link", { link, target }, { signal });
        return succeed("link.import", res.data, { globals, stdout });
      }
      if (sub === "delete") {
        const link = requireArg(positional, 2, "<link>");
        const res = await client.cmd("migrate.delete_link", { link }, { signal });
        return succeed("link.delete", res.data, { globals, stdout });
      }
      if (sub === "remove-record") {
        const link = requireArg(positional, 2, "<link>");
        const res = await client.cmd("migrate.remove_record", { link }, { signal });
        return succeed("link.remove-record", res.data, { globals, stdout });
      }
      if (sub === "delete-old-target") {
        const link = requireArg(positional, 2, "<link>");
        const res = await client.cmd(
          "migrate.delete_old_target",
          { link, permanent: Boolean(flags.permanent) },
          { signal }
        );
        return succeed("link.delete-old-target", res.data, { globals, stdout });
      }
      if (sub === "delete-backup") {
        const link = requireArg(positional, 2, "<link>");
        const res = await client.cmd(
          "migrate.delete_link_backup",
          { link, permanent: Boolean(flags.permanent) },
          { signal }
        );
        return succeed("link.delete-backup", res.data, { globals, stdout });
      }
      if (sub === "find") {
        const fsub = positional[2] ? String(positional[2]).toLowerCase() : "status";
        if (fsub === "drives") {
          const res = await client.cmd("linkfind.list_drives", {}, { signal });
          return succeed("link.find.drives", res.data, { globals, stdout });
        }
        if (fsub === "status") {
          const res = await client.cmd("linkfind.status", {}, { signal });
          return succeed("link.find.status", res.data, { globals, stdout });
        }
        if (fsub === "result") {
          const res = await client.cmd("linkfind.result", {}, { signal });
          return succeed("link.find.result", res.data, { globals, stdout });
        }
        if (fsub === "start") {
          const target = requireArg(positional, 3, "<target>");
          const payload = {
            target,
            mode: flags.mode ? String(flags.mode) : "scan",
            drives: flags.drives ? String(flags.drives).split(",").map((s) => s.trim()).filter(Boolean) : [],
            snapshot: flags.snapshot ? String(flags.snapshot) : "",
          };
          const streamRes = await client.streamPost("/api/stream/cmd/linkfind.start", payload, { signal });
          return handleStreamResult("link.find.start", streamRes, { globals, stdout, stderr });
        }
        return fail("UNKNOWN_SUBCOMMAND", `未知子命令: link find ${fsub}`, { globals, stdout, stderr });
      }
      return fail("UNKNOWN_SUBCOMMAND", `未知子命令: link ${sub}`, { globals, stdout, stderr });
    }

    if (cmd === "migrate") {
      if (sub === "validate") {
        const source = requireArg(positional, 2, "<source>");
        const dest = requireArg(positional, 3, "<dest>");
        const res = await client.cmd("migrate.validate", { source, dest }, { signal });
        return succeed("migrate.validate", res.data, { globals, stdout });
      }
      if (sub === "validate-remigrate") {
        const link = requireArg(positional, 2, "<link>");
        const dest = requireArg(positional, 3, "<dest>");
        const res = await client.cmd("migrate.validate_remigrate", { link, dest }, { signal });
        return succeed("migrate.validate-remigrate", res.data, { globals, stdout });
      }
      if (sub === "start") {
        const source = requireArg(positional, 2, "<source>");
        const dest = requireArg(positional, 3, "<dest>");
        const rawBackup = String(flags.backup || "keep").trim().toLowerCase();
        const backup_action = rawBackup === "trash" ? "recycle" : rawBackup === "permanent" ? "purge" : rawBackup;
        const streamRes = await client.streamPost(
          "/api/stream/cmd/migrate.start",
          { source, dest, backup_action },
          { signal, onEvent: makeMigrateAskListener({ globals, stderr }) }
        );
        return handleStreamResult("migrate.start", streamRes, { globals, stdout, stderr });
      }
      if (sub === "remigrate") {
        const link = requireArg(positional, 2, "<link>");
        const dest = requireArg(positional, 3, "<dest>");
        const rawOldTarget = String(flags["old-target"] || "keep").trim().toLowerCase();
        const old_target_action =
          rawOldTarget === "trash" ? "recycle" : rawOldTarget === "permanent" ? "purge" : rawOldTarget;
        const streamRes = await client.streamPost(
          "/api/stream/cmd/migrate.remigrate",
          { link, dest, old_target_action },
          { signal, onEvent: makeMigrateAskListener({ globals, stderr }) }
        );
        return handleStreamResult("migrate.remigrate", streamRes, { globals, stdout, stderr });
      }
      if (sub === "restore") {
        const link = requireArg(positional, 2, "<link>");
        const streamRes = await client.streamPost(
          "/api/stream/cmd/migrate.restore",
          { link, permanent: Boolean(flags.permanent) },
          { signal, onEvent: makeMigrateAskListener({ globals, stderr }) }
        );
        return handleStreamResult("migrate.restore", streamRes, { globals, stdout, stderr });
      }
      if (sub === "reply" || sub === "answer") {
        const rawId = requireArg(positional, 2, "<ask_id>");
        const ask_id = Number(rawId);
        if (!Number.isInteger(ask_id) || ask_id <= 0) {
          throw new DiscoverError("INVALID_ARGS", `询问编号必须为正整数: ${rawId}`);
        }
        const rawAction = requireArg(positional, 3, "<continue|force|cancel>").trim().toLowerCase();
        if (!["continue", "force", "cancel", "abort"].includes(rawAction)) {
          throw new DiscoverError("INVALID_ARGS", `无效的回复动作（仅支持 continue / force / cancel）: ${rawAction}`);
        }
        const action = rawAction === "abort" ? "cancel" : rawAction;
        const res = await client.control("ask-reply", { ask_id, action }, { signal });
        return succeed("migrate.reply", res.data, { globals, stdout });
      }
      if (sub === "incomplete") {
        const res = await client.cmd("migrate.list_incomplete", {}, { signal });
        return succeed("migrate.incomplete", res.data, { globals, stdout });
      }
      if (sub === "recover") {
        const entry_id = requireArg(positional, 2, "<entry-id>");
        const action = flags.action ? String(flags.action) : "restore";
        const res = await client.cmd("migrate.recover_incomplete", { entry_id, action }, { signal });
        return succeed("migrate.recover", res.data, { globals, stdout });
      }
      return fail("UNKNOWN_SUBCOMMAND", `未知子命令: migrate ${sub}`, { globals, stdout, stderr });
    }

    // ---- 6. 定时扫描任务 -------------------------------------------------
    if (cmd === "schedule" || cmd === "schedules") {
      if (sub === "list" || !sub) {
        const res = await client.cmd("schedules.list", {}, { signal });
        return succeed("schedule.list", res.data, { globals, stdout });
      }
      if (sub === "add") {
        const payload = buildSchedulePayload(positional, flags, { isUpdate: false });
        const res = await client.cmd("schedules.add", payload, { signal });
        return succeed("schedule.add", res.data, { globals, stdout });
      }
      if (sub === "update") {
        const payload = buildSchedulePayload(positional, flags, { isUpdate: true });
        const res = await client.cmd("schedules.update", payload, { signal });
        return succeed("schedule.update", res.data, { globals, stdout });
      }
      if (sub === "toggle") {
        const id = requireArg(positional, 2, "<id>");
        const enabled = flags.disable ? false : true;
        const res = await client.cmd("schedules.toggle", { id, enabled }, { signal });
        return succeed("schedule.toggle", res.data, { globals, stdout });
      }
      if (sub === "delete" || sub === "rm") {
        const id = requireArg(positional, 2, "<id>");
        const res = await client.cmd("schedules.delete", { id }, { signal });
        return succeed("schedule.delete", res.data, { globals, stdout });
      }
      return fail("UNKNOWN_SUBCOMMAND", `未知子命令: schedule ${sub}`, { globals, stdout, stderr });
    }

    // ---- 6.5 后台目录监控与增长记录 ---------------------------------------
    if (cmd === "watch" || cmd === "dirwatch") {
      if (sub === "status" || !sub) {
        const res = await client.cmd("dirwatch.status", {}, { signal });
        return succeed("watch.status", res.data, { globals, stdout });
      }
      if (sub === "list") {
        const res = await client.cmd("dirwatch.rules_list", {}, { signal });
        return succeed("watch.list", res.data, { globals, stdout });
      }
      if (sub === "add") {
        const targetPath = requireArg(positional, 2, "<目录路径>");
        const payload = { path: targetPath };
        if (flags["threshold-mb"] !== undefined) {
          payload.threshold_mb = parseUiNumber(flags["threshold-mb"], "threshold-mb", {
            min: 1,
            max: 102400,
            integer: true,
          });
        }
        if (typeof flags.note === "string") payload.note = flags.note;
        if (flags["no-notify"]) payload.notify = false;
        else if (flags.notify) payload.notify = true;
        if (flags.disabled || flags.disable) payload.enabled = false;
        else if (flags.enabled || flags.enable) payload.enabled = true;
        const res = await client.cmd("dirwatch.rules_add", payload, { signal });
        return succeed("watch.add", res.data, { globals, stdout });
      }
      if (sub === "update") {
        const id = requireArg(positional, 2, "<id>");
        const payload = { id };
        if (typeof flags.path === "string" && flags.path.trim()) payload.path = flags.path.trim();
        if (flags["threshold-mb"] !== undefined) {
          payload.threshold_mb = parseUiNumber(flags["threshold-mb"], "threshold-mb", {
            min: 1,
            max: 102400,
            integer: true,
          });
        }
        if (typeof flags.note === "string") payload.note = flags.note;
        if (flags["no-notify"]) payload.notify = false;
        else if (flags.notify) payload.notify = true;
        if (flags.disable || flags.disabled) payload.enabled = false;
        else if (flags.enable || flags.enabled) payload.enabled = true;
        const res = await client.cmd("dirwatch.rules_update", payload, { signal });
        return succeed("watch.update", res.data, { globals, stdout });
      }
      if (sub === "toggle") {
        const id = requireArg(positional, 2, "<id>");
        const enabled = flags.disable || flags.disabled ? false : true;
        const res = await client.cmd("dirwatch.rules_toggle", { id, enabled }, { signal });
        return succeed("watch.toggle", res.data, { globals, stdout });
      }
      if (sub === "delete" || sub === "rm") {
        const id = requireArg(positional, 2, "<id>");
        const res = await client.cmd("dirwatch.rules_delete", { id }, { signal });
        return succeed("watch.delete", res.data, { globals, stdout });
      }
      if (sub === "events") {
        const payload = {};
        if (typeof flags["rule-id"] === "string" && flags["rule-id"].trim()) {
          payload.rule_id = flags["rule-id"].trim();
        } else if (flags["rule-id"] === true) {
          throw new DiscoverError("INVALID_ARGS", "缺少必需参数: --rule-id <id>");
        }
        if (typeof flags.process === "string" && flags.process.trim()) {
          payload.process = flags.process.trim();
        } else if (flags.process === true) {
          throw new DiscoverError("INVALID_ARGS", "缺少必需参数: --process <程序名>");
        }
        if (flags["time-query"] === true) {
          throw new DiscoverError("INVALID_ARGS", "缺少必需参数: --time-query <时间片段>");
        }
        if (typeof flags["time-query"] === "string" && flags["time-query"].trim()) {
          payload.time_query = flags["time-query"].trim();
        }
        if (flags["since-ts"] !== undefined || flags.since !== undefined) {
          const isTsFlag = flags["since-ts"] !== undefined;
          payload.since_ts = parseWatchTimestamp(
            isTsFlag ? flags["since-ts"] : flags.since,
            isTsFlag ? "since-ts" : "since",
            { endOfDay: false }
          );
        }
        if (flags["until-ts"] !== undefined || flags.until !== undefined) {
          const isTsFlag = flags["until-ts"] !== undefined;
          payload.until_ts = parseWatchTimestamp(
            isTsFlag ? flags["until-ts"] : flags.until,
            isTsFlag ? "until-ts" : "until",
            { endOfDay: true }
          );
        }
        if (flags.limit !== undefined) {
          payload.limit = parseUiNumber(flags.limit, "limit", { min: 1, integer: true });
        }
        const res = await client.cmd("dirwatch.events_list", payload, { signal });
        return succeed("watch.events", res.data, { globals, stdout });
      }
      if (sub === "clear") {
        const payload = {};
        if (typeof flags["rule-id"] === "string" && flags["rule-id"].trim()) {
          payload.rule_id = flags["rule-id"].trim();
        } else if (flags["rule-id"] === true) {
          throw new DiscoverError("INVALID_ARGS", "缺少必需参数: --rule-id <id>");
        }
        if (typeof flags.mode === "string" && flags.mode.trim()) {
          payload.mode = flags.mode.trim();
        } else if (flags.mode === true) {
          throw new DiscoverError("INVALID_ARGS", "缺少必需参数: --mode <all|older_than_days|date_range|keep_latest>");
        }
        if (flags.days !== undefined) {
          payload.days = parseUiNumber(flags.days, "days", { min: 1, max: 36500, integer: true });
        }
        if (flags["since-ts"] !== undefined || flags.since !== undefined) {
          const isTsFlag = flags["since-ts"] !== undefined;
          payload.since_ts = parseWatchTimestamp(
            isTsFlag ? flags["since-ts"] : flags.since,
            isTsFlag ? "since-ts" : "since",
            { endOfDay: false }
          );
        }
        if (flags["until-ts"] !== undefined || flags.until !== undefined) {
          const isTsFlag = flags["until-ts"] !== undefined;
          payload.until_ts = parseWatchTimestamp(
            isTsFlag ? flags["until-ts"] : flags.until,
            isTsFlag ? "until-ts" : "until",
            { endOfDay: true }
          );
        }
        if (flags["keep-count"] !== undefined || flags.keep !== undefined) {
          const isKeepCount = flags["keep-count"] !== undefined;
          payload.keep_count = parseUiNumber(
            isKeepCount ? flags["keep-count"] : flags.keep,
            isKeepCount ? "keep-count" : "keep",
            { min: 0, max: 500, integer: true }
          );
        }
        if (flags["dry-run"]) payload.dry_run = true;
        const res = await client.cmd("dirwatch.events_clear", payload, { signal });
        return succeed("watch.clear", res.data, { globals, stdout });
      }
      if (sub === "mark-read") {
        const res = await client.cmd("dirwatch.mark_read", {}, { signal });
        return succeed("watch.mark-read", res.data, { globals, stdout });
      }
      return fail("UNKNOWN_SUBCOMMAND", `未知子命令: watch ${sub}`, { globals, stdout, stderr });
    }

    // ---- 7. 设置、存储、性能探测与卸载 ------------------------------------
    if (cmd === "config" || cmd === "settings") {
      if (sub === "get" || !sub) {
        const res = await client.cmd("settings.get", {}, { signal });
        return succeed("config.get", res.data, { globals, stdout });
      }
      if (sub === "schema") {
        if (flags.category === true) {
          throw new DiscoverError("INVALID_ARGS", "缺少必需参数: --category <分组名>");
        }
        const payload = {
          include_ui: !flags["no-ui"],
        };
        if (typeof flags.category === "string" && flags.category.trim()) {
          payload.category = flags.category.trim();
        }
        const res = await client.cmd("settings.schema", payload, { signal });
        return succeed("config.schema", res.data, { globals, stdout });
      }
      if (sub === "set") {
        const pairs = positional.slice(2);
        if (!pairs.length) throw new DiscoverError("INVALID_ARGS", "请以 key=value 形式传入至少一项设置");
        const payload = {};
        for (const pair of pairs) {
          const eq = String(pair).indexOf("=");
          if (eq <= 0) throw new DiscoverError("INVALID_ARGS", `无效设置项格式（需 key=value）: ${pair}`);
          const k = pair.slice(0, eq).trim();
          const v = parseScalar(pair.slice(eq + 1));
          payload[k] = v;
        }
        const res = await client.cmd("settings.apply", payload, { signal });
        return succeed("config.set", res.data, { globals, stdout });
      }
      if (sub === "reset") {
        const res = await client.cmd("settings.reset", {}, { signal });
        return succeed("config.reset", res.data, { globals, stdout });
      }
      if (sub === "storage") {
        const res = await client.cmd("settings.storage_status", {}, { signal, allowBusinessFalse: true });
        return succeed("config.storage", res.data, { globals, stdout });
      }
      if (sub === "probe-dir") {
        const target = requireArg(positional, 2, "<path>");
        const res = await client.cmd("settings.probe_snapshot_dir", { path: target }, { signal });
        return succeed("config.probe-dir", res.data, { globals, stdout });
      }
      if (sub === "set-snapshot-dir") {
        const target = positional[2] ? String(positional[2]) : "";
        const res = await client.cmd("settings.set_snapshot_dir", { path: target }, { signal });
        return succeed("config.set-snapshot-dir", res.data, { globals, stdout });
      }
      if (sub === "switch-data-root") {
        const target = requireArg(positional, 2, "<path>");
        const res = await client.cmd("settings.switch_data_root", { path: target }, { signal });
        return succeed("config.switch-data-root", res.data, { globals, stdout });
      }
      if (sub === "legacy-list") {
        const res = await client.cmd("settings.legacy_data", {}, { signal });
        return succeed("config.legacy-list", res.data, { globals, stdout });
      }
      if (sub === "legacy-conflicts") {
        const target = requireArg(positional, 2, "<path>");
        const res = await client.cmd("settings.scan_legacy_conflicts", { path: target }, { signal });
        return succeed("config.legacy-conflicts", res.data, { globals, stdout });
      }
      if (sub === "legacy-import") {
        const target = requireArg(positional, 2, "<path>");
        let choices = {};
        if (flags.choices) {
          choices = JSON.parse(String(flags.choices));
        }
        const res = await client.cmd("settings.import_legacy_data", { path: target, choices }, { signal });
        return succeed("config.legacy-import", res.data, { globals, stdout });
      }
      return fail("UNKNOWN_SUBCOMMAND", `未知子命令: config ${sub}`, { globals, stdout, stderr });
    }

    if (cmd === "perf") {
      if (sub === "drives" || !sub) {
        const res = await client.cmd("perf.list_drives", {}, { signal });
        return succeed("perf.drives", res.data, { globals, stdout });
      }
      if (sub === "run") {
        const root = requireArg(positional, 2, "<root>");
        const rawMode = String(flags.mode || "all").trim().toLowerCase();
        const mode = rawMode === "walk" ? "threads" : rawMode === "procs" ? "mft" : rawMode;
        const payload = {
          root,
          mode,
          save: !flags["no-save"],
        };
        const streamRes = await client.streamPost("/api/stream/cmd/perf.start", payload, { signal });
        return handleStreamResult("perf.run", streamRes, { globals, stdout, stderr });
      }
      return fail("UNKNOWN_SUBCOMMAND", `未知子命令: perf ${sub}`, { globals, stdout, stderr });
    }

    if (cmd === "uninstall") {
      if (sub === "wipe") {
        const res = await client.cmd(
          "uninstall.wipe",
          { delete_data: !flags["keep-data"] },
          { signal }
        );
        clearCliLaunchState(undefined, undefined, env);
        return succeed("uninstall.wipe", res.data, { globals, stdout });
      }
      return fail("UNKNOWN_SUBCOMMAND", `未知子命令: uninstall ${sub}`, { globals, stdout, stderr });
    }

    if (cmd === "gui") {
      const hasTimeoutFlag = flags["timeout-ms"] !== undefined && flags["timeout-ms"] !== true;
      const guiTimeoutMs = hasTimeoutFlag
        ? parseUiNumber(flags["timeout-ms"], "timeout-ms", { min: 500, max: 180000, integer: true })
        : 45000;
      const clientTimeoutMs = Math.max(guiTimeoutMs + 2000, guiTimeoutMs);
      const openGui = !flags["no-open"];
      const returnSnapshot = !flags["no-snapshot"];
      const maxElements =
        flags["max-elements"] !== undefined && flags["max-elements"] !== true
          ? parseUiNumber(flags["max-elements"], "max-elements", { min: 10, max: 300, integer: true })
          : undefined;

      if (sub === "open") {
        const res = await client.control("open-gui", {}, { signal });
        return succeed("open-gui", res.data, { globals, stdout });
      }
      if (sub === "snapshot" || !sub) {
        const payload = { open_gui: openGui };
        if (maxElements !== undefined) payload.max_elements = maxElements;
        if (hasTimeoutFlag) {
          payload.timeout_s = Math.max(0.5, Math.min(60, guiTimeoutMs / 1000));
        }
        const res = await client.cmd("gui.snapshot", payload, { signal, timeoutMs: clientTimeoutMs });
        return succeed("gui.snapshot", res.data, { globals, stdout });
      }
      if (sub === "done") {
        const rawSummary =
          flags.summary !== undefined && flags.summary !== true
            ? String(flags.summary)
            : positional[2] !== undefined
              ? String(positional[2])
              : "";
        const res = await client.cmd("gui.done", { summary: rawSummary }, { signal });
        return succeed("gui.done", res.data, { globals, stdout });
      }
      if (sub === "stop") {
        const res = await client.cmd(
          "gui.stop",
          { reason: flags.reason ? String(flags.reason) : "cli_stop" },
          { signal }
        );
        return succeed("gui.stop", res.data, { globals, stdout });
      }
      if (sub === "act") {
        const rawJson = requireArg(positional, 2, "<steps-json>");
        let parsed;
        try {
          parsed = JSON.parse(rawJson);
        } catch (err) {
          throw new DiscoverError(
            "INVALID_ARGS",
            `动作 JSON 格式无效: ${err instanceof Error ? err.message : String(err)}`
          );
        }
        const steps = Array.isArray(parsed) ? parsed : [parsed];
        const payload = {
          steps,
          open_gui: openGui,
          return_snapshot: returnSnapshot,
        };
        if (maxElements !== undefined) payload.max_elements = maxElements;
        if (hasTimeoutFlag) {
          payload.timeout_s = Math.max(0.5, Math.min(180, guiTimeoutMs / 1000));
        }
        const actClientTimeoutMs = computeGuiActClientTimeoutMs(steps, hasTimeoutFlag ? guiTimeoutMs : null);
        const res = await client.cmd("gui.act", payload, { signal, timeoutMs: actClientTimeoutMs });
        return succeed("gui.act", res.data, { globals, stdout });
      }
      if (sub === "point" || sub === "click" || sub === "right-click" || sub === "right_click" || sub === "input" || sub === "scroll" || sub === "drag") {
        const step = { action: sub === "right-click" ? "right_click" : sub };
        const hasFlagTarget = Boolean(flags.ref || flags.path || flags.selector || flags.id);
        let refVal = flags.ref ? String(flags.ref) : "";

        if (sub === "input") {
          if (hasFlagTarget) {
            step.text =
              flags.text !== undefined
                ? String(flags.text)
                : positional[2] !== undefined
                  ? String(positional[2])
                  : "";
          } else {
            refVal = requireArg(positional, 2, "<ref>");
            step.text = flags.text !== undefined ? String(flags.text) : requireArg(positional, 3, "<text>");
          }
          if (flags.enter) step.enter = true;
        } else {
          if (!refVal && positional[2]) refVal = String(positional[2]);
          if (sub === "scroll") {
            if (!refVal && !flags.path && !flags.selector && !flags.id && !flags.area) {
              throw new DiscoverError("INVALID_ARGS", "请指定滚动目标（<ref> / --path / --selector / --area）");
            }
          } else if (!refVal && !flags.path && !flags.selector && !flags.id) {
            throw new DiscoverError("INVALID_ARGS", "请指定目标元素（<ref> / --path / --selector）");
          }
        }

        if (refVal) step.ref = refVal;
        if (flags.path) step.path = String(flags.path);
        if (flags.id) step.id = String(flags.id);
        if (flags.selector) step.selector = String(flags.selector);
        if (flags.label) step.label = String(flags.label);
        if (flags.danger) step.danger = true;
        if (flags.wait !== undefined && flags.wait !== true) {
          step.wait_ms = parseUiNumber(flags.wait, "wait", { min: 0, max: 30000, integer: true });
        }
        if (flags.select) step.select = true;
        if (flags.range) step.range = true;
        if (flags["add-pending"]) step.add_pending = true;
        if (flags.area) step.area = String(flags.area);
        if (sub === "drag") {
          for (const [flagKey, stepKey] of [
            ["to-ref", "to_ref"],
            ["to-id", "to_id"],
            ["to-selector", "to_selector"],
            ["to-path", "to_path"],
          ]) {
            if (flags[flagKey] !== undefined) {
              if (flags[flagKey] === true || String(flags[flagKey]).trim() === "") {
                throw new DiscoverError("INVALID_ARGS", `缺少必需参数: --${flagKey} <目标>`);
              }
              step[stepKey] = String(flags[flagKey]).trim();
            }
          }
          if (flags["to-folder"] !== undefined) {
            if (flags["to-folder"] === true) {
              throw new DiscoverError("INVALID_ARGS", '缺少必需参数: --to-folder <分组名>（传 "" 表示未归类）');
            }
            step.to_folder = String(flags["to-folder"]).trim();
          }
          if (flags.position !== undefined) {
            if (flags.position === true || String(flags.position).trim() === "") {
              throw new DiscoverError("INVALID_ARGS", "缺少必需参数: --position <before|after|inside>");
            }
            const pos = String(flags.position).trim().toLowerCase();
            if (!VALID_DRAG_POSITIONS.has(pos)) {
              throw new DiscoverError("INVALID_ARGS", `无效的拖拽落点位置（支持 before / after / inside）: ${pos}`);
            }
            step.position = pos;
          }
          const hasDropTarget = Boolean(
            step.to_ref || step.to_id || step.to_selector || step.to_path || step.to_folder !== undefined
          );
          const hasDx = flags.dx !== undefined && flags.dx !== true;
          const hasDeltaX = flags["delta-x"] !== undefined && flags["delta-x"] !== true;
          if (hasDx || hasDeltaX) {
            step.dx = parseUiNumber(hasDx ? flags.dx : flags["delta-x"], hasDx ? "dx" : "delta-x", {
              min: -4000,
              max: 4000,
              integer: true,
            });
          }
          const hasDy = flags.dy !== undefined && flags.dy !== true;
          const hasDeltaY = flags["delta-y"] !== undefined && flags["delta-y"] !== true;
          if (hasDy || hasDeltaY) {
            step.dy = parseUiNumber(hasDy ? flags.dy : flags["delta-y"], hasDy ? "dy" : "delta-y", {
              min: -4000,
              max: 4000,
              integer: true,
            });
          }
          if (!hasDropTarget && !Number(step.dx || 0) && !Number(step.dy || 0)) {
            throw new DiscoverError(
              "INVALID_ARGS",
              "请指定目标落点（--to-ref / --to-path / --to-folder / --to-id / --to-selector）或非零 --dx / --dy 拖拽偏移像素"
            );
          }
        } else if (flags["delta-y"] !== undefined && flags["delta-y"] !== true) {
          step.delta_y = parseUiNumber(flags["delta-y"], "delta-y", { min: -20000, max: 20000, integer: true });
        }

        const payload = {
          steps: [step],
          open_gui: openGui,
          return_snapshot: returnSnapshot,
        };
        if (maxElements !== undefined) payload.max_elements = maxElements;
        if (hasTimeoutFlag) {
          payload.timeout_s = Math.max(0.5, Math.min(180, guiTimeoutMs / 1000));
        }
        const stepClientTimeoutMs = computeGuiActClientTimeoutMs([step], hasTimeoutFlag ? guiTimeoutMs : null);
        const res = await client.cmd("gui.act", payload, { signal, timeoutMs: stepClientTimeoutMs });
        return succeed("gui.act", res.data, { globals, stdout });
      }
      return fail("UNKNOWN_SUBCOMMAND", `未知子命令: gui ${sub}`, { globals, stdout, stderr });
    }

    // ---- 8. 通用直通逃生舱 -----------------------------------------------
    if (cmd === "raw") {
      const action = requireArg(positional, 1, "<module.action>");
      let args = {};
      if (positional[2]) {
        args = JSON.parse(String(positional[2]));
      }
      const res = await client.cmd(action, args, { signal });
      return succeed("raw", res.data, { globals, stdout });
    }

    return fail(
      "UNKNOWN_COMMAND",
      globals.lang === "en"
        ? `Unknown command: ${cmd} (run 'wsmc help' to list all commands)`
        : `未知命令: ${cmd}，运行 wsmc help 查看全部命令`,
      {
        globals,
        stdout,
        stderr,
      }
    );
  } catch (err) {
    if (err instanceof DiscoverError || err instanceof BackendHttpError) {
      return fail(err.code, err.message, { globals, stdout, stderr, details: err.details });
    }
    if (err && err.name === "AbortError") {
      return fail("ABORTED", "命令已中断。", { globals, stdout, stderr });
    }
    return fail("INTERNAL_ERROR", err instanceof Error ? err.message : String(err), {
      globals,
      stdout,
      stderr,
    });
  }
}
