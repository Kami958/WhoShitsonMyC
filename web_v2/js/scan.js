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

/** Motion Prompt #068 + #070：更新扫描三步进度条与完成态蓝圆打勾闭环（单调不回退）。 */
let _scanDoneHideTimer = 0;
let _scanMaxStep = 0;

function resolveScanStepIndex(payload) {
  if (!payload || typeof payload !== "object") return 0;
  const stg = String(payload.stage || payload.phase || "").trim().toLowerCase();
  if (stg) {
    if (stg === "save" || stg.includes("save") || stg.includes("compress") || stg.includes("index") || stg.includes("finalize")) {
      return 2;
    }
    if (stg === "build" || stg.includes("build") || stg.includes("tree") || stg.includes("aggregate")) {
      return 1;
    }
    if (stg === "read" || stg.includes("read") || stg.includes("parse") || stg.includes("walk") || stg.includes("scan")) {
      return 0;
    }
  }
  const cur = String(payload.current || "").trim();
  if (!cur) return 0;
  const curLow = cur.toLowerCase();
  const mode = String(payload.scan_mode || "").trim().toLowerCase();

  // 无 stage 兜底时仅认可精确系统状态文案，绝不对普通路径做裸子串撞词匹配
  if (
    cur === "正在建立索引" ||
    curLow === "building index" ||
    cur === "正在保存快照" ||
    curLow === "saving snapshot" ||
    cur === "正在压缩快照" ||
    curLow === "compressing snapshot"
  ) {
    return 2;
  }
  if (cur === "正在汇总目录" || curLow === "aggregating folders") {
    return 1;
  }

  // 仅当未显式标为 walk 且具备 MFT： / MFT: 前缀时，解析 MFT 固定阶段文案
  if (mode !== "walk" && (cur.startsWith("MFT：") || curLow.startsWith("mft:"))) {
    const body = cur.slice(4).trim();
    const bodyLow = body.toLowerCase();
    if (
      body === "建立索引" ||
      body === "完成" ||
      bodyLow === "building index" ||
      bodyLow === "done"
    ) {
      return 2;
    }
    if (
      body === "构建目录树" ||
      body.startsWith("构建并写入") ||
      bodyLow === "building tree" ||
      bodyLow.startsWith("building & writing")
    ) {
      return 1;
    }
    return 0;
  }
  return 0;
}

function applyScanStepFromProgress(payload) {
  if (!payload) return;
  const next = resolveScanStepIndex(payload);
  if (next > _scanMaxStep) _scanMaxStep = next;
  setScanStepUI(_scanMaxStep, false);
}

function setScanStepUI(stepIdx, allDone) {
  const visual = $("#scanVisual");
  if (visual) visual.classList.toggle("is-done", !!allDone);
  const fill = $("#scanStepsFill");
  if (fill) {
    fill.style.width = allDone ? "100%" : (stepIdx <= 0 ? "0%" : (stepIdx === 1 ? "50%" : "100%"));
  }
  const nodes = document.querySelectorAll("#scanSteps .rd-step-node");
  nodes.forEach((n, i) => {
    const done = !!allDone || i < stepIdx;
    const active = !allDone && i === stepIdx;
    n.classList.toggle("is-done", done);
    n.classList.toggle("is-active", active);
    const dot = n.querySelector(".rd-step-dot");
    if (dot) dot.textContent = done ? "✓" : String(i + 1);
  });
  const cancelBtn = $("#cancelScanBtn");
  if (cancelBtn) cancelBtn.disabled = !!allDone;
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
    el.classList.remove("is-warn", "rd-badge-warn");
    el.classList.add("rd-badge-new");
    el.textContent = t("scanMftModeHint");
    el.classList.remove("hidden");
  } else if (mode === "non-mft" || mode === "fallback") {
    el.classList.remove("rd-badge-new");
    el.classList.add("is-warn", "rd-badge-warn");
    el.textContent = t("scanNonMftHint");
    el.classList.remove("hidden");
  } else {
    el.classList.remove("is-warn", "rd-badge-warn", "rd-badge-new");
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
  const obj = payloadOrSeconds && typeof payloadOrSeconds === "object" ? payloadOrSeconds : null;
  const rawSec = obj ? obj.seconds : payloadOrSeconds;
  const targetPath = obj ? String(obj.root || obj.path || "").trim() : "";
  const formatText = (sec) =>
    targetPath ? t("schedCountdownToastWithPath", sec, targetPath) : t("schedCountdownToast", sec);
  let rem = Math.max(1, Math.round(Number(rawSec) || 10));
  const el = toast(formatText(rem), "warn", {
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
    if (textEl) textEl.textContent = formatText(rem);
  }, 1000);
}

function showScanOverlay(root, opts) {
  clearScheduleCountdownToast();
  if (_scanDoneHideTimer) {
    clearTimeout(_scanDoneHideTimer);
    _scanDoneHideTimer = 0;
  }
  _scanMaxStep = 0;
  setScanStepUI(0, false);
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
  if (_scanDoneHideTimer) {
    clearTimeout(_scanDoneHideTimer);
    _scanDoneHideTimer = 0;
  }
  _scanMaxStep = 0;
  setScanStepUI(0, false);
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
          applyScanStepFromProgress(prog);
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
        if (ov && (ov.classList.contains("hidden") || _scanDoneHideTimer)) {
          showScanOverlay("", { scheduled: payload.source === "schedule" });
        } else if (payload.source === "schedule") {
          const titleEl = $("#scanOverlay .scan-title");
          if (titleEl) titleEl.textContent = t("scanTitleScheduled");
        }
      }
      break;
    case "schedule-countdown":
      startScheduleCountdownToast(payload || {});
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
      applyScanStepFromProgress(payload);
      // 只入队；DOM 在 rAF 合并刷新，避免频繁排版卡 UI
      queueScanProgress(payload.files, payload.current);
      break;
    case "scan-done":
      clearScheduleCountdownToast();
      flushScanProgress(true);
      {
        const finishHide = () => {
          hideScanOverlay();
          if (payload && payload.warning) toastWarn(payload.warning);
          toast(formatScanDoneToast(payload));
        };
        const ov = $("#scanOverlay");
        const reduced = typeof isMotionReduced === "function" && isMotionReduced();
        if (ov && !ov.classList.contains("hidden") && !reduced) {
          if (_scanTimer) {
            clearInterval(_scanTimer);
            _scanTimer = null;
          }
          setScanStepUI(2, true);
          const titleEl = $("#scanOverlay .scan-title");
          if (titleEl) {
            const isZh = typeof LANG === "string" ? LANG !== "en" : true;
            titleEl.textContent = isZh ? "扫描完成" : "Scan complete";
          }
          const scale = typeof getMpScale === "function" ? getMpScale() : 1;
          _scanDoneHideTimer = setTimeout(finishHide, Math.max(220, Math.round(520 * scale)));
        } else {
          finishHide();
        }
      }
      loadSnapshots().then(() => {
        const path = payload.snapshot && payload.snapshot.path;
        // 只有用户主动选择两份快照时才对比。后台任务也不应切走正在浏览的树。
        if (path && payload.source !== "schedule" && !state.compared && !state.comparing) {
          browseSnapshot(path);
        }
        // 侧栏对应项缓慢闪烁约 2.4 秒，提示刚生成的记录
        if (path) flashSnapshot(path, 2500);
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
