/* 快照列表 / 文件夹 / 备注 / 导入 */
"use strict";

// ---- 快照列表与启动骨架屏 ----

/** 移除启动首帧骨架屏（幂等，绝不残留）。 */
function hideBootSkeleton() {
  const skel = $("#bootSkeleton");
  if (skel && skel.parentNode) {
    skel.parentNode.removeChild(skel);
  }
  const list = $("#snapshotList");
  if (list) {
    list.querySelectorAll(".boot-skeleton, .snap-skeleton, [data-boot-skeleton]").forEach((n) => {
      n.remove();
    });
  }
}
if (typeof window !== "undefined") {
  window.hideBootSkeleton = hideBootSkeleton;
}

function _normPath(p) {
  if (typeof normWinPathKey === "function") return normWinPathKey(p);
  const s = String(p || "").trim().replace(/\//g, "\\");
  if (!s) return "";
  if (/^[a-zA-Z]:\\*$/.test(s)) return `${s.slice(0, 2).toLowerCase()}\\`;
  return s.replace(/\\+$/, "").toLowerCase();
}

/** 置顶图钉图标（Material push_pin）。 */
const _PIN_ICON =
  '<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">' +
  '<path fill="currentColor" d="M16 9V4h1c.55 0 1-.45 1-1s-.45-1-1-1H7c-.55 0-1 .45-1 1s.45 1 1 1h1v5c0 1.66-1.34 3-3 3v2h5.97v7l1 1 1-1v-7H19v-2c-1.66 0-3-1.34-3-3z"/>' +
  "</svg>";

const _VALID_SNAP_SORTS = new Set([
  "time-desc",
  "time-asc",
  "name-asc",
  "name-desc",
  "manual",
]);

/** 当前自定义排序路径列表副本。 */
function getSnapshotOrderList() {
  const list = state._settings && state._settings.snapshot_order;
  return Array.isArray(list) ? list.slice() : [];
}

/** 从 state._settings 同步快照排序模式，保证启动与刷新阶段一致。 */
function _syncSortModeFromSettings() {
  const s = state._settings;
  if (!s || typeof s.snapshot_sort !== "string") return;
  const v = s.snapshot_sort.trim().toLowerCase();
  if (_VALID_SNAP_SORTS.has(v) && state.snapSort !== v) {
    state.snapSort = v;
    if (typeof syncSummaryToolButtons === "function") {
      syncSummaryToolButtons();
    }
  }
}

/** 本地把指定设置路径列表中的旧路径替换为新路径并去重。 */
function _replacePathInSettingsList(field, oldPath, newPath) {
  const settings = state._settings;
  if (!settings || !Array.isArray(settings[field])) return;
  const oldKey = _normPath(oldPath);
  if (!oldKey || !newPath) return;
  const seen = new Set();
  const next = [];
  for (const p of settings[field]) {
    const mapped = _normPath(p) === oldKey ? newPath : p;
    const mk = _normPath(mapped);
    if (mk && !seen.has(mk)) {
      seen.add(mk);
      next.push(mapped);
    }
  }
  settings[field] = next;
}

/** 文件夹重命名或解散移出后，按 content_key / basename 重映射指定设置路径列表。 */
function _remapPathsInSettingsList(field, oldPathSet, oldSnapshotsByNorm) {
  const settings = state._settings;
  if (!settings || !Array.isArray(settings[field]) || !oldPathSet || !oldPathSet.size) return;
  const normSet = new Set([...oldPathSet].map(_normPath));
  const byContent = new Map();
  const byBase = new Map();
  for (const s of state.snapshots) {
    if (!s || !s.path) continue;
    const ck = contentKeyOf(s);
    if (ck && !byContent.has(ck)) byContent.set(ck, s.path);
    const base = String(s.path).replace(/^.*[\\/]/, "").toLowerCase();
    if (base && !byBase.has(base)) byBase.set(base, s.path);
  }
  const seen = new Set();
  const next = [];
  for (const p of settings[field]) {
    let mapped = p;
    const pk = _normPath(p);
    if (normSet.has(pk)) {
      const oldSnap = oldSnapshotsByNorm && oldSnapshotsByNorm.get(pk);
      const ck = oldSnap ? contentKeyOf(oldSnap) : "";
      const base = String(p || "").replace(/^.*[\\/]/, "").toLowerCase();
      mapped = (ck && byContent.get(ck)) || (base && byBase.get(base)) || "";
    }
    const mk = _normPath(mapped);
    if (mk && !seen.has(mk)) {
      seen.add(mk);
      next.push(mapped);
    }
  }
  settings[field] = next;
}

/** 从本地 snapshot_order 中摘除已删除的快照路径。 */
function _removeSnapshotOrderPaths(paths) {
  const settings = state._settings;
  if (!settings || !Array.isArray(settings.snapshot_order)) return;
  const gone = new Set((paths || []).map(_normPath).filter(Boolean));
  if (!gone.size) return;
  settings.snapshot_order = settings.snapshot_order.filter(
    (p) => !gone.has(_normPath(p))
  );
}

/** 本地把 snapshot_order 中的旧路径替换为新路径并去重。 */
function _replaceSnapshotOrderPath(oldPath, newPath) {
  _replacePathInSettingsList("snapshot_order", oldPath, newPath);
}

/** 本地把 pinned_snapshots 中的旧路径替换为新路径并去重。 */
function _replacePinnedSnapshotPath(oldPath, newPath) {
  _replacePathInSettingsList("pinned_snapshots", oldPath, newPath);
}

/** 文件夹重命名或解散移出后，按 content_key / basename 重映射本地 snapshot_order。 */
function _remapSnapshotOrderAfterMove(oldPathSet, oldSnapshotsByNorm) {
  _remapPathsInSettingsList("snapshot_order", oldPathSet, oldSnapshotsByNorm);
}

/** 文件夹重命名或解散移出后，按 content_key / basename 重映射本地 pinned_snapshots。 */
function _remapPinnedSnapshotsAfterMove(oldPathSet, oldSnapshotsByNorm) {
  _remapPathsInSettingsList("pinned_snapshots", oldPathSet, oldSnapshotsByNorm);
}

/** 当前置顶路径列表副本。 */
function getPinnedList() {
  const list = state._settings && state._settings.pinned_snapshots;
  return Array.isArray(list) ? list.slice() : [];
}

/** 置顶集合：按归一化路径比对，兼容分隔符差异。 */
function pinnedPathSet() {
  const set = new Set();
  for (const p of getPinnedList()) set.add(_normPath(p));
  return set;
}

/** 置顶的快照在同组内排到最前，其余保持当前排序。 */
function pinFirstSnapshots(items, pins) {
  if (!pins || pins.size === 0) return items;
  const head = [];
  const tail = [];
  for (const s of items) {
    (pins.has(_normPath(s.path)) ? head : tail).push(s);
  }
  return [...head, ...tail];
}

/** 写回置顶列表：乐观更新先改本地再落盘，失败回退。 */
async function toggleSnapshotPin(path) {
  if (!path) return;
  const settings = (state._settings = state._settings || {});
  const prev = getPinnedList();
  const key = _normPath(path);
  const next = prev.filter((p) => _normPath(p) !== key);
  const nowPinned = next.length === prev.length;
  if (nowPinned) next.push(path);
  settings.pinned_snapshots = next;
  renderSnapshotList();

  let res;
  try {
    res = await state.api.set_pinned_snapshots(next);
  } catch (e) {
    settings.pinned_snapshots = prev;
    renderSnapshotList();
    toast(String(e), true);
    return;
  }
  if (res && res.error) {
    settings.pinned_snapshots = prev;
    renderSnapshotList();
    toast(res.error, true);
    return;
  }
  settings.pinned_snapshots = (res && res.pinned_snapshots) || next;
  renderSnapshotList();
}

/** 快照删掉后把对应置顶记录摘掉，保留其余顺序。 */
async function unpinSnapshots(paths) {
  const gone = new Set((paths || []).map(_normPath));
  const prev = getPinnedList();
  const next = prev.filter((p) => !gone.has(_normPath(p)));
  if (next.length === prev.length) return;
  const settings = (state._settings = state._settings || {});
  settings.pinned_snapshots = next;
  try {
    const res = await state.api.set_pinned_snapshots(next);
    if (res && !res.error && res.pinned_snapshots) {
      settings.pinned_snapshots = res.pinned_snapshots;
    }
  } catch (e) {
    /* 置顶记录清理失败不影响删除结果，下次置顶操作会重写列表 */
  }
}

/** 内容指纹：同一扫描结果（可在不同路径）视为同一条。优先用后端 content_key。 */
function contentKeyOf(s) {
  if (!s) return "";
  if (s.content_key) return String(s.content_key);
  const tsMs = Math.round(Number(s.scanned_at) * 1000) || 0;
  return [
    s.root || "",
    tsMs,
    Number(s.total_size) || 0,
    Number(s.file_count) || 0,
    Number(s.skipped_count) || 0,
  ].join("|");
}

/**
 * 合并默认目录与手动导入。
 * 先按 path 去重，再按 content_key 去重（移动/复制的同一份只留一条；
 * 默认目录项优先于导入项）。
 */
function mergeSnapshotLists(managed, importedKeep) {
  const byPath = new Map();
  for (const s of managed || []) {
    if (s && s.path) byPath.set(_normPath(s.path), s);
  }
  for (const s of importedKeep || []) {
    if (!s || !s.path) continue;
    const key = _normPath(s.path);
    if (!byPath.has(key)) byPath.set(key, s);
  }
  const byContent = new Map();
  for (const s of byPath.values()) {
    const ck = contentKeyOf(s);
    if (!ck) {
      byContent.set(_normPath(s.path), s);
      continue;
    }
    if (!byContent.has(ck)) {
      byContent.set(ck, s);
      continue;
    }
    // 已有一条：若新来的在默认目录侧（managed），替换导入副本
    const prev = byContent.get(ck);
    const sIsManaged = (managed || []).some(
      (m) => m && _normPath(m.path) === _normPath(s.path)
    );
    if (sIsManaged) byContent.set(ck, s);
    else if (!prev) byContent.set(ck, s);
  }
  return [...byContent.values()];
}

/**
 * 从默认目录拉取快照并刷新左侧列表。
 * 手动导入（state.importedPaths）的项会保留：若文件仍可读则更新摘要，
 * 已消失则从 imported 标记中剔除。
 */
async function loadSnapshots(opts) {
  const quiet = !!(opts && opts.quiet);
  let managed = [];
  let folders = [];
  let loadError = "";
  try {
    try {
      const res = await state.api.list_snapshots();
      if (Array.isArray(res)) {
        managed = res;
      } else if (res && res.error) {
        loadError = String(res.error);
      }
    } catch (e) {
      loadError = String(e);
    }
    try {
      if (state.api.list_snapshot_folders) {
        const res = await state.api.list_snapshot_folders();
        if (Array.isArray(res)) {
          folders = res;
        } else if (!loadError && res && res.error) {
          loadError = String(res.error);
        }
      }
    } catch (e) {
      if (!loadError) loadError = String(e);
    }
    if (loadError && !quiet) toast(loadError, true);
    // 合并列表里出现过、但磁盘空夹未返回的 folder 名（防御）
    const folderSet = new Set(
      (folders || []).map((n) => String(n || "").trim()).filter(Boolean)
    );
    for (const s of managed) {
      const f = (s && s.folder) || "";
      if (f) folderSet.add(f);
    }
    state.folders = [...folderSet].sort((a, b) =>
      a.localeCompare(b, cmpLocale(), { sensitivity: "base" })
    );

    const managedKeys = new Set(managed.map((s) => _normPath(s.path)));

    // 已回到默认目录的路径不再算「手动导入」
    for (const k of Object.keys(state.importedPaths || {})) {
      if (managedKeys.has(_normPath(k))) delete state.importedPaths[k];
    }

    // state.importedPaths 按规范键存原始路径字符串（兼容历史布尔值），避免把小写路径发给后端
    const externalEntries = Object.entries(state.importedPaths || {});
    const externalPaths = externalEntries.map(([k, v]) =>
      typeof v === "string" && v ? v : k
    );
    let importedKeep = [];
    if (externalPaths.length && state.api.read_snapshot_infos) {
      try {
        const res = await state.api.read_snapshot_infos(externalPaths);
        importedKeep = (res && res.items) || [];
        const ok = new Set(importedKeep.map((s) => _normPath(s.path)));
        const next = {};
        for (const s of importedKeep) {
          if (s && s.path) next[_normPath(s.path)] = s.path;
        }
        // 读失败（文件挪走/损坏）的导入标记清掉
        for (const [k] of externalEntries) {
          if (!ok.has(_normPath(k))) delete state.importedPaths[k];
        }
        state.importedPaths = next;
      } catch (e) {
        importedKeep = state.snapshots.filter(
          (s) =>
            state.importedPaths[_normPath(s.path)] &&
            !managedKeys.has(_normPath(s.path))
        );
      }
    }

    // 导入项若与默认目录内容指纹相同，丢掉导入标记（避免刷新后又冒出来）
    const managedContent = new Set(managed.map(contentKeyOf).filter(Boolean));
    importedKeep = importedKeep.filter((s) => {
      const ck = contentKeyOf(s);
      if (ck && managedContent.has(ck)) {
        delete state.importedPaths[_normPath(s.path)];
        return false;
      }
      return true;
    });

    state.snapshots = mergeSnapshotLists(managed, importedKeep);
    hideBootSkeleton();
    renderSnapshotList();
    updatePickers();
    return loadError ? null : managed.length;
  } finally {
    hideBootSkeleton();
  }
}

/** 用户点击刷新：展示 #069 骨架屏柔光扫过过渡后重扫默认目录。 */
async function refreshSnapshots() {
  const list = $("#snapshotList");
  const reduced = typeof isMotionReduced === "function" && isMotionReduced();
  if (list && !reduced) {
    list.innerHTML = [0, 1, 2].map(() => (
      `<div class="rd-skel-snap" aria-busy="true">` +
        `<div style="display:flex;gap:8px;align-items:center;">` +
          `<span class="rd-skel-block" style="width:42%;height:13px;"></span>` +
          `<span class="rd-skel-block" style="width:36px;height:14px;border-radius:999px;"></span>` +
        `</div>` +
        `<span class="rd-skel-block" style="width:76%;height:11px;"></span>` +
        `<span class="rd-skel-block" style="width:58%;height:11px;"></span>` +
      `</div>`
    )).join("");
  }
  const n = await loadSnapshots();
  if (n === null) return;
  toast(t("refreshDone", n));
}

/** 导入结果对话框：重复/失败明细，需手动关闭，不自动消失。 */
function closeImportResultDialog() {
  const el = $("#importOverlay");
  if (el) el.classList.add("hidden");
}

function showImportResultDialog({ added, dups, fails }) {
  const summary = $("#importSummary");
  if (summary) {
    summary.textContent = t(
      "importSummaryLine",
      added || 0,
      (dups && dups.length) || 0,
      (fails && fails.length) || 0
    );
  }
  const dupBlock = $("#importDupBlock");
  const dupList = $("#importDupList");
  if (dupBlock && dupList) {
    dupList.innerHTML = "";
    if (dups && dups.length) {
      dupBlock.classList.remove("hidden");
      for (const d of dups) {
        const li = document.createElement("li");
        const path = d.path || d.label || "";
        const reason =
          d.reason === "both"
            ? t("importDupBoth")
            : d.reason === "content"
              ? t("importDupContent")
              : t("importDupPath");
        li.innerHTML = `${escapeHtml(path)}<span class="import-reason">${escapeHtml(reason)}</span>`;
        dupList.appendChild(li);
      }
    } else {
      dupBlock.classList.add("hidden");
    }
  }
  const failBlock = $("#importFailBlock");
  const failList = $("#importFailList");
  if (failBlock && failList) {
    failList.innerHTML = "";
    if (fails && fails.length) {
      failBlock.classList.remove("hidden");
      for (const f of fails) {
        const li = document.createElement("li");
        const path = f.path || "";
        const err = f.error || "";
        li.innerHTML = `${escapeHtml(path)}${
          err ? `<span class="import-reason">${escapeHtml(err)}</span>` : ""
        }`;
        failList.appendChild(li);
      }
    } else {
      failBlock.classList.add("hidden");
    }
  }
  const overlay = $("#importOverlay");
  if (overlay) overlay.classList.remove("hidden");
}

/** 从其它位置选择 .db/.dbz 读入列表（多选；不复制文件，只登记路径）。 */
async function importSnapshots() {
  let pick;
  try {
    pick = await state.api.choose_snapshot_files({ title: t("pathPickerImportTitle") });
  } catch (e) {
    toast(String(e), true);
    return;
  }
  if (pick && pick.error) {
    toast(pick.error, true);
    return;
  }
  const paths = (pick && pick.paths) || [];
  if (!paths.length) {
    toast(t("importNone"));
    return;
  }

  let res;
  try {
    res = await state.api.read_snapshot_infos(paths);
  } catch (e) {
    toast(String(e), true);
    return;
  }
  const items = (res && res.items) || [];
  const errors = (res && res.errors) || [];
  const byPath = new Set(state.snapshots.map((s) => _normPath(s.path)));
  const byContent = new Set(state.snapshots.map(contentKeyOf).filter(Boolean));
  let added = 0;
  const dups = [];
  for (const s of items) {
    const pathKey = _normPath(s.path);
    const ck = contentKeyOf(s);
    const pathHit = byPath.has(pathKey);
    const contentHit = !!(ck && byContent.has(ck));
    // 同路径或同内容指纹 → 重复（仍刷新同路径项的元数据）
    if (pathHit || contentHit) {
      dups.push({
        path: s.path || pathKey,
        reason: pathHit && contentHit ? "both" : contentHit ? "content" : "path",
      });
      if (pathHit) {
        state.snapshots = state.snapshots.map((x) =>
          _normPath(x.path) === pathKey ? s : x
        );
      }
      continue;
    }
    state.importedPaths[pathKey] = s.path || pathKey;
    state.snapshots.push(s);
    byPath.add(pathKey);
    if (ck) byContent.add(ck);
    added += 1;
  }
  renderSnapshotList();
  updatePickers();
  const fails = errors.map((e) => ({
    path: e.path || "",
    error: e.error || String(e),
  }));
  // 有重复或失败：弹窗列出明细，不自动消失；仅全部成功时 toast
  if (dups.length || fails.length) {
    showImportResultDialog({ added, dups, fails });
    if (added) toast(t("importDone", added));
  } else if (added) {
    toast(t("importDone", added));
  } else {
    toast(t("importNone"));
  }
}

/** 快照列表的排序方式。 */
const SNAP_SORTERS = {
  "time-desc": (a, b) => b.scanned_at - a.scanned_at,
  "time-asc": (a, b) => a.scanned_at - b.scanned_at,
  "name-asc": (a, b) => a.root.localeCompare(b.root, cmpLocale()),
  "name-desc": (a, b) => b.root.localeCompare(a.root, cmpLocale()),
};

/** 新扫描完成的侧栏闪烁：归一化 path + 定时清除（重绘时靠 path 重新挂 class）。 */
let _flashSnapPath = "";
let _flashSnapTimer = 0;

/** 让指定快照在列表中按 #001 完整 5 帧高光闪烁约 ms 毫秒，结束原地移除类不重绘整表。 */
function flashSnapshot(path, ms = 2500) {
  if (!path) return;
  _flashSnapPath = _normPath(path);
  if (_flashSnapTimer) {
    clearTimeout(_flashSnapTimer);
    _flashSnapTimer = 0;
  }
  renderSnapshotList();
  _flashSnapTimer = setTimeout(() => {
    _flashSnapPath = "";
    _flashSnapTimer = 0;
    document.querySelectorAll("#snapshotList .snap.snap-flash").forEach((el) => {
      el.classList.remove("snap-flash");
    });
  }, ms);
}

/** 按 folder 分组；folder 空串 = 未归类。 */
function groupSnapshotsByFolder(ordered) {
  const map = new Map(); // folder → snapshots[]
  map.set("", []);
  for (const name of state.folders || []) {
    if (name && !map.has(name)) map.set(name, []);
  }
  for (const s of ordered) {
    const f = (s && s.folder) || "";
    if (!map.has(f)) map.set(f, []);
    map.get(f).push(s);
  }
  return map;
}

function isFolderCollapsed(name) {
  const key = name || "";
  const collapsed = state.folderCollapsed[key];
  // 未归类默认展开（undefined 时返回 false），其他文件夹默认折叠（undefined 时返回 true）；
  // 一旦用户点击过则按 !!collapsed 返回。
  if (collapsed === undefined) return key !== "";
  return !!collapsed;
}

/** 原地折叠/展开归纳文件夹，保留 DOM 让箭头旋转与 #052 高度平滑过渡生效。 */
function toggleFolderCollapsed(name, sectionEl) {
  const key = name || "";
  const nextCollapsed = !isFolderCollapsed(name);
  state.folderCollapsed[key] = nextCollapsed;
  if (sectionEl) {
    const btn = sectionEl.querySelector(".snap-folder-toggle");
    const body = sectionEl.querySelector(".snap-folder-body");
    if (btn) {
      btn.classList.toggle("is-open", !nextCollapsed);
      btn.setAttribute("aria-expanded", nextCollapsed ? "false" : "true");
    }
    if (body) {
      body.classList.toggle("is-collapsed", nextCollapsed);
    }
    return;
  }
  renderSnapshotList();
}

/** 按当前排序模式与置顶优先规则排好并分组；manual 模式下未入列的新快照按时间倒序置前。 */
function _sortAndGroupSnapshots() {
  _syncSortModeFromSettings();
  const pins = pinnedPathSet();
  let sorted;
  if (state.snapSort === "manual") {
    const orderIdx = new Map();
    for (const p of getSnapshotOrderList()) {
      const k = _normPath(p);
      if (k && !orderIdx.has(k)) orderIdx.set(k, orderIdx.size);
    }
    sorted = [...state.snapshots].sort((a, b) => {
      const ka = _normPath(a && a.path);
      const kb = _normPath(b && b.path);
      const ia = orderIdx.has(ka) ? orderIdx.get(ka) : -1;
      const ib = orderIdx.has(kb) ? orderIdx.get(kb) : -1;
      if (ia >= 0 && ib >= 0) return ia - ib;
      if (ia < 0 && ib < 0) {
        return (Number(b && b.scanned_at) || 0) - (Number(a && a.scanned_at) || 0);
      }
      return ia < 0 ? -1 : 1;
    });
  } else {
    sorted = [...state.snapshots].sort(
      SNAP_SORTERS[state.snapSort] || SNAP_SORTERS["time-desc"]
    );
  }
  const ordered = pinFirstSnapshots(sorted, pins);
  const groups = groupSnapshotsByFolder(ordered);
  const folderNames = [...groups.keys()].filter((k) => k !== "");
  folderNames.sort((a, b) =>
    a.localeCompare(b, cmpLocale(), { sensitivity: "base" })
  );
  const sectionOrder = [...folderNames, ""];
  return { pins, groups, folderNames, sectionOrder };
}

// ---- 快照列表卡片拖拽排序与跨文件夹拖入 ----

let _snapDrag = null; // { path, normPath, folder, pinned, el }
let _snapDropHint = null; // { folder, targetPath, position }
let _snapDropBusy = false;
let _snapAutoScrollVel = 0;
let _snapAutoScrollRaf = 0;

function _clearSnapDropIndicators() {
  const list = $("#snapshotList");
  if (list) {
    list.querySelectorAll(".snap.is-drop-before, .snap.is-drop-after").forEach((n) => {
      n.classList.remove("is-drop-before", "is-drop-after");
    });
    list.querySelectorAll(".snap-folder.is-drop-folder").forEach((n) => {
      n.classList.remove("is-drop-folder");
    });
  }
  _snapDropHint = null;
}

function _stopSnapAutoScroll() {
  _snapAutoScrollVel = 0;
  if (_snapAutoScrollRaf) {
    cancelAnimationFrame(_snapAutoScrollRaf);
    _snapAutoScrollRaf = 0;
  }
}

function _stepSnapAutoScroll() {
  _snapAutoScrollRaf = 0;
  if (!_snapDrag || !_snapAutoScrollVel) return;
  const list = $("#snapshotList");
  if (!list) return;
  const prevTop = list.scrollTop;
  list.scrollTop = prevTop + _snapAutoScrollVel;
  if (list.scrollTop !== prevTop) {
    _snapAutoScrollRaf = requestAnimationFrame(_stepSnapAutoScroll);
  }
}

function _updateSnapAutoScroll(clientY) {
  const list = $("#snapshotList");
  if (!list || !_snapDrag) {
    _stopSnapAutoScroll();
    return;
  }
  const rect = list.getBoundingClientRect();
  const edge = 36;
  let vel = 0;
  if (clientY >= rect.top && clientY < rect.top + edge && list.scrollTop > 0) {
    vel = -Math.max(2, Math.round(((rect.top + edge - clientY) / edge) * 10));
  } else if (
    clientY <= rect.bottom &&
    clientY > rect.bottom - edge &&
    list.scrollTop + list.clientHeight < list.scrollHeight
  ) {
    vel = Math.max(2, Math.round(((clientY - (rect.bottom - edge)) / edge) * 10));
  }
  _snapAutoScrollVel = vel;
  if (vel !== 0 && !_snapAutoScrollRaf) {
    _snapAutoScrollRaf = requestAnimationFrame(_stepSnapAutoScroll);
  } else if (vel === 0 && _snapAutoScrollRaf) {
    _stopSnapAutoScroll();
  }
}

/** 清理全部拖动状态与视觉样式。 */
function _resetSnapDragState() {
  const list = $("#snapshotList");
  if (list) list.classList.remove("is-snap-dragging");
  if (_snapDrag && _snapDrag.el) {
    _snapDrag.el.classList.remove("is-dragging");
  }
  _snapDrag = null;
  _clearSnapDropIndicators();
  _stopSnapAutoScroll();
}

/** 根据鼠标位置和置顶区边界解析当前落点与插线指示目标。 */
function _resolveSnapDropHint(folderEl, clientY, rawCardEl) {
  if (!folderEl || !_snapDrag) return null;
  const targetFolder = folderEl.dataset.folder || "";
  const cards = Array.from(folderEl.querySelectorAll(".snap"));
  const pinnedCards = cards.filter((c) => c.classList.contains("is-pinned"));
  const unpinnedCards = cards.filter((c) => !c.classList.contains("is-pinned"));
  const isCrossFolder = targetFolder !== _snapDrag.folder;

  let hintCard = null;
  let position = "before";

  if (rawCardEl && cards.includes(rawCardEl)) {
    const rect = rawCardEl.getBoundingClientRect();
    const rawPos = clientY >= rect.top + rect.height / 2 ? "after" : "before";
    const targetPinned = rawCardEl.classList.contains("is-pinned");

    if (_snapDrag.pinned) {
      if (targetPinned) {
        hintCard = rawCardEl;
        position = rawPos;
      } else if (pinnedCards.length > 0) {
        // 置顶卡拖到非置顶区：归位到置顶区最后一张之后，确保插线与落点一致
        hintCard = pinnedCards[pinnedCards.length - 1];
        position = "after";
      } else if (isCrossFolder && unpinnedCards.length > 0) {
        hintCard = unpinnedCards[0];
        position = "before";
      }
    } else {
      if (!targetPinned) {
        hintCard = rawCardEl;
        position = rawPos;
      } else if (unpinnedCards.length > 0) {
        // 非置顶卡拖到置顶区：归位到非置顶区第一张之前，避免跨区穿插
        hintCard = unpinnedCards[0];
        position = "before";
      } else if (isCrossFolder && pinnedCards.length > 0) {
        hintCard = pinnedCards[pinnedCards.length - 1];
        position = "after";
      }
    }
  } else if (!isCrossFolder) {
    // 同文件夹拖到内容区底部空白处，归位到所属区最后一张之后
    const bodyEl = folderEl.querySelector(".snap-folder-body");
    const zone = _snapDrag.pinned ? pinnedCards : unpinnedCards;
    if (bodyEl && zone.length > 0) {
      const last = zone[zone.length - 1];
      const lastRect = last.getBoundingClientRect();
      if (clientY >= lastRect.bottom) {
        hintCard = last;
        position = "after";
      }
    }
  }

  // 同文件夹内检查是否紧邻自己原位（落手后不会产生位置变动，则不画无意义插线）
  if (!isCrossFolder && hintCard) {
    if (hintCard === _snapDrag.el) {
      hintCard = null;
    } else {
      const zone = _snapDrag.pinned ? pinnedCards : unpinnedCards;
      const srcIdx = zone.indexOf(_snapDrag.el);
      const tgtIdx = zone.indexOf(hintCard);
      if (
        srcIdx >= 0 &&
        tgtIdx >= 0 &&
        ((position === "before" && tgtIdx === srcIdx + 1) ||
          (position === "after" && tgtIdx === srcIdx - 1))
      ) {
        hintCard = null;
      }
    }
  }

  return {
    folder: targetFolder,
    folderEl,
    hintCard,
    targetPath: hintCard ? hintCard.dataset.path || "" : "",
    position,
    isCrossFolder,
  };
}

/** 计算把 srcPath 放到目标文件夹 items 内（严格保持置顶区在前、非置顶区在后）的新路径数组。 */
function _computeFolderReorderedPaths(items, srcPath, srcPinned, targetPath, position) {
  const srcKey = _normPath(srcPath);
  const pins = pinnedPathSet();
  const pinnedList = [];
  const unpinnedList = [];
  for (const item of items) {
    if (!item || !item.path) continue;
    if (_normPath(item.path) === srcKey) continue;
    if (pins.has(_normPath(item.path))) pinnedList.push(item.path);
    else unpinnedList.push(item.path);
  }
  const zone = srcPinned ? pinnedList : unpinnedList;
  const tKey = _normPath(targetPath);
  let insertIdx = tKey ? zone.findIndex((p) => _normPath(p) === tKey) : -1;
  if (insertIdx < 0) {
    if (position === "start") zone.unshift(srcPath);
    else zone.push(srcPath);
  } else {
    if (position === "after") insertIdx += 1;
    zone.splice(insertIdx, 0, srcPath);
  }
  return {
    folderPaths: [...pinnedList, ...unpinnedList],
    pinnedPaths: pinnedList,
  };
}

/** 合并更新全局 snapshot_order，保留其余文件夹当前展示顺序。 */
function _buildGlobalSnapshotOrder(groups, sectionOrder, targetFolder, newFolderPaths) {
  const seen = new Set();
  const result = [];
  const pushPath = (p) => {
    const k = _normPath(p);
    if (k && !seen.has(k)) {
      seen.add(k);
      result.push(p);
    }
  };
  for (const fname of sectionOrder) {
    if (fname === targetFolder) {
      for (const p of newFolderPaths) pushPath(p);
    } else {
      const items = groups.get(fname) || [];
      for (const s of items) pushPath(s && s.path);
    }
  }
  return result;
}

/** 把同文件夹重排后的置顶项顺序写回全局 pinned_snapshots，不打乱其它文件夹置顶项。 */
function _mergePinnedOrderForFolder(groups, targetFolder, newFolderPinnedPaths) {
  const prevPins = getPinnedList();
  const folderNorms = new Set(
    ((groups && groups.get(targetFolder)) || [])
      .map((s) => _normPath(s && s.path))
      .filter(Boolean)
  );
  for (const p of newFolderPinnedPaths) folderNorms.add(_normPath(p));
  const seen = new Set();
  const next = [];
  let inserted = false;
  for (const p of prevPins) {
    const k = _normPath(p);
    if (!k) continue;
    if (folderNorms.has(k)) {
      if (!inserted) {
        for (const np of newFolderPinnedPaths) {
          const nk = _normPath(np);
          if (nk && !seen.has(nk)) {
            seen.add(nk);
            next.push(np);
          }
        }
        inserted = true;
      }
    } else if (!seen.has(k)) {
      seen.add(k);
      next.push(p);
    }
  }
  if (!inserted) {
    for (const np of newFolderPinnedPaths) {
      const nk = _normPath(np);
      if (nk && !seen.has(nk)) {
        seen.add(nk);
        next.push(np);
      }
    }
  }
  return next;
}

/** 执行同文件夹重排并乐观落盘，失败回滚。 */
async function _commitSameFolderReorder(drag, hint) {
  if (!hint || !hint.targetPath) return;
  const { groups, sectionOrder } = _sortAndGroupSnapshots();
  const items = groups.get(drag.folder) || [];
  const { folderPaths, pinnedPaths } = _computeFolderReorderedPaths(
    items,
    drag.path,
    drag.pinned,
    hint.targetPath,
    hint.position
  );
  const unchanged =
    items.length === folderPaths.length &&
    items.every((s, idx) => _normPath(s && s.path) === _normPath(folderPaths[idx]));
  if (unchanged && state.snapSort === "manual") return;

  const settings = (state._settings = state._settings || {});
  const prevOrder = getSnapshotOrderList();
  const prevSort = state.snapSort;
  const prevSettingsSort = settings.snapshot_sort;
  const prevPinned = getPinnedList();

  const nextOrder = _buildGlobalSnapshotOrder(groups, sectionOrder, drag.folder, folderPaths);
  const nextPinned = drag.pinned
    ? _mergePinnedOrderForFolder(groups, drag.folder, pinnedPaths)
    : prevPinned;
  const pinnedChanged =
    drag.pinned &&
    (nextPinned.length !== prevPinned.length ||
      nextPinned.some((p, idx) => _normPath(p) !== _normPath(prevPinned[idx])));

  settings.snapshot_order = nextOrder;
  settings.snapshot_sort = "manual";
  state.snapSort = "manual";
  if (drag.pinned) settings.pinned_snapshots = nextPinned;
  if (typeof syncSummaryToolButtons === "function") syncSummaryToolButtons();
  renderSnapshotList();

  const rollback = (errMsg) => {
    settings.snapshot_order = prevOrder;
    state.snapSort = prevSort;
    settings.snapshot_sort = prevSettingsSort;
    settings.pinned_snapshots = prevPinned;
    if (typeof syncSummaryToolButtons === "function") syncSummaryToolButtons();
    renderSnapshotList();
    toast(t("snapOrderSaveFailed", errMsg), true);
  };

  if (drag.pinned && pinnedChanged && state.api && typeof state.api.set_pinned_snapshots === "function") {
    try {
      const pinRes = await state.api.set_pinned_snapshots(nextPinned);
      if (pinRes && pinRes.error) {
        rollback(pinRes.error);
        return;
      }
      if (pinRes && Array.isArray(pinRes.pinned_snapshots)) {
        settings.pinned_snapshots = pinRes.pinned_snapshots;
      }
    } catch (e) {
      rollback(String(e));
      return;
    }
  }

  if (state.api && typeof state.api.set_snapshot_order === "function") {
    try {
      const res = await state.api.set_snapshot_order(nextOrder, "manual");
      if (res && res.error) {
        if (drag.pinned && pinnedChanged && typeof state.api.set_pinned_snapshots === "function") {
          try {
            await state.api.set_pinned_snapshots(prevPinned);
          } catch (_) {}
        }
        rollback(res.error);
        return;
      }
      if (res && Array.isArray(res.snapshot_order)) {
        settings.snapshot_order = res.snapshot_order;
      }
      if (res && typeof res.snapshot_sort === "string") {
        settings.snapshot_sort = res.snapshot_sort;
        state.snapSort = res.snapshot_sort;
        if (typeof syncSummaryToolButtons === "function") syncSummaryToolButtons();
      }
    } catch (e) {
      if (drag.pinned && pinnedChanged && typeof state.api.set_pinned_snapshots === "function") {
        try {
          await state.api.set_pinned_snapshots(prevPinned);
        } catch (_) {}
      }
      rollback(String(e));
    }
  }
}

/** 跨文件夹拖入移动，若落到具体卡片前后则顺手保存新顺序。 */
async function _commitCrossFolderDrop(drag, hint) {
  if (_snapDropBusy || !drag || !hint) return;
  _snapDropBusy = true;
  try {
    let res;
    try {
      res = await state.api.move_snapshot_to_folder(drag.path, hint.folder || "");
    } catch (e) {
      toast(t("folderMoveFailed", e), true);
      return;
    }
    if (res && res.error) {
      toast(t("folderMoveFailed", res.error), true);
      return;
    }
    const newPath = res && res.path ? res.path : drag.path;
    const same = typeof sameWinPath === "function" ? sameWinPath : (a, b) => a === b;
    if (same(state.oldPath, drag.path)) state.oldPath = newPath;
    if (same(state.newPath, drag.path)) state.newPath = newPath;
    if (state.importedPaths[_normPath(drag.path)]) {
      delete state.importedPaths[_normPath(drag.path)];
    }

    const settings = (state._settings = state._settings || {});
    if (res && Array.isArray(res.snapshot_order)) {
      settings.snapshot_order = res.snapshot_order;
    } else {
      _replaceSnapshotOrderPath(drag.path, newPath);
    }

    // 跨文件夹移入时本地同步置顶路径（后端 move_to_folder 已落盘重映射，此处保持前端立即一致）
    if (drag.pinned) {
      if (res && Array.isArray(res.pinned_snapshots)) {
        settings.pinned_snapshots = res.pinned_snapshots;
      } else {
        _replacePinnedSnapshotPath(drag.path, newPath);
      }
    }

    await loadSnapshots({ quiet: true });

    const shouldPersistOrder = !!hint.targetPath || state.snapSort === "manual";
    if (shouldPersistOrder) {
      const { groups, sectionOrder } = _sortAndGroupSnapshots();
      const targetItems = groups.get(hint.folder) || [];
      const { folderPaths, pinnedPaths } = _computeFolderReorderedPaths(
        targetItems,
        newPath,
        drag.pinned,
        hint.targetPath || "",
        hint.targetPath ? hint.position : "start"
      );
      const nextOrder = _buildGlobalSnapshotOrder(groups, sectionOrder, hint.folder, folderPaths);
      const prevOrder = getSnapshotOrderList();
      const prevSort = state.snapSort;
      const prevSettingsSort = settings.snapshot_sort;
      const prevPinned = getPinnedList();
      const nextPinned = drag.pinned
        ? _mergePinnedOrderForFolder(groups, hint.folder, pinnedPaths)
        : prevPinned;
      const pinnedOrderChanged =
        drag.pinned &&
        (nextPinned.length !== prevPinned.length ||
          nextPinned.some((p, idx) => _normPath(p) !== _normPath(prevPinned[idx])));

      settings.snapshot_order = nextOrder;
      settings.snapshot_sort = "manual";
      state.snapSort = "manual";
      if (pinnedOrderChanged) settings.pinned_snapshots = nextPinned;
      if (typeof syncSummaryToolButtons === "function") syncSummaryToolButtons();
      renderSnapshotList();

      if (pinnedOrderChanged && state.api && typeof state.api.set_pinned_snapshots === "function") {
        try {
          const pinRes = await state.api.set_pinned_snapshots(nextPinned);
          if (pinRes && !pinRes.error && Array.isArray(pinRes.pinned_snapshots)) {
            settings.pinned_snapshots = pinRes.pinned_snapshots;
          }
        } catch (_) {}
      }

      if (state.api && typeof state.api.set_snapshot_order === "function") {
        try {
          const orderRes = await state.api.set_snapshot_order(nextOrder, "manual");
          if (orderRes && orderRes.error) {
            settings.snapshot_order = prevOrder;
            state.snapSort = prevSort;
            settings.snapshot_sort = prevSettingsSort;
            settings.pinned_snapshots = prevPinned;
            if (typeof syncSummaryToolButtons === "function") syncSummaryToolButtons();
            renderSnapshotList();
            toast(t("snapOrderSaveFailed", orderRes.error), true);
          } else if (orderRes && Array.isArray(orderRes.snapshot_order)) {
            settings.snapshot_order = orderRes.snapshot_order;
          }
        } catch (e) {
          settings.snapshot_order = prevOrder;
          state.snapSort = prevSort;
          settings.snapshot_sort = prevSettingsSort;
          settings.pinned_snapshots = prevPinned;
          if (typeof syncSummaryToolButtons === "function") syncSummaryToolButtons();
          renderSnapshotList();
          toast(t("snapOrderSaveFailed", String(e)), true);
        }
      }
    }
    toast(t("folderMoved"));
  } finally {
    _snapDropBusy = false;
  }
}

/** 当前渲染快照按归一化路径索引，供 #snapshotList 单一事件委托查询。 */
let _snapByNormPath = new Map();

/** 在 #snapshotList 上幂等绑定一次点击、右键与拖拽委托，消除逐卡绑定监听开销。 */
function _ensureSnapshotListDragWired(list) {
  if (!list || list._snapDragWired) return;
  list._snapDragWired = true;

  list.addEventListener("click", (e) => {
    const toggleBtn = e.target && e.target.closest ? e.target.closest('.snap-folder-toggle[data-act="toggle"]') : null;
    if (toggleBtn && list.contains(toggleBtn)) {
      const section = toggleBtn.closest(".snap-folder");
      if (section) toggleFolderCollapsed(section.dataset.folder || "", section);
      return;
    }
    const actEl = e.target && e.target.closest ? e.target.closest(".snap [data-act]") : null;
    if (!actEl || !list.contains(actEl)) return;
    const card = actEl.closest(".snap");
    if (!card) return;
    const path = card.dataset.path || "";
    const s = _snapByNormPath.get(_normPath(path));
    if (!s) return;
    const act = actEl.dataset.act;
    if (act === "browse") {
      e.stopPropagation();
      if (typeof browseSnapshot === "function") browseSnapshot(s.path);
    } else if (act === "old") {
      selectSnapshot("old", s.path);
    } else if (act === "new") {
      selectSnapshot("new", s.path);
    } else if (act === "note") {
      e.stopPropagation();
      editSnapshotNote(s);
    } else if (act === "move") {
      e.stopPropagation();
      openMoveFolderDialog(s);
    } else if (act === "del") {
      deleteSnapshot(s.path);
    } else if (act === "pin") {
      e.stopPropagation();
      toggleSnapshotPin(s.path);
    } else if (act === "sched-history") {
      e.stopPropagation();
      const rid = Number(actEl.getAttribute("data-run-id"));
      if (rid > 0 && typeof openScheduleHistory === "function") {
        openScheduleHistory(rid);
      }
    }
  });

  list.addEventListener("contextmenu", (e) => {
    const head = e.target && e.target.closest ? e.target.closest(".snap-folder-head") : null;
    if (!head || !list.contains(head)) return;
    const section = head.closest(".snap-folder");
    const fname = section ? section.dataset.folder || "" : "";
    if (!fname) return;
    e.preventDefault();
    openFolderCtxMenu(e, fname, Number(section.dataset.count) || 0);
  });

  list.addEventListener("mousedown", (e) => {
    const el = e.target && e.target.closest ? e.target.closest(".snap") : null;
    if (!el || !list.contains(el)) return;
    const interactive =
      e.target && e.target.closest
        ? e.target.closest("button, .snap-act, .snap-pin, .snap-note, a, input")
        : null;
    if (interactive) el.dataset.noDrag = "1";
    else delete el.dataset.noDrag;
  });

  list.addEventListener("mouseup", (e) => {
    const el = e.target && e.target.closest ? e.target.closest(".snap") : null;
    if (el) delete el.dataset.noDrag;
    list.querySelectorAll(".snap[data-no-drag]").forEach((card) => delete card.dataset.noDrag);
  });

  list.addEventListener("mouseleave", () => {
    list.querySelectorAll(".snap[data-no-drag]").forEach((card) => delete card.dataset.noDrag);
  });

  list.addEventListener("dragstart", (e) => {
    const el = e.target && e.target.closest ? e.target.closest(".snap") : null;
    if (!el || !list.contains(el)) return;
    const interactive =
      e.target && e.target.closest
        ? e.target.closest("button, .snap-act, .snap-pin, .snap-note, a, input")
        : null;
    if (el.dataset.noDrag === "1" || interactive || _snapDropBusy) {
      delete el.dataset.noDrag;
      e.preventDefault();
      return;
    }
    const path = el.dataset.path || "";
    const s = _snapByNormPath.get(_normPath(path));
    if (!s) {
      e.preventDefault();
      return;
    }
    const folderEl = el.closest(".snap-folder");
    _snapDrag = {
      path: s.path,
      normPath: _normPath(s.path),
      folder: folderEl ? folderEl.dataset.folder || "" : s.folder || "",
      pinned: el.classList.contains("is-pinned"),
      el,
    };
    if (e.dataTransfer) {
      e.dataTransfer.effectAllowed = "move";
      e.dataTransfer.setData("text/plain", s.path);
    }
    requestAnimationFrame(() => {
      if (_snapDrag && _snapDrag.el === el) {
        el.classList.add("is-dragging");
        list.classList.add("is-snap-dragging");
      }
    });
  });

  list.addEventListener("dragend", (e) => {
    const el = e.target && e.target.closest ? e.target.closest(".snap") : null;
    if (el) delete el.dataset.noDrag;
    _resetSnapDragState();
  });

  list.addEventListener("dragover", (e) => {
    if (!_snapDrag) return;
    e.preventDefault();
    if (e.dataTransfer) e.dataTransfer.dropEffect = "move";
    _updateSnapAutoScroll(e.clientY);

    const folderEl = e.target && e.target.closest ? e.target.closest(".snap-folder") : null;
    if (!folderEl) {
      _clearSnapDropIndicators();
      return;
    }
    const rawCardEl = e.target && e.target.closest ? e.target.closest(".snap") : null;
    const hint = _resolveSnapDropHint(folderEl, e.clientY, rawCardEl);
    _clearSnapDropIndicators();
    if (!hint) return;
    if (hint.isCrossFolder) {
      folderEl.classList.add("is-drop-folder");
    }
    if (hint.hintCard) {
      hint.hintCard.classList.add(
        hint.position === "before" ? "is-drop-before" : "is-drop-after"
      );
    }
    _snapDropHint = {
      folder: hint.folder,
      targetPath: hint.targetPath,
      position: hint.position,
    };
  });

  list.addEventListener("dragleave", (e) => {
    if (!_snapDrag) return;
    const rel = e.relatedTarget;
    if (rel && list.contains(rel)) return;
    _clearSnapDropIndicators();
    _stopSnapAutoScroll();
  });

  list.addEventListener("drop", async (e) => {
    if (!_snapDrag) return;
    e.preventDefault();
    const drag = _snapDrag;
    let hint = _snapDropHint;
    if (!hint) {
      const folderEl = e.target && e.target.closest ? e.target.closest(".snap-folder") : null;
      const rawCardEl = e.target && e.target.closest ? e.target.closest(".snap") : null;
      const resolved = _resolveSnapDropHint(folderEl, e.clientY, rawCardEl);
      if (resolved) {
        hint = {
          folder: resolved.folder,
          targetPath: resolved.targetPath,
          position: resolved.position,
        };
      }
    }
    _resetSnapDragState();
    if (!hint) return;
    if (hint.folder === drag.folder) {
      await _commitSameFolderReorder(drag, hint);
    } else {
      await _commitCrossFolderDrop(drag, hint);
    }
  });
}

/** 判断某快照是否与当前已选基准/当前快照根路径冲突（不可对比）。 */
function _getIncompatibleReason(s, oldSnap, newSnap) {
  if (!s) return "";
  const sRoot = _normPath(s.root);
  if (!sRoot) return "";
  for (const ref of [oldSnap, newSnap]) {
    if (!ref || !ref.root) continue;
    const rRoot = _normPath(ref.root);
    if (rRoot && rRoot !== sRoot) {
      return typeof t === "function"
        ? t("snapIncompatibleWithRole", s.root || "", ref.root || "")
        : "";
    }
  }
  return "";
}

/** 构建单条快照 DOM；展示顺序：路径 + 徽章右齐 → 时间与剩余空间 → 文件数与占用大小 → 备注 → 悬停快捷操作。 */
function buildSnapEl(s, pins, oldSnap, newSnap) {
  const same = typeof sameWinPath === "function" ? sameWinPath : (a, b) => a === b;
  const isOld = !!(state.oldPath && same(s.path, state.oldPath));
  const isNew = !!(state.newPath && same(s.path, state.newPath));
  const isFlash = !!_flashSnapPath && _normPath(s.path) === _flashSnapPath;
  const isPinned = !!(pins && pins.has(_normPath(s.path)));
  const incompReason = (isOld || isNew) ? "" : _getIncompatibleReason(s, oldSnap, newSnap);

  const el = document.createElement("div");
  el.className =
    "snap" +
    (isOld ? " sel-old" : "") +
    (isNew ? " sel-new" : "") +
    (isFlash ? " snap-flash" : "") +
    (isPinned ? " is-pinned" : "") +
    (incompReason ? " is-incompatible" : "");
  el.dataset.path = s.path;
  if (incompReason) el.title = incompReason;
  el.draggable = true;

  const isBrowseThis = state.treeMode === "browse" && isOld && isNew;
  const isZh = typeof LANG === "string" ? LANG !== "en" : true;
  const role = isBrowseThis
    ? `<span class="snap-role new-c">${isZh ? "浏览中" : "Viewing"}</span>`
    : (isOld ? `<span class="snap-role old-c">${t("pickOldLabel")}</span>` : "") +
      (isNew ? `<span class="snap-role new-c">${t("pickNewLabel")}</span>` : "");

  const zipTag = s.compressed
    ? `<span class="snap-zip" title="${escapeHtml(fmtBytes(s.file_size || 0))}">${t("tagCompressed")}</span>`
    : "";
  const rawRunId = Number(s.schedule_run_id);
  const schedRunId = Number.isInteger(rawRunId) && rawRunId > 0 ? rawRunId : 0;
  const legacyAuto = String(s.auto_source || s.trigger_kind || "").trim().toLowerCase();
  const autoTag = schedRunId > 0
    ? `<button type="button" draggable="false" class="snap-auto-tag is-link" data-act="sched-history" data-run-id="${schedRunId}" title="${escapeHtml(t("snapAutoRunTitle", schedRunId))}">${escapeHtml(t("snapAutoRunTag", schedRunId))}</button>`
    : legacyAuto
    ? `<span class="snap-auto-tag" title="${escapeHtml(t("snapAutoLegacyTitle"))}">${escapeHtml(t("snapAutoLegacyTag"))}</span>`
    : "";
  // 快照格式版本：做成与压缩标签同款的小徽章，结束右对齐、悬停只说明版本。
  const verNum = Number(s.format_version) || 0;
  const verTag = verNum > 0
    ? `<span class="snap-ver" title="${escapeHtml(t("snapVersionTitle", verNum))}">v${verNum}</span>`
    : "";
  const noteText = (s.note || "").trim();
  const noteLine = noteText
    ? `<div class="snap-note" draggable="false" data-act="note" title="${escapeHtml(t("noteTitle"))}">${escapeHtml(noteText)}</div>`
    : `<div class="snap-note snap-note-empty" draggable="false" data-act="note" title="${escapeHtml(t("noteTitle"))}">${escapeHtml(t("notePlaceholder"))}</div>`;
  // 顺序（1:1 对齐设计稿）：路径 + 徽章右齐 → 相对时间(短时间) + 剩余空间 → 文件数 + 占用大小 → 备注（最底）→ 悬停快捷操作
  const fullTime = s.scanned_at ? fmtTime(s.scanned_at) : "";
  const agoText = fmtAgo(s.scanned_at);
  const shortTime = typeof fmtShortTime === "function" ? fmtShortTime(s.scanned_at) : fullTime;
  const timeParts = [];
  if (agoText) timeParts.push(escapeHtml(agoText));
  if (shortTime) timeParts.push(`<span class="snap-short-time">(${escapeHtml(shortTime)})</span>`);
  const timeTitleAttr = fullTime ? ` title="${escapeHtml(fullTime)}"` : "";
  const freeText = s.free_size > 0
    ? `${t("freeLabel")} ${fmtBytes(s.free_size)}`
    : `${t("freeLabel")} ${t("freeUnknown")}`;
  const pinTitle = t(isPinned ? "snapUnpinTitle" : "snapPinTitle");
  const pinBtn =
    `<button type="button" draggable="false" class="snap-pin${isPinned ? " is-on" : ""}" data-act="pin"` +
    ` title="${escapeHtml(pinTitle)}" aria-label="${escapeHtml(pinTitle)}"` +
    ` aria-pressed="${isPinned ? "true" : "false"}"></button>`;
  el.innerHTML = `
    <div class="snap-root">
      <span class="snap-root-path" title="${escapeHtml(s.root)}">${escapeHtml(s.root)}</span>
      <span class="snap-root-side">${role}${autoTag}${zipTag}${verTag}${pinBtn}</span>
    </div>
    <div class="snap-time"${timeTitleAttr}>
      <span class="snap-ago">${timeParts.join(" ")}</span>
      <span class="snap-free">${escapeHtml(freeText)}</span>
    </div>
    <div class="snap-meta">
      <span class="snap-files">${escapeHtml(t("filesN", (s.file_count || 0).toLocaleString()))}</span>
      <span class="snap-size" title="${escapeHtml(t("snapSizeTitle"))}">${escapeHtml(`${t("usedLabel")} ${fmtBytes(snapshotDisplaySize(s))}`)}</span>
    </div>
    ${noteLine}
    <div class="snap-acts">
      <button type="button" draggable="false" class="snap-act old" data-act="old">${t("setAsBase")}</button>
      <button type="button" draggable="false" class="snap-act new" data-act="new">${t("setAsCurrent")}</button>
      <button type="button" draggable="false" class="snap-act browse" data-act="browse" title="${escapeHtml(t("browseSnapshotTitle"))}">${t("browseSnapshot")}</button>
      <button type="button" draggable="false" class="snap-act move-btn" data-act="move">${t("folderMove")}</button>
      <button type="button" draggable="false" class="snap-act del" data-act="del">${t("delete")}</button>
    </div>`;
  return { el, isFlash };
}

let _lastSnapRenderSig = "";

function _computeSnapRenderSig() {
  const pins = getPinnedList().join("\x1f");
  const order = state.snapSort === "manual" ? getSnapshotOrderList().join("\x1f") : "";
  const collapsedSig = Object.keys(state.folderCollapsed || {})
    .sort()
    .map((k) => `${k}=${state.folderCollapsed[k] ? 1 : 0}`)
    .join("\x1f");
  const snapsSig = (state.snapshots || [])
    .map((s) =>
      s
        ? [
            s.path || "",
            s.root || "",
            s.folder || "",
            s.note || "",
            s.scanned_at || "",
            s.compressed ? 1 : 0,
            s.file_size || 0,
            s.schedule_run_id || 0,
            s.auto_source || "",
            s.trigger_kind || "",
            s.free_size || 0,
            s.file_count || 0,
            s.total_size || 0,
            s.format_version || 0,
          ].join("|")
        : ""
    )
    .join("\x1e");
  return [
    typeof LANG === "string" ? LANG : "",
    state.snapSort || "",
    state.oldPath || "",
    state.newPath || "",
    state.treeMode || "",
    _flashSnapPath || "",
    pins,
    order,
    collapsedSig,
    (state.folders || []).join("\x1f"),
    snapsSig,
  ].join("\x1d");
}

function renderSnapshotList(opts) {
  const list = $("#snapshotList");
  if (!list) return;
  hideBootSkeleton();
  _ensureSnapshotListDragWired(list);
  _syncSortModeFromSettings();
  const nextSig = _computeSnapRenderSig();
  if (opts && opts.ifChanged && nextSig === _lastSnapRenderSig && list.childElementCount > 0) {
    return;
  }
  _lastSnapRenderSig = nextSig;
  _resetSnapDragState();
  _snapByNormPath = new Map();
  list.innerHTML = "";
  if (state.snapshots.length === 0 && !(state.folders && state.folders.length)) {
    list.innerHTML = `<div class="side-empty">${t("noSnapshots")}</div>`;
    return;
  }
  const { pins, groups, folderNames, sectionOrder } = _sortAndGroupSnapshots();
  const findSnap = typeof snapByPath === "function" ? snapByPath : () => null;
  const oldSnap = state.oldPath ? findSnap(state.oldPath) : null;
  const newSnap = state.newPath ? findSnap(state.newPath) : null;
  let flashEl = null;
  const frag = document.createDocumentFragment();

  for (const fname of sectionOrder) {
    const items = groups.get(fname) || [];
    // 无任何快照且无真实文件夹时，不画「未归类」空壳
    if (fname === "" && items.length === 0 && folderNames.length === 0) continue;
    // 空的未归类区：若有文件夹也保留，方便放回
    const section = document.createElement("div");
    section.className = "snap-folder" + (fname ? "" : " snap-folder-root");
    section.dataset.folder = fname;
    section.dataset.count = String(items.length);

    const head = document.createElement("div");
    head.className = "snap-folder-head";
    const collapsed = isFolderCollapsed(fname);
    const label =
      fname === ""
        ? t("folderUnfiled")
        : fname;
    head.innerHTML = `
      <button type="button" class="snap-folder-toggle${collapsed ? "" : " is-open"}" data-act="toggle" aria-expanded="${collapsed ? "false" : "true"}" title="">
        <svg class="snap-folder-caret-svg" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 3.75L10.25 8 6 12.25"/></svg>
        <span class="snap-folder-name">${escapeHtml(label)}</span>
        <span class="snap-folder-count">${escapeHtml(t("folderCount", items.length))}</span>
      </button>`;
    section.appendChild(head);

    const body = document.createElement("div");
    body.className = "snap-folder-body" + (collapsed ? " is-collapsed" : "");
    if (items.length === 0) {
      const empty = document.createElement("div");
      empty.className = "snap-folder-empty";
      empty.textContent = t("folderEmpty");
      body.appendChild(empty);
    } else {
      for (const s of items) {
        if (s && s.path) _snapByNormPath.set(_normPath(s.path), s);
        const { el, isFlash } = buildSnapEl(s, pins, oldSnap, newSnap);
        body.appendChild(el);
        if (isFlash) flashEl = el;
      }
    }
    section.appendChild(body);
    frag.appendChild(section);
  }
  list.appendChild(frag);

  if (flashEl) {
    try {
      flashEl.scrollIntoView({ block: "nearest", behavior: "smooth" });
    } catch (e) {
      try {
        flashEl.scrollIntoView(false);
      } catch (e2) {}
    }
  }
}

/** 备注对话框状态。 */
let _noteTarget = null; // 当前编辑的 snapshot 摘要
/** 正在落盘的备注 path → 防止连点重复提交。 */
const _noteSavingPaths = new Set();

/** 文件夹对话框：create | rename | move */
let _folderDialog = null; // { mode, folder?, snap? }

function openFolderNameDialog({ mode, title, initial, onSave }) {
  _folderDialog = { mode, onSave };
  const overlay = $("#folderOverlay");
  const titleEl = $("#folderDialogTitle");
  const hint = $("#folderDialogHint");
  const input = $("#folderNameInput");
  const pick = $("#folderPickList");
  const nameRow = $("#folderNameRow");
  if (titleEl) titleEl.textContent = title;
  if (hint) hint.textContent = "";
  if (pick) {
    pick.innerHTML = "";
    pick.classList.add("hidden");
  }
  if (nameRow) nameRow.classList.remove("hidden");
  if (input) {
    input.value = initial || "";
    input.placeholder = t("folderNamePlaceholder");
    input.disabled = false;
    input.classList.remove("hidden");
  }
  const saveBtn = $("#folderSaveBtn");
  if (saveBtn) {
    saveBtn.classList.remove("hidden");
    saveBtn.disabled = false;
  }
  if (overlay) overlay.classList.remove("hidden");
  setTimeout(() => {
    try {
      if (input) {
        input.focus();
        input.select();
      }
    } catch (e) {}
  }, 30);
}

function openFolderPickDialog({ title, current, options, onPick }) {
  _folderDialog = { mode: "move", onPick };
  const overlay = $("#folderOverlay");
  const titleEl = $("#folderDialogTitle");
  const hint = $("#folderDialogHint");
  const input = $("#folderNameInput");
  const nameRow = $("#folderNameRow");
  const pick = $("#folderPickList");
  if (titleEl) titleEl.textContent = title;
  if (hint) hint.textContent = t("folderMoveTitle");
  if (nameRow) nameRow.classList.add("hidden");
  if (input) {
    input.value = "";
    input.classList.add("hidden");
  }
  const saveBtn = $("#folderSaveBtn");
  if (saveBtn) saveBtn.classList.add("hidden");
  if (pick) {
    pick.innerHTML = "";
    pick.classList.remove("hidden");
    for (const opt of options) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className =
        "folder-pick-item" +
        (opt.value === current ? " is-current" : "");
      btn.textContent = opt.label;
      btn.disabled = opt.value === current;
      btn.onclick = () => {
        closeFolderDialog();
        if (onPick) onPick(opt.value);
      };
      pick.appendChild(btn);
    }
  }
  if (overlay) overlay.classList.remove("hidden");
}

