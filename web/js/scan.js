/* 扫描流程与 Python 事件 */
"use strict";

// ---- 扫描流程 ----

async function startScanForPath(targetPath) {
  const path = String(targetPath || "").trim();
  if (!path) return;
  // 尽量用最新 is_admin / use_mft，避免启动后权限状态陈旧
  try {
    const s = await state.api.get_settings();
    if (s) state._settings = Object.assign(state._settings || {}, s);
  } catch (_) {
    /* 仍用缓存 */
  }
  showScanOverlay(path);
  const mftOn = !!(state._settings && state._settings.use_mft);
  const isAdmin = !!(state._settings && state._settings.is_admin);
  if (mftOn && isDriveRootPath(path) && !isAdmin) {
    toastWarn(t("scanMftFallbackNonAdmin"));
  }
  const started = await state.api.start_scan(path);
  if (started && started.error) {
    hideScanOverlay();
    toast(started.error, true);
  }
}

async function newScan() {
  const res = await state.api.choose_folder({ title: t("pathPickerScanTitle") });
  if (res && res.error) {
    toast(res.error, true);
    return;
  }
  if (!res || !res.path) return;
  await startScanForPath(res.path);
}

/** 扫描墙钟：仅 UI 用，非开发分段计时。 */
let _scanTimer = null;
let _scanT0 = 0;
/**
 * 进度 UI 合并：Python 桥只写缓冲，rAF 再刷 DOM。
 * 文件数跟帧刷新；路径单独 ~280ms 节流，避免长路径 split/排版卡顿。
 */
let _scanProg = {
  files: 0,
  current: "",
  dirty: false,
  raf: 0,
  lastPath: "",
  pathTimer: 0,
};
const _SCAN_PATH_MIN_MS = 280;
let _scanPathLastMs = 0;

