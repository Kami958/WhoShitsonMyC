/**
 * 唯一后端发现、健康验真与四层阶梯自动拉起（零第三方依赖）。
 *
 * 策略顺序：
 * 1. 读 runtime 状态文件并向 /api/health 验真；若在线且满足权限要求直接返回并清理 CLI 拉起记录。
 * 2. 若离线（或在线但非管理员而本次显式要求提权）：
 *    - 离线前先做短时间窗强杀检测熔断（刚由命令行拉起且非正常消失），防反复拉起重复弹窗。
 *    - 若系统已登记且路径一致的开机自动启动任务可用，优先由系统任务计划服务唤起（天然脱离且管理员权限）。
 *    - 未开自启且不需管理员权限时，直接启动主程序并由主程序内部依次尝试作业对象脱离与桌面 COM 代启（纯原生脱离）。
 *    - 未开自启且需要管理员权限时，普通终端委托主程序直接调系统 ShellExecuteExW(runas) 提权，管理员终端走脱离标记拉起。
 */

import { spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

export const APP_DIR_NAME = "WhoShitsOnMyC";
export const DATA_DIR_POINTER = "WhoShitsOnMyC.data-dir";
export const RUNTIME_FILENAME = "runtime.json";
export const INSTALL_FILENAME = "install.json";
export const CLI_LAUNCH_FILENAME = "cli-launch.json";
export const DEFAULT_KILL_DETECT_WINDOW_MS = 180000;
export const AUTO_START_TASK_NAME = "WhoShitsOnMyC_AutoStart";

export class DiscoverError extends Error {
  constructor(code, message, details = null) {
    super(message);
    this.name = "DiscoverError";
    this.code = code;
    this.details = details;
  }
}

export function resolveEffectiveDataDir(env = process.env) {
  const localApp = String(env.LOCALAPPDATA || "").trim();
  if (localApp && fs.existsSync(localApp)) {
    const pointer = path.join(localApp, DATA_DIR_POINTER);
    if (fs.existsSync(pointer)) {
      try {
        const raw = fs.readFileSync(pointer, "utf8");
        const firstLine = String(raw.split(/\r?\n/)[0] || "").trim();
        if (firstLine && path.isAbsolute(firstLine)) {
          const norm = path.normalize(firstLine);
          if (path.basename(norm).toLowerCase() === APP_DIR_NAME.toLowerCase()) {
            return norm;
          }
          return path.join(norm, APP_DIR_NAME);
        }
      } catch {
        // 指针读取失败回退默认数据目录
      }
    }
    return path.join(localApp, APP_DIR_NAME);
  }
  return path.join(os.tmpdir(), APP_DIR_NAME);
}

export function resolveRuntimeFile(env = process.env) {
  const override = String(env.WSMC_RUNTIME_FILE || "").trim();
  if (override) return path.resolve(override);
  return path.join(resolveEffectiveDataDir(env), RUNTIME_FILENAME);
}

export function resolveInstallFile(runtimeFile, env = process.env) {
  const override = String(env.WSMC_INSTALL_FILE || "").trim();
  if (override) return path.resolve(override);
  const base = runtimeFile ? path.resolve(runtimeFile) : resolveRuntimeFile(env);
  return path.join(path.dirname(base), INSTALL_FILENAME);
}

export function resolveCliLaunchFile(runtimeFile, env = process.env) {
  const override = String(env.WSMC_CLI_LAUNCH_FILE || "").trim();
  if (override) return path.resolve(override);
  const base = runtimeFile ? path.resolve(runtimeFile) : resolveRuntimeFile(env);
  return path.join(path.dirname(base), CLI_LAUNCH_FILENAME);
}

export function readJsonSafe(filePath) {
  if (!filePath || !fs.existsSync(filePath)) return null;
  try {
    const raw = fs.readFileSync(filePath, "utf8");
    const obj = JSON.parse(raw);
    return obj && typeof obj === "object" ? obj : null;
  } catch {
    return null;
  }
}

export function readRuntimeState(runtimeFile, env = process.env) {
  const target = runtimeFile || resolveRuntimeFile(env);
  const obj = readJsonSafe(target);
  if (obj) return obj;
  // 若未传自定义路径且环境变量未显式指定，尝试临时子目录回退位置
  if (!runtimeFile && !String(env.WSMC_RUNTIME_FILE || "").trim()) {
    const fallback = path.join(os.tmpdir(), APP_DIR_NAME, RUNTIME_FILENAME);
    if (path.resolve(target) !== path.resolve(fallback)) {
      return readJsonSafe(fallback);
    }
  }
  return null;
}

export function readInstallState(installFile, runtimeFile, env = process.env) {
  const target = installFile || resolveInstallFile(runtimeFile, env);
  return readJsonSafe(target);
}

export function readCliLaunchState(launchFile, runtimeFile, env = process.env) {
  const target = launchFile || resolveCliLaunchFile(runtimeFile, env);
  return readJsonSafe(target);
}

export function writeCliLaunchState(filePath, payload) {
  if (!filePath || !payload || typeof payload !== "object") return false;
  const target = path.resolve(filePath);
  const tmp = `${target}.${process.pid}.${Date.now()}.${Math.random().toString(16).slice(2)}.tmp`;
  try {
    fs.mkdirSync(path.dirname(target), { recursive: true });
    fs.writeFileSync(tmp, JSON.stringify(payload, null, 2), "utf8");
    fs.renameSync(tmp, target);
    return true;
  } catch {
    return false;
  } finally {
    try {
      if (fs.existsSync(tmp)) fs.unlinkSync(tmp);
    } catch {
      // 忽略清理失败
    }
  }
}

export function clearCliLaunchState(launchFile, runtimeFile, env = process.env) {
  const target = launchFile || resolveCliLaunchFile(runtimeFile, env);
  if (!target) return false;
  try {
    if (fs.existsSync(target)) {
      fs.unlinkSync(target);
      return true;
    }
  } catch {
    // 忽略清理失败
  }
  return false;
}

export async function probeHealth(port, expectedInstanceId = null, timeoutMs = 1500) {
  const p = Number(port || 0);
  if (!Number.isInteger(p) || p <= 0 || p > 65535) return null;
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), Math.max(200, timeoutMs));
  try {
    const res = await fetch(`http://127.0.0.1:${p}/api/health`, {
      method: "GET",
      signal: ctrl.signal,
    });
    if (!res.ok) return null;
    const body = await res.json();
    if (!body || !body.ok || !body.data || typeof body.data !== "object") return null;
    if (expectedInstanceId && String(body.data.instance_id || "") !== String(expectedInstanceId)) {
      return null;
    }
    return { ...body.data, port: p };
  } catch {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

export async function discoverRunningBackend(runtimeFile, { timeoutMs = 1200, env = process.env } = {}) {
  const state = readRuntimeState(runtimeFile, env);
  if (!state) return null;
  const health = await probeHealth(state.port, state.instance_id || null, timeoutMs);
  if (!health) return null;
  return { ...state, ...health, port: Number(state.port) };
}

function defaultIsAdmin() {
  if (process.platform !== "win32") return false;
  try {
    const res = spawnSync("net", ["session"], { stdio: "ignore", windowsHide: true, timeout: 2500 });
    return res.status === 0;
  } catch {
    return false;
  }
}

function decodeXmlEntities(text) {
  return String(text || "")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"')
    .replace(/&apos;/g, "'")
    .replace(/&amp;/g, "&");
}

function stripOuterQuotes(text) {
  const s = String(text || "").trim();
  if (s.length >= 2 && s.startsWith('"') && s.endsWith('"')) {
    return s.slice(1, -1).trim();
  }
  return s;
}

const WIN_CODEPAGE_TO_ENCODING = {
  65001: "utf-8",
  1200: "utf-16le",
  1201: "utf-16be",
  936: "gb18030",
  54936: "gb18030",
  950: "big5",
  932: "shift_jis",
  949: "euc-kr",
  866: "ibm866",
  874: "windows-874",
  1250: "windows-1250",
  1251: "windows-1251",
  1252: "windows-1252",
  1253: "windows-1253",
  1254: "windows-1254",
  1255: "windows-1255",
  1256: "windows-1256",
  1257: "windows-1257",
  1258: "windows-1258",
};

let _cachedWinCodePages = null;

function detectWindowsCodePages() {
  if (_cachedWinCodePages) return _cachedWinCodePages;
  if (process.platform !== "win32") {
    _cachedWinCodePages = [];
    return _cachedWinCodePages;
  }
  const pages = [];
  for (const valName of ["OEMCP", "ACP"]) {
    try {
      const res = spawnSync(
        "reg",
        ["query", "HKLM\\SYSTEM\\CurrentControlSet\\Control\\Nls\\CodePage", "/v", valName],
        { encoding: "utf8", windowsHide: true, timeout: 1500 }
      );
      if (res.status === 0 && res.stdout) {
        const m = new RegExp(`${valName}\\s+REG_SZ\\s+(\\d+)`, "i").exec(res.stdout);
        if (m) {
          const cp = Number(m[1]);
          if (Number.isInteger(cp) && cp > 0 && !pages.includes(cp)) pages.push(cp);
        }
      }
    } catch {
      // ignore registry read failures
    }
  }
  _cachedWinCodePages = pages;
  return _cachedWinCodePages;
}

export function decodeConsoleXml(raw, { codePages } = {}) {
  if (raw == null) return "";
  if (typeof raw === "string") return raw.replace(/^\ufeff/, "").trim();
  if (!raw.length) return "";
  if (raw.length >= 2 && raw[0] === 0xff && raw[1] === 0xfe) {
    return raw.subarray(2).toString("utf16le").replace(/^\ufeff/, "").trim();
  }
  if (raw.length >= 2 && raw[0] === 0xfe && raw[1] === 0xff) {
    const swapped = Buffer.allocUnsafe(raw.length - 2);
    for (let i = 2; i + 1 < raw.length; i += 2) {
      swapped[i - 2] = raw[i + 1];
      swapped[i - 1] = raw[i];
    }
    return swapped.toString("utf16le").replace(/^\ufeff/, "").trim();
  }
  // 1) 优先严格 UTF-8（含通过 chcp 65001 源头强制 UTF-8 输出的场景）
  try {
    return new TextDecoder("utf-8", { fatal: true }).decode(raw).replace(/^\ufeff/, "").trim();
  } catch {
    // 非合法 UTF-8：按本机真实 Windows OEM/ANSI 代码页精准解码，不盲猜语言顺序
  }
  const cps = Array.isArray(codePages) ? codePages : detectWindowsCodePages();
  const seen = new Set();
  for (const cp of cps) {
    const enc = WIN_CODEPAGE_TO_ENCODING[Number(cp)];
    if (!enc || seen.has(enc)) continue;
    seen.add(enc);
    try {
      return new TextDecoder(enc, { fatal: true }).decode(raw).replace(/^\ufeff/, "").trim();
    } catch {
      // try next detected system code page
    }
  }
  return raw.toString("utf8").replace(/^\ufeff/, "").trim();
}

export function parseAutoStartTaskXml(xmlText, opts) {
  const text = decodeConsoleXml(xmlText, opts);
  const execMatch = /<Exec\b[^>]*>([\s\S]*?)<\/Exec>/i.exec(text);
  const execScope = execMatch ? execMatch[1] : text;
  const cmdMatch = /<Command\b[^>]*>([\s\S]*?)<\/Command>/i.exec(execScope);
  const argsMatch = /<Arguments\b[^>]*>([\s\S]*?)<\/Arguments>/i.exec(execScope);
  const settingsMatch = /<Settings\b[^>]*>([\s\S]*?)<\/Settings>/i.exec(text);
  const settingsScope = settingsMatch ? settingsMatch[1] : text;
  const enabledMatch = /<Enabled\b[^>]*>([\s\S]*?)<\/Enabled>/i.exec(settingsScope);
  const runLevelMatch = /<RunLevel\b[^>]*>([\s\S]*?)<\/RunLevel>/i.exec(text);

  const command = cmdMatch ? stripOuterQuotes(decodeXmlEntities(cmdMatch[1])) : "";
  const args = argsMatch ? decodeXmlEntities(argsMatch[1]).trim() : "";
  const enabledRaw = enabledMatch ? decodeXmlEntities(enabledMatch[1]).trim().toLowerCase() : "";
  const enabled = enabledRaw !== "false";
  const runLevel = runLevelMatch ? decodeXmlEntities(runLevelMatch[1]).trim() : "";

  return {
    installed: true,
    enabled,
    command,
    arguments: args,
    highestPrivileges: /^highestavailable$/i.test(runLevel),
  };
}

function normalizePathForCompare(p) {
  const cleaned = stripOuterQuotes(p);
  if (!cleaned) return "";
  return path.resolve(cleaned).toLowerCase();
}

export function isTaskMatchingLaunchCmd(taskInfo, launchCmd, { existsSync = fs.existsSync } = {}) {
  if (!taskInfo || !taskInfo.installed || !taskInfo.enabled) {
    return { ok: false, mismatch: false };
  }
  if (taskInfo.skipPathCheck === true) {
    return { ok: true, mismatch: false };
  }
  const regCmd = stripOuterQuotes(taskInfo.command);
  if (regCmd && !existsSync(regCmd)) {
    return { ok: false, mismatch: true, reason: "missing_target" };
  }
  if (Array.isArray(launchCmd) && launchCmd.length > 0) {
    const expExe = stripOuterQuotes(launchCmd[0]);
    if (!regCmd || normalizePathForCompare(regCmd) !== normalizePathForCompare(expExe)) {
      return { ok: false, mismatch: true, reason: "path_mismatch" };
    }
    if (launchCmd.length >= 2) {
      const expScript = normalizePathForCompare(launchCmd[1]);
      const regArgs = String(taskInfo.arguments || "").toLowerCase();
      if (!expScript || !regArgs.includes(expScript)) {
        return { ok: false, mismatch: true, reason: "path_mismatch" };
      }
    }
  }
  return { ok: true, mismatch: false };
}

function defaultInspectAutoStartTask() {
  if (process.platform !== "win32") {
    return { installed: false, enabled: false, command: "", arguments: "", highestPrivileges: false };
  }
  try {
    // 源头强制 UTF-8（chcp 65001），无损兼容任意语种与跨代码页 Unicode 路径；失败再回退直接调用 schtasks
    const cmdLine = `chcp 65001>nul & schtasks /Query /TN ${AUTO_START_TASK_NAME} /XML`;
    let res = spawnSync("cmd.exe", ["/d", "/c", cmdLine], {
      encoding: "buffer",
      windowsHide: true,
      timeout: 3000,
    });
    if (res.error) {
      res = spawnSync("schtasks", ["/Query", "/TN", AUTO_START_TASK_NAME, "/XML"], {
        encoding: "buffer",
        windowsHide: true,
        timeout: 3000,
      });
    }
    if (res.status !== 0) {
      return { installed: false, enabled: false, command: "", arguments: "", highestPrivileges: false };
    }
    const buf = res.stdout;
    if (!buf || !buf.length) {
      return { installed: true, enabled: true, command: "", arguments: "", highestPrivileges: false, skipPathCheck: true };
    }
    return parseAutoStartTaskXml(buf);
  } catch {
    return { installed: false, enabled: false, command: "", arguments: "", highestPrivileges: false };
  }
}

export function quoteWinArg(arg) {
  const s = String(arg ?? "");
  if (!s) return '""';
  if (!/[\s\t\n\v"]/.test(s)) return s;
  let out = '"';
  let backslashes = 0;
  for (let i = 0; i < s.length; i += 1) {
    const ch = s[i];
    if (ch === "\\") {
      backslashes += 1;
    } else if (ch === '"') {
      out += "\\".repeat(backslashes * 2 + 1) + '"';
      backslashes = 0;
    } else {
      if (backslashes > 0) {
        out += "\\".repeat(backslashes);
        backslashes = 0;
      }
      out += ch;
    }
  }
  if (backslashes > 0) {
    out += "\\".repeat(backslashes * 2);
  }
  out += '"';
  return out;
}

function defaultRunAutoStartTask() {
  if (process.platform !== "win32") return false;
  try {
    const res = spawnSync("schtasks", ["/Run", "/TN", AUTO_START_TASK_NAME], {
      stdio: "ignore",
      windowsHide: true,
      timeout: 4000,
    });
    return res.status === 0;
  } catch {
    return false;
  }
}

function defaultSpawnDetached(cmdParts, env = process.env) {
  const [exe, ...args] = cmdParts;
  const child = spawn(exe, [...args, "--backend"], {
    detached: true,
    stdio: "ignore",
    windowsHide: true,
    env,
  });
  child.unref();
}

function defaultSpawnBreakaway(cmdParts, env = process.env) {
  const [exe, ...args] = cmdParts;
  const child = spawn(exe, [...args, "--backend", "--breakaway"], {
    detached: true,
    stdio: "ignore",
    windowsHide: true,
    env,
  });
  child.unref();
}

function defaultSpawnElevated(cmdParts, lang = "zh") {
  const [exe, ...rest] = cmdParts;
  const res = spawnSync(exe, [...rest, "--elevate-backend"], {
    stdio: "ignore",
    windowsHide: true,
    timeout: 65000,
  });
  if (res.error || res.status !== 0) {
    const msg =
      lang === "en"
        ? "UAC elevation request was cancelled or failed; cannot start administrator backend."
        : "UAC 提权请求被取消或失败，无法启动管理员权限后台。";
    throw new DiscoverError("ELEVATION_CANCELLED", msg);
  }
}

export function resolveLaunchCommand({ exeOverride = "", runtimeFile, installFile, lang = "zh", env = process.env } = {}) {
  const explicit = String(exeOverride || env.WSMC_EXE || "").trim();
  if (explicit) {
    const resolved = path.resolve(explicit);
    if (!fs.existsSync(resolved)) {
      const msg =
        lang === "en"
          ? `Specified executable path does not exist: ${resolved}`
          : `显式指定的程序路径不存在: ${resolved}`;
      throw new DiscoverError("EXE_NOT_FOUND", msg);
    }
    if (resolved.toLowerCase().endsWith(".py")) {
      const py = String(env.WSMC_PYTHON || "python").trim();
      return [py, resolved];
    }
    return [resolved];
  }

  const install = readInstallState(installFile, runtimeFile, env);
  if (install) {
    if (Array.isArray(install.launch_cmd) && install.launch_cmd.length > 0) {
      const first = String(install.launch_cmd[0] || "");
      const second = install.launch_cmd[1] ? String(install.launch_cmd[1]) : "";
      if (first && fs.existsSync(first) && (!second || fs.existsSync(second))) {
        return install.launch_cmd.map(String);
      }
    }
    if (typeof install.exe_path === "string" && fs.existsSync(install.exe_path)) {
      return [install.exe_path];
    }
  }

  const runtime = readRuntimeState(runtimeFile, env);
  if (runtime && typeof runtime.exe_path === "string" && fs.existsSync(runtime.exe_path)) {
    return [runtime.exe_path];
  }

  return null;
}

async function waitForBackend(runtimeFile, { requireAdmin = false, previousInstanceId = "", timeoutMs = 10000, env = process.env } = {}) {
  const deadline = Date.now() + Math.max(1000, timeoutMs);
  while (Date.now() < deadline) {
    const found = await discoverRunningBackend(runtimeFile, { timeoutMs: 800, env });
    if (found) {
      const changedOrFresh = !previousInstanceId || found.instance_id !== previousInstanceId;
      if ((!requireAdmin || found.admin) && changedOrFresh) {
        return found;
      }
    }
    await new Promise((r) => setTimeout(r, 120));
  }
  return null;
}

function formatLocalTimestamp(ms) {
  const n = Number(ms);
  if (!Number.isFinite(n) || n <= 0) return "";
  const d = new Date(n);
  if (Number.isNaN(d.getTime())) return "";
  const pad = (v) => String(v).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function buildHostKillMessage({
  lang = "zh",
  taskPathMismatch = false,
  launchedAtMs = 0,
  elapsedMs = 0,
  windowMs = DEFAULT_KILL_DETECT_WINDOW_MS,
} = {}) {
  const whenLocal = formatLocalTimestamp(launchedAtMs);
  const elapsedSec = Math.max(0, Math.round(Number(elapsedMs || 0) / 1000));
  const retrySec = Math.max(1, Math.ceil(Math.max(0, Number(windowMs || DEFAULT_KILL_DETECT_WINDOW_MS) - Number(elapsedMs || 0)) / 1000));
  if (lang === "en") {
    const whenPart = whenLocal
      ? `at ${whenLocal} (${elapsedSec}s ago)`
      : `${elapsedSec}s ago`;
    let msg =
      `The WhoShitsOnMyC background service launched by the previous command ${whenPart} was terminated by the current terminal environment after that command exited. ` +
      `Automatic re-launch is paused for ~${retrySec}s to avoid repeated safety confirmation popups. ` +
      "Please double-click WhoShitsOnMyC on your desktop once (closing the main window keeps it running in the system tray), or enable Auto-start in Settings, then continue.";
    if (taskPathMismatch) {
      msg += " Note: the registered Auto-start scheduled task points to an outdated path; please update it in Settings.";
    }
    return msg;
  }
  const whenPart = whenLocal
    ? `于 ${whenLocal}（约 ${elapsedSec} 秒前）`
    : `（约 ${elapsedSec} 秒前）`;
  let msg =
    `上次${whenPart}由命令行自动拉起的 WhoShitsOnMyC 后台在命令结束后被当前终端环境强制终止，已暂停自动重拉以避免反复弹出数据安全确认窗（约 ${retrySec} 秒后自动解除）。` +
    "请先在桌面手动双击打开一次 WhoShitsOnMyC（关闭主窗口缩到系统托盘即可），或在设置中开启“开机自动启动”后再继续。";
  if (taskPathMismatch) {
    msg += " 另外检测到已登记的开机自动启动任务路径已过期，请同步在设置中更新路径。";
  }
  return msg;
}

/**
 * 发现并按需拉起唯一后端。
 */
export async function ensureBackend({
  runtimeFile,
  installFile,
  cliLaunchFile,
  exeOverride = "",
  autoStart = true,
  requireAdmin = false,
  lang = "zh",
  killDetectWindowMs = DEFAULT_KILL_DETECT_WINDOW_MS,
  timeoutMs = 10000,
  env = process.env,
  hooks = {},
} = {}) {
  // 保留调用方原始 runtimeFile（未传时不预先填充默认路径），避免遮蔽 readRuntimeState 的临时目录回退逻辑
  const instPath = installFile || resolveInstallFile(runtimeFile, env);
  const launchPath = cliLaunchFile || resolveCliLaunchFile(runtimeFile, env);

  const isAdmin = hooks.isAdmin || defaultIsAdmin;
  const runTask = hooks.runAutoStartTask || defaultRunAutoStartTask;
  const spawnElevated = hooks.spawnElevated || defaultSpawnElevated;
  const existsSync = hooks.existsSync || fs.existsSync;
  const nowFn = hooks.now || Date.now;

  const existing = await discoverRunningBackend(runtimeFile, { timeoutMs: 1200, env });
  if (existing && (!requireAdmin || existing.admin)) {
    clearCliLaunchState(launchPath, runtimeFile, env);
    return existing;
  }

  // 若旧普通权限后台正在执行长任务，拒绝无谓触发计划任务或弹 UAC 提权
  if (existing && requireAdmin && !existing.admin && existing.busy) {
    const msg =
      lang === "en"
        ? "A non-administrator backend task is currently running and cannot elevate immediately. Wait for it to finish or run 'wsmc cancel'."
        : "当前普通权限后台正在执行任务，无法立刻提权交接。请等待任务完成或先执行 wsmc cancel。";
    throw new DiscoverError("BUSY", msg);
  }

  if (!autoStart) {
    if (existing && requireAdmin && !existing.admin) {
      const msg =
        lang === "en"
          ? "The running backend does not have administrator privileges required for this command. Remove --no-start or pass --elevate to elevate."
          : "当前运行中的后台为普通权限，本次操作需要管理员权限。可移除 --no-start 或带 --elevate 提权接管。";
      throw new DiscoverError("ADMIN_REQUIRED", msg);
    }
    const msg =
      lang === "en"
        ? "WhoShitsOnMyC backend is not running (--no-start prevented auto-launch). Remove --no-start to launch it automatically."
        : "WhoShitsOnMyC 后台服务当前未运行（因指定了 --no-start 未自动启动）。移除 --no-start 再次执行任意命令即可自动拉起后台。";
    throw new DiscoverError("BACKEND_OFFLINE", msg);
  }

  // 1) 预解析目标启动命令与开机计划任务状态，并比对路径一致性
  const explicitExe = String(exeOverride || env.WSMC_EXE || "").trim();
  const launchCmd = resolveLaunchCommand({
    exeOverride,
    runtimeFile,
    installFile: instPath,
    lang,
    env,
  });

  let taskInfo;
  if (typeof hooks.inspectAutoStartTask === "function") {
    taskInfo = hooks.inspectAutoStartTask();
  } else if (typeof hooks.hasAutoStartTask === "function") {
    const has = Boolean(hooks.hasAutoStartTask());
    taskInfo = { installed: has, enabled: has, command: "", arguments: "", highestPrivileges: has, skipPathCheck: true };
  } else {
    taskInfo = defaultInspectAutoStartTask();
  }
  const taskMatch = isTaskMatchingLaunchCmd(taskInfo, launchCmd, { existsSync });
  const taskUsable = Boolean(taskMatch.ok);
  const taskPathMismatch = Boolean(taskMatch.mismatch);

  // 2) 短时间窗强杀检测熔断：刚由 CLI 自动拉起且正常退出未删的 runtime.json 仍残留，说明被终端宿主强杀
  if (!existing) {
    const staleRuntime = readRuntimeState(runtimeFile, env);
    const lastLaunch = readCliLaunchState(launchPath, runtimeFile, env);
    if (lastLaunch) {
      const winMs = Number(killDetectWindowMs || DEFAULT_KILL_DETECT_WINDOW_MS);
      const launchedAtMs = Number(lastLaunch.launched_at || 0);
      const elapsedMs = Number(nowFn()) - launchedAtMs;
      const inWindow = launchedAtMs > 0 && elapsedMs >= 0 && elapsedMs <= winMs;
      const sameInst = Boolean(
        staleRuntime &&
          staleRuntime.instance_id &&
          lastLaunch.instance_id &&
          String(lastLaunch.instance_id) === String(staleRuntime.instance_id)
      );
      if (!sameInst || !inWindow) {
        // 已超时、runtime.json 已正常退出删除或实例已变更：主动清理过期 cli-launch.json，避免陈旧残留干扰
        clearCliLaunchState(launchPath, runtimeFile, env);
      } else {
        const canRecoverViaNewTask = lastLaunch.method !== "task" && taskUsable;
        if (!explicitExe && !canRecoverViaNewTask) {
          const retryAfterMs = Math.max(0, winMs - elapsedMs);
          throw new DiscoverError(
            "BACKEND_KILLED_BY_HOST",
            buildHostKillMessage({
              lang,
              taskPathMismatch,
              launchedAtMs,
              elapsedMs,
              windowMs: winMs,
            }),
            {
              instance_id: String(lastLaunch.instance_id),
              pid: staleRuntime.pid ?? lastLaunch.pid ?? null,
              method: String(lastLaunch.method || ""),
              launched_at: launchedAtMs,
              launched_at_iso: new Date(launchedAtMs).toISOString(),
              launched_at_local: formatLocalTimestamp(launchedAtMs),
              elapsed_ms: elapsedMs,
              window_ms: winMs,
              retry_after_ms: retryAfterMs,
              task_path_mismatch: taskPathMismatch,
            }
          );
        }
      }
    }
  }

  const prevId = existing ? String(existing.instance_id || "") : "";
  const termAdmin = Boolean(isAdmin());
  let launchMethod = "";
  let started = null;

  // 3-1) 已开启开机自启且路径一致时，无论当前终端是否为管理员，一律优先走系统任务计划唤起
  if (taskUsable) {
    if (runTask()) {
      const ready = await waitForBackend(runtimeFile, {
        requireAdmin: false,
        previousInstanceId: prevId,
        timeoutMs,
        env,
      });
      if (ready && (!requireAdmin || ready.admin)) {
        launchMethod = "task";
        started = ready;
      }
    }
  }

  if (!started) {
    if (!launchCmd) {
      const msg =
        lang === "en"
          ? "WhoShitsOnMyC executable was not found. Download the portable single-file release from https://github.com/Kami958/WhoShitsonMyC/releases, launch it once, or pass --exe <path>."
          : "未找到 WhoShitsOnMyC 软件本体。若尚未下载，请前往 https://github.com/Kami958/WhoShitsonMyC/releases 获取免安装便携单文件；已有主程序请先运行一次，或通过 --exe <路径> / 环境变量 WSMC_EXE 指定程序路径。";
      throw new DiscoverError("EXE_NOT_FOUND", msg);
    }

    if (!requireAdmin) {
      // 3-2) 未开自启 + 无需管理员：默认直接由主程序内部原生 Breakaway / 桌面 COM 脱离启动
      if (typeof hooks.spawnViaExplorer === "function") {
        const okExp = hooks.spawnViaExplorer(launchCmd, env);
        if (okExp !== false) {
          launchMethod = "explorer";
        } else if (typeof hooks.spawnBreakaway === "function") {
          hooks.spawnBreakaway(launchCmd, env);
          launchMethod = "breakaway";
        } else if (typeof hooks.spawnDetached === "function") {
          hooks.spawnDetached(launchCmd, env);
          launchMethod = "detached";
        } else {
          defaultSpawnBreakaway(launchCmd, env);
          launchMethod = "breakaway";
        }
      } else if (typeof hooks.spawnBreakaway === "function") {
        hooks.spawnBreakaway(launchCmd, env);
        launchMethod = "breakaway";
      } else if (typeof hooks.spawnDetached === "function") {
        hooks.spawnDetached(launchCmd, env);
        launchMethod = "detached";
      } else {
        defaultSpawnBreakaway(launchCmd, env);
        launchMethod = "breakaway";
      }
    } else if (!termAdmin) {
      // 3-3A) 未开自启 + 需要管理员 + 普通终端：UAC 提权由系统拉起（天然脱离）
      spawnElevated(launchCmd, lang);
      launchMethod = "elevated";
    } else {
      // 3-3B) 未开自启 + 需要管理员 + 管理员终端：走原生作业对象脱离标记拉起
      if (typeof hooks.spawnBreakaway === "function") {
        hooks.spawnBreakaway(launchCmd, env);
        launchMethod = "breakaway";
      } else if (typeof hooks.spawnDetached === "function") {
        hooks.spawnDetached(launchCmd, env);
        launchMethod = "detached";
      } else {
        defaultSpawnBreakaway(launchCmd, env);
        launchMethod = "breakaway";
      }
    }

    started = await waitForBackend(runtimeFile, {
      requireAdmin,
      previousInstanceId: prevId,
      timeoutMs,
      env,
    });
  }

  if (!started) {
    const msg =
      lang === "en"
        ? (requireAdmin
            ? "Timed out waiting for administrator backend to start or take over."
            : "Timed out waiting for WhoShitsOnMyC backend to start.")
        : (requireAdmin
            ? "等待管理员权限后台启动或接管超时，请检查是否有 UAC 弹窗未确认或后台正忙。"
            : "等待 WhoShitsOnMyC 后台启动超时。");
    throw new DiscoverError("START_TIMEOUT", msg);
  }

  writeCliLaunchState(launchPath, {
    instance_id: String(started.instance_id || ""),
    pid: started.pid ?? null,
    port: started.port,
    launched_at: Number(nowFn()),
    method: launchMethod,
    exe_path: String(started.exe_path || (launchCmd ? launchCmd[0] : "")),
    admin: Boolean(started.admin),
  });

  if (taskPathMismatch && launchMethod !== "task") {
    return { ...started, task_path_mismatch: true };
  }
  return started;
}