function closeFolderDialog() {
  const overlay = $("#folderOverlay");
  if (overlay) overlay.classList.add("hidden");
  _folderDialog = null;
  const input = $("#folderNameInput");
  if (input) {
    input.disabled = false;
    input.classList.remove("hidden");
  }
  const nameRow = $("#folderNameRow");
  if (nameRow) nameRow.classList.remove("hidden");
  const pick = $("#folderPickList");
  if (pick) {
    pick.innerHTML = "";
    pick.classList.add("hidden");
  }
  const saveBtn = $("#folderSaveBtn");
  if (saveBtn) {
    saveBtn.disabled = false;
    saveBtn.classList.remove("hidden");
  }
}

async function submitFolderDialog() {
  const dlg = _folderDialog;
  if (!dlg) {
    closeFolderDialog();
    return;
  }
  if (dlg.mode === "move") {
    // 选择列表用点击项提交
    return;
  }
  const input = $("#folderNameInput");
  const name = input ? String(input.value || "").trim() : "";
  if (!name) {
    toast(t("folderNameInvalid"), true);
    return;
  }
  const saveBtn = $("#folderSaveBtn");
  if (saveBtn) saveBtn.disabled = true;
  if (input) input.disabled = true;
  try {
    if (dlg.onSave) await dlg.onSave(name);
  } finally {
    if (saveBtn) saveBtn.disabled = false;
    if (input) input.disabled = false;
  }
}