function formatElapsed(sec) {
  sec = Math.max(0, Math.floor(sec));
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  if (m >= 60) {
    const h = Math.floor(m / 60);
    const mm = m % 60;
    return `${h}:${String(mm).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  }
  return `${m}:${String(s).padStart(2, "0")}`;
}

/**
 * 长路径显示：优先保留尾部（文件/末级目录名），前面用 … 省略。
 * 例如 …\\Users\\name\\file.md，而不是只露出中间一段。
 */
function formatPathKeepEnd(path, maxLen) {
  const s = String(path || "");
  const limit = maxLen || 52;
  if (s.length <= limit) return s;
  const sep = s.indexOf("\\") >= 0 ? "\\" : "/";
  const parts = s.split(/[/\\]+/).filter((p) => p !== "");
  if (parts.length === 0) return s.slice(0, limit - 1) + "…";
  // 从末段往前拼，直到放不下
  let tail = parts[parts.length - 1];
  for (let i = parts.length - 2; i >= 0; i--) {
    const next = parts[i] + sep + tail;
    // 预留 "…" + sep
    if (next.length + 2 > limit) break;
    tail = next;
  }
  // 末段本身就超长：保留末尾字符
  if (tail.length + 1 > limit) {
    return "…" + tail.slice(-(limit - 1));
  }
  return "…" + sep + tail;
}

function applyScanPath(path, force) {
  const el = $("#scanCurrent");
  if (!el) return;
  const full = String(path || "");
  if (!force && full === _scanProg.lastPath) return;
  const now = performance.now();
  if (!force && now - _scanPathLastMs < _SCAN_PATH_MIN_MS) {
    // 路径变化太快：悬停仍看最新，正文延后刷新
    el.title = full;
    if (!_scanProg.pathTimer) {
      const wait = Math.max(16, _SCAN_PATH_MIN_MS - (now - _scanPathLastMs));
      _scanProg.pathTimer = setTimeout(() => {
        _scanProg.pathTimer = 0;
        applyScanPath(_scanProg.current, false);
      }, wait);
    }
    return;
  }
  _scanPathLastMs = now;
  _scanProg.lastPath = full;
  el.title = full;
  el.textContent = formatPathKeepEnd(full, 52);
}

function flushScanProgress(forcePath) {
  _scanProg.raf = 0;
  if (!_scanProg.dirty && !forcePath) return;
  _scanProg.dirty = false;
  const filesEl = $("#scanFiles");
  if (filesEl) {
    filesEl.textContent = t(
      "scannedFiles",
      Number(_scanProg.files || 0).toLocaleString()
    );
  }
  applyScanPath(_scanProg.current, !!forcePath);
}

function queueScanProgress(files, current) {
  if (files != null && files !== "") _scanProg.files = files;
  if (current != null) _scanProg.current = current;
  _scanProg.dirty = true;
  if (!_scanProg.raf) {
    _scanProg.raf = requestAnimationFrame(() => flushScanProgress(false));
  }
}

function tickScanElapsed() {
  const el = $("#scanElapsed");
  if (!el || !_scanT0) return;
  const sec = (performance.now() - _scanT0) / 1000;
  el.textContent = t("scanElapsed", formatElapsed(sec));
}

/** 是否像 Windows 盘符根（C:\\ / C:/），用于扫描遮罩常驻 MFT 提示。 */
function isDriveRootPath(path) {
  const s = String(path || "").trim().replace(/\//g, "\\");
  return /^[A-Za-z]:\\?$/.test(s);
}

/**
 * 扫描遮罩模式提示。
 * @param {false|"mft"|"non-mft"|"fallback"} mode
 *   false 隐藏；mft 将读 MFT；non-mft / fallback 非 MFT 扫描（黄色提示）
 */
function setScanModeHint(mode) {
  const el = $("#scanModeHint");
  if (!el) return;
  if (mode === "mft") {
    el.classList.remove("is-warn");
    el.textContent = t("scanMftModeHint");
    el.classList.remove("hidden");
  } else if (mode === "non-mft" || mode === "fallback") {
    el.classList.add("is-warn");
    el.textContent = t("scanNonMftHint");
    el.classList.remove("hidden");
  } else {
    el.classList.remove("is-warn");
    el.textContent = "";
    el.classList.add("hidden");
  }
}

function formatScanDoneToast(payload) {
  const p = payload || {};
  const tm = p.timings;
  const totalSec = tm && typeof tm === "object" && tm.total_s != null ? tm.total_s : p.elapsed_s;
  const elapsedTxt = fmtElapsed(totalSec);
  return elapsedTxt ? t("scanDoneWithTime", elapsedTxt) : t("scanDone");
}

let _schedCountdownTimer = null;
let _schedCountdownToastEl = null;

function clearScheduleCountdownToast() {
  if (_schedCountdownTimer) {
    clearInterval(_schedCountdownTimer);
    _schedCountdownTimer = null;
  }
  if (_schedCountdownToastEl) {
    if (typeof _dismissToast === "function") _dismissToast(_schedCountdownToastEl);
    _schedCountdownToastEl = null;
  }
}

function startScheduleCountdownToast(payloadOrSeconds) {
  clearScheduleCountdownToast();
  const isObj = payloadOrSeconds && typeof payloadOrSeconds === "object";
  let rem = Math.max(1, Math.round(Number(isObj ? payloadOrSeconds.seconds : payloadOrSeconds) || 10));
  const root = isObj ? String(payloadOrSeconds.root || payloadOrSeconds.path || "").trim() : "";
  const fmtMsg = (sec) => (root ? t("schedCountdownToastWithPath", sec, root) : t("schedCountdownToast", sec));
  const el = toast(fmtMsg(rem), "warn", {
    noHoverPause: true,
    durationMs: rem * 1000 + 300,
  });
  _schedCountdownToastEl = el;
  _schedCountdownTimer = setInterval(() => {
    rem -= 1;
    if (rem <= 0 || !el || !el.isConnected) {
      clearScheduleCountdownToast();
      return;
    }
    const textEl = el.querySelector(".toast-text");
    if (textEl) textEl.textContent = fmtMsg(rem);
  }, 1000);
}

function showScanOverlay(root, opts) {
  clearScheduleCountdownToast();
  if (_scanProg.pathTimer) {
    clearTimeout(_scanProg.pathTimer);
  }
  if (_scanProg.raf) {
    cancelAnimationFrame(_scanProg.raf);
  }
  _scanProg = {
    files: 0,
    current: root || "",
    dirty: false,
    raf: 0,
    lastPath: "",
    pathTimer: 0,
  };
  _scanPathLastMs = 0;
  const titleEl = $("#scanOverlay .scan-title");
  if (titleEl) {
    titleEl.textContent =
      opts && opts.scheduled ? t("scanTitleScheduled") : t("scanning");
  }
  $("#scanFiles").textContent = t("scannedFiles", 0);
  $("#scanElapsed").textContent = t("scanElapsedInit");
  // 仅当「开启 MFT + 盘符根 + 管理员」时先显示 MFT 提示，其余一律给黄色「非MFT扫描」提示
  if (opts && opts.scanMode === "walk") {
    setScanModeHint("non-mft");
  } else if (opts && opts.scanMode === "mft") {
    setScanModeHint("mft");
  } else if (root) {
    const mftOn = !!(state._settings && state._settings.use_mft);
    const isRoot = isDriveRootPath(root);
    const isAdmin = !!(state._settings && state._settings.is_admin);
    setScanModeHint(mftOn && isRoot && isAdmin ? "mft" : "non-mft");
  } else {
    setScanModeHint(false);
  }
  applyScanPath(root, true);
  _scanT0 = performance.now();
  if (_scanTimer) clearInterval(_scanTimer);
  _scanTimer = setInterval(tickScanElapsed, 250);
  tickScanElapsed();
  $("#scanOverlay").classList.remove("hidden");
}
function hideScanOverlay() {
  $("#scanOverlay").classList.add("hidden");
  setScanModeHint(false);
  if (_scanTimer) {
    clearInterval(_scanTimer);
    _scanTimer = null;
  }
  _scanT0 = 0;
  if (_scanProg.raf) {
    cancelAnimationFrame(_scanProg.raf);
    _scanProg.raf = 0;
  }
  if (_scanProg.pathTimer) {
    clearTimeout(_scanProg.pathTimer);
    _scanProg.pathTimer = 0;
  }
  _scanProg.dirty = false;
}

/** 处理来自 Python 的事件推送。 */
function onPyEvent(event, payload) {
  switch (event) {
    case "update-available":
      markUpdateAvailable();
      break;
    case "confirm-close-window":
      if (typeof openCloseChoiceDialog === "function") openCloseChoiceDialog();
      break;
    case "close-exit-busy":
      toastWarn(t("closeExitBusyWarn"));
      break;
    case "state-snapshot": {
      const active = payload && payload.active_task;
      if (active && active.kind === "scan") {
        const prog = active.progress || {};
        const ov = $("#scanOverlay");
        if (ov && ov.classList.contains("hidden")) {
          showScanOverlay(
            prog.root || prog.current || "",
            { scheduled: active.source === "schedule", scanMode: prog.scan_mode || "" }
          );
        }
        if (prog.scan_mode === "walk") setScanModeHint("non-mft");
        else if (prog.scan_mode === "mft") setScanModeHint("mft");
        if (active.progress) {
          queueScanProgress(prog.files, prog.current);
        }
      }
      if (payload && payload.pending_ask && typeof onMigrateDirAsk === "function") {
        onMigrateDirAsk(payload.pending_ask);
      }
      if (payload && "active_compare" in payload) {
        state._initialActiveCompare = payload.active_compare || null;
      }
      if (typeof onDeleteBatchTaskEvent === "function") {
        onDeleteBatchTaskEvent("state-snapshot", payload);
      }
      break;
    }
    case "task-failed":
    case "task-cancelled":
    case "backend-shutdown":
      if (typeof onDeleteBatchTaskEvent === "function") {
        onDeleteBatchTaskEvent(event, payload);
      }
      break;
    case "task-started":
      if (payload && payload.kind === "scan") {
        const ov = $("#scanOverlay");
        if (ov && ov.classList.contains("hidden")) {
          showScanOverlay("", { scheduled: payload.source === "schedule" });
        } else if (payload.source === "schedule") {
          const titleEl = $("#scanOverlay .scan-title");
          if (titleEl) titleEl.textContent = t("scanTitleScheduled");
        }
      }
      break;
    case "schedule-countdown":
      startScheduleCountdownToast(payload);
      break;
    case "compare-changed":
      if (payload && payload.old_path && payload.new_path) {
        state._initialActiveCompare = payload;
      }
      if (payload && payload.source && payload.source !== "gui") {
        const riskDlg = $("#safetyRiskDialog");
        const syncDlg = $("#compareSyncDialog");
        if ((riskDlg && riskDlg.open) || (syncDlg && syncDlg.open)) {
          break;
        }
        if (typeof syncCompareFromBackend === "function") {
          syncCompareFromBackend(payload, { toastText: t("compareUpdatedByCli") });
        } else if (payload.old_path && payload.new_path) {
          toast(t("compareUpdatedByCli"));
          if (typeof clearPendingList === "function") clearPendingList();
          state.oldPath = payload.old_path;
          state.newPath = payload.new_path;
          if (typeof updatePickers === "function") updatePickers();
          if (typeof renderSnapshotList === "function") renderSnapshotList();
          if (typeof doCompare === "function") doCompare();
        }
      }
      break;
    case "compare-closed":
      state._initialActiveCompare = null;
      break;
    case "paths-deleted":
      if (
        payload &&
        Array.isArray(payload.rel_paths) &&
        typeof markSessionDeletedBatch === "function"
      ) {
        markSessionDeletedBatch(payload.root, payload.rel_paths, !!payload.permanent);
      }
      break;
    case "scan-progress":
      clearScheduleCountdownToast();
      if (payload && payload.scan_mode === "walk") setScanModeHint("non-mft");
      else if (payload && payload.scan_mode === "mft") setScanModeHint("mft");
      // 只入队；DOM 在 rAF 合并刷新，避免频繁排版卡 UI
      queueScanProgress(payload.files, payload.current);
      break;
    case "scan-done":
      clearScheduleCountdownToast();
      flushScanProgress(true);
      hideScanOverlay();
      {
        if (payload && payload.warning) toastWarn(payload.warning);
        toast(formatScanDoneToast(payload));
      }
      loadSnapshots().then(() => {
        const path = payload.snapshot && payload.snapshot.path;
        // 新快照自动选作「当前」，方便紧接着对比。
        if (path) selectSnapshot("new", path);
        // 侧栏对应项缓慢闪烁约 3 秒，提示刚生成的记录
        if (path) flashSnapshot(path, 3000);
      });
      break;
    case "scan-cancelled":
      clearScheduleCountdownToast();
      hideScanOverlay();
      toast(t("scanCancelled"));
      break;
    case "scan-error":
      clearScheduleCountdownToast();
      hideScanOverlay();
      toast(t("scanError", payload.message), true);
      break;
    case "migrate-progress": {
      const ov = $("#migrateOverlay");
      if (ov && ov.classList.contains("hidden")) showMigrateOverlay();
      updateMigrateProgress(payload);
      break;
    }
    case "migrate-done":
      // 遮罩与完成 toast 由 applySettingsAndClose / settings-applied 统一处理
      break;
    case "migrate-dir-progress":
      if (typeof onMigrateDirProgress === "function") onMigrateDirProgress(payload);
      break;
    case "migrate-dir-ask":
      if (typeof onMigrateDirAsk === "function") onMigrateDirAsk(payload);
      break;
    case "migrate-dir-done":
      if (typeof onMigrateDirDone === "function") onMigrateDirDone(payload);
      break;
    case "migrate-dir-restore-progress":
      if (typeof onRestoreDirProgress === "function") onRestoreDirProgress(payload);
      break;
    // 删除途中后端的逐项进度（仅彻底删除有，回收站是系统一次调用）
    case "delete-progress":
      if (typeof onDeleteProgress === "function") onDeleteProgress(payload);
      break;
    case "delete-done":
      if (typeof onDeleteBatchDone === "function") onDeleteBatchDone(payload);
      break;
    case "link-backup-progress":
      if (typeof onLinkBackupProgress === "function") onLinkBackupProgress(payload);
      break;
    case "link-backup-done":
      if (typeof onLinkBackupDone === "function") onLinkBackupDone(payload);
      break;
    case "migrate-dir-restore-done":
      if (typeof onRestoreDirDone === "function") onRestoreDirDone(payload);
      break;
    // 反查跑完：后端已写好历史，刷新历史列表并兜底刷新反查结果
    case "link-find-done":
      if (typeof refreshMigrationHistory === "function") refreshMigrationHistory();
      if (typeof pollLinkFindOnce === "function" && typeof _linkFind === "object" && _linkFind && _linkFind.running) {
        pollLinkFindOnce();
      }
      break;
    case "settings-applied":
      if (payload && typeof payload === "object" && typeof state === "object" && state) {
        const synced = {};
        if (payload.path_picker_mode) synced.path_picker_mode = payload.path_picker_mode;
        for (const k of ["cli_auto_approve_danger", "ai_gui_allow_danger", "safety_risk_prompt"]) {
          if (typeof payload[k] === "boolean") synced[k] = payload[k];
        }
        if (Object.keys(synced).length > 0) {
          state._settings = Object.assign(state._settings || {}, synced);
        }
      }
      // Promise 等待方在 applySettingsAndClose 里处理
      break;
    case "search-preheat":
      // 打开搜索框时内存索引预热进度（started / ready / failed）
      if (typeof onSearchPreheatEvent === "function") onSearchPreheatEvent(payload);
      break;
  }
}
if (window.wsmcEvents && typeof window.wsmcEvents.on === "function") {
  window.wsmcEvents.on(onPyEvent);
} else {
  window.__onPyEvent = onPyEvent;
}
