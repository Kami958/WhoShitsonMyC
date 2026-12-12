/* 待删除队列（状态、入队/移除、排序、列表渲染与对比树定位；会话内，不写 yaml） */
"use strict";

/**
 * items[].result: null | { status: 'ok'|'missing'|'blacklist'|'blocked'|'fail', message?: string }
 * @type {{ items: Array, permanent: boolean, executing: boolean, batch: ?object, lastResult: ?object, sort: string }}
 */
const _pending = {
  items: [],
  permanent: false,
  executing: false,
  // 批量执行中：{total, done, ok, fail, released, currentId, currentRoot, currentRel, items}
  batch: null,
  // 上一次批量执行的结果行：{ok, fail, bytes, finished}，执行完留在底部，直到下一次执行或清空
  lastResult: null,
  // 待删除列表排序：added-desc|added-asc|delta-desc|pct-desc|size-desc|name-asc 等
  sort: "added-desc",
};

let _pendingIdSeq = 1;

function pendingItemKey(root, rel) {
  const norm =
    typeof normWinPathKey === "function"
      ? normWinPathKey
      : (p) => String(p || "").trim().replace(/\//g, "\\").replace(/\\+$/, "").toLowerCase();
  return `${norm(root)}\0${norm(rel)}`;
}

/** child 是否在 parent 之下（路径前缀比较，不看大小写，末尾斜杠先去掉）。 */
function pendingPathUnder(child, parent) {
  const norm = (s) => String(s || "").toLowerCase().replace(/\\+$/, "");
  const c = norm(child);
  const p = norm(parent);
  if (!c || !p || c === p) return false;
  return c.startsWith(`${p}\\`);
}

function _buildPendingItem(root, rel, node) {
  const full = fullPath(root, rel);
  const oldSize = Number(node && node.old_size) || 0;
  const newSize = Number(node && node.new_size) || 0;
  return {
    id: `p${_pendingIdSeq++}`,
    root,
    rel,
    name: (node && (node.name || node.path)) || rel,
    isDir: !!(node && node.is_dir),
    full,
    size: Number(node && (node.new_size != null ? node.new_size : node.old_size)) || 0,
    oldSize,
    newSize,
    delta: Number(node && node.delta) || (newSize - oldSize),
    addedAt: Date.now(),
    result: null,
  };
}

/**
 * 右键「加入待删除」：入队并打开待删除页签。
 */
function addCompareNodeToPending(node) {
  if (!state.compareRoot) {
    toast(t("deleteFail"), true);
    return;
  }
  const rel = (node && node.path) || "";
  if (!rel) {
    toast(t("deleteBlockedRoot"), true);
    return;
  }
  const root = state.compareRoot;
  const key = pendingItemKey(root, rel);
  if (_pending.items.some((it) => pendingItemKey(it.root, it.rel) === key)) {
    toast(t("pendingExists"));
    if (typeof switchPendingView === "function") switchPendingView("queue");
    openToolPanel("pending");
    return;
  }
  _pending.items.push(_buildPendingItem(root, rel, node));
  renderPendingList();
  if (typeof switchPendingView === "function") switchPendingView("queue");
  openToolPanel("pending");
  toast(t("pendingAdded"));
}

/** 批量加入待删除；nodes 为对比树节点摘要列表。 */
function addCompareNodesToPending(nodes) {
  const list = Array.isArray(nodes) ? nodes : [];
  if (!list.length) {
    toastWarn(t("treeSelectNeed"));
    return { added: 0, skippedDup: 0 };
  }
  if (!state.compareRoot) {
    toast(t("deleteFail"), true);
    return { added: 0, skippedDup: 0 };
  }
  const root = state.compareRoot;
  let added = 0;
  let skippedDup = 0;
  for (const node of list) {
    const rel = (node && node.path) || "";
    if (!rel) continue;
    const key = pendingItemKey(root, rel);
    if (_pending.items.some((it) => pendingItemKey(it.root, it.rel) === key)) {
      skippedDup += 1;
      continue;
    }
    _pending.items.push(_buildPendingItem(root, rel, node));
    added += 1;
  }
  if (added > 0) {
    renderPendingList();
    if (typeof switchPendingView === "function") switchPendingView("queue");
    openToolPanel("pending");
    toast(t("pendingAddedN", added));
  } else if (skippedDup > 0) {
    toast(t("pendingExists"));
    if (typeof switchPendingView === "function") switchPendingView("queue");
    openToolPanel("pending");
  } else {
    toastWarn(t("treeSelectNeed"));
  }
  return { added, skippedDup };
}

let _lastPendingBadgeCount = 0;

function removePendingItem(id) {
  const rowEl = pendingRowElement(String(id));
  // 立即从业务数组剔除并更新角标/按钮禁用态，防止动画期间点击「执行删除」误删或连删闪回
  _pending.items = _pending.items.filter((it) => it.id !== id);
  if (!_pending.items.length) _pending.lastResult = null;
  if (typeof renderPendingProgress === "function") renderPendingProgress();
  updatePendingBadge();

  const empty = $("#pendingEmpty");
  const reduced = typeof isMotionReduced === "function" && isMotionReduced();
  if (rowEl && !reduced) {
    rowEl.classList.add("is-removing");
    const scale = parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--mp-scale")) || 1;
    setTimeout(() => {
      if (rowEl.isConnected) rowEl.remove();
      if (empty) empty.classList.toggle("hidden", (_pending.items || []).length > 0);
    }, Math.max(80, Math.round(250 * scale)));
    return;
  }
  if (rowEl && rowEl.isConnected) rowEl.remove();
  if (empty) empty.classList.toggle("hidden", (_pending.items || []).length > 0);
}

function clearPendingList() {
  if (!_pending.items.length) return;
  _pending.items = [];
  // 列表已经空了，上一次执行留下的汇总行不再保留
  _pending.lastResult = null;
  if (typeof renderPendingProgress === "function") renderPendingProgress();
  renderPendingList();
}

/** 未执行完、仍可再删的条目数（用于执行按钮状态）。 */
function pendingActiveCount() {
  return _pending.items.filter((it) => !it.result || it.result.status !== "ok").length;
}

/** 同步执行/清空按钮禁用态、顶部工具栏计数角标（#071 弹跳波纹）及列表统计摘要。 */
function updatePendingBadge() {
  const n = _pending.items.length;
  const active = pendingActiveCount();
  const execBtn = $("#pendingExecuteBtn");
  if (execBtn) execBtn.disabled = active === 0 || _pending.executing;
  const clearBtn = $("#pendingClearBtn");
  if (clearBtn) clearBtn.disabled = n === 0 || _pending.executing;

  const pill = $("#toolPendingPill");
  if (pill) {
    pill.textContent = n > 0 ? String(n) : "";
    pill.classList.toggle("hidden", n <= 0);
    if (n > _lastPendingBadgeCount && typeof pulseBadge === "function") {
      pulseBadge(pill);
    }
  }
  _lastPendingBadgeCount = n;

  const summaryEl = $("#pendingSummary");
  if (summaryEl) {
    const isZh = typeof LANG === "string" ? LANG !== "en" : true;
    summaryEl.textContent = n > 0
      ? (isZh ? `共 ${n} 项（待处理 ${active}），点击可定位对比树` : `${n} items (${active} pending), click to locate`)
      : (isZh ? "待删除清单" : "Delete queue");
  }
}

// 排序项：key + 默认方向。选中后再次点击同一项切换正倒序。
const PENDING_SORT_OPTIONS = [
  { key: "added", dir: "desc", i18nKey: "pendingSortAdded" }, // 默认：加入时间
  { key: "delta", dir: "desc", i18nKey: "pendingSortDelta" }, // 变化大小
  { key: "pct", dir: "desc", i18nKey: "pendingSortPct" },     // 变化比例
  { key: "size", dir: "desc", i18nKey: "pendingSortSize" },   // 占用大小
  { key: "name", dir: "asc", i18nKey: "pendingSortName" },    // 名称
];

/** 把 "added-desc" 拆成 { key, dir }。 */
function _splitPendingSort(v) {
  const s = String(v || "added-desc");
  const i = s.lastIndexOf("-");
  return i > 0 ? { key: s.slice(0, i), dir: s.slice(i + 1) } : { key: s, dir: "desc" };
}

/** 把 { key, dir } 拼成 "added-desc"。 */
function _joinPendingSort(key, dir) {
  return `${key}-${dir}`;
}

function _pendingDelta(it) {
  if (!it) return 0;
  if (it.delta != null && Number.isFinite(Number(it.delta))) return Number(it.delta);
  return (Number(it.newSize) || 0) - (Number(it.oldSize) || 0);
}

function _pendingPct(it) {
  const oldSize = Number(it && it.oldSize) || 0;
  const delta = Math.abs(_pendingDelta(it));
  if (oldSize > 0) return delta / oldSize;
  return delta !== 0 ? Number.POSITIVE_INFINITY : 0;
}

function sortedPendingItems(items) {
  const list = Array.isArray(items) ? items.slice() : [];
  const { key, dir } = _splitPendingSort(_pending.sort || "added-desc");
  const loc = typeof cmpLocale === "function" ? cmpLocale() : undefined;
  const byPath = (a, b) =>
    String(a.full || a.rel || "").localeCompare(String(b.full || b.rel || ""), loc);
  // 先定义升序比较器，dir=desc 时整体取反。
  let cmp;
  if (key === "delta") {
    cmp = (a, b) =>
      Math.abs(_pendingDelta(a)) - Math.abs(_pendingDelta(b)) ||
      (Number(a.size) || 0) - (Number(b.size) || 0) ||
      byPath(a, b);
  } else if (key === "pct") {
    cmp = (a, b) =>
      _pendingPct(a) - _pendingPct(b) ||
      Math.abs(_pendingDelta(a)) - Math.abs(_pendingDelta(b)) ||
      byPath(a, b);
  } else if (key === "size") {
    cmp = (a, b) =>
      (Number(a.size) || 0) - (Number(b.size) || 0) ||
      byPath(a, b);
  } else if (key === "name") {
    cmp = (a, b) =>
      String(a.name || a.rel || "").localeCompare(String(b.name || b.rel || ""), loc) ||
      byPath(a, b);
  } else {
    // added：先加入的在前
    cmp = (a, b) => (a.addedAt || 0) - (b.addedAt || 0) || byPath(a, b);
  }
  if (dir === "desc") {
    const asc = cmp;
    cmp = (a, b) => -asc(a, b);
  }
  list.sort(cmp);
  return list;
}

function syncPendingSortChrome() {
  const { key, dir } = _splitPendingSort(_pending.sort || "added-desc");
  const btn = $("#pendingSortBtn");
  const opt = PENDING_SORT_OPTIONS.find((o) => o.key === key) || PENDING_SORT_OPTIONS[0];
  if (btn) {
    const active = _pending.sort !== "added-desc";
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-expanded", "false");
    const dot = btn.querySelector(".rd-dot-badge");
    if (dot) dot.classList.toggle("hidden", !active);
    const title = opt
      ? `${t(opt.i18nKey)} · ${t(dir === "asc" ? "pendingSortAsc" : "pendingSortDesc")}`
      : t("pendingSortTitle");
    btn.title = title;
    btn.setAttribute("data-i18n-title", "pendingSortTitle");
  }
}

function closePendingSortMenu() {
  const menu = $("#pendingSortMenu");
  const btn = $("#pendingSortBtn");
  if (menu) menu.classList.add("hidden");
  if (btn) btn.setAttribute("aria-expanded", "false");
}

function openPendingSortMenu(anchor) {
  const menu = $("#pendingSortMenu");
  const btn = $("#pendingSortBtn");
  if (!menu || !anchor) return;
  if (_pending.executing) return;
  if (!menu.classList.contains("hidden")) {
    closePendingSortMenu();
    return;
  }
  if (typeof closeSummaryMenus === "function") closeSummaryMenus();
  if (menu.parentElement !== document.body) {
    document.body.appendChild(menu);
  }
  const pairedOptions = [];
  for (const opt of PENDING_SORT_OPTIONS) {
    pairedOptions.push(
      { value: `${opt.key}-desc`, key: opt.i18nKey },
      { value: `${opt.key}-asc`, key: opt.i18nKey }
    );
  }
  if (typeof _fillIconMenu === "function") {
    _fillIconMenu(menu, pairedOptions, _pending.sort || "added-desc", (val) => {
      _pending.sort = val;
      syncPendingSortChrome();
      renderPendingList();
    });
  }
  const r = anchor.getBoundingClientRect();
  menu.classList.remove("hidden");
  const mw = menu.offsetWidth || 230;
  let left = r.right - mw;
  if (left < 8) left = 8;
  if (left + mw > window.innerWidth - 8) {
    left = Math.max(8, window.innerWidth - mw - 8);
  }
  let top = r.bottom + 4;
  const mh = menu.offsetHeight || 220;
  if (top + mh > window.innerHeight - 8) {
    top = Math.max(8, r.top - mh - 4);
  }
  menu.style.left = `${left}px`;
  menu.style.top = `${top}px`;
  if (btn) btn.setAttribute("aria-expanded", "true");
}

function pendingMetaLine(it) {
  const size = Number(it && it.size) || 0;
  const delta = _pendingDelta(it);
  const parts = [];
  if (size > 0) parts.push(fmtBytes(size));
  parts.push(delta !== 0 ? fmtDelta(delta) : "±0");
  return parts.join(" · ");
}

/** 一行的 HTML：整表渲染与执行中的单行刷新共用同一份模板。 */
function pendingRowHtml(it) {
  const icon = it.isDir ? "📁" : "📄";
  const st = it.result && it.result.status;
  const stClass = st ? ` is-${escapeHtml(st)}` : "";
  const stLabel = st ? pendingStatusLabel(st) : "";
  const stTitle = (it.result && it.result.message) || stLabel;
  const stBadgeCls = st === "ok" ? "rd-badge-ok"
    : st === "fail" ? "rd-badge-grow"
    : (st === "blocked" || st === "blacklist") ? "rd-badge-warn"
    : "rd-badge-muted";
  const badge = stLabel
    ? `<span class="pending-item-status rd-badge ${stBadgeCls}" title="${escapeHtml(stTitle)}">${escapeHtml(stLabel)}</span>`
    : "";
  const detail = pendingDetailMessage(it);
  const running = !!(_pending.batch && _pending.batch.currentId === it.id);
  const metaText = running ? pendingRunningText() : pendingMetaLine(it);
  return (
    `<div class="pending-item${stClass}${running ? " is-running" : ""}" data-id="${escapeHtml(it.id)}" title="${escapeHtml(t("pendingLocate"))}">` +
    `<div class="pending-item-head">` +
    `<div class="pending-item-main">` +
    `<span class="pending-item-icon" aria-hidden="true">${icon}</span>` +
    `<div class="pending-item-text">` +
    `<div class="pending-item-name" title="${escapeHtml(it.full)}">${escapeHtml(it.name)}</div>` +
    `<div class="pending-item-path" title="${escapeHtml(it.full)}">${escapeHtml(it.full || it.rel || "")}</div>` +
    `<div class="pending-item-meta">${escapeHtml(metaText)}</div>` +
    `</div></div>` +
    badge +
    `<button type="button" class="btn-plain compact pending-item-remove" data-remove-id="${escapeHtml(it.id)}" data-i18n-title="pendingRemove" title="${escapeHtml(t("pendingRemove"))}">✕</button>` +
    `</div>` +
    (detail ? `<div class="pending-item-error">${escapeHtml(detail)}</div>` : "") +
    `</div>`
  );
}

/** 整卡点击可定位对比树，右侧 ✕ 按钮触发左滑淡出移除。 */
function bindPendingRowButtons(root) {
  if (!root) return;
  const rows = root.classList && root.classList.contains("pending-item")
    ? [root]
    : Array.from(root.querySelectorAll(".pending-item"));
  rows.forEach((row) => {
    row.onclick = (e) => {
      if (e.target && e.target.closest && e.target.closest("[data-remove-id]")) return;
      const id = row.getAttribute("data-id");
      const item = _pending.items.find((x) => String(x.id) === String(id));
      if (item) locatePendingItem(item);
    };
  });
  root.querySelectorAll("[data-remove-id]").forEach((btn) => {
    btn.onclick = (e) => {
      e.stopPropagation();
      if (_pending.executing) return;
      removePendingItem(btn.getAttribute("data-remove-id"));
    };
  });
}

/** 按编号找到已经画出来的那一行。 */
function pendingRowElement(id) {
  const list = $("#pendingList");
  if (!list) return null;
  for (const row of list.querySelectorAll(".pending-item")) {
    if (row.getAttribute("data-id") === id) return row;
  }
  return null;
}

/**
 * 只重画一行。批量删除每完成一项就用到它：
 * 整表重建是平方级开销，还会丢焦点、让读屏器反复播报。
 */
function refreshPendingRow(it) {
  const row = it ? pendingRowElement(String(it.id)) : null;
  if (!row) return false;
  const holder = document.createElement("div");
  holder.innerHTML = pendingRowHtml(it);
  const next = holder.firstElementChild;
  if (!next) return false;
  row.replaceWith(next);
  bindPendingRowButtons(next);
  return true;
}

function renderPendingList() {
  const list = $("#pendingList");
  const empty = $("#pendingEmpty");
  if (!list) return;
  syncPendingSortChrome();
  const items = sortedPendingItems(_pending.items);
  if (empty) empty.classList.toggle("hidden", (_pending.items || []).length > 0);
  list.innerHTML = items.map(pendingRowHtml).join("");
  bindPendingRowButtons(list);
  updatePendingBadge();
  const chk = $("#pendingPermanentChk");
  if (chk) chk.checked = !!_pending.permanent;
}

/** 待删除项定位回对比树：逐段展开路径并高亮目标行。 */
function locatePendingItem(it) {
  if (!it || !it.rel) return;
  if (!state.compared) {
    toastWarn(t("pendingLocateNoTree"));
    return;
  }
  if (
    it.root &&
    state.compareRoot &&
    _treePathKey(String(it.root).replace(/[\\/]+$/, "")) !==
      _treePathKey(String(state.compareRoot).replace(/[\\/]+$/, ""))
  ) {
    toastWarn(t("pendingLocateOtherRoot"));
    return;
  }
  if (typeof locateTreePath === "function") {
    locateTreePath(it.rel);
  } else {
    toastWarn(t("pendingLocateNoTree"));
  }
}

function wirePendingUi() {
  const sortBtn = $("#pendingSortBtn");
  if (sortBtn) {
    sortBtn.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      openPendingSortMenu(sortBtn);
    });
    syncPendingSortChrome();
  }
  document.addEventListener("click", (e) => {
    const menu = $("#pendingSortMenu");
    if (!menu || menu.classList.contains("hidden")) return;
    if (e.target.closest("#pendingSortMenu") || e.target.closest("#pendingSortBtn")) return;
    closePendingSortMenu();
  });
  const clearBtn = $("#pendingClearBtn");
  if (clearBtn) clearBtn.onclick = () => clearPendingList();
  const execBtn = $("#pendingExecuteBtn");
  if (execBtn) execBtn.onclick = () => executePendingDeletes();
  const rescanBtn = $("#pendingRescanBtn");
  if (rescanBtn) {
    rescanBtn.onclick = () => {
      if (state.compareRoot && typeof startScanForPath === "function") {
        startScanForPath(state.compareRoot);
      }
    };
  }
  const permChk = $("#pendingPermanentChk");
  if (permChk) {
    permChk.onchange = async (e) => {
      const on = !!e.target.checked;
      if (!on) {
        _pending.permanent = false;
        return;
      }
      // 先保持未勾选，确认后再打开，避免取消时闪一下勾选态
      e.target.checked = false;
      _pending.permanent = false;
      const ok = await showConfirmDialog({
        title: t("pendingPermanentWarnTitle"),
        message: t("pendingPermanentWarn"),
        okText: t("confirmOk"),
        danger: true,
      });
      if (!ok) return;
      e.target.checked = true;
      _pending.permanent = true;
    };
  }
  renderPendingList();
  if (typeof wireDeleteHistoryUi === "function") wireDeleteHistoryUi();
}