function openCreateFolderDialog() {
  openFolderNameDialog({
    mode: "create",
    title: t("folderDialogCreateTitle"),
    initial: "",
    onSave: async (name) => {
      let res;
      try {
        res = await state.api.create_snapshot_folder(name);
      } catch (e) {
        toast(t("folderCreateFailed", e), true);
        return;
      }
      if (res && res.error) {
        toast(t("folderCreateFailed", res.error), true);
        return;
      }
      closeFolderDialog();
      await loadSnapshots({ quiet: true });
      toast(t("folderCreated", (res && res.folder) || name));
    },
  });
}

function openRenameFolderDialog(folder) {
  openFolderNameDialog({
    mode: "rename",
    title: t("folderDialogRenameTitle"),
    initial: folder || "",
    onSave: async (name) => {
      let res;
      try {
        res = await state.api.rename_snapshot_folder(folder, name);
      } catch (e) {
        toast(t("folderRenameFailed", e), true);
        return;
      }
      if (res && res.error) {
        toast(t("folderRenameFailed", res.error), true);
        return;
      }
      // 折叠状态跟着改名，保留用户当前的展开或折叠状态（以服务端规范化后的最终名称为准）
      const finalName = (res && res.folder) || name;
      const wasCollapsed = isFolderCollapsed(folder);
      delete state.folderCollapsed[folder];
      state.folderCollapsed[finalName] = wasCollapsed;
      closeFolderDialog();
      // 路径会变：刷新列表；对比选中与自定义顺序若在该夹内需靠 load 后 path 更新
      const oldInFolder = state.snapshots.filter((s) => (s.folder || "") === folder);
      const oldPaths = new Set(oldInFolder.map((s) => s.path));
      const oldByNorm = new Map(oldInFolder.map((s) => [_normPath(s.path), s]));
      await loadSnapshots({ quiet: true });
      if (res && Array.isArray(res.snapshot_order)) {
        (state._settings = state._settings || {}).snapshot_order = res.snapshot_order;
      } else {
        _remapSnapshotOrderAfterMove(oldPaths, oldByNorm);
      }
      if (res && Array.isArray(res.pinned_snapshots)) {
        (state._settings = state._settings || {}).pinned_snapshots = res.pinned_snapshots;
      } else {
        _remapPinnedSnapshotsAfterMove(oldPaths, oldByNorm);
      }
      renderSnapshotList();
      // 尝试按 content_key 或 basename 对齐 old/new 选择（路径变了）
      _remapSelectionAfterMove(oldPaths);
      toast(t("folderRenamed", (res && res.folder) || name));
    },
  });
}

function openMoveFolderDialog(s) {
  if (!s || !s.path) return;
  const current = s.folder || "";
  const options = [
    { value: "", label: t("folderMoveRoot") },
    ...((state.folders || []).map((n) => ({ value: n, label: n }))),
  ];
  openFolderPickDialog({
    title: t("folderDialogMoveTitle"),
    current,
    options,
    onPick: async (folder) => {
      const prevPath = s.path;
      let res;
      try {
        res = await state.api.move_snapshot_to_folder(prevPath, folder || "");
      } catch (e) {
        toast(t("folderMoveFailed", e), true);
        return;
      }
      if (res && res.error) {
        toast(t("folderMoveFailed", res.error), true);
        return;
      }
      const newPath = res && res.path ? res.path : prevPath;
      const same = typeof sameWinPath === "function" ? sameWinPath : (a, b) => a === b;
      if (same(state.oldPath, prevPath)) state.oldPath = newPath;
      if (same(state.newPath, prevPath)) state.newPath = newPath;
      if (state.importedPaths[_normPath(prevPath)]) {
        delete state.importedPaths[_normPath(prevPath)];
        // 移入默认目录管理范围，不再算导入
      }
      if (res && Array.isArray(res.snapshot_order)) {
        (state._settings = state._settings || {}).snapshot_order = res.snapshot_order;
      } else {
        _replaceSnapshotOrderPath(prevPath, newPath);
      }
      if (res && Array.isArray(res.pinned_snapshots)) {
        (state._settings = state._settings || {}).pinned_snapshots = res.pinned_snapshots;
      } else {
        _replacePinnedSnapshotPath(prevPath, newPath);
      }
      await loadSnapshots({ quiet: true });
      toast(t("folderMoved"));
    },
  });
}

/** 文件夹重命名后，用「旧路径集合」对齐仍选中的快照（按文件名）。 */
function _remapSelectionAfterMove(oldPathSet) {
  if (!oldPathSet || !oldPathSet.size) return;
  const normSet = new Set([...oldPathSet].map(_normPath));
  const byBase = new Map();
  for (const s of state.snapshots) {
    const base = String(s.path || "").replace(/^.*[\\/]/, "");
    if (base) byBase.set(base.toLowerCase(), s.path);
  }
  const mapOne = (p) => {
    if (!p || !normSet.has(_normPath(p))) return p;
    const base = String(p).replace(/^.*[\\/]/, "").toLowerCase();
    return byBase.get(base) || p;
  };
  state.oldPath = mapOne(state.oldPath);
  state.newPath = mapOne(state.newPath);
  updatePickers();
}

// ---- 文件夹右键菜单 ----

let _folderCtx = null; // { folder, count }

function openFolderCtxMenu(e, folder, count) {
  _folderCtx = { folder, count };
  const menu = $("#folderCtxMenu");
  menu.classList.remove("hidden");
  const mw = menu.offsetWidth, mh = menu.offsetHeight;
  menu.style.left = `${Math.min(e.clientX, window.innerWidth - mw - 6)}px`;
  menu.style.top = `${Math.min(e.clientY, window.innerHeight - mh - 6)}px`;
}

function closeFolderCtxMenu() {
  $("#folderCtxMenu").classList.add("hidden");
  _folderCtx = null;
}

function folderCtxCommand(cmd) {
  const ctx = _folderCtx;
  closeFolderCtxMenu();
  if (!ctx) return;
  if (cmd === "rename") {
    openRenameFolderDialog(ctx.folder);
  } else if (cmd === "delete") {
    deleteSnapshotFolder(ctx.folder, ctx.count);
  }
}

async function deleteSnapshotFolder(name, itemCount) {
  if (!name) return;
  const count = Math.max(0, Number(itemCount) || 0);
  let deleteSnapshots = false;
  if (count > 0) {
    const result = await showConfirmDialog({
      title: t("folderDelete"),
      message: t("folderDeleteConfirmWithItems", name, count),
      okText: t("folderDelete"),
      checkboxLabel: t("folderDeleteSnapshots"),
      checkboxLabelChecked: t("folderDeleteSnapshotsChecked"),
      checkboxDefault: false,
    });
    if (!result) return;
    deleteSnapshots = !!(result && result.checked);
  } else {
    const ok = await showConfirmDialog({
      title: t("folderDelete"),
      message: t("folderDeleteConfirm", name),
      okText: t("folderDelete"),
      danger: true,
    });
    if (!ok) return;
  }

  // 夹内快照若正被选中/对比，先记下以便清掉
  const inFolder = state.snapshots.filter((s) => (s.folder || "") === name);
  const paths = new Set(inFolder.map((s) => s.path));
  const oldByNorm = new Map(inFolder.map((s) => [_normPath(s.path), s]));
  const pathKeys = new Set(inFolder.map((s) => _normPath(s.path)));
  const hitCompare =
    pathKeys.has(_normPath(state.oldPath)) || pathKeys.has(_normPath(state.newPath));

  let res;
  try {
    if (deleteSnapshots) {
      res = await state.api.delete_snapshot_folder(name, true, false, false);
    } else {
      res = await state.api.delete_snapshot_folder(name, false, false, true);
    }
  } catch (e) {
    toast(t("folderDeleteFailed", e), true);
    return;
  }
  if (res && res.error) {
    toast(t("folderDeleteFailed", res.error), true);
    return;
  }
  if (pathKeys.has(_normPath(state.oldPath))) state.oldPath = "";
  if (pathKeys.has(_normPath(state.newPath))) state.newPath = "";
  for (const p of paths) delete state.importedPaths[_normPath(p)];
  if (deleteSnapshots) {
    unpinSnapshots([...paths]);
    _removeSnapshotOrderPaths([...paths]);
  }
  if (state.compared && hitCompare) resetCompareView();
  delete state.folderCollapsed[name];
  await loadSnapshots({ quiet: true });
  if (!deleteSnapshots) {
    if (res && Array.isArray(res.snapshot_order)) {
      (state._settings = state._settings || {}).snapshot_order = res.snapshot_order;
    } else {
      _remapSnapshotOrderAfterMove(paths, oldByNorm);
    }
    if (res && Array.isArray(res.pinned_snapshots)) {
      (state._settings = state._settings || {}).pinned_snapshots = res.pinned_snapshots;
    } else {
      _remapPinnedSnapshotsAfterMove(paths, oldByNorm);
    }
    renderSnapshotList();
  }
  const moved = Number((res && res.count) || 0);
  if (moved > 0) {
    if (deleteSnapshots) {
      toast(t("folderDeletedRemoved", moved));
    } else {
      toast(t("folderDeletedMoved", moved));
    }
  } else {
    toast(t("folderDeleted"));
  }
  const renamed = (res && res.renamed) || [];
  if (renamed.length) {
    setTimeout(() => toastWarn(t("folderDeletedRenamed", renamed)), 600);
  }
}

function openNoteDialog(s) {
  if (!s || !s.path) {
    toast(t("noteNeedSnapshot"));
    return;
  }
  _noteTarget = s;
  const input = $("#noteInput");
  const hint = $("#noteDialogHint");
  if (hint) hint.textContent = t("noteFor", s.root || s.path || "");
  if (input) {
    input.value = s.note || "";
    input.placeholder = t("notePlaceholder");
    input.disabled = false;
  }
  const saveBtn = $("#noteSaveBtn");
  if (saveBtn) saveBtn.disabled = false;
  $("#noteOverlay").classList.remove("hidden");
  setTimeout(() => {
    try {
      input.focus();
      input.select();
    } catch (e) {}
  }, 30);
}

function closeNoteDialog() {
  $("#noteOverlay").classList.add("hidden");
  _noteTarget = null;
  const input = $("#noteInput");
  if (input) input.disabled = false;
  const saveBtn = $("#noteSaveBtn");
  if (saveBtn) saveBtn.disabled = false;
}

/**
 * 保存备注：先关对话框 + 乐观更新列表 + toast「正在保存」，
 * 再异步写文件，避免 .dbz 重写时界面像卡住。
 */
async function saveNoteDialog(raw) {
  const s = _noteTarget;
  if (!s || !s.path) {
    closeNoteDialog();
    return;
  }
  const path = s.path;
  if (_noteSavingPaths.has(path)) return;

  const text = (raw == null ? "" : String(raw)).trim();
  const prev = (s.note || "").trim();
  // 未改动：直接关，不写盘
  if (text === prev) {
    closeNoteDialog();
    return;
  }

  _noteSavingPaths.add(path);
  // 乐观更新并立刻关闭，不 await 写盘
  for (const item of state.snapshots) {
    if (item.path === path) item.note = text;
  }
  closeNoteDialog();
  renderSnapshotList();
  updatePickers();
  toast(t("noteSaving"));

  let res;
  try {
    res = await state.api.set_snapshot_note(path, text);
  } catch (e) {
    for (const item of state.snapshots) {
      if (item.path === path) item.note = prev;
    }
    renderSnapshotList();
    updatePickers();
    toast(String(e), true);
    _noteSavingPaths.delete(path);
    return;
  }
  _noteSavingPaths.delete(path);

  if (res && res.error) {
    for (const item of state.snapshots) {
      if (item.path === path) item.note = prev;
    }
    renderSnapshotList();
    updatePickers();
    toast(res.error, true);
    return;
  }

  const finalText = res && res.note != null ? String(res.note) : text;
  for (const item of state.snapshots) {
    if (item.path === path) item.note = finalText;
  }
  renderSnapshotList();
  updatePickers();
  toast(finalText ? t("noteSaved") : t("noteCleared"));
}

/** 编辑快照备注（应用内对话框，写入快照文件本身）。 */
function editSnapshotNote(s) {
  openNoteDialog(s);
}

async function deleteSnapshot(path) {
  if (!path) return;
  // 无增量信息：不写正文；勾选放底栏脚注级，主按钮表达默认进回收站
  const result = await showConfirmDialog({
    title: t("snapshotDeleteTitle"),
    okText: t("deleteToRecycle"),
    okTextChecked: t("deletePermanent"),
    danger: true,
    checkboxLabel: t("pendingPermanent"),
    checkboxDefault: false,
  });
  if (!result) return;
  const permanent = !!(result && result.checked);

  let res;
  try {
    res = await state.api.delete_snapshot(path, permanent);
  } catch (err) {
    toast(t("deleteFailed", err), true);
    return;
  }
  if (res && res.error) {
    toast(res.error, true);
    return;
  }
  // 播放 240ms 左滑塌缩退场动画后再刷新列表
  const reduced = typeof isMotionReduced === "function" && isMotionReduced();
  const cardEl = !reduced && Array.from(document.querySelectorAll("#snapshotList .snap")).find(
    (n) => (typeof sameWinPath === "function" ? sameWinPath(n.dataset.path, path) : n.dataset.path === path)
  );
  if (cardEl) {
    cardEl.classList.add("is-deleting");
    const scale = parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--mp-scale")) || 1;
    await new Promise((r) => setTimeout(r, Math.max(80, Math.round(240 * scale))));
  }
  // 被删的快照若正参与对比，结果树已成无源之水，清掉回到空态。
  const same = typeof sameWinPath === "function" ? sameWinPath : (a, b) => a === b;
  const inCompare = same(path, state.oldPath) || same(path, state.newPath);
  if (same(state.oldPath, path)) state.oldPath = "";
  if (same(state.newPath, path)) state.newPath = "";
  delete state.importedPaths[_normPath(path)];
  unpinSnapshots([path]);
  _removeSnapshotOrderPaths([path]);
  if (state.compared && inCompare) resetCompareView();
  await loadSnapshots({ quiet: true });
  toast(
    permanent ? t("snapshotDeletedPermanent") : t("snapshotDeletedRecycle")
  );
}

/** 清空对比结果区域，回到初始空态（快照列表不动）。 */
function resetCompareView() {
  if (typeof clearTreeSelection === "function") clearTreeSelection();
  if (typeof clearSessionDeleted === "function") clearSessionDeleted();
  state.compared = false;
  state.treeMode = "compare";
  state.searchIncludeUnchanged = false;
  state.compareRoot = "";
  state._topNodes = null;
  if (typeof clearChildrenCache === "function") clearChildrenCache();
  else {
    state._childrenCache = {};
    state._openPaths = {};
    state._childrenInflight = {};
  }
  state._lastSummary = null;
  state._lastCompareKey = "";
  state._lastComparePaths = "";
  if (typeof resetSearchPreheatUi === "function") resetSearchPreheatUi();
  else {
    state.searchPreheat = "idle";
    state.searchPreheatKey = "";
  }
  clearTreeSearch();
  $("#summaryBar").classList.add("hidden");
  const fbRow = $("#sizeFallbackRow");
  if (fbRow) fbRow.classList.add("hidden");
  const fbNote = $("#sizeFallbackNote");
  if (fbNote) {
    fbNote.textContent = "";
    fbNote.classList.add("hidden");
  }
  const srcHint = $("#sizeSourceHint");
  if (srcHint) {
    srcHint.classList.add("hidden");
    srcHint.classList.remove("is-fallback");
    srcHint.removeAttribute("title");
  }
  const sortMenu = $("#sortMenu");
  if (sortMenu) sortMenu.classList.add("hidden");
  const filterMenu = $("#filterMenu");
  if (filterMenu) filterMenu.classList.add("hidden");
  $("#skipWarn").classList.add("hidden");
  $("#tree").innerHTML = "";
  $("#emptyState").classList.remove("hidden");
  if (window.WsmcTreeEnhancer && typeof window.WsmcTreeEnhancer.onCompareReset === "function") {
    window.WsmcTreeEnhancer.onCompareReset();
  }
  // 释放后端对比会话与内存搜索索引，避免清空后仍占内存、再推就绪事件
  try {
    const p = state.api && state.api.close_diff_session && state.api.close_diff_session();
    if (p && typeof p.catch === "function") p.catch(() => {});
  } catch (_) { /* 后端不可用时忽略 */ }
}
