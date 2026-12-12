/* 对比结果树 / 排序 / 右键菜单 */
"use strict";

// ---- 对比与变化树 ----

function _searchPreheatKeyFor(oldPath, newPath) {
  return `${oldPath || ""}\n${newPath || ""}`;
}

function _currentSearchPreheatKey() {
  return _searchPreheatKeyFor(state.oldPath, state.newPath);
}

function setCompareBusy(text) {
  const el = $("#compareBusy");
  if (!el) return;
  const msg = String(text || "").trim();
  if (!msg) {
    el.textContent = "";
    el.classList.add("hidden");
    el.classList.remove("is-busy");
    return;
  }
  el.textContent = msg;
  el.classList.remove("hidden");
  el.classList.add("is-busy");
}


function isBrowseMode() {
  return state.treeMode === "browse";
}

function isTreeMultiSelectMode() {
  return !!state.treeMultiSelect;
}

// 连按两下 Esc 退出多选的两次按键最大间隔
const _TREE_ESC_DOUBLE_MS = 500;
let _treeEscAt = 0;

function setTreeMultiSelectMode(on) {
  state.treeMultiSelect = !!on;
  _treeEscAt = 0;
  const btn = $("#treeMultiSelectBtn");
  if (btn) {
    btn.classList.toggle("is-active", state.treeMultiSelect);
    btn.setAttribute("aria-pressed", state.treeMultiSelect ? "true" : "false");
    btn.title = t("treeMultiSelectTitle");
  }
  // 关闭多选时清掉已选，避免残留高亮干扰普通浏览
  if (!state.treeMultiSelect && typeof clearTreeSelection === "function") {
    clearTreeSelection();
  } else if (typeof syncTreeSelectBar === "function") {
    syncTreeSelectBar();
  }
  if (window.WsmcTreeEnhancer && typeof window.WsmcTreeEnhancer.onMultiSelectChanged === "function") {
    window.WsmcTreeEnhancer.onMultiSelectChanged(state.treeMultiSelect || treeSelectionCount() > 0);
  }
  if (state.treeMultiSelect && typeof detachSharedRowActions === "function") {
    detachSharedRowActions();
  }
}

function toggleTreeMultiSelectMode() {
  setTreeMultiSelectMode(!state.treeMultiSelect);
  if (typeof toast === "function") {
    toast(state.treeMultiSelect ? t("treeMultiSelectOn") : t("treeMultiSelectOff"));
  }
}

/**
 * 全局 Esc 在弹窗、菜单都关掉之后调用：设置开启且处于多选时，连按两下退出多选。
 * 单按一下只提示，不和关弹窗的 Esc 抢意思。
 */
function handleTreeMultiSelectEscape() {
  if (!state.treeMultiSelect) {
    _treeEscAt = 0;
    return;
  }
  const s = state._settings;
  if (s && s.ui_multiselect_double_esc === false) {
    _treeEscAt = 0;
    return;
  }
  const now = Date.now();
  if (now - _treeEscAt <= _TREE_ESC_DOUBLE_MS) {
    _treeEscAt = 0;
    setTreeMultiSelectMode(false);
    if (typeof toast === "function") toast(t("treeMultiSelectOff"));
    return;
  }
  _treeEscAt = now;
  if (typeof toast === "function") toast(t("treeMultiSelectEscHint"));
}

/** 多选里把选中项加入待删除后，按设置退出多选；本来不在多选就不动。 */
function exitTreeMultiSelectAfterPendingAdd() {
  if (!state.treeMultiSelect) return;
  const s = state._settings;
  if (s && s.ui_multiselect_exit_after_add === false) return;
  setTreeMultiSelectMode(false);
}

function treeSelectionCount() {
  const bag = state.treeSelected || {};
  return Object.keys(bag).length;
}

/** 返回对比树与左右分栏右侧详情窗格中全部节点行（支持附带额外类/属性选择器）。 */
function _allTreeNodes(extraSelector = "") {
  const s = extraSelector || "";
  return document.querySelectorAll(`#tree .node${s}, #v2MillerRight .node${s}`);
}

/** 按节点路径返回对比树与左右分栏右侧窗格中对应的全部 DOM 行。 */
function _allTreeNodesByPath(path) {
  if (!path) return [];
  const esc = typeof cssEscapeAttr === "function"
    ? cssEscapeAttr(path)
    : String(path).replace(/"/g, '\\"');
  return _allTreeNodes(`[data-path="${esc}"]`);
}

function clearTreeSelection() {
  state.treeSelected = {};
  state._treeSelectAnchor = "";
  _allTreeNodes(".is-selected").forEach((el) => {
    el.classList.remove("is-selected");
  });
  syncTreeSelectBar();
}

function selectedTreeNodes() {
  const bag = state.treeSelected || {};
  return Object.keys(bag).map((k) => bag[k]).filter(Boolean);
}

/** Motion Prompt #069：渲染对比树结构化柔光扫过骨架屏。 */
function showTreeSkeleton() {
  if (typeof isMotionReduced === "function" && isMotionReduced()) return false;
  const tree = $("#tree");
  if (!tree) return false;
  const rows = [
    { pad: 14, nw: 148, bw: 92 },
    { pad: 34, nw: 186, bw: 76 },
    { pad: 34, nw: 124, bw: 62 },
    { pad: 14, nw: 162, bw: 84 },
    { pad: 14, nw: 132, bw: 54 },
    { pad: 14, nw: 108, bw: 38 },
  ];
  tree.innerHTML = `<div class="rd-skel-tree" aria-busy="true">${rows.map((r) => (
    `<div class="rd-skel-row" style="padding-left:${r.pad}px">` +
      `<span class="rd-skel-block" style="width:16px;height:16px;border-radius:4px;flex-shrink:0;"></span>` +
      `<span class="rd-skel-block" style="width:${r.nw}px;height:13px;"></span>` +
      `<span style="flex:1"></span>` +
      `<span class="rd-skel-block" style="width:${r.bw}px;height:6px;border-radius:999px;"></span>` +
      `<span class="rd-skel-block" style="width:62px;height:13px;"></span>` +
    `</div>`
  )).join("")}</div>`;
  return true;
}

function toggleSelectAllVisibleTreeNodes() {
  if (!state.compared) return;
  const rows = Array.from(_allTreeNodes())
    .filter((r) => r.offsetParent !== null && r.dataset.path);
  if (!rows.length) return;
  const allSelected = rows.every((r) => !!(state.treeSelected && state.treeSelected[_treePathKey(r.dataset.path)]));
  if (allSelected) {
    clearTreeSelection();
    return;
  }
  const map = state._pathNodeMap || {};
  state.treeSelected = state.treeSelected || {};
  for (const r of rows) {
    const k = _treePathKey(r.dataset.path);
    const nd = map[k];
    if (nd) {
      state.treeSelected[k] = nd;
      r.classList.add("is-selected");
    }
  }
  syncTreeSelectBar();
}

function syncTreeSelectBar() {
  const bar = $("#treeSelectBar");
  const meta = $("#treeSelectMeta");
  const allBtn = $("#treeSelectAllBtn");
  const addBtn = $("#treeSelectAddPendingBtn");
  const n = treeSelectionCount();
  const isZh = typeof LANG === "string" ? LANG !== "en" : true;
  if (!bar) return;
  if (window.WsmcTreeEnhancer && typeof window.WsmcTreeEnhancer.onMultiSelectChanged === "function") {
    window.WsmcTreeEnhancer.onMultiSelectChanged(state.treeMultiSelect || n > 0);
  }
  if ((!state.treeMultiSelect && n <= 0) || !state.compared) {
    bar.classList.add("hidden");
    if (meta) meta.textContent = "";
    return;
  }
  bar.classList.remove("hidden");
  if (meta) {
    meta.textContent = n > 0
      ? t("treeSelectMeta", n)
      : (isZh ? "多选模式：点击勾选项目，Shift 可连选，点击左侧箭头展开目录" : "Multi-select: click to pick, Shift for range, click arrow to expand");
  }
  if (addBtn) addBtn.disabled = n <= 0;
  if (allBtn) {
    const rows = Array.from(_allTreeNodes())
      .filter((r) => r.offsetParent !== null && r.dataset.path);
    const allSel = rows.length > 0 && rows.every((r) => !!(state.treeSelected && state.treeSelected[_treePathKey(r.dataset.path)]));
    allBtn.textContent = allSel ? (isZh ? "取消全选" : "Deselect all") : (isZh ? "全选当前可见" : "Select visible");
    allBtn.disabled = rows.length === 0;
  }
}

function _treePathKey(path) {
  return String(path || "").replace(/\\/g, "/").replace(/\/+/g, "/");
}

function _sessionDelKey(path) {
  return String(path || "")
    .replace(/\\/g, "/")
    .replace(/\/+/g, "/")
    .replace(/^\/+|\/+$/g, "")
    .toLowerCase();
}

function _sameCompareRoot(rootA, rootB) {
  const norm = (s) =>
    String(s || "")
      .trim()
      .replace(/\\/g, "/")
      .replace(/\/+$/, "")
      .toLowerCase();
  const a = norm(rootA);
  const b = norm(rootB);
  return !!a && a === b;
}

function clearSessionDeleted() {
  state.sessionDeleted = {};
  state._sessionDeletedCompareKey = "";
}

/** 查询某相对路径（或其祖先目录）是否在当前会话中已被删除。 */
function getSessionDeletedInfo(relPath) {
  const bag = state.sessionDeleted;
  if (!bag || typeof bag !== "object") return null;
  const k = _sessionDelKey(relPath);
  if (!k) return null;
  if (Object.prototype.hasOwnProperty.call(bag, k)) return bag[k];
  let idx = k.indexOf("/");
  while (idx > 0) {
    const anc = k.slice(0, idx);
    if (Object.prototype.hasOwnProperty.call(bag, anc)) return bag[anc];
    idx = k.indexOf("/", idx + 1);
  }
  return null;
}

function _sessionDeletedTagHtml(info) {
  if (!info) return "";
  const title = info.permanent
    ? t("tagSessionDeletedPermTitle")
    : t("tagSessionDeletedRecycleTitle");
  return `<span class="node-tag session-deleted" title="${escapeHtml(title)}">${escapeHtml(t("tagSessionDeleted"))}</span>`;
}

/** 原地同步对比树与搜索结果 DOM 上的「本次已删」临时标记（不丢失展开态与滚动位置）。 */
function syncSessionDeletedToDom() {
  const titleFor = (info) =>
    info && info.permanent
      ? t("tagSessionDeletedPermTitle")
      : t("tagSessionDeletedRecycleTitle");
  const labelText = t("tagSessionDeleted");

  _allTreeNodes().forEach((row) => {
    const p = row.dataset.path || "";
    const info = getSessionDeletedInfo(p);
    row.classList.toggle("is-session-deleted", !!info);
    let badge = row.querySelector(".node-tag.session-deleted");
    if (info) {
      if (!badge) {
        badge = document.createElement("span");
        badge.className = "node-tag session-deleted";
        const bar = row.querySelector(".node-bar");
        if (bar && bar.parentNode === row) row.insertBefore(badge, bar);
        else row.appendChild(badge);
      }
      badge.textContent = labelText;
      badge.title = titleFor(info);
    } else if (badge) {
      badge.remove();
    }
  });

  document.querySelectorAll("#searchList .search-item").forEach((el) => {
    const p = el.dataset.path || "";
    const info = getSessionDeletedInfo(p);
    el.classList.toggle("is-session-deleted", !!info);
    let badge = el.querySelector(".node-tag.session-deleted");
    if (info) {
      if (!badge) {
        badge = document.createElement("span");
        badge.className = "node-tag session-deleted";
        const pathEl = el.querySelector(".si-path");
        if (pathEl && pathEl.parentNode === el) el.insertBefore(badge, pathEl);
        else el.appendChild(badge);
      }
      badge.textContent = labelText;
      badge.title = titleFor(info);
    } else if (badge) {
      badge.remove();
    }
  });
  if (_v2SharedActsRow && _v2SharedActsEl && _v2SharedActsNode) {
    const delBtn = _v2SharedActsEl.querySelector('[data-v2-act="delete"]');
    if (delBtn) delBtn.classList.toggle("hidden", !!getSessionDeletedInfo(_v2SharedActsNode.path));
  }
}

function markSessionDeletedBatch(root, relPaths, permanent) {
  if (!state.compared || !state.compareRoot) return;
  if (!_sameCompareRoot(root, state.compareRoot)) return;
  if (!state.sessionDeleted || typeof state.sessionDeleted !== "object") {
    state.sessionDeleted = {};
  }
  let changed = false;
  for (const rel of relPaths || []) {
    const k = _sessionDelKey(rel);
    if (!k) continue;
    state.sessionDeleted[k] = { permanent: !!permanent };
    changed = true;
  }
  if (changed) syncSessionDeletedToDom();
}

function markSessionDeleted(root, rel, permanent) {
  if (!rel) return;
  markSessionDeletedBatch(root, [rel], permanent);
}

function _nodeSelectPayload(node) {
  const oldSize = Number(node.old_size) || 0;
  const newSize = Number(node.new_size) || 0;
  return {
    path: node.path || "",
    name: node.name || node.path || "",
    is_dir: !!node.is_dir,
    new_size: newSize,
    old_size: oldSize,
    delta: Number(node.delta) || (newSize - oldSize),
  };
}

function setTreeNodeSelected(node, selected) {
  if (!node || !node.path) return;
  if (!state.treeSelected) state.treeSelected = {};
  const key = _treePathKey(node.path);
  if (selected) state.treeSelected[key] = _nodeSelectPayload(node);
  else delete state.treeSelected[key];
  _allTreeNodesByPath(node.path).forEach((row) => {
    row.classList.toggle("is-selected", !!selected);
  });
}

function applyTreeSelectionToDom() {
  const bag = state.treeSelected || {};
  _allTreeNodes().forEach((row) => {
    const p = row.dataset.path || "";
    const on = !!bag[_treePathKey(p)];
    row.classList.toggle("is-selected", on);
  });
  syncTreeSelectBar();
}

function toggleTreeSelection(node, { range } = {}) {
  if (!node || !node.path) return;
  if (!state.treeSelected) state.treeSelected = {};
  const key = _treePathKey(node.path);
  if (range && state._treeSelectAnchor) {
    // Shift 圈选只看同一层（同一父文件夹的直接子项）的行；
    // 锚点或目标不在 DOM、或不在同一层时，回退为单选目标项。
    const rows = siblingRows(state._treeSelectAnchor, node.path);
    if (rows) {
      const paths = rows.map((r) => r.dataset.path || "");
      const a = paths.indexOf(state._treeSelectAnchor);
      const b = paths.indexOf(node.path);
      if (a >= 0 && b >= 0) {
        const lo = Math.min(a, b);
        const hi = Math.max(a, b);
        for (let i = lo; i <= hi; i++) {
          const row = rows[i];
          const p = row.dataset.path || "";
          if (!p) continue;
          // 优先用会话索引里的完整节点数据（含大小字段）；
          // 行数据本身不够 size，索引缺失时才降级为仅 path/name。
          const fullNode = state._pathNodeMap && state._pathNodeMap[_treePathKey(p)];
          const nameEl = row.querySelector(".node-name");
          state.treeSelected[_treePathKey(p)] = fullNode
            ? _nodeSelectPayload(fullNode)
            : {
                path: p,
                name: nameEl ? nameEl.textContent : p,
                is_dir: row.classList.contains("dir"),
                new_size: 0,
                old_size: 0,
              };
          row.classList.add("is-selected");
        }
        syncTreeSelectBar();
        return;
      }
    }
  }
  if (state.treeSelected[key]) {
    delete state.treeSelected[key];
  } else {
    state.treeSelected[key] = _nodeSelectPayload(node);
  }
  state._treeSelectAnchor = node.path || "";
  applyTreeSelectionToDom();
}

/**
 * Shift 圈选时取两行所在层的兄弟行序列。
 * 每个节点一行、独占一个 .node-group；同一层的行，其 group 挂在同一个
 * 容器下（顶层是 #tree，子层是父行的 .children）。两行须同在 DOM 且
 * 各自 group 的父容器相同（同一层）；否则返回 null。
 */
function siblingRows(anchorPath, targetPath) {
  if (!anchorPath || !targetPath) return null;
  const esc = (p) => `.node[data-path="${cssEscapeAttr(p)}"]`;
  const millerWrap = $("#v2MillerWrap");
  const millerRight = $("#v2MillerRight");
  const roots = [];
  if (millerWrap && !millerWrap.classList.contains("hidden") && millerRight) {
    roots.push(millerRight);
  }
  const tree = $("#tree");
  if (tree) roots.push(tree);
  for (const root of roots) {
    const anchorRow = root.querySelector(esc(anchorPath));
    const targetRow = root.querySelector(esc(targetPath));
    if (!anchorRow || !targetRow) continue;
    const anchorGroup = anchorRow.parentElement;
    const targetGroup = targetRow.parentElement;
    if (!anchorGroup || !targetGroup) continue;
    const container = anchorGroup.parentElement;
    if (!container || container !== targetGroup.parentElement) continue;
    return Array.from(container.querySelectorAll(":scope > .node-group > .node"));
  }
  return null;
}


function nodeSize(n) {
  const v = Number(n && n.new_size);
  return Number.isFinite(v) && v > 0 ? v : 0;
}

/** 缓存键：统一分隔符，避免同一目录因 \ / 混用而 miss。 */
function treePathKey(path) {
  return String(path || "").replace(/\\/g, "/").replace(/\/+/g, "/").replace(/^\//, "");
}

/** 当前主树应使用的排序键（对比 / 展开各自独立）。 */
function currentTreeSort() {
  if (isBrowseMode()) {
    const s = state.browseSort || "size-desc";
    if (s === "delta-desc" || s === "pct-desc") return "size-desc";
    return s;
  }
  const s = state.sort || "delta-desc";
  if (s === "size-desc") return "delta-desc";
  return s;
}

/** 搜索结果排序键：展开模式默认按占用，对比模式默认按变化量。 */
function currentSearchSort() {
  let s = state.searchSort || (isBrowseMode() ? "size-desc" : "delta-desc");
  if (isBrowseMode()) {
    if (s === "delta-desc" || s === "pct-desc") s = "size-desc";
  } else if (s === "size-desc") {
    s = "delta-desc";
  }
  return s;
}

function clearChildrenCache() {
  state._childrenCache = {};
  state._openPaths = {};
  state._childrenInflight = {};
}

function cacheChildren(path, nodes) {
  if (!state._childrenCache || typeof state._childrenCache !== "object" || Array.isArray(state._childrenCache)) {
    state._childrenCache = {};
  }
  // 防止误写成 Object 构造器
  if (state._childrenCache === Object) state._childrenCache = {};
  state._childrenCache[treePathKey(path)] = Array.isArray(nodes) ? nodes : [];
}

function cachedChildren(path) {
  const bag = state._childrenCache;
  if (!bag || bag === Object || typeof bag !== "object") return null;
  const key = treePathKey(path);
  return Object.prototype.hasOwnProperty.call(bag, key) ? bag[key] : null;
}

function markPathOpen(path, open) {
  if (!state._openPaths || state._openPaths === Object) state._openPaths = {};
  const key = treePathKey(path);
  if (open) state._openPaths[key] = true;
  else delete state._openPaths[key];
}

function isPathOpen(path) {
  return !!(state._openPaths && state._openPaths !== Object && state._openPaths[treePathKey(path)]);
}

function collectOpenPathsFromDom() {
  const tree = document.querySelector("#tree");
  if (!tree) return;
  if (!state._openPaths || state._openPaths === Object) state._openPaths = {};
  for (const ch of tree.querySelectorAll(".children")) {
    if (ch.classList.contains("hidden")) continue;
    const group = ch.parentElement;
    if (!group || !group.classList.contains("node-group")) continue;
    const row = group.querySelector(":scope > .node");
    if (!row) continue;
    const p = row.dataset.path;
    if (p != null) state._openPaths[treePathKey(p)] = true;
  }
}

/** 用会话 cache 回填已打开目录；只读 cache，不请求后端。 */
function hydrateOpenDirs(rootEl, depth) {
  if (!rootEl) return;
  const groups = rootEl.querySelectorAll(":scope > .node-group");
  for (const group of groups) {
    const row = group.querySelector(":scope > .node");
    const children = group.querySelector(":scope > .children");
    if (!row || !children) continue;
    const path = row.dataset.path || "";
    if (!isPathOpen(path)) continue;
    const hit = cachedChildren(path);
    if (!hit) continue;
    const twisty = row.querySelector(".twisty");
    children.innerHTML = "";
    children.appendChild(buildLevel(hit, depth + 1));
    children.dataset.loaded = "1";
    children.classList.remove("hidden");
    if (twisty) twisty.classList.add("open");
    row.classList.add("expanded", "is-open");
    group.classList.add("is-open-group");
    if (!children.querySelector(".node")) {
      const ph = document.createElement("div");
      ph.className = "child-loading";
      // 对齐到下一级目录行缩进，与子节点行最左对齐
      ph.style.paddingLeft = `${14 + (depth + 1) * 20}px`;
      ph.textContent = t("noMatchChild");
      children.appendChild(ph);
    } else {
      hydrateOpenDirs(children, depth + 1);
    }
  }
}

function fetchChildrenNodes(parentPath) {
  const key = treePathKey(parentPath);
  if (!state._childrenInflight || state._childrenInflight === Object) state._childrenInflight = {};
  if (state._childrenInflight[key]) return state._childrenInflight[key];

  const req = (async () => {
    // 筛「新增/已删除」时下钻请求带上标记开关，保证子节点可作下钻入口
    const needMarks = isSubtreeFilter();
    const res = await state.api.get_children(
      state.oldPath,
      state.newPath,
      parentPath,
      needMarks
    );
    if (res && res.error) {
      const err = new Error(String(res.error));
      throw err;
    }
    const nodes = Array.isArray(res && res.nodes) ? res.nodes : [];
    cacheChildren(parentPath, nodes);
    return nodes;
  })();

  state._childrenInflight[key] = req;
  const clear = () => {
    if (state._childrenInflight && state._childrenInflight[key] === req) {
      delete state._childrenInflight[key];
    }
  };
  req.then(clear, clear);
  return req;
}

async function doCompare() {
  if (state.comparing) return;
  if (typeof clearTreeSelection === "function") clearTreeSelection();
  // 基准=当前：走占用展开，不走差分对比
  const sameSide =
    typeof sameWinPath === "function"
      ? sameWinPath(state.oldPath, state.newPath)
      : state.oldPath === state.newPath;
  if (state.oldPath && state.newPath && sameSide) {
    await browseSnapshot(state.oldPath);
    return;
  }
  state.comparing = true;
  state.treeMode = "compare";
  state.searchIncludeUnchanged = false;
  if (state.searchSort === "size-desc") state.searchSort = "delta-desc";
  clearChildrenCache();
  // 新一轮对比：立刻收起搜索栏；并强制作废上一对的索引就绪状态
  if (typeof collapseTreeSearch === "function") collapseTreeSearch({ clear: true });
  if (typeof resetSearchPreheatUi === "function") resetSearchPreheatUi();
  else {
    state.searchPreheat = "idle";
    state.searchPreheatKey = "";
  }
  const btn = $("#compareBtn");
  btn.disabled = true;
  // 按钮保持短文案「对比」，长状态放到下方独立行，避免顶栏被「正在解压…」撑乱
  btn.textContent = t("compare");
  // 是否真要解压以后端会话缓存为准，避免同快照再点对比误提示「正在解压」
  let needDecompress = false;
  try {
    if (state.api && state.api.compare_cache_status) {
      const st = await state.api.compare_cache_status(state.oldPath, state.newPath);
      if (st && st.ok !== false && !st.error) {
        needDecompress = !!st.need_decompress;
      } else {
        // 接口异常时：仅两侧都是未缓存的压缩包才猜解压
        needDecompress = [state.oldPath, state.newPath].some((p) => {
          const s = snapByPath(p);
          return s && s.compressed;
        });
      }
    } else {
      needDecompress = [state.oldPath, state.newPath].some((p) => {
        const s = snapByPath(p);
        return s && s.compressed;
      });
    }
  } catch (_) {
    needDecompress = [state.oldPath, state.newPath].some((p) => {
      const s = snapByPath(p);
      return s && s.compressed;
    });
  }
  const busyText = needDecompress ? t("decompressing") : t("comparing");
  setCompareBusy(busyText);
  // 已有对比结果切换时，用骨架屏扫光过渡；首次对比同步更新空态标题
  const empty = $("#emptyState");
  const emptyTitle = empty && empty.querySelector(".empty-title");
  const prevEmptyTitle = emptyTitle ? emptyTitle.textContent : "";
  let showedSkeleton = false;
  if (empty && !empty.classList.contains("hidden") && emptyTitle) {
    emptyTitle.textContent = busyText;
  } else if (state.compared) {
    showedSkeleton = showTreeSkeleton();
  }
  let succeeded = false;
  try {
    const res = await state.api.compare(state.oldPath, state.newPath);
    if (res.error) {
      toast(res.error, true);
      return;
    }
    succeeded = true;
    state.compared = true;
    state.treeMode = "compare";
    state.compareRoot = res.summary.new.root;
    state._lastSummary = res.summary;
    const nextCompareKey = `${state.oldPath}\n${state.newPath}`;
    if (state._sessionDeletedCompareKey !== nextCompareKey) {
      state.sessionDeleted = {};
      state._sessionDeletedCompareKey = nextCompareKey;
    }
    state._lastCompareKey = nextCompareKey;
    state._lastComparePaths = [state.oldPath, state.newPath]
      .filter(Boolean)
      .slice()
      .sort()
      .join("\n");
    // 对比开始时已收起搜索；成功后再确保一次（防异步预热回调又撑开）
    if (typeof collapseTreeSearch === "function") collapseTreeSearch({ clear: true });
    // 新一轮对比不沿用上一对的筛选状态，回到默认「全部变化」
    resetTreeFilters();
    state._marksLoaded = false;
    syncSummaryToolButtons();
    renderSummary(res.summary);
    renderTopLevel(res.nodes);
    // 搜索仅回车触发；内存索引在打开搜索框时再预热
  } catch (err) {
    toast(t("compareFailed", err), true);
  } finally {
    if (!succeeded && showedSkeleton && state._topNodes) {
      renderTopLevel(state._topNodes);
    }
    state.comparing = false;
    setCompareBusy("");
    if (emptyTitle) {
      emptyTitle.textContent = prevEmptyTitle || t("emptyTitle");
    }
    btn.textContent = t("compare");
    updatePickers();
    if (typeof _flushQueuedBackendSync === "function") _flushQueuedBackendSync();
  }
}


/** 单份快照按占用展开；复用 compare/get_children，两侧传同一路径。 */
async function browseSnapshot(path) {
  if (!path || state.comparing) return;
  if (typeof clearTreeSelection === "function") clearTreeSelection();
  state.comparing = true;
  state.treeMode = "browse";
  state.searchIncludeUnchanged = false;
  if (!state.browseSort || state.browseSort === "delta-desc" || state.browseSort === "pct-desc") {
    state.browseSort = "size-desc";
  }
  // 展开模式下搜索按占用；避免沿用对比的 delta/pct
  if (!state.searchSort || state.searchSort === "delta-desc" || state.searchSort === "pct-desc") {
    state.searchSort = "size-desc";
  }
  clearChildrenCache();
  state.oldPath = path;
  state.newPath = path;
  if (typeof collapseTreeSearch === "function") collapseTreeSearch({ clear: true });
  if (typeof resetSearchPreheatUi === "function") resetSearchPreheatUi();
  else {
    state.searchPreheat = "idle";
    state.searchPreheatKey = "";
  }
  updatePickers();
  renderSnapshotList();
  syncSummaryToolButtons();

  let needDecompress = false;
  try {
    if (state.api && state.api.compare_cache_status) {
      const st = await state.api.compare_cache_status(path, path);
      if (st && st.ok !== false && !st.error) {
        needDecompress = !!st.need_decompress;
      } else {
        const s = snapByPath(path);
        needDecompress = !!(s && s.compressed);
      }
    } else {
      const s = snapByPath(path);
      needDecompress = !!(s && s.compressed);
    }
  } catch (_) {
    const s = snapByPath(path);
    needDecompress = !!(s && s.compressed);
  }
  const busyText = needDecompress ? t("decompressing") : t("browsing");
  setCompareBusy(busyText);
  const empty = $("#emptyState");
  const emptyTitle = empty && empty.querySelector(".empty-title");
  const prevEmptyTitle = emptyTitle ? emptyTitle.textContent : "";
  let showedSkeleton = false;
  if (empty && !empty.classList.contains("hidden") && emptyTitle) {
    emptyTitle.textContent = busyText;
  } else if (state.compared) {
    showedSkeleton = showTreeSkeleton();
  }
  let succeeded = false;
  try {
    const res = await state.api.compare(path, path);
    if (res.error) {
      toast(res.error, true);
      return;
    }
    succeeded = true;
    state.compared = true;
    state.treeMode = "browse";
    state.compareRoot = (res.summary && res.summary.new && res.summary.new.root) || "";
    state._lastSummary = res.summary;
    const nextBrowseKey = `${path}\n${path}`;
    if (state._sessionDeletedCompareKey !== nextBrowseKey) {
      state.sessionDeleted = {};
      state._sessionDeletedCompareKey = nextBrowseKey;
    }
    state._lastCompareKey = nextBrowseKey;
    state._lastComparePaths = path || "";
    if (typeof collapseTreeSearch === "function") collapseTreeSearch({ clear: true });
    syncSummaryToolButtons();
    renderSummary(res.summary);
    renderTopLevel(res.nodes);
  } catch (err) {
    toast(t("browseFailed", err), true);
  } finally {
    if (!succeeded && showedSkeleton && state._topNodes) {
      renderTopLevel(state._topNodes);
    }
    state.comparing = false;
    setCompareBusy("");
    if (emptyTitle) {
      emptyTitle.textContent = prevEmptyTitle || t("emptyTitle");
    }
    updatePickers();
    if (typeof _flushQueuedBackendSync === "function") _flushQueuedBackendSync();
  }
}

/** 设置过滤并同步图标按钮状态（不触发重渲染，渲染由调用方负责）。 */
function setFilter(f) {
  state.filter = f;
  syncSummaryToolButtons();
}

const SORT_OPTIONS = [
  { value: "delta-desc", key: "sortDeltaDesc" },
  { value: "delta-asc", key: "sortDeltaDesc" },
  { value: "pct-desc", key: "sortPctDesc" },
  { value: "pct-asc", key: "sortPctDesc" },
  { value: "name-asc", key: "sortNameAsc" },
  { value: "name-desc", key: "sortNameDesc" },
  { value: "mtime-desc", key: "sortMtimeDesc" },
  { value: "mtime-asc", key: "sortMtimeDesc" },
];

// 浏览模式：按占用排序，不展示变化百分比
const BROWSE_SORT_OPTIONS = [
  { value: "size-desc", key: "sortSizeDesc" },
  { value: "size-asc", key: "sortSizeDesc" },
  { value: "name-asc", key: "sortNameAsc" },
  { value: "name-desc", key: "sortNameDesc" },
  { value: "mtime-desc", key: "sortMtimeDesc" },
  { value: "mtime-asc", key: "sortMtimeDesc" },
];

const FILTER_OPTIONS = [
  { value: "all", key: "filterAll" },
  { value: "grew", key: "filterGrew" },
  { value: "shrank", key: "filterShrank" },
  { value: "added", key: "filterAdded", slowHint: "filterReRenderHint" },
  { value: "removed", key: "filterRemoved", slowHint: "filterReRenderHint" },
  { value: "link", key: "filterLink", slowHint: "filterReRenderHint" },
];

/** 是否启用依赖「目录子树含新增/删除/链接」标记的筛选。 */
function isSubtreeFilter() {
  return (
    state.filter === "added" ||
    state.filter === "removed" ||
    state.filter === "link" ||
    state.filter === "grew" ||
    state.filter === "shrank"
  );
}

const SNAP_SORT_OPTIONS = [
  { value: "time-desc", key: "snapSortTimeDesc" },
  { value: "time-asc", key: "snapSortTimeAsc" },
  { value: "name-asc", key: "snapSortNameAsc" },
  { value: "name-desc", key: "snapSortNameDesc" },
  { value: "manual", key: "snapSortManual" },
];

function syncActiveFilterPills() {
  const host = $("#activeFilterPills");
  if (!host) return;
  host.textContent = "";
  if (isBrowseMode()) return;
  const isZh = typeof LANG === "string" ? LANG !== "en" : true;
  const addPill = (label, onRemove) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "rd-active-pill";
    btn.innerHTML = `<span>${escapeHtml(label)}</span><span class="rd-active-pill-x" aria-hidden="true">✕</span>`;
    btn.onclick = (e) => {
      e.stopPropagation();
      onRemove();
    };
    host.appendChild(btn);
  };
  if (state.filter && state.filter !== "all") {
    const opt = FILTER_OPTIONS.find((o) => o.value === state.filter);
    addPill(opt ? t(opt.key) : state.filter, () => {
      setFilter("all");
      applyFilterToTree();
    });
  }
  if (state.filterTime) {
    const timeTxt = state.filterTime === "today" ? t("filterTimeToday")
      : state.filterTime === "7d" ? t("filterTime7d")
      : state.filterTime === "30d" ? t("filterTime30d")
      : (isZh ? `近 ${state.filterTimeDays || 1} 天` : `Last ${state.filterTimeDays || 1}d`);
    addPill(timeTxt, () => {
      state.filterTime = "";
      state.filterTimeDays = 0;
      applyFilterToTree();
    });
  }
  const dv = String(state.filterDeltaVal || "").trim();
  if (dv) {
    const opTxt = state.filterDeltaOp === "lt" ? "<" : ">";
    addPill(`${opTxt} ${dv} ${state.filterDeltaUnit || "MB"}`, () => {
      state.filterDeltaVal = "";
      applyFilterToTree();
    });
  }
}

function syncSummaryToolButtons() {
  const sortBtn = $("#sortMenuBtn");
  if (sortBtn) {
    const defaultSort = isBrowseMode() ? "size-desc" : "delta-desc";
    const sortActive = currentTreeSort() !== defaultSort;
    sortBtn.classList.toggle("is-active", sortActive);
    sortBtn.setAttribute("aria-expanded", "false");
    const dot = sortBtn.querySelector(".rd-dot-badge");
    if (dot) dot.classList.toggle("hidden", !sortActive);
  }
  const filterBtn = $("#filterMenuBtn");
  if (filterBtn) {
    // 占用浏览没有「变大/变小」筛选
    const filterActive =
      state.filter !== "all" ||
      !!state.filterTime ||
      !!(String(state.filterDeltaVal || "").trim());
    filterBtn.classList.toggle("hidden", isBrowseMode());
    filterBtn.classList.toggle("is-active", !isBrowseMode() && filterActive);
    filterBtn.setAttribute("aria-expanded", "false");
    const dot = filterBtn.querySelector(".rd-dot-badge");
    if (dot) dot.classList.toggle("hidden", isBrowseMode() || !filterActive);
  }
  const snapSortBtn = $("#snapSortMenuBtn");
  if (snapSortBtn) {
    snapSortBtn.classList.toggle("is-active", state.snapSort !== "time-desc");
    snapSortBtn.setAttribute("aria-expanded", "false");
  }
  const searchSortBtn = $("#searchSortBtn");
  if (searchSortBtn) {
    const defaultSearchSort = isBrowseMode() ? "size-desc" : "delta-desc";
    searchSortBtn.classList.toggle(
      "is-active",
      currentSearchSort() !== defaultSearchSort
    );
    searchSortBtn.setAttribute("aria-expanded", "false");
  }
  syncActiveFilterPills();
}

function closeSummaryMenus() {
  for (const id of ["sortMenu", "filterMenu", "snapSortMenu", "searchSortMenu"]) {
    const menu = $(`#${id}`);
    if (menu) menu.classList.add("hidden");
  }
  const sortBtn = $("#sortMenuBtn");
  if (sortBtn) sortBtn.setAttribute("aria-expanded", "false");
  const filterBtn = $("#filterMenuBtn");
  if (filterBtn) filterBtn.setAttribute("aria-expanded", "false");
  const snapSortBtn = $("#snapSortMenuBtn");
  if (snapSortBtn) snapSortBtn.setAttribute("aria-expanded", "false");
  const searchSortBtn = $("#searchSortBtn");
  if (searchSortBtn) searchSortBtn.setAttribute("aria-expanded", "false");
}

function _fillIconMenu(menu, options, current, onPick) {
  menu.innerHTML = "";
  const pairRegex = /^(.+)-(desc|asc)$/;
  const grouped = new Map();
  const soloOpts = [];
  for (const opt of options) {
    const m = pairRegex.exec(String(opt.value || ""));
    if (!m) {
      soloOpts.push(opt);
      continue;
    }
    const base = m[1];
    const dir = m[2];
    if (!grouped.has(base)) grouped.set(base, { base, dirs: {}, rawLabel: "" });
    const g = grouped.get(base);
    g.dirs[dir] = opt;
    if (!g.rawLabel) {
      g.rawLabel = String(t(opt.key) || "")
        .replace(/\s*[↓↑]\s*/g, "")
        .replace(/\s*(?:A\s*→\s*Z|Z\s*→\s*A|新\s*→\s*旧|旧\s*→\s*新|从大到小|从小到大|由新到旧|由旧到新|降序|升序|Desc|Asc)\s*/gi, "")
        .trim() || t(opt.key);
    }
  }
  const pairedGroups = [...grouped.values()];
  const hasAnyPair =
    pairedGroups.length > 0 &&
    pairedGroups.every((g) => g.dirs.desc && g.dirs.asc);

  if (hasAnyPair) {
    menu.classList.add("rd-sort-pop");
    const isZh = typeof LANG === "string" ? LANG !== "en" : true;
    const soloSet = new Set(soloOpts.map((o) => String(o.value || "")));
    const parseVal = (val) => {
      const sv = String(val || "");
      if (soloSet.has(sv)) return { base: "", dir: "desc", solo: sv };
      const m = pairRegex.exec(sv);
      return {
        base: m ? m[1] : pairedGroups[0].base,
        dir: m ? m[2] : "desc",
        solo: "",
      };
    };
    const defaultDirFor = (base) => (base === "name" ? "asc" : "desc");
    let curState = parseVal(current);

    const head = document.createElement("div");
    head.className = "rd-sort-head";
    const headTitle = document.createElement("span");
    headTitle.textContent = isZh ? "排序依据" : "Sort by";
    const headDir = document.createElement("span");
    headDir.style.fontWeight = "500";
    head.append(headTitle, headDir);
    menu.appendChild(head);

    const arrowSvg = '<svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M8 3.2v9.6M4.5 9.2 8 12.8l3.5-3.6"/></svg>';
    const fieldRows = new Map();
    const soloRows = new Map();

    for (const g of grouped.values()) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "rd-sort-field-btn";
      btn.setAttribute("role", "menuitemradio");

      const chk = document.createElement("span");
      chk.className = "rd-sort-check";
      const lbl = document.createElement("span");
      lbl.style.flex = "1";
      lbl.textContent = g.rawLabel;
      const arr = document.createElement("span");
      arr.className = "rd-sort-arrow";
      arr.innerHTML = arrowSvg;
      btn.append(chk, lbl, arr);

      btn.onclick = (e) => {
        e.stopPropagation();
        let targetOpt;
        if (!curState.solo && g.base === curState.base) {
          const flipped = curState.dir === "desc" ? "asc" : "desc";
          targetOpt = g.dirs[flipped] || g.dirs[curState.dir];
        } else {
          const defDir = defaultDirFor(g.base);
          targetOpt = g.dirs[defDir] || g.dirs.desc || g.dirs.asc;
        }
        if (targetOpt) {
          curState = parseVal(targetOpt.value);
          syncInPlace();
          onPick(targetOpt.value);
        }
      };
      fieldRows.set(g.base, { g, btn, chk, arr });
      menu.appendChild(btn);
    }

    for (const opt of soloOpts) {
      const val = String(opt.value || "");
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "rd-sort-field-btn";
      btn.setAttribute("role", "menuitemradio");
      if (val === "manual") btn.title = t("snapSortDragHint");

      const chk = document.createElement("span");
      chk.className = "rd-sort-check";
      const lbl = document.createElement("span");
      lbl.style.flex = "1";
      lbl.textContent = t(opt.key);
      btn.append(chk, lbl);

      btn.onclick = (e) => {
        e.stopPropagation();
        if (curState.solo === val) return;
        curState = parseVal(val);
        syncInPlace();
        onPick(val);
      };
      soloRows.set(val, { opt, btn, chk });
      menu.appendChild(btn);
    }

    const dirBar = document.createElement("div");
    dirBar.className = "rd-sort-dir-bar";
    const seg = document.createElement("div");
    seg.className = "rd-seg";
    seg.style.setProperty("--seg-count", "2");
    const thumb = document.createElement("div");
    thumb.className = "rd-seg-thumb";
    thumb.setAttribute("aria-hidden", "true");
    seg.appendChild(thumb);

    const descBtn = document.createElement("button");
    descBtn.type = "button";
    descBtn.className = "rd-seg-btn";
    const ascBtn = document.createElement("button");
    ascBtn.type = "button";
    ascBtn.className = "rd-seg-btn";

    const pickDir = (dir) => (e) => {
      e.stopPropagation();
      if (curState.solo || curState.dir === dir) return;
      const g = grouped.get(curState.base) || pairedGroups[0];
      const opt = g && g.dirs[dir];
      if (opt) {
        curState = parseVal(opt.value);
        syncInPlace();
        onPick(opt.value);
      }
    };
    descBtn.onclick = pickDir("desc");
    ascBtn.onclick = pickDir("asc");
    seg.append(descBtn, ascBtn);
    dirBar.appendChild(seg);
    menu.appendChild(dirBar);

    const syncInPlace = () => {
      const isSolo = !!curState.solo;
      const isNameField = curState.base === "name";
      const isTimeField = curState.base === "time" || curState.base === "mtime" || curState.base === "added";
      const isPctField = curState.base === "pct";
      const descTxt = isNameField ? "Z → A"
        : isTimeField ? (isZh ? "从新到旧" : "New → Old")
        : isPctField ? (isZh ? "从高到低" : "High → Low")
        : (isZh ? "从大到小" : "Large → Small");
      const ascTxt = isNameField ? "A → Z"
        : isTimeField ? (isZh ? "从旧到新" : "Old → New")
        : isPctField ? (isZh ? "从低到高" : "Low → High")
        : (isZh ? "从小到大" : "Small → Large");
      headDir.textContent = isSolo
        ? ""
        : curState.dir === "desc" ? descTxt : ascTxt;
      for (const [base, entry] of fieldRows.entries()) {
        const isSel = !isSolo && base === curState.base;
        entry.btn.classList.toggle("is-selected", isSel);
        entry.btn.setAttribute("aria-checked", isSel ? "true" : "false");
        entry.chk.textContent = isSel ? "✓" : "";
        entry.arr.style.visibility = isSel ? "visible" : "hidden";
        entry.arr.classList.toggle("is-asc", curState.dir === "asc");
      }
      for (const [val, entry] of soloRows.entries()) {
        const isSel = isSolo && val === curState.solo;
        entry.btn.classList.toggle("is-selected", isSel);
        entry.btn.setAttribute("aria-checked", isSel ? "true" : "false");
        entry.chk.textContent = isSel ? "✓" : "";
      }
      const activeGroup = !isSolo && (grouped.get(curState.base) || pairedGroups[0]);
      const hasBoth = !!(activeGroup && activeGroup.dirs.desc && activeGroup.dirs.asc);
      dirBar.style.display = hasBoth ? "" : "none";
      if (hasBoth) {
        seg.style.setProperty("--seg-index", curState.dir === "desc" ? "0" : "1");
        const isDesc = curState.dir === "desc";
        descBtn.classList.toggle("is-active", isDesc);
        ascBtn.classList.toggle("is-active", !isDesc);
        descBtn.setAttribute("aria-pressed", isDesc ? "true" : "false");
        ascBtn.setAttribute("aria-pressed", !isDesc ? "true" : "false");
        descBtn.textContent = descTxt;
        ascBtn.textContent = ascTxt;
        if (isTimeField) {
          descBtn.title = isZh ? "最新的排在最前面" : "Newest items first";
          ascBtn.title = isZh ? "最早的排在最前面" : "Oldest items first";
        } else {
          descBtn.title = descTxt;
          ascBtn.title = ascTxt;
        }
      }
    };
    syncInPlace();
    return;
  }

  menu.classList.remove("rd-sort-pop");
  for (const opt of options) {
    const item = document.createElement("button");
    item.type = "button";
    item.className = "icon-menu-item" + (opt.value === current ? " is-selected" : "");
    item.setAttribute("role", "menuitemradio");
    item.setAttribute("aria-checked", opt.value === current ? "true" : "false");
    item.textContent = t(opt.key);
    item.onclick = (e) => {
      e.stopPropagation();
      onPick(opt.value);
      closeSummaryMenus();
    };
    menu.appendChild(item);
  }
}
_fillIconMenu.supportsPairedSort = true;

/** 筛选菜单：变化方向单选列表 + 修改时间分段器与自定义天数 + 变化量门槛（原地更新不关弹窗，实时应用）。 */
function _fillFilterMenu(menu) {
  if (window.WsmcSelectEnhancer && typeof window.WsmcSelectEnhancer.teardownAll === "function") {
    window.WsmcSelectEnhancer.teardownAll(menu);
  }
  menu.innerHTML = "";
  const isZh = typeof LANG === "string" ? LANG !== "en" : true;

  // ---- 1. 变化方向（清晰规整单选列表行，「需要重新渲染」拆成右侧低调灰字小副标） ----
  const dirSec = document.createElement("div");
  dirSec.className = "filter-section";
  const dirTitle = document.createElement("div");
  dirTitle.className = "filter-section-title";
  dirTitle.textContent = isZh ? "变化方向" : "Change direction";
  const dirList = document.createElement("div");
  dirList.className = "rd-filter-list";
  const dirRowMap = new Map();
  const syncDirRows = () => {
    for (const [val, entry] of dirRowMap.entries()) {
      const active = val === state.filter;
      entry.btn.classList.toggle("is-active", active);
      entry.btn.setAttribute("aria-checked", active ? "true" : "false");
      entry.chk.textContent = active ? "✓" : "";
    }
  };
  for (const opt of FILTER_OPTIONS) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "rd-filter-row";
    btn.setAttribute("role", "menuitemradio");
    const chk = document.createElement("span");
    chk.className = "rd-filter-check";
    const lbl = document.createElement("span");
    lbl.className = "rd-filter-row-label";
    lbl.textContent = t(opt.key);
    btn.append(chk, lbl);
    if (opt.slowHint) {
      const sub = document.createElement("span");
      sub.className = "rd-filter-row-hint";
      sub.textContent = t(opt.slowHint);
      btn.appendChild(sub);
    }
    btn.onclick = (e) => {
      e.stopPropagation();
      if (state.filter === opt.value) return;
      setFilter(opt.value);
      syncDirRows();
      applyFilterToTree();
    };
    dirRowMap.set(opt.value, { btn, chk });
    dirList.appendChild(btn);
  }
  syncDirRows();
  dirSec.append(dirTitle, dirList);
  menu.appendChild(dirSec);

  const divider = document.createElement("div");
  divider.className = "filter-menu-divider";
  menu.appendChild(divider);

  // ---- 2. 修改时间：规整 4 等分分段器 + 充足宽度的自定义天数输入 ----
  const timeSec = document.createElement("div");
  timeSec.className = "filter-section";
  const timeLabel = document.createElement("div");
  timeLabel.className = "filter-section-title";
  timeLabel.textContent = t("filterTimeGroup");

  const timeChoices = [
    { v: "", label: isZh ? "不限" : "Any" },
    { v: "today", label: t("filterTimeToday") },
    { v: "7d", label: t("filterTime7d") },
    { v: "30d", label: t("filterTime30d") },
  ];
  const timeSeg = document.createElement("div");
  timeSeg.className = "rd-seg rd-filter-time-seg";
  timeSeg.style.setProperty("--seg-count", String(timeChoices.length));
  const timeThumb = document.createElement("div");
  timeThumb.className = "rd-seg-thumb";
  timeThumb.setAttribute("aria-hidden", "true");
  timeSeg.appendChild(timeThumb);

  const timeBtnMap = new Map();
  let customInput = null;
  const syncTimeUi = () => {
    let activeIdx = -1;
    timeChoices.forEach((c, idx) => {
      const btn = timeBtnMap.get(c.v);
      const isAct = state.filterTime === c.v;
      if (isAct) activeIdx = idx;
      if (btn) {
        btn.classList.toggle("is-active", isAct);
        btn.setAttribute("aria-pressed", isAct ? "true" : "false");
      }
    });
    if (activeIdx >= 0) {
      timeSeg.classList.remove("is-none-active");
      timeSeg.style.setProperty("--seg-index", String(activeIdx));
    } else {
      timeSeg.classList.add("is-none-active");
    }
    if (customInput) {
      if (state.filterTime !== "custom") customInput.value = "";
      customInput.classList.toggle("is-active", state.filterTime === "custom" && state.filterTimeDays > 0);
    }
  };

  timeChoices.forEach((c) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "rd-seg-btn";
    btn.textContent = c.label;
    btn.onclick = (e) => {
      e.stopPropagation();
      state.filterTime = c.v;
      if (c.v !== "custom") state.filterTimeDays = 0;
      syncTimeUi();
      applyFilterToTree();
    };
    timeBtnMap.set(c.v, btn);
    timeSeg.appendChild(btn);
  });

  const timeCustomRow = document.createElement("div");
  timeCustomRow.className = "filter-group-row";
  const customLbl = document.createElement("span");
  customLbl.className = "filter-group-label";
  customLbl.textContent = isZh ? "自定义近" : "Within";
  customInput = document.createElement("input");
  customInput.type = "number";
  customInput.min = "1";
  customInput.className = "filter-num filter-num-days";
  customInput.setAttribute("data-native-number", "1");
  customInput.placeholder = isZh ? "输入天数" : "Days";
  customInput.value = state.filterTime === "custom" ? String(state.filterTimeDays || "") : "";
  let timeTimer = 0;
  const commitCustomDays = () => {
    if (!customInput.isConnected || menu.classList.contains("hidden")) return;
    const d = Math.floor(Number(customInput.value));
    if (d > 0) {
      state.filterTime = "custom";
      state.filterTimeDays = d;
    } else if (state.filterTime === "custom") {
      state.filterTime = "";
      state.filterTimeDays = 0;
    }
    syncTimeUi();
    applyFilterToTree();
  };
  customInput.oninput = (e) => {
    e.stopPropagation();
    clearTimeout(timeTimer);
    timeTimer = setTimeout(commitCustomDays, 260);
  };
  customInput.onchange = (e) => {
    e.stopPropagation();
    clearTimeout(timeTimer);
    commitCustomDays();
  };
  const daySuffix = document.createElement("span");
  daySuffix.className = "filter-group-suffix";
  daySuffix.textContent = t("filterTimeDays");
  timeCustomRow.append(customLbl, customInput, daySuffix);
  syncTimeUi();
  timeSec.append(timeLabel, timeSeg, timeCustomRow);
  menu.appendChild(timeSec);

  const divider2 = document.createElement("div");
  divider2.className = "filter-menu-divider";
  menu.appendChild(divider2);

  // ---- 3. 变化量门槛：大于/小于 + 数字 + 单位 ----
  const deltaSec = document.createElement("div");
  deltaSec.className = "filter-section";
  const deltaLabel = document.createElement("div");
  deltaLabel.className = "filter-section-title";
  deltaLabel.textContent = t("filterDeltaGroup");
  const deltaRow = document.createElement("div");
  deltaRow.className = "filter-group-row";
  const opSel = _filterSelect(
    [
      { v: "gt", key: "filterDeltaGt" },
      { v: "lt", key: "filterDeltaLt" },
    ],
    state.filterDeltaOp,
    (v) => {
      state.filterDeltaOp = v;
      applyFilterToTree();
    }
  );
  deltaRow.appendChild(opSel);
  const numInput = document.createElement("input");
  numInput.type = "number";
  numInput.min = "0";
  numInput.step = "any";
  numInput.className = "filter-num";
  numInput.setAttribute("data-native-number", "1");
  numInput.placeholder = t("filterDeltaValue");
  numInput.value = String(state.filterDeltaVal || "");
  let deltaTimer = 0;
  const commitDelta = () => {
    if (!numInput.isConnected || menu.classList.contains("hidden")) return;
    state.filterDeltaVal = String(numInput.value || "").trim();
    applyFilterToTree();
  };
  numInput.oninput = (e) => {
    e.stopPropagation();
    clearTimeout(deltaTimer);
    deltaTimer = setTimeout(commitDelta, 260);
  };
  numInput.onchange = (e) => {
    e.stopPropagation();
    clearTimeout(deltaTimer);
    commitDelta();
  };
  deltaRow.appendChild(numInput);
  const unitSel = _filterSelect(
    [
      { v: "KB", key: "unitKB" },
      { v: "MB", key: "unitMB" },
      { v: "GB", key: "unitGB" },
    ],
    state.filterDeltaUnit,
    (v) => {
      state.filterDeltaUnit = v;
      applyFilterToTree();
    }
  );
  deltaRow.appendChild(unitSel);
  deltaSec.append(deltaLabel, deltaRow);
  menu.appendChild(deltaSec);

  // ---- 底部栏：实时应用提示 + 清除全部筛选（含方向+时间+变化量） ----
  const foot = document.createElement("div");
  foot.className = "filter-foot";
  const hint = document.createElement("span");
  hint.className = "filter-foot-hint";
  hint.textContent = isZh ? "已实时应用到对比树" : "Applied live";
  const clearBtn = document.createElement("button");
  clearBtn.type = "button";
  clearBtn.className = "btn-plain compact";
  clearBtn.textContent = isZh ? "清除全部筛选" : "Clear all";
  clearBtn.onclick = (e) => {
    e.stopPropagation();
    clearTimeout(timeTimer);
    clearTimeout(deltaTimer);
    resetTreeFilters();
    applyFilterToTree();
    closeSummaryMenus();
  };
  foot.append(hint, clearBtn);
  menu.appendChild(foot);
  if (window.WsmcSelectEnhancer && typeof window.WsmcSelectEnhancer.enhanceAll === "function") {
    window.WsmcSelectEnhancer.enhanceAll(menu);
  }
}

/** 清除修改时间与变化量两组筛选并重渲染。 */
function resetTimeDeltaFilters() {
  state.filterTime = "";
  state.filterTimeDays = 0;
  state.filterDeltaOp = "gt";
  state.filterDeltaVal = "";
  state.filterDeltaUnit = "MB";
  applyFilterToTree();
}

/** 对比会话级筛选状态全部重置（方向 + 时间 + 变化量），不触发重渲染。 */
function resetTreeFilters() {
  state.filter = "all";
  state.filterTime = "";
  state.filterTimeDays = 0;
  state.filterDeltaOp = "gt";
  state.filterDeltaVal = "";
  state.filterDeltaUnit = "MB";
}

/** 组内下拉选择。 */
function _filterSelect(items, current, onPick) {
  const s = document.createElement("select");
  s.className = "filter-select";
  for (const it of items) {
    const o = document.createElement("option");
    o.value = it.v;
    o.textContent = t(it.key);
    s.appendChild(o);
  }
  s.value = current;
  s.onchange = (e) => {
    e.stopPropagation();
    onPick(s.value);
  };
  return s;
}

/** 筛选条件变化后重渲染对比树。 */
function applyFilterToTree() {
  syncSummaryToolButtons();
  if (state.compared && state._topNodes) {
    collectOpenPathsFromDom();
    // 筛「新增/已删除」需要后端下钻标记；本会话还没拉过就重拉顶层
    if (
      isSubtreeFilter() && !state._marksLoaded
    ) {
      refreshTopWithMarks();
      return;
    }
    renderTopLevel(state._topNodes);
  }
}

/** 筛「新增/已删除」时重拉带下钻标记的顶层数据（后端首次一次性计算）。 */
async function refreshTopWithMarks() {
  if (!state.compared) return;
  state._marksLoaded = true; // 先置位防重入；失败再回退
  const tree = $("#tree");
  if (tree) {
    // 这里要扫两侧全表才能得出递归范围内的标记，数据量大时要几秒，
    // 必须给出明确提示，否则用户看到的是树突然空白却没有任何反馈。
    tree.innerHTML = `<div class="child-loading loading tree-loading">${t("filterPrepLoading")}</div>`;
  }
  try {
    const res = await state.api.compare(state.oldPath, state.newPath, true);
    if (res && res.error) {
      toast(String(res.error), true);
      throw new Error("marks_refresh_failed");
    }
    if (!Array.isArray(res && res.nodes)) throw new Error("marks_bad_response");
    clearChildrenCache();
    state._topNodes = res.nodes;
    renderTopLevel(res.nodes);
  } catch (err) {
    if (err && err.message !== "marks_refresh_failed") {
      toast(t("loadFailed", err && err.message ? err.message : String(err)), true);
    }
    state._marksLoaded = false;
    if (state._topNodes) renderTopLevel(state._topNodes);
  }
}

function openSummaryMenu(kind, anchor) {
  const cfg = {
    sort: {
      menu: "#sortMenu",
      btn: "#sortMenuBtn",
      options: isBrowseMode() ? BROWSE_SORT_OPTIONS : SORT_OPTIONS,
      current: () => currentTreeSort(),
      onPick: (value) => {
        if (isBrowseMode()) {
          if ((state.browseSort || "size-desc") === value) return;
          state.browseSort = value;
        } else {
          if (state.sort === value) return;
          state.sort = value;
        }
        syncSummaryToolButtons();
        if (state.compared && state._topNodes) {
          collectOpenPathsFromDom();
          renderTopLevel(state._topNodes);
        }
      },
    },
    filter: {
      menu: "#filterMenu",
      btn: "#filterMenuBtn",
      options: FILTER_OPTIONS,
      current: () => state.filter,
      onPick: (value) => {
        if (state.filter === value) return;
        setFilter(value);
        if (state.compared && state._topNodes) {
          collectOpenPathsFromDom();
          renderTopLevel(state._topNodes);
        }
      },
    },
    snapSort: {
      menu: "#snapSortMenu",
      btn: "#snapSortMenuBtn",
      options: SNAP_SORT_OPTIONS,
      current: () => state.snapSort,
      onPick: (value) => {
        if (state.snapSort === value) return;
        const prev = state.snapSort;
        state.snapSort = value;
        const settings = (state._settings = state._settings || {});
        const prevSettingSort = settings.snapshot_sort;
        settings.snapshot_sort = value;
        syncSummaryToolButtons();
        renderSnapshotList();
        if (state.api && typeof state.api.set_snapshot_sort === "function") {
          const rollback = (errMsg) => {
            toast(errMsg, true);
            state.snapSort = prev;
            settings.snapshot_sort = prevSettingSort;
            syncSummaryToolButtons();
            renderSnapshotList();
          };
          Promise.resolve(state.api.set_snapshot_sort(value))
            .then((res) => {
              if (res && res.error) {
                rollback(res.error);
              } else if (res && res.snapshot_sort) {
                settings.snapshot_sort = res.snapshot_sort;
              }
            })
            .catch((e) => {
              rollback(String(e));
            });
        }
      },
    },
    searchSort: {
      menu: "#searchSortMenu",
      btn: "#searchSortBtn",
      options: isBrowseMode() ? BROWSE_SORT_OPTIONS : SORT_OPTIONS,
      current: () => currentSearchSort(),
      onPick: (value) => {
        if (currentSearchSort() === value) return;
        state.searchSort = value;
        syncSummaryToolButtons();
        // 仅重排搜索结果，不影响主树
        if (_searchQuery) runTreeSearch(_searchQuery);
      },
    },
  }[kind];
  if (!cfg || !anchor) return;

  const menu = $(cfg.menu);
  const btn = $(cfg.btn);
  if (!menu) return;

  if (!menu.classList.contains("hidden")) {
    closeSummaryMenus();
    return;
  }
  // 关掉其它图标菜单
  closeSummaryMenus();

  if (kind === "filter") _fillFilterMenu(menu);
  else _fillIconMenu(menu, cfg.options, cfg.current(), cfg.onPick);

  const r = anchor.getBoundingClientRect();
  menu.classList.remove("hidden");
  // 先显示再量宽，贴按钮右对齐，避免溢出视口
  const mw = menu.offsetWidth || 180;
  let left = r.right - mw;
  if (left < 8) left = 8;
  if (left + mw > window.innerWidth - 8) left = Math.max(8, window.innerWidth - mw - 8);
  menu.style.left = `${left}px`;
  menu.style.top = `${r.bottom + 4}px`;
  if (btn) btn.setAttribute("aria-expanded", "true");
}

function renderSummary(summary) {
  $("#emptyState").classList.add("hidden");
  $("#summaryBar").classList.remove("hidden");

  const cap = document.querySelector("#summaryBar .summary-caption");
  const dEl = $("#summaryDelta");
  const browseHint = $("#browseModeHint");
  const srcHint = $("#sizeSourceHint");
  const fbNote = $("#sizeFallbackNote");
  const fbRow = $("#sizeFallbackRow");

  // 取数口径标签：只写口径词；旧快照回落到逻辑占用时，标签转为警告色，
  // 说明另起一行，不塞进标签。
  const source = (summary && summary.size_source) || "actual";
  const fallback = !!(summary && summary.size_fallback);
  if (srcHint) {
    srcHint.textContent =
      source === "actual" ? t("sizeSourceActual") : t("sizeSourceLogical");
    srcHint.classList.remove("hidden");
    srcHint.classList.toggle("is-fallback", fallback);
  }
  if (fbNote) {
    if (fallback) {
      // 哪一侧没有数据要说清楚：只有基准侧旧、只有当前侧旧、两侧都旧，
      // 说法不同。后端已按侧给出原因，这里不再用合并后的单一原因。
      // 浏览单个快照时只有一份数据，不能说成「两侧」，也不该提基准侧
      const browsing = isBrowseMode();
      const sides = [];
      if (!browsing && summary.old && summary.old.size_fallback) {
        sides.push({
          who: t("sizeFallbackWhoBase"),
          why: summary.old.fallback_reason,
        });
      }
      if (summary.new && summary.new.size_fallback) {
        sides.push({
          who: browsing
            ? t("sizeFallbackWhoThis")
            : t("sizeFallbackWhoCurrent"),
          why: summary.new.fallback_reason,
        });
      }
      const whyKey = (why) =>
        why === "unrecorded"
          ? t("sizeFallbackWhyUnrecorded")
          : t("sizeFallbackWhyVersion");
      if (sides.length >= 2) {
        // 两侧原因可能不同，此时按更常见的「版本过低」说，不挑单侧原因
        const bothWhy = sides.some((s) => s.why !== "unrecorded")
          ? t("sizeFallbackWhyVersion")
          : t("sizeFallbackWhyUnrecorded");
        fbNote.textContent = t("sizeFallbackBoth", bothWhy);
      } else if (sides.length === 1) {
        fbNote.textContent = t(
          "sizeFallbackOne",
          sides[0].who,
          whyKey(sides[0].why)
        );
      } else {
        // 后端没给出分侧结果时只说明原因，不猜是哪一侧，也不硬编码成
        // 「版本过低」——那份快照可能版本不低，只是没采集。
        const reason = (summary && summary.fallback_reason) || "version";
        fbNote.textContent = t("sizeFallbackGeneric", whyKey(reason));
      }
      fbNote.classList.remove("hidden");
      if (fbRow) fbRow.classList.remove("hidden");
    } else {
      fbNote.classList.add("hidden");
      if (fbRow) fbRow.classList.add("hidden");
    }
  }
  // 采集过但有漏网条目时，在口径标签的悬停里披露出缺口，不在行内再增文字
  if (srcHint) {
    const missing =
      (summary && summary.new && summary.new.actual_unrecorded) || 0;
    if (missing > 0) {
      srcHint.title = t("sizePartialUnrecorded", missing.toLocaleString());
    } else {
      srcHint.removeAttribute("title");
    }
  }
  const animateSummaryValue = (targetVal, formatter) => {
    if (dEl._mpCountRaf) {
      cancelAnimationFrame(dEl._mpCountRaf);
      dEl._mpCountRaf = 0;
    }
    dEl.classList.remove("is-landed");
    const reduced = typeof isMotionReduced === "function" && isMotionReduced();
    if (reduced || !Number.isFinite(targetVal) || targetVal === 0) {
      dEl.textContent = formatter(targetVal);
      return;
    }
    const scale = typeof getMpScale === "function" ? getMpScale() : 1;
    const dur = Math.max(140, Math.round(520 * scale));
    const t0 = performance.now();
    let lastTxt = "";
    const step = (now) => {
      const p = Math.min(1, (now - t0) / dur);
      const eased = 1 - Math.pow(1 - p, 4);
      const txt = formatter(Math.round(targetVal * eased));
      if (txt !== lastTxt) {
        lastTxt = txt;
        dEl.textContent = txt;
      }
      if (p < 1) {
        dEl._mpCountRaf = requestAnimationFrame(step);
      } else {
        dEl._mpCountRaf = 0;
        const finalTxt = formatter(targetVal);
        if (finalTxt !== lastTxt) dEl.textContent = finalTxt;
        dEl.classList.add("is-landed");
      }
    };
    dEl._mpCountRaf = requestAnimationFrame(step);
  };

  if (isBrowseMode()) {
    if (cap) cap.textContent = t("totalSize");
    const total = (summary && summary.new && summary.new.total_size) || 0;
    dEl.className = "summary-delta size";
    animateSummaryValue(total, fmtBytes);
    if (browseHint) {
      browseHint.textContent = t("browseModeHint");
      browseHint.classList.remove("hidden");
    }
  } else {
    if (cap) cap.textContent = t("totalChange");
    const delta = summary.total_delta;
    dEl.className = "summary-delta " + (delta >= 0 ? "grow" : "shrink");
    animateSummaryValue(delta, fmtDelta);
    if (browseHint) browseHint.classList.add("hidden");
  }

  const skipped = summary.old.skipped_count + summary.new.skipped_count;
  const warn = $("#skipWarn");
  // 浏览单快照（自对比）时不显示 skipWarn：没有对比语境，「不可比较」无意义
  if (skipped > 0 && state.treeMode !== "browse") {
    warn.innerHTML = `<span class="skip-warn-text">${t("skipWarn", skipped)}</span><button class="skip-warn-show" type="button">${t("skippedShow")}</button>`;
    warn.classList.remove("hidden");
    const btn = warn.querySelector(".skip-warn-show");
    if (btn) btn.onclick = () => openSkippedOverlay(summary.old, summary.new);
  } else {
    warn.classList.add("hidden");
  }
}

/** 打开跳过目录列表弹窗。oldSnap/newSnap 为 summary 的 old/new 子对象。 */
function openSkippedOverlay(oldSnap, newSnap) {
  const ov = $("#skippedOverlay");
  if (!ov) return;
  $("#skippedDialogTitle").textContent = t("skippedDialogTitle");
  $("#skippedHint").textContent = t("skippedHint");
  const body = $("#skippedBody");
  body.innerHTML = "";
  const oldList = (oldSnap && oldSnap.skipped) || [];
  const newList = (newSnap && newSnap.skipped) || [];
  // 合并去重，标注来源：1=基准，2=当前，3=两者
  const map = new Map();
  for (const p of oldList) map.set(p, (map.get(p) || 0) | 1);
  for (const p of newList) map.set(p, (map.get(p) || 0) | 2);
  const paths = Array.from(map.keys()).sort();
  if (paths.length === 0) {
    body.innerHTML = `<div class="skipped-empty">${t("skippedEmpty")}</div>`;
  } else {
    for (const p of paths) {
      const flag = map.get(p);
      const tags = [];
      if (flag & 1) tags.push(`<span class="skipped-tag tag-old">${t("setAsBase")}</span>`);
      if (flag & 2) tags.push(`<span class="skipped-tag tag-new">${t("setAsCurrent")}</span>`);
      const baseName = p.split(/[\\/]/).pop() || p;
      const row = document.createElement("div");
      row.className = "skipped-item";
      row.innerHTML = `<span class="skipped-path" title="${escapeHtml(p)}">${escapeHtml(baseName)}</span>${tags.join("")}`;
      row.addEventListener("contextmenu", (e) => {
        e.preventDefault();
        const root = (flag & 2) ? newSnap.root : oldSnap.root;
        openCtxMenu(e, { path: p, _revealRoot: root });
      });
      body.appendChild(row);
    }
  }
  ov.classList.remove("hidden");
}

/** 关闭跳过目录列表弹窗。 */
function closeSkippedOverlay() {
  const ov = $("#skippedOverlay");
  if (ov) ov.classList.add("hidden");
}

let _preheatReadyTimer = 0;
let _pendingPreheatSearch = false;
let _preheatWaiters = [];

function _resolvePreheatWaiters(status) {
  const list = _preheatWaiters.splice(0, _preheatWaiters.length);
  for (const fn of list) {
    try { fn(status); } catch (_) { /* ignore */ }
  }
}

/** 预热完成后，若用户在窗口期已输入关键词，立即自动触发搜索。 */
function _flushPendingPreheatSearch() {
  if (!_pendingPreheatSearch) return;
  const wrap = $("#treeSearchWrap");
  const input = $("#treeSearchInput");
  if (!wrap || !wrap.classList.contains("is-open") || !state.compared) {
    _pendingPreheatSearch = false;
    return;
  }
  const q = input ? String(input.value || "").trim() : "";
  _pendingPreheatSearch = false;
  if (q && state.searchPreheat !== "started") {
    runTreeSearch(q);
  }
}

/** 处理后端搜索内存索引预热事件。 */
function onSearchPreheatEvent(payload) {
  const st = payload && payload.status;
  if (st !== "started" && st !== "ready" && st !== "failed" && st !== "aborted") {
    return;
  }
  // 已清空对比：丢弃迟到推送
  if (!state.compared) {
    return;
  }
  if (st === "started" && state.searchPreheat === "ready") return;
  if (st === "aborted") {
    state.searchPreheat = "idle";
    state.searchPreheatKey = "";
    _pendingPreheatSearch = false;
    renderSearchPreheatStatus();
    _resolvePreheatWaiters("aborted");
    return;
  }
  state.searchPreheat = st;
  if (st === "ready" || st === "started" || st === "failed") {
    state.searchPreheatKey = _currentSearchPreheatKey();
  }
  renderSearchPreheatStatus();
  if (st === "ready" || st === "failed") {
    _resolvePreheatWaiters(st);
    _flushPendingPreheatSearch();
  }
}

/**
 * 状态写在搜索输入框 placeholder 上：
 * 预热窗口期保持可输入不锁死，用户输入后就绪瞬间自动搜索。
 */
function renderSearchPreheatStatus() {
  const wrap = $("#treeSearchWrap");
  const input = $("#treeSearchInput");
  if (!input) return;
  if (_preheatReadyTimer) {
    clearTimeout(_preheatReadyTimer);
    _preheatReadyTimer = 0;
  }
  const st = state.searchPreheat || "idle";
  const open = !!(wrap && wrap.classList.contains("is-open"));
  const busy = open && st === "started" && !!state.compared && !!state.searchMemoryIndex;

  if (wrap) wrap.classList.toggle("is-preheating", busy);
  input.readOnly = false;
  input.classList.toggle("is-preheating", busy);

  if (busy) {
    input.placeholder = t("searchPreheatTypingHint");
    input.removeAttribute("title");
    const q = String(input.value || "").trim();
    const panel = $("#searchPanel");
    const meta = $("#searchMeta");
    if (q) _pendingPreheatSearch = true;
    if (panel && !panel.classList.contains("hidden") && meta) {
      meta.textContent = q
        ? t("searchPreheatPendingQuery", q)
        : t("searchPreheatTypingHint");
    }
    return;
  }

  // 恢复 placeholder；不覆盖任何已输入内容
  const normalPh = t("treeSearchPlaceholder");
  if (st === "failed" && open && state.compared) {
    input.placeholder = t("searchPreheatFailed");
    input.removeAttribute("title");
    _preheatReadyTimer = setTimeout(() => {
      _preheatReadyTimer = 0;
      input.placeholder = normalPh;
    }, 2600);
  } else {
    if (!input.value
        || input.placeholder === t("searchPreheatStarted")
        || input.placeholder === t("searchPreheatTypingHint")
        || input.placeholder === t("searchPreheatReady")
        || input.placeholder === t("searchPreheatFailed")) {
      input.placeholder = normalPh;
    }
    input.removeAttribute("title");
  }
}

/** 清空对比 / 收起时复位预热 UI。 */
function resetSearchPreheatUi() {
  if (_preheatReadyTimer) {
    clearTimeout(_preheatReadyTimer);
    _preheatReadyTimer = 0;
  }
  _pendingPreheatSearch = false;
  state.searchPreheat = "idle";
  state.searchPreheatKey = "";
  _resolvePreheatWaiters("idle");
  const wrap = $("#treeSearchWrap");
  const input = $("#treeSearchInput");
  if (wrap) wrap.classList.remove("is-preheating");
  if (input) {
    input.readOnly = false;
    input.classList.remove("is-preheating");
    input.placeholder = t("treeSearchPlaceholder");
    input.removeAttribute("title");
  }
}

/**
 * 打开搜索时按设置触发内存索引预热；开启时需等到 ready/failed。
 * @returns {Promise<"ready"|"failed"|"skipped"|"idle">}
 */
async function ensureSearchPreheatForOpen() {
  if (!state.compared || !state.oldPath || !state.newPath) {
    return "idle";
  }
  const key = _currentSearchPreheatKey();
  // 换过快照对：上一对的 ready 一律作废
  if (state.searchPreheatKey && state.searchPreheatKey !== key) {
    state.searchPreheat = "idle";
    state.searchPreheatKey = "";
  }
  // 设置关闭：不预热
  if (!state.searchMemoryIndex) {
    state.searchPreheat = "skipped";
    state.searchPreheatKey = key;
    renderSearchPreheatStatus();
    return "skipped";
  }
  if (state.searchPreheat === "ready" && state.searchPreheatKey === key) {
    renderSearchPreheatStatus();
    return "ready";
  }
  // failed 不在这里直接返回：允许再次打开搜索时重试预热

  // 已在进行中且仍是当前快照对：等事件（带轮询兜底）
  if (state.searchPreheat === "started" && state.searchPreheatKey === key) {
    renderSearchPreheatStatus();
    return await _waitPreheatTerminal();
  }

  state.searchPreheat = "started";
  state.searchPreheatKey = key;
  renderSearchPreheatStatus();

  try {
    const res = await state.api.start_search_preheat(state.oldPath, state.newPath);
    // 请求返回期间用户可能又换了对
    if (_currentSearchPreheatKey() !== key) {
      return "idle";
    }
    if (res && res.error) {
      state.searchPreheat = "failed";
      state.searchPreheatKey = key;
      renderSearchPreheatStatus();
      _flushPendingPreheatSearch();
      return "failed";
    }
    const st = (res && res.status) || "started";
    if (st === "skipped") {
      state.searchPreheat = "skipped";
      state.searchMemoryIndex = false;
      state.searchPreheatKey = key;
      renderSearchPreheatStatus();
      _flushPendingPreheatSearch();
      return "skipped";
    }
    if (st === "ready") {
      state.searchPreheat = "ready";
      state.searchPreheatKey = key;
      renderSearchPreheatStatus();
      _flushPendingPreheatSearch();
      return "ready";
    }
    // started：等事件（带轮询兜底）
    state.searchPreheat = "started";
    state.searchPreheatKey = key;
    renderSearchPreheatStatus();
    const term = await _waitPreheatTerminal(key);
    if (!state.compared || _currentSearchPreheatKey() !== key) return "idle";
    _flushPendingPreheatSearch();
    return term;
  } catch (_) {
    if (_currentSearchPreheatKey() !== key) return "idle";
    state.searchPreheat = "failed";
    state.searchPreheatKey = key;
    renderSearchPreheatStatus();
    _flushPendingPreheatSearch();
    return "failed";
  }
}

/** 等待预热结束：事件优先，定时查后端状态兜底（绑定启动会话键防异步串态）。 */
function _waitPreheatTerminal(expectedKey) {
  const key = expectedKey || _currentSearchPreheatKey();
  return new Promise((resolve) => {
    let settled = false;
    const finish = (st) => {
      if (settled) return;
      settled = true;
      if (pollTimer) clearInterval(pollTimer);
      resolve(st);
    };
    _preheatWaiters.push(finish);
    const pollTimer = setInterval(async () => {
      if (settled) return;
      if (!state.compared || _currentSearchPreheatKey() !== key) {
        finish("idle");
        return;
      }
      // 事件已先更新 state
      if (state.searchPreheat === "ready" || state.searchPreheat === "failed"
          || state.searchPreheat === "idle" || state.searchPreheat === "skipped") {
        finish(state.searchPreheat);
        return;
      }
      const reqOld = state.oldPath;
      const reqNew = state.newPath;
      try {
        const res = await state.api.search_preheat_status(reqOld, reqNew);
        if (settled || !state.compared || _currentSearchPreheatKey() !== key) {
          finish("idle");
          return;
        }
        const st = res && res.status;
        if (st === "ready" || st === "failed" || st === "skipped") {
          state.searchPreheat = st;
          renderSearchPreheatStatus();
          _resolvePreheatWaiters(st);
          _flushPendingPreheatSearch();
        }
      } catch (_) { /* 忽略轮询失败 */ }
    }, 400);
  });
}

/** 过滤判定：某节点在当前过滤下是否显示。 */
function matchFilter(node) {
  // 占用浏览：展示整层，按 size 排序即可
  if (isBrowseMode()) return true;
  // 变化方向
  if (state.filter === "grew") {
    // 目录的大小是递归汇总的：整体变小不代表下面没有变大的文件。
    // 只看 net 会把这类目录整条滤掉，靠 has_grew 保留作下钻入口。
    if (node.kind !== "incomparable") {
      const isGrew = node.delta > 0;
      const containsGrew = node.is_dir && node.has_grew;
      if (!isGrew && !containsGrew) return false;
    }
  } else if (state.filter === "shrank") {
    // 与 grew 完全对称：整体变大的目录里可能有变小的文件；
    // 「不可比较」的条目同样不参与方向判定，由下面的统一规则处理。
    if (node.kind !== "incomparable") {
      const isShrank = node.delta < 0;
      const containsShrank = node.is_dir && node.has_shrank;
      if (!isShrank && !containsShrank) return false;
    }
  } else if (state.filter === "added") {
    // 目录大小是递归汇总的：深层文件新增不会让目录 kind 变 added，
    // 靠 has_added 保留这类目录作下钻入口。
    const isAdded = node.kind === "added";
    const containsAdded = node.is_dir && node.has_added;
    if (!isAdded && !containsAdded) return false;
  } else if (state.filter === "removed") {
    const isRemoved = node.kind === "removed";
    const containsRemoved = node.is_dir && node.has_removed;
    if (!isRemoved && !containsRemoved) return false;
  } else if (state.filter === "link") {
    // 链接节点自身，或递归范围内含链接的目录（作下钻入口）。
    const isLink = !!node.link_kind;
    const containsLink = node.is_dir && node.has_link;
    if (!isLink && !containsLink) return false;
  } else if (node.kind === "incomparable") {
    // all：不可比节点照常显示
  } else if (node.delta === 0) {
    return false; // all：隐藏「大小未变」的噪声
  }
  // 修改时间：早于门槛的隐藏（mtime 为 0 的旧数据视为无时间信息，同样隐藏）
  const tl = filterTimeThreshold();
  if (tl && (!node.mtime || node.mtime < tl)) return false;
  // 变化量：|delta| 与阈值比较
  const lim = filterDeltaLimitBytes();
  if (lim != null) {
    const d = Math.abs(node.delta);
    if (state.filterDeltaOp === "lt" ? d > lim : d < lim) return false;
  }
  return true;
}

/** 修改时间过滤的门槛时间戳（秒）；未启用返回 0。 */
function filterTimeThreshold() {
  const f = state.filterTime;
  if (!f) return 0;
  let days = 0;
  if (f === "today") {
    const d = new Date();
    const startOfDay = new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime() / 1000;
    return startOfDay;
  }
  if (f === "7d") days = 7;
  else if (f === "30d") days = 30;
  else if (f === "custom") days = Math.max(1, Math.floor(Number(state.filterTimeDays) || 0));
  if (days <= 0) return 0;
  return Date.now() / 1000 - days * 86400;
}

const DELTA_UNIT_MULT = { B: 1, KB: 1024, MB: 1024 * 1024, GB: 1024 * 1024 * 1024 };

/** 变化量过滤的字节阈值；未启用返回 null。 */
function filterDeltaLimitBytes() {
  const v = Number(String(state.filterDeltaVal || "").trim());
  if (!Number.isFinite(v) || v <= 0) return null;
  const mult = DELTA_UNIT_MULT[state.filterDeltaUnit] || DELTA_UNIT_MULT.MB;
  return v * mult;
}

// ---- 排序 ----

/** 变化百分比（|delta| / 旧大小）；旧不存在视为无穷大（新增即 +100%+）。 */
function deltaPct(n) {
  if (n.old_size > 0) return Math.abs(n.delta) / n.old_size;
  return n.delta !== 0 ? Infinity : 0;
}

const SORTERS = {
  "delta-desc": (a, b) => Math.abs(b.delta) - Math.abs(a.delta),
  "delta-asc": (a, b) => Math.abs(a.delta) - Math.abs(b.delta),
  "size-desc": (a, b) =>
    (nodeSize(b) - nodeSize(a)) ||
    (a.name || a.path || "").localeCompare(b.name || b.path || "", cmpLocale()),
  "size-asc": (a, b) =>
    (nodeSize(a) - nodeSize(b)) ||
    (a.name || a.path || "").localeCompare(b.name || b.path || "", cmpLocale()),
  "pct-desc": (a, b) =>
    (deltaPct(b) - deltaPct(a)) || (Math.abs(b.delta) - Math.abs(a.delta)),
  "pct-asc": (a, b) =>
    (deltaPct(a) - deltaPct(b)) || (Math.abs(a.delta) - Math.abs(b.delta)),
  "name-asc": (a, b) =>
    (a.name || a.path).localeCompare(b.name || b.path, cmpLocale()),
  "name-desc": (a, b) =>
    (b.name || b.path).localeCompare(a.name || a.path, cmpLocale()),
  // v1 旧快照没有 mtime（为 0），自然沉底。
  "mtime-desc": (a, b) => (b.mtime || 0) - (a.mtime || 0),
  "mtime-asc": (a, b) => ((a.mtime || 0) || Infinity) - ((b.mtime || 0) || Infinity),
};

function renderTopLevel(nodes) {
  _ensureTreeWrapDelegation();
  detachSharedRowActions();
  state._topNodes = nodes;
  // 会话索引：path → 完整节点数据，供圈选等场景按路径取回大小字段
  state._pathNodeMap = {};
  // 顶层最大变化量/占用：作为「顶层基准」模式下整棵树统一的条长标尺，
  // 取全部顶层节点（不受筛选影响），保证切换筛选时条长不跳变。
  state._barRef = isBrowseMode()
    ? nodes.reduce((m, n) => Math.max(m, nodeSize(n)), 1)
    : nodes.reduce((m, n) => Math.max(m, Math.abs(n.delta)), 1);
  const tree = $("#tree");
  tree.innerHTML = "";
  const frag = buildLevel(nodes, 0);
  tree.appendChild(frag);
  if (!tree.querySelector(".node")) {
    const isZh = typeof LANG === "string" ? LANG !== "en" : true;
    const hasFilter = !isBrowseMode() && (
      state.filter !== "all" || !!state.filterTime || !!String(state.filterDeltaVal || "").trim()
    );
    tree.innerHTML =
      `<div class="empty-state" style="position:relative;min-height:220px;">` +
        `<div class="empty-icon-box" aria-hidden="true">` +
          `<svg width="22" height="22" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M2.2 3h11.6L9.5 8.1v4.2l-3 1.4V8.1L2.2 3Z"/></svg>` +
        `</div>` +
        `<p class="empty-title" style="font-size:14.5px;">${escapeHtml(t("noMatchTop"))}</p>` +
        (hasFilter ? `<button type="button" class="btn-ghost compact" id="emptyClearFilterBtn">${isZh ? "清除全部筛选" : "Clear all filters"}</button>` : "") +
      `</div>`;
    const clrBtn = tree.querySelector("#emptyClearFilterBtn");
    if (clrBtn) {
      clrBtn.onclick = () => {
        resetTreeFilters();
        applyFilterToTree();
      };
    }
    if (window.WsmcTreeEnhancer && typeof window.WsmcTreeEnhancer.onTreeRendered === "function") {
      window.WsmcTreeEnhancer.onTreeRendered();
    }
    return;
  }
  // 改排序/筛选会重建 DOM：用会话 cache 回填已打开目录，不重新 get_children
  hydrateOpenDirs(tree, 0);
  applyTreeSelectionToDom();
  if (window.WsmcTreeEnhancer && typeof window.WsmcTreeEnhancer.onTreeRendered === "function") {
    window.WsmcTreeEnhancer.onTreeRendered();
  }
  // Motion Prompt #002 + #060：顶层分支错峰入场与占比条生长（避免不必要的强制同步回流）
  if (!(typeof isMotionReduced === "function" && isMotionReduced())) {
    const topGrps = Array.from(tree.querySelectorAll(":scope > .node-group"));
    topGrps.slice(0, 16).forEach((g, idx) => g.style.setProperty("--stagger-i", String(idx)));
    const wasStaggering = tree.classList.contains("is-staggering");
    if (wasStaggering) {
      tree.classList.remove("is-staggering");
      requestAnimationFrame(() => tree.classList.add("is-staggering"));
    } else {
      tree.classList.add("is-staggering");
    }
    clearTimeout(tree._staggerTimer);
    const scale = typeof getMpScale === "function" ? getMpScale() : 1;
    tree._staggerTimer = setTimeout(() => tree.classList.remove("is-staggering"), Math.max(200, Math.ceil(960 * scale)));
  }
}

/** 由一层节点数据构建 DOM 片段（含展开/懒加载逻辑）。 */
function buildLevel(nodes, depth) {
  const frag = document.createDocumentFragment();
  const visible = nodes.filter(matchFilter);
  const sortKey = currentTreeSort();
  visible.sort(SORTERS[sortKey] || SORTERS[isBrowseMode() ? "size-desc" : "delta-desc"]);
  // 条长统一按顶层最大变化量，保证切换筛选时比例不跳变
  const ref = state._barRef || 1;

  const renderCount = Math.min(visible.length, PER_LEVEL_CAP);
  for (let i = 0; i < renderCount; i++) {
    frag.appendChild(buildNode(visible[i], depth, ref));
  }
  if (visible.length > PER_LEVEL_CAP) {
    const more = document.createElement("div");
    more.className = "show-more";
    // 本层「显示更多」对齐到下一级目录行的缩进，与子节点行最左对齐
    more.style.paddingLeft = `${14 + (depth + 1) * 20}px`;
    let shown = renderCount;
    more.textContent = t("showMore", visible.length - shown);
    more.onclick = () => {
      const next = Math.min(visible.length, shown + PER_LEVEL_CAP);
      const f = document.createDocumentFragment();
      for (let i = shown; i < next; i++) f.appendChild(buildNode(visible[i], depth, ref));
      more.parentNode.insertBefore(f, more);
      shown = next;
      if (shown >= visible.length) more.remove();
      else more.textContent = t("showMore", visible.length - shown);
    };
    frag.appendChild(more);
  }
  return frag;
}

/* 全树共享的单实例浮层悬停操作条：固定挂在 #treeWrap，零树内 DOM 插拔 + 35ms 划过防抖 */
let _v2SharedActsEl = null;
let _v2SharedActsRow = null;
let _v2SharedActsNode = null;
let _v2SharedActsLang = null;
let _v2SharedActsShowTimer = 0;
let _v2SharedActsHideTimer = 0;
let _v2SharedActsHovered = false;

function _isTreeRowVisible(nodeEl, stopAt) {
  let cur = nodeEl;
  while (cur && cur !== stopAt) {
    if (cur.hidden) return false;
    if (cur.classList && cur.classList.contains("hidden")) return false;
    if (cur.style && cur.style.display === "none") return false;
    if (typeof getComputedStyle === "function") {
      const cs = getComputedStyle(cur);
      if (cs && (cs.display === "none" || cs.visibility === "hidden")) return false;
    }
    cur = cur.parentElement;
  }
  return true;
}

function _getVisibleSharedActionButtons(actsEl) {
  if (!actsEl || !actsEl.classList.contains("is-visible")) return [];
  return Array.from(actsEl.querySelectorAll(".v2-mini-act")).filter((btn) => {
    if (btn.disabled || btn.hidden || btn.classList.contains("hidden")) return false;
    if (typeof getComputedStyle === "function" && getComputedStyle(btn).display === "none") return false;
    return true;
  });
}

function _findNextVisibleTreeRow(row) {
  const wrapEl = $("#treeWrap");
  if (!row || !wrapEl) return null;
  const scope = row.closest("#v2MillerRight") || document.getElementById("tree") || wrapEl;
  const allRows = Array.from(scope.querySelectorAll(".node"));
  const idx = allRows.indexOf(row);
  if (idx < 0) return null;
  for (let i = idx + 1; i < allRows.length; i++) {
    const candidate = allRows[i];
    if (_isTreeRowVisible(candidate, wrapEl)) return candidate;
  }
  return null;
}

function getSharedRowActionsRow() {
  return _v2SharedActsRow;
}

function _ensureSharedRowActionsEl() {
  const wrapEl = $("#treeWrap");
  if (!wrapEl) return null;
  if (_v2SharedActsEl) {
    if (_v2SharedActsEl.parentNode !== wrapEl) wrapEl.appendChild(_v2SharedActsEl);
    return _v2SharedActsEl;
  }
  const wrap = document.createElement("div");
  wrap.className = "v2-row-actions";
  wrap.id = "v2SharedRowActions";
  wrap.innerHTML =
    `<button type="button" class="v2-mini-act" data-v2-act="migrate"></button>` +
    `<button type="button" class="v2-mini-act" data-v2-act="watch"></button>` +
    `<button type="button" class="v2-mini-act" data-v2-act="reveal"></button>` +
    `<button type="button" class="v2-mini-act is-danger" data-v2-act="delete"></button>`;
  wrap.addEventListener("pointerenter", () => {
    _v2SharedActsHovered = true;
    clearTimeout(_v2SharedActsHideTimer);
    _v2SharedActsHideTimer = 0;
  });
  wrap.addEventListener("pointerleave", () => {
    _v2SharedActsHovered = false;
    scheduleHideSharedRowActions();
  });
  wrap.addEventListener("focusout", (e) => {
    const rel = e.relatedTarget;
    if (rel && (wrap.contains(rel) || (_v2SharedActsRow && _v2SharedActsRow.contains(rel)))) return;
    detachSharedRowActions();
  });
  wrap.addEventListener("keydown", (e) => {
    if (e.key !== "Tab" || e.ctrlKey || e.metaKey || e.altKey) return;
    const btns = _getVisibleSharedActionButtons(wrap);
    if (!btns.length) return;
    const active = document.activeElement;
    if (e.shiftKey) {
      if (active === btns[0] && _v2SharedActsRow && _v2SharedActsRow.isConnected && _isTreeRowVisible(_v2SharedActsRow, wrapEl)) {
        e.preventDefault();
        _v2SharedActsRow.focus();
      }
    } else if (active === btns[btns.length - 1] && _v2SharedActsRow && _v2SharedActsRow.isConnected) {
      const nextRow = _findNextVisibleTreeRow(_v2SharedActsRow);
      if (nextRow) {
        e.preventDefault();
        nextRow.focus();
      }
    }
  });
  wrap.addEventListener("click", async (e) => {
    const btn = e.target && e.target.closest ? e.target.closest("[data-v2-act]") : null;
    const node = _v2SharedActsNode;
    if (!btn || !node) return;
    e.preventDefault();
    e.stopPropagation();
    const act = btn.dataset.v2Act;
    if (act === "migrate") {
      const abs = fullPath(state.compareRoot, node.path);
      if (typeof openMigrateTab === "function") openMigrateTab(abs);
    } else if (act === "watch") {
      if (typeof openDirWatchDialogForPath === "function") {
        openDirWatchDialogForPath(fullPath(state.compareRoot, node.path));
      }
    } else if (act === "reveal") {
      const root = (node && node._revealRoot) || state.compareRoot;
      const res = await state.api.reveal_path(root, node.path);
      if (res && res.error) toast(res.error, true);
      else if (res && res.message) toastWarn(res.message);
    } else if (act === "delete") {
      if (typeof addCompareNodeToPending === "function") addCompareNodeToPending(node);
    }
  });
  wrapEl.appendChild(wrap);
  _v2SharedActsEl = wrap;
  return wrap;
}

function detachSharedRowActions() {
  clearTimeout(_v2SharedActsShowTimer);
  _v2SharedActsShowTimer = 0;
  clearTimeout(_v2SharedActsHideTimer);
  _v2SharedActsHideTimer = 0;
  _v2SharedActsHovered = false;
  if (_v2SharedActsRow) {
    _v2SharedActsRow.classList.remove("is-acts-hover");
  }
  if (_v2SharedActsEl) {
    _v2SharedActsEl.classList.remove("is-visible", "is-selected-row");
  }
  _v2SharedActsRow = null;
  _v2SharedActsNode = null;
}

function scheduleHideSharedRowActions() {
  clearTimeout(_v2SharedActsShowTimer);
  _v2SharedActsShowTimer = 0;
  clearTimeout(_v2SharedActsHideTimer);
  _v2SharedActsHideTimer = setTimeout(() => {
    _v2SharedActsHideTimer = 0;
    if (!_v2SharedActsHovered) detachSharedRowActions();
  }, 55);
}

function scheduleShowSharedRowActions(row) {
  clearTimeout(_v2SharedActsShowTimer);
  _v2SharedActsShowTimer = 0;
  if (!row || isTreeMultiSelectMode()) return;
  clearTimeout(_v2SharedActsHideTimer);
  _v2SharedActsHideTimer = 0;
  if (_v2SharedActsRow === row && _v2SharedActsEl && _v2SharedActsEl.classList.contains("is-visible")) {
    return;
  }
  _v2SharedActsShowTimer = setTimeout(() => {
    _v2SharedActsShowTimer = 0;
    if (row.isConnected && !isTreeMultiSelectMode() && (row.matches(":hover") || row.matches(":focus-within"))) {
      attachSharedRowActions(row);
    }
  }, 35);
}

function attachSharedRowActions(row) {
  if (!row || !row.isConnected || isTreeMultiSelectMode()) return;
  const wrapEl = $("#treeWrap");
  if (!wrapEl) return;
  const node =
    row._v2Node ||
    (state._pathNodeMap && row.dataset.path ? state._pathNodeMap[_treePathKey(row.dataset.path)] : null);
  if (!node) return;
  const el = _ensureSharedRowActionsEl();
  if (!el) return;
  const isZh = typeof LANG === "string" ? LANG !== "en" : true;
  if (_v2SharedActsLang !== isZh) {
    _v2SharedActsLang = isZh;
    const m = el.children[0];
    const w = el.children[1];
    const r = el.children[2];
    const d = el.children[3];
    if (m) m.textContent = isZh ? "迁移" : "Migrate";
    if (w) w.textContent = isZh ? "监控" : "Watch";
    if (r) r.textContent = isZh ? "打开目录" : "Open";
    if (d) d.textContent = isZh ? "待删除" : "Delete";
  }
  if (_v2SharedActsRow && _v2SharedActsRow !== row) {
    _v2SharedActsRow.classList.remove("is-acts-hover");
  }
  const delInfo = getSessionDeletedInfo(node.path);
  if (el.children[0]) el.children[0].classList.toggle("hidden", !(node.is_dir && !node.link_kind));
  if (el.children[1]) el.children[1].classList.toggle("hidden", !node.is_dir);
  if (el.children[3]) el.children[3].classList.toggle("hidden", !!delInfo);
  const rowRect = row.getBoundingClientRect();
  const wrapRect = wrapEl.getBoundingClientRect();
  const y = Math.round(rowRect.top - wrapRect.top + wrapEl.scrollTop + 2);
  const wrapRightEdge =
    wrapRect.left +
    (wrapEl.clientLeft || 0) +
    (wrapEl.clientWidth > 0 ? wrapEl.clientWidth : wrapRect.width);
  const deltaEl = row.querySelector(".node-delta");
  const deltaRect = deltaEl ? deltaEl.getBoundingClientRect() : null;
  const rightOffset =
    deltaRect && deltaRect.width > 0
      ? Math.max(0, Math.round(wrapRightEdge - deltaRect.left + 4))
      : Math.max(112, Math.round(112 + (wrapRightEdge - rowRect.right)));
  el.style.setProperty("--act-y", `${y}px`);
  el.style.setProperty("--act-right", `${rightOffset}px`);
  el.classList.toggle("is-selected-row", row.classList.contains("is-selected"));
  el.classList.add("is-visible");
  row.classList.add("is-acts-hover");
  _v2SharedActsRow = row;
  _v2SharedActsNode = node;
}

if (typeof window !== "undefined") {
  window.attachSharedRowActions = attachSharedRowActions;
  window.scheduleShowSharedRowActions = scheduleShowSharedRowActions;
  window.scheduleHideSharedRowActions = scheduleHideSharedRowActions;
  window.detachSharedRowActions = detachSharedRowActions;
  window.getSharedRowActionsRow = getSharedRowActionsRow;
}

function _ensureTreeWrapDelegation() {
  const wrap = $("#treeWrap");
  if (!wrap || wrap.dataset.v2TreeDelegated === "1") return;
  wrap.dataset.v2TreeDelegated = "1";

  wrap.addEventListener("click", (e) => {
    if (e.target && e.target.closest && e.target.closest(".v2-row-actions")) return;
    const row = e.target && e.target.closest ? e.target.closest(".node") : null;
    if (!row || !wrap.contains(row)) return;
    const node =
      row._v2Node ||
      (state._pathNodeMap && row.dataset.path ? state._pathNodeMap[_treePathKey(row.dataset.path)] : null);
    if (!node) return;
    const canExpand = row.dataset.canExpand === "1";
    const hitTwisty = !!(canExpand && e.target && e.target.closest && e.target.closest(".twisty"));

    if (row.closest("#v2MillerRight")) {
      if (!hitTwisty && (e.shiftKey || e.ctrlKey || e.metaKey || isTreeMultiSelectMode())) {
        e.preventDefault();
        e.stopPropagation();
        toggleTreeSelection(node, { range: !!e.shiftKey });
        return;
      }
      if (row.classList.contains("dir")) {
        const p = row.dataset.path || "";
        if (p && window.WsmcTreeEnhancer && typeof window.WsmcTreeEnhancer.enterMillerDir === "function") {
          window.WsmcTreeEnhancer.enterMillerDir(p);
        }
      }
      return;
    }

    const group = row.parentElement;
    const children = canExpand && group ? group.querySelector(":scope > .children") : null;
    const depth = Number(row._v2Depth) || 0;
    if (hitTwisty) {
      e.preventDefault();
      e.stopPropagation();
      if (children) toggleDir(node, row, children, depth);
      return;
    }
    if (e.shiftKey) {
      e.preventDefault();
      e.stopPropagation();
      toggleTreeSelection(node, { range: true });
      return;
    }
    if (e.ctrlKey || e.metaKey || isTreeMultiSelectMode()) {
      e.preventDefault();
      e.stopPropagation();
      toggleTreeSelection(node, { range: false });
      return;
    }
    if (canExpand && children) toggleDir(node, row, children, depth);
  });

  wrap.addEventListener("contextmenu", (e) => {
    const row = e.target && e.target.closest ? e.target.closest(".node") : null;
    if (!row || !wrap.contains(row)) return;
    const node =
      row._v2Node ||
      (state._pathNodeMap && row.dataset.path ? state._pathNodeMap[_treePathKey(row.dataset.path)] : null);
    if (!node) return;
    e.preventDefault();
    openCtxMenu(e, node);
  });

  wrap.addEventListener("keydown", (e) => {
    if (e.key !== "Tab" || e.shiftKey || e.ctrlKey || e.metaKey || e.altKey) return;
    if (isTreeMultiSelectMode()) return;
    if (e.target && e.target.closest && e.target.closest("#v2SharedRowActions")) return;
    const row = e.target && e.target.closest ? e.target.closest(".node") : null;
    if (!row || !wrap.contains(row)) return;
    if (!_v2SharedActsEl || !_v2SharedActsEl.classList.contains("is-visible") || _v2SharedActsRow !== row) return;
    const btns = _getVisibleSharedActionButtons(_v2SharedActsEl);
    if (!btns.length) return;
    e.preventDefault();
    btns[0].focus();
  });
}

if (typeof window !== "undefined" && typeof window.wsmcRegisterShellInit === "function") {
  window.wsmcRegisterShellInit(_ensureTreeWrapDelegation);
}

/* 预构建对比树节点模板：通过 cloneNode(true) 替代每行 innerHTML 解析，零 HTML 解析开销且大幅降低 DOM 数量 */
let _v2LeafGroupTpl = null;
let _v2DirGroupTpl = null;

function _getLeafGroupTpl() {
  if (_v2LeafGroupTpl) return _v2LeafGroupTpl;
  const g = document.createElement("div");
  g.className = "node-group";
  const r = document.createElement("div");
  r.tabIndex = 0;
  const nm = document.createElement("span");
  nm.className = "node-name";
  const bar = document.createElement("span");
  bar.className = "node-bar";
  const delta = document.createElement("span");
  delta.className = "node-delta delta-val";
  r.append(nm, bar, delta);
  g.appendChild(r);
  _v2LeafGroupTpl = g;
  return g;
}

function _getDirGroupTpl() {
  if (_v2DirGroupTpl) return _v2DirGroupTpl;
  const g = document.createElement("div");
  g.className = "node-group";
  const r = document.createElement("div");
  r.tabIndex = 0;
  const tw = document.createElement("span");
  tw.className = "twisty can-expand";
  const nm = document.createElement("span");
  nm.className = "node-name";
  const bar = document.createElement("span");
  bar.className = "node-bar";
  const delta = document.createElement("span");
  delta.className = "node-delta delta-val";
  r.append(tw, nm, bar, delta);
  const ch = document.createElement("div");
  ch.className = "children hidden";
  g.append(r, ch);
  _v2DirGroupTpl = g;
  return g;
}

function _makeTagEl(cls, text, title) {
  const s = document.createElement("span");
  s.className = cls;
  s.textContent = text;
  if (title) s.title = title;
  return s;
}

/** 构建单个节点（模板克隆 + 零内联 SVG + 统一事件委托 + 按需共享悬停操作条）。 */
function buildNode(node, depth, ref) {
  const canExpand = !!(node.is_dir && node.has_children);
  const group = (canExpand ? _getDirGroupTpl() : _getLeafGroupTpl()).cloneNode(true);
  const pathStr = node.path || "";
  group.dataset.path = pathStr;
  if (state._pathNodeMap) {
    state._pathNodeMap[_treePathKey(pathStr)] = node;
  }

  const browse = isBrowseMode();
  const sizeVal = nodeSize(node);
  const kindClass = browse
    ? "size"
    : node.kind === "incomparable" ? "incomparable"
    : node.delta > 0 ? "grow"
    : node.delta < 0 ? "shrink"
    : "unchanged";

  const row = group.firstChild;
  const delInfo = getSessionDeletedInfo(pathStr);
  const selected = !!(state.treeSelected && state.treeSelected[_treePathKey(pathStr)]);
  row.className = `node ${kindClass}${node.is_dir ? " dir" : ""}${delInfo ? " is-session-deleted" : ""}${selected ? " is-selected" : ""}`;
  row.dataset.path = pathStr;
  const basePad = 14 + depth * 20;
  row.style.paddingLeft = `${canExpand ? basePad : basePad + 22}px`;
  // 间隔线左端对齐子级引导线位置，不超出
  row.style.setProperty("--sep-left", `${14 + (depth + 1) * 20 - 10}px`);
  if (canExpand) {
    row.dataset.canExpand = "1";
    group.lastChild.style.setProperty("--gleft", `${14 + (depth + 1) * 20 - 10}px`);
  }
  row._v2Node = node;
  row._v2Depth = depth;

  const metric = browse ? sizeVal : Math.abs(node.delta);
  const barPct = Math.max(2, Math.min(100, Math.round((metric / ref) * 100)));
  const deltaText = browse
    ? fmtBytes(sizeVal)
    : node.kind === "incomparable" ? t("incomparable") : fmtDelta(node.delta);

  const offset = canExpand ? 1 : 0;
  const nameEl = row.children[offset];
  const barEl = row.children[offset + 1];
  const deltaEl = row.children[offset + 2];

  nameEl.textContent = node.name || pathStr;
  barEl.style.setProperty("--bar-w", `${barPct}%`);
  deltaEl.textContent = deltaText;

  // 仅在存在徽标时才插入标签节点（大多数普通文件行 0 额外标签节点）
  if (!browse) {
    if (node.kind === "added") row.insertBefore(_makeTagEl("node-tag added", t("tagAdded")), barEl);
    else if (node.kind === "removed") row.insertBefore(_makeTagEl("node-tag removed", t("tagRemoved")), barEl);
  }
  if (node.link_kind) {
    const isJunction = node.link_kind === "junction";
    const isSymlink = node.link_kind === "symlink";
    const typeText = isJunction ? t("tagJunction") : isSymlink ? t("tagSymlink") : t("tagReparse");
    const typeTitle = isJunction ? t("tagJunctionTitle") : isSymlink ? t("tagSymlinkTitle") : t("tagReparseTitle");
    const targetLine = node.link_target ? t("linkTargetLine", node.link_target) : "";
    row.insertBefore(_makeTagEl("node-tag link", typeText, `${typeTitle}${targetLine}`), barEl);
  }
  if (node.whitelisted) {
    row.insertBefore(_makeTagEl("node-tag whitelist", t("tagWhitelist"), t("tagWhitelistTitle")), barEl);
  }
  if (delInfo) {
    const dTitle = delInfo.permanent ? t("tagSessionDeletedPermTitle") : t("tagSessionDeletedRecycleTitle");
    row.insertBefore(_makeTagEl("node-tag session-deleted", t("tagSessionDeleted"), dTitle), barEl);
  }
  return group;
}

/** 清理 .children 节点上挂着的展开/合拢动画定时器与瞬态类名。 */
function _resetChildrenAnimState(ch) {
  if (!ch) return;
  if (ch._v2CloseTimer) {
    clearTimeout(ch._v2CloseTimer);
    ch._v2CloseTimer = 0;
  }
  if (ch._v2AnimTimer) {
    clearTimeout(ch._v2AnimTimer);
    ch._v2AnimTimer = 0;
  }
  ch.classList.remove("is-closing", "is-anim-collapsed", "v2-just-opened", "is-fast-reveal");
  ch.classList.add("hidden");
}

/** 将整棵对比树收起到顶层（仅隐藏展开态，不卸载已加载子节点）。 */
function collapseAllTree() {
  const tree = $("#tree");
  if (!tree) return;
  for (const ch of tree.querySelectorAll(".children")) {
    _resetChildrenAnimState(ch);
  }
  for (const tw of tree.querySelectorAll(".twisty.open")) {
    tw.classList.remove("open");
  }
  for (const r of tree.querySelectorAll(".node.expanded, .node.is-open")) {
    r.classList.remove("expanded", "is-open");
  }
  for (const g of tree.querySelectorAll(".node-group.is-open-group")) {
    g.classList.remove("is-open-group");
  }
  state._openPaths = {};
  const wrap = $("#treeWrap");
  if (wrap) wrap.scrollTop = 0;
  if (window.WsmcTreeEnhancer && typeof window.WsmcTreeEnhancer.onCollapsed === "function") {
    window.WsmcTreeEnhancer.onCollapsed();
  }
}

/** 折叠某目录节点及其子树内所有已展开目录（仅隐藏展开态，不卸载已加载子节点）。 */
function collapseNodeSubtree(path) {
  const esc = cssEscapeAttr(path);
  const groups = new Set();
  _allTreeNodes(`[data-path="${esc}"]`).forEach((row) => {
    const grp = row.closest(".node-group");
    if (grp) groups.add(grp);
  });
  for (const group of groups) {
    group.classList.remove("is-open-group");
    for (const g of group.querySelectorAll(".node-group.is-open-group")) {
      g.classList.remove("is-open-group");
    }
    for (const ch of group.querySelectorAll(".children")) {
      _resetChildrenAnimState(ch);
    }
    for (const tw of group.querySelectorAll(".twisty.open")) {
      tw.classList.remove("open");
    }
    for (const r of group.querySelectorAll(".node.expanded, .node.is-open")) {
      r.classList.remove("expanded", "is-open");
      if (r.dataset.path != null) markPathOpen(r.dataset.path, false);
    }
  }
  if (window.WsmcTreeEnhancer && typeof window.WsmcTreeEnhancer.onCollapsed === "function") {
    window.WsmcTreeEnhancer.onCollapsed(path);
  }
}

// ---- 对比树搜索 ----

const SEARCH_PAGE_SIZE = 50;

let _searchTimer = 0;
let _searchSeq = 0;
let _searchQuery = "";
let _searchOffset = 0;
let _searchTotal = 0;
let _searchLoadingMore = false;
let _searchInFlight = false;

let _searchFeedbackTimer = 0;

function _normTreePath(p) {
  return String(p || "").replace(/\//g, "\\");
}

function _clearSearchMoreFeedback() {
  if (_searchFeedbackTimer) {
    clearTimeout(_searchFeedbackTimer);
    _searchFeedbackTimer = 0;
  }
  const fb = $("#searchMoreFeedback");
  if (fb) {
    fb.textContent = "";
    fb.classList.add("hidden");
  }
}

function _setSearchMoreVisible(show, { keepFeedback = false } = {}) {
  const wrap = $("#searchMoreWrap");
  const btn = $("#searchMoreBtn");
  const fb = $("#searchMoreFeedback");
  const hasFeedback = keepFeedback && fb && !fb.classList.contains("hidden") && fb.textContent;
  if (btn) {
    btn.classList.toggle("hidden", !show);
    btn.classList.remove("is-loading");
    btn.disabled = false;
    btn.textContent = t("treeSearchMore");
  }
  if (wrap) wrap.classList.toggle("hidden", !show && !hasFeedback);
}

/** 同步搜索选项勾选与 title（不触发搜索）。 */
function syncSearchOptionsChrome() {
  const caseChk = $("#searchCaseChk");
  if (caseChk) {
    caseChk.checked = !!state.searchCaseSensitive;
    const lab = caseChk.closest("label");
    if (lab) lab.title = t("treeSearchCaseTitle");
  }
  const exactChk = $("#searchExactChk");
  if (exactChk) {
    exactChk.checked = !!state.searchExact;
    const lab = exactChk.closest("label");
    if (lab) lab.title = t("treeSearchExactTitle");
  }
  const unchChk = $("#searchUnchangedChk");
  const unchOpt = $("#searchUnchangedOpt") || (unchChk && unchChk.closest("label"));
  const browse = isBrowseMode();
  if (unchOpt) unchOpt.classList.toggle("hidden", browse);
  if (unchChk) {
    unchChk.checked = !!state.searchIncludeUnchanged;
    if (unchOpt) unchOpt.title = t("treeSearchIncludeUnchangedTitle");
  }
}

/**
 * 切换搜索选项。
 * 区分大小写/严格匹配是最宽结果的子集，后端走同一关键词缓存后内存过滤，
 * 这里仍调一次接口以刷新分页与 total，不会重新扫库。
 */
function setSearchOption(key, value) {
  if (key === "case") state.searchCaseSensitive = !!value;
  else if (key === "exact") state.searchExact = !!value;
  else if (key === "unchanged") state.searchIncludeUnchanged = !!value;
  else return;
  syncSearchOptionsChrome();
  if (_searchQuery) {
    const input = $("#treeSearchInput");
    runTreeSearch(input ? input.value : _searchQuery);
  }
}

function syncTreeSearchChrome() {
  const wrap = $("#treeSearchWrap");
  const input = $("#treeSearchInput");
  const clearBtn = $("#treeSearchClear");
  const toggle = $("#treeSearchToggle");
  const hasText = !!(input && String(input.value || "").trim());
  const hasResult = !!_searchQuery;
  const open = !!(wrap && wrap.classList.contains("is-open"));
  if (clearBtn) clearBtn.classList.toggle("hidden", !hasText);
  if (wrap) wrap.classList.toggle("is-active", hasResult || hasText);
  if (toggle) {
    toggle.classList.toggle("is-active", hasResult || hasText);
    toggle.setAttribute("aria-expanded", open ? "true" : "false");
  }
  if (input) input.tabIndex = 0;
  syncSearchOptionsChrome();
}

async function openTreeSearch({ focus = true } = {}) {
  const wrap = $("#treeSearchWrap");
  if (!wrap) return;
  wrap.classList.add("is-open");
  syncTreeSearchChrome();
  // 预热窗口期不再阻断输入：先立即允许聚焦并打字，后台异步触发索引预热
  if (focus) {
    const input = $("#treeSearchInput");
    if (input) {
      requestAnimationFrame(() => {
        if (!wrap.classList.contains("is-open")) return;
        input.readOnly = false;
        input.focus();
        if (input.value) input.select();
      });
    }
  }
  const keyBefore = _currentSearchPreheatKey();
  await ensureSearchPreheatForOpen();
  // 若期间又被收起或已切换对比会话，不再刷旧态
  if (!wrap.classList.contains("is-open") || !state.compared || _currentSearchPreheatKey() !== keyBefore) return;
  syncTreeSearchChrome();
  renderSearchPreheatStatus();
}

function collapseTreeSearch({ clear = false } = {}) {
  if (clear) clearTreeSearch({ keepInput: false });
  const wrap = $("#treeSearchWrap");
  if (wrap) wrap.classList.remove("is-open");
  const input = $("#treeSearchInput");
  if (input) input.blur();
  syncTreeSearchChrome();
}

/** 有搜索请求在后端进行中时，通知其强行中断（空闲时是无害空调用）。 */
function cancelTreeSearchBackend() {
  if (!_searchInFlight) return;
  try {
    const p = state.api.cancel_search && state.api.cancel_search();
    if (p && typeof p.catch === "function") p.catch(() => {});
  } catch (_) { /* 后端不可用时忽略 */ }
}

function clearTreeSearch({ keepInput = false } = {}) {
  _searchSeq += 1;
  _pendingPreheatSearch = false;
  cancelTreeSearchBackend();
  if (_searchTimer) {
    clearTimeout(_searchTimer);
    _searchTimer = 0;
  }
  _searchQuery = "";
  _searchOffset = 0;
  _searchTotal = 0;
  _searchLoadingMore = false;
  _clearSearchMoreFeedback();
  const panel = $("#searchPanel");
  const list = $("#searchList");
  const meta = $("#searchMeta");
  if (panel) panel.classList.add("hidden");
  if (list) list.innerHTML = "";
  if (meta) meta.textContent = "";
  _setSearchMoreVisible(false);
  if (!keepInput) {
    const input = $("#treeSearchInput");
    if (input) input.value = "";
  }
  syncTreeSearchChrome();
}

/** 同步清除钮显示；预热窗口期内允许用户输入并登记自动搜索意图。 */
function onTreeSearchInput() {
  const input = $("#treeSearchInput");
  const q = input ? String(input.value || "").trim() : "";
  if (state.searchMemoryIndex && state.searchPreheat === "started") {
    _pendingPreheatSearch = !!q;
    const panel = $("#searchPanel");
    const meta = $("#searchMeta");
    if (panel && !panel.classList.contains("hidden") && meta) {
      meta.textContent = q
        ? t("searchPreheatPendingQuery", q)
        : t("searchPreheatTypingHint");
    }
  }
  syncTreeSearchChrome();
}

async function runTreeSearch(raw, { append = false } = {}) {
  const q = String(raw || "").trim();
  const panel = $("#searchPanel");
  const list = $("#searchList");
  const meta = $("#searchMeta");
  if (!panel || !list || !meta) return;

  if (!q) {
    clearTreeSearch({ keepInput: true });
    return;
  }
  // 内存索引开启且仍在准备：记录待搜索关键词，不阻断输入，预热完成立刻自动搜索
  if (state.searchMemoryIndex && state.searchPreheat === "started") {
    _pendingPreheatSearch = true;
    panel.classList.remove("hidden");
    list.innerHTML = "";
    meta.textContent = t("searchPreheatPendingQuery", q);
    _clearSearchMoreFeedback();
    _setSearchMoreVisible(false);
    return;
  }
  // 单个 ASCII 字符（字母/数字/符号）匹配面过大，要求再补充；单个汉字等宽字符放行
  if (q.length === 1 && q.charCodeAt(0) < 128) {
    panel.classList.remove("hidden");
    list.innerHTML = "";
    meta.textContent = t("treeSearchTooBroad");
    _clearSearchMoreFeedback();
    _setSearchMoreVisible(false);
    return;
  }
  if (!state.compared || !state.oldPath || !state.newPath) {
    panel.classList.remove("hidden");
    list.innerHTML = "";
    meta.textContent = t("treeSearchNeedCompare");
    _clearSearchMoreFeedback();
    _setSearchMoreVisible(false);
    return;
  }

  if (append && (_searchLoadingMore || _searchInFlight)) return;

  const offset = append ? _searchOffset : 0;
  if (!append) {
    _searchQuery = q;
    _searchOffset = 0;
    _searchTotal = 0;
  } else if (q !== _searchQuery) {
    // 关键词已变：走首搜
    return runTreeSearch(q, { append: false });
  }

  const seq = ++_searchSeq;
  // 上一个搜索还在后端跑：先强行中断，避免新旧搜索排队且旧的白耗 CPU
  if (!append) cancelTreeSearchBackend();
  panel.classList.remove("hidden");
  _clearSearchMoreFeedback();
  if (!append) {
    // 状态只写在 meta，避免 list 里再塞一份「正在搜索」
    meta.textContent = t("treeSearchSearching");
    list.innerHTML = "";
    _setSearchMoreVisible(false);
  } else {
    _searchLoadingMore = true;
    const moreBtn = $("#searchMoreBtn");
    if (moreBtn) {
      moreBtn.disabled = true;
      moreBtn.classList.add("is-loading");
      moreBtn.textContent = t("treeSearchLoadingMore");
    }
  }

  const t0 = (typeof performance !== "undefined" && performance.now)
    ? performance.now()
    : Date.now();

  let res;
  _searchInFlight = true;
  try {
    res = await state.api.search_diff(
      state.oldPath, state.newPath, q, SEARCH_PAGE_SIZE, offset,
      currentSearchSort(),
      !!state.searchCaseSensitive,
      !!state.searchExact,
      !!state.searchIncludeUnchanged
    );
  } catch (err) {
    if (seq !== _searchSeq) return;
    _searchLoadingMore = false;
    if (!append) list.innerHTML = "";
    meta.textContent = t("treeSearchFailed", String(err));
    _setSearchMoreVisible(append && _searchOffset < _searchTotal);
    return;
  } finally {
    _searchInFlight = false;
  }
  if (seq !== _searchSeq) return;
  // 被取消的搜索：结果已无人需要，静默丢弃并复位加载更多按钮态
  if (res && res.cancelled) {
    _searchLoadingMore = false;
    if (append) _setSearchMoreVisible(_searchOffset < _searchTotal);
    return;
  }

  const clientMs = Math.max(0, Math.round(
    ((typeof performance !== "undefined" && performance.now)
      ? performance.now()
      : Date.now()) - t0
  ));

  if (res && res.error) {
    _searchLoadingMore = false;
    if (!append) list.innerHTML = "";
    meta.textContent = t("treeSearchFailed", res.error);
    _setSearchMoreVisible(append && _searchOffset < _searchTotal);
    return;
  }

  const nodes = (res && res.nodes) || [];
  const total = (res && typeof res.total === "number") ? res.total : nodes.length;
  const elapsedMs = (res && typeof res.elapsed_ms === "number")
    ? res.elapsed_ms
    : clientMs;
  const truncated = !!(res && res.truncated);

  if (!append) list.innerHTML = "";

  if (!append && !nodes.length) {
    _searchTotal = 0;
    _searchOffset = 0;
    meta.textContent = t("treeSearchEmpty");
    _setSearchMoreVisible(false);
    _searchLoadingMore = false;
    return;
  }

  const frag = document.createDocumentFragment();
  let firstAppended = null;
  for (const node of nodes) {
    const itemEl = buildSearchItem(node, q);
    if (append) {
      itemEl.classList.add("is-just-appended");
      if (!firstAppended) firstAppended = itemEl;
    }
    frag.appendChild(itemEl);
  }
  list.appendChild(frag);
  if (append && firstAppended) {
    try {
      firstAppended.scrollIntoView({ block: "nearest", behavior: "smooth" });
    } catch (_) {}
  }

  _searchTotal = total;
  _searchOffset = offset + nodes.length;
  _searchLoadingMore = false;

  const shown = _searchOffset;
  meta.textContent = truncated
    ? t("treeSearchTruncated", shown, total, q)
    : t("treeSearchMeta", shown, total, q, elapsedMs);

  const hasMore = shown < total && nodes.length > 0;
  if (append) {
    const fb = $("#searchMoreFeedback");
    if (fb) {
      fb.textContent = t("treeSearchAppended", nodes.length, shown, total);
      fb.classList.remove("hidden");
    }
    _setSearchMoreVisible(hasMore, { keepFeedback: true });
    _searchFeedbackTimer = setTimeout(() => {
      _searchFeedbackTimer = 0;
      _clearSearchMoreFeedback();
      const wrap = $("#searchMoreWrap");
      if (wrap && !hasMore) wrap.classList.add("hidden");
    }, 2800);
  } else {
    _setSearchMoreVisible(hasMore);
  }
}

function loadMoreTreeSearch() {
  if (!_searchQuery || _searchOffset >= _searchTotal) return;
  runTreeSearch(_searchQuery, { append: true });
}

/**
 * 高亮关键词，返回安全 HTML。
 * 跟随搜索选项：严格匹配只整串相等时高亮；区分大小写则按原样比对。
 */
function highlightQueryHtml(text, query) {
  const src = String(text || "");
  const q = String(query || "").trim();
  if (!src) return "";
  if (!q) return escapeHtml(src);
  const cs = !!state.searchCaseSensitive;
  const exact = !!state.searchExact;
  if (exact) {
    const ok = cs ? src === q : src.toLowerCase() === q.toLowerCase();
    return ok
      ? `<mark class="si-hit">${escapeHtml(src)}</mark>`
      : escapeHtml(src);
  }
  const hay = cs ? src : src.toLowerCase();
  const needle = cs ? q : q.toLowerCase();
  let out = "";
  let i = 0;
  while (i < src.length) {
    const hit = hay.indexOf(needle, i);
    if (hit < 0) {
      out += escapeHtml(src.slice(i));
      break;
    }
    if (hit > i) out += escapeHtml(src.slice(i, hit));
    out += `<mark class="si-hit">${escapeHtml(src.slice(hit, hit + q.length))}</mark>`;
    i = hit + Math.max(1, q.length);
  }
  return out;
}

/**
 * 路径展示：命中段完整显示并高亮；前后过长用 … 省略。
 * 例：…\\xxxx\\[aaaa命中bbbb]\\cccc
 */
function formatSearchPathHtml(path, query) {
  const norm = _normTreePath(path);
  const parts = norm.split("\\").filter(Boolean);
  if (!parts.length) return "";

  const q = String(query || "").trim();
  const cs = !!state.searchCaseSensitive;
  const exact = !!state.searchExact;
  const sepInQuery = /[\\/]/.test(q);

  const nameMatches = (p) => {
    if (!q) return false;
    if (exact) return cs ? p === q : p.toLowerCase() === q.toLowerCase();
    return cs ? p.includes(q) : p.toLowerCase().includes(q.toLowerCase());
  };

  // 优先：路径子串命中所在的段；否则名字段；否则第一段包含关键词
  let hitIdx = parts.length - 1;
  if (sepInQuery && q) {
    const qPath = q.replace(/\//g, "\\");
    const full = parts.join("\\");
    const hay = cs ? full : full.toLowerCase();
    const needle = cs ? qPath : qPath.toLowerCase();
    let qi = -1;
    if (exact) {
      qi = hay === needle ? 0 : -1;
    } else {
      qi = hay.indexOf(needle);
    }
    if (qi >= 0) {
      let acc = 0;
      for (let i = 0; i < parts.length; i++) {
        const end = acc + parts[i].length;
        if (qi < end) {
          hitIdx = i;
          break;
        }
        acc = end + 1; // + sep
      }
    }
  } else if (q) {
    const nameHit = parts.findIndex((p) => nameMatches(p));
    if (nameHit >= 0) hitIdx = nameHit;
  }

  const MAX_HEAD = 18;
  const MAX_TAIL = 14;
  const segs = [];
  for (let i = 0; i < parts.length; i++) {
    const part = parts[i];
    if (i === hitIdx) {
      segs.push(highlightQueryHtml(part, q));
      continue;
    }
    // 命中段前后各保留有限长度；更远的段折叠
    if (i < hitIdx - 1) {
      if (i === 0) segs.push("…");
      continue;
    }
    if (i > hitIdx + 1) {
      if (i === parts.length - 1) segs.push(escapeHtml(
        part.length > MAX_TAIL ? `…${part.slice(-MAX_TAIL)}` : part
      ));
      else if (i === hitIdx + 2) segs.push("…");
      continue;
    }
    // 紧邻命中段：可截断显示
    if (i === hitIdx - 1) {
      const shown = part.length > MAX_HEAD ? `…${part.slice(-MAX_HEAD)}` : part;
      segs.push(escapeHtml(shown));
    } else if (i === hitIdx + 1) {
      const shown = part.length > MAX_TAIL ? `${part.slice(0, MAX_TAIL)}…` : part;
      segs.push(escapeHtml(shown));
    }
  }
  return segs.join("\\");
}

function _ensureSearchListDelegation() {
  const list = $("#searchList");
  if (!list || list.dataset.v2SearchDelegated === "1") return;
  list.dataset.v2SearchDelegated = "1";
  list.addEventListener("click", async (e) => {
    const el = e.target && e.target.closest ? e.target.closest(".search-item") : null;
    const node = el && el._searchNode;
    if (!node) return;
    const isUnchangedDiff =
      !isBrowseMode() &&
      node.kind !== "incomparable" &&
      Number(node.delta || 0) === 0;
    if (isUnchangedDiff) {
      const ok = await locateTreePath(node.path, { silent: true });
      if (!ok) {
        toastWarn(t("treeSearchLocateUnchanged", node.path || node.name || ""));
      }
      return;
    }
    locateTreePath(node.path);
  });
  list.addEventListener("contextmenu", (e) => {
    const el = e.target && e.target.closest ? e.target.closest(".search-item") : null;
    const node = el && el._searchNode;
    if (!node) return;
    e.preventDefault();
    openCtxMenu(e, node);
  });
}

function buildSearchItem(node, query) {
  _ensureSearchListDelegation();
  const el = document.createElement("div");
  el.className = "search-item";
  const browse = isBrowseMode();
  const kindClass = browse
    ? "size"
    : node.kind === "incomparable" ? "muted"
    : node.delta > 0 ? "grow"
    : node.delta < 0 ? "shrink"
    : "muted";
  const deltaText = browse
    ? fmtBytes(nodeSize(node))
    : node.kind === "incomparable" ? t("incomparable") : fmtDelta(node.delta);
  const name = node.name || node.path || "";
  const path = node.path || "";
  el.dataset.path = path;
  el._searchNode = node;
  const delInfo = getSessionDeletedInfo(path);
  if (delInfo) el.classList.add("is-session-deleted");
  el.innerHTML =
    `<span class="si-name" title="${escapeHtml(name)}">${highlightQueryHtml(name, query)}</span>` +
    _sessionDeletedTagHtml(delInfo) +
    `<span class="si-path" title="${escapeHtml(path)}">${formatSearchPathHtml(path, query)}</span>` +
    `<span class="si-delta ${kindClass}">${deltaText}</span>`;
  return el;
}

/**
 * 沿路径逐段展开对比树并滚动到目标节点。
 * 临时展示「含未变节点」，否则中间路径在默认筛选下会被隐藏。
 * @param {string} targetPath 相对路径
 * @param {{silent?: boolean}} [opts] silent=true 时定位失败不发内部 toast
 * @returns {Promise<boolean>} 完整定位成功返回 true
 */
async function locateTreePath(targetPath, opts) {
  if (!targetPath || !state.compared) return false;
  const silent = !!(opts && opts.silent);
  const normTarget = _normTreePath(targetPath);
  const parts = normTarget.split("\\").filter(Boolean);
  if (!parts.length) return false;

  const tree = $("#tree");
  if (!tree) return false;

  let prefix = "";
  for (let i = 0; i < parts.length; i++) {
    prefix = prefix ? `${prefix}\\${parts[i]}` : parts[i];
    const isLast = i === parts.length - 1;
    let row = tree.querySelector(`.node[data-path="${cssEscapeAttr(prefix)}"]`);

    // 本层可能被 PER_LEVEL_CAP 截断：点「显示更多」直到出现或耗尽
    if (!row) {
      row = await revealCappedNode(tree, prefix);
    }
    if (!row) {
      if (!silent) toastWarn(t("treeSearchLocateFailed", prefix));
      return false;
    }
    if (!isLast) {
      const group = row.parentElement;
      const children = group && group.querySelector(":scope > .children");
      if (children) {
        const needOpen =
          children.classList.contains("hidden") ||
          children.dataset.loaded !== "1";
        if (needOpen) {
          const twisty = row.querySelector(".twisty");
          if (twisty) twisty.click();
          else row.click();
          await waitForChildrenLoaded(children);
        }
      }
    } else {
      const handled =
        window.WsmcTreeEnhancer &&
        typeof window.WsmcTreeEnhancer.focusLocatedPath === "function"
          ? await window.WsmcTreeEnhancer.focusLocatedPath(prefix)
          : false;
      if (handled === "not_found") {
        if (!silent) toastWarn(t("treeSearchLocateFailed", prefix));
        return false;
      }
      if (!handled) {
        row.classList.remove("flash-hit");
        void row.offsetWidth;
        row.classList.add("flash-hit");
        row.scrollIntoView({ block: "center", behavior: "smooth" });
      }
    }
  }
  return true;
}

/** 在当前树中点击「显示更多」直到出现指定 path 的节点，或没有更多。 */
async function revealCappedNode(tree, path) {
  const sel = `.node[data-path="${cssEscapeAttr(path)}"]`;
  let row = tree.querySelector(sel);
  if (row) return row;
  // 只处理顶层或已展开层中仍挂着的 show-more
  let guard = 0;
  while (guard++ < 50) {
    const more = tree.querySelector(".show-more");
    if (!more) break;
    more.click();
    row = tree.querySelector(sel);
    if (row) return row;
    await new Promise((r) => setTimeout(r, 0));
  }
  return tree.querySelector(sel);
}

function cssEscapeAttr(s) {
  // 路径里 \ 在 CSS 属性选择器中需转义
  if (window.CSS && typeof CSS.escape === "function") return CSS.escape(s);
  return String(s).replace(/\\/g, "\\\\").replace(/"/g, '\\"');
}

function waitForChildrenLoaded(childrenEl, timeoutMs = 8000) {
  return new Promise((resolve) => {
    if (!childrenEl) {
      resolve(false);
      return;
    }
    if (childrenEl.dataset.loaded === "1" || childrenEl.querySelector(".child-error")) {
      resolve(true);
      return;
    }
    const t0 = Date.now();
    const tick = () => {
      if (childrenEl.dataset.loaded === "1" || childrenEl.querySelector(".child-error")) {
        resolve(true);
        return;
      }
      if (Date.now() - t0 > timeoutMs) {
        resolve(false);
        return;
      }
      setTimeout(tick, 40);
    };
    setTimeout(tick, 40);
  });
}

// ---- 路径跳转定位 ----

function openGotoPathDialog() {
  if (!state.compared) {
    toastWarn(t("gotoPathNeedCompare"));
    return;
  }
  const overlay = $("#gotoPathOverlay");
  if (!overlay) return;
  const hint = $("#gotoPathHint");
  const root = state.compareRoot || "";
  const base = t("gotoPathHint", root);
  // 对比模式只展示有变化的目录；浏览模式展示完整树。
  const modeNote = isBrowseMode() ? "" : "\n" + t("gotoPathCompareModeNote");
  if (hint) hint.textContent = base + modeNote;
  const input = $("#gotoPathInput");
  if (input) {
    input.value = "";
    input.disabled = false;
    setTimeout(() => {
      try { input.focus(); } catch (e) {}
    }, 0);
  }
  overlay.classList.remove("hidden");
}

function closeGotoPathDialog() {
  const overlay = $("#gotoPathOverlay");
  if (overlay) overlay.classList.add("hidden");
}

/** 用户输入 → 相对路径；根不匹配（绝对路径在别的盘）返回 null。 */
function resolveInputPath(input) {
  const raw = String(input || "").trim().replace(/\//g, "\\");
  if (!raw) return null;
  const root = String(state.compareRoot || "").trim().replace(/[\\/]+$/, "");
  if (!root) return raw; // 无扫描根时按相对路径处理
  const norm = raw.replace(/[\\/]+$/, "");
  if (norm.toLowerCase() === root.toLowerCase()) return ""; // 根自身
  if (norm.toLowerCase().startsWith(root.toLowerCase() + "\\")) {
    return norm.slice(root.length + 1);
  }
  // 绝对路径（盘符或 UNC）但不匹配扫描根：不可定位
  if (/^[a-zA-Z]:[\\/]/.test(norm) || norm.startsWith("\\\\")) return null;
  return norm; // 相对路径
}

/**
 * 跳转定位：先按完整路径定位，失败则逐段去掉末段重试，
 * 直到能匹配的最深一层并定位过去。
 */
async function gotoPath(input) {
  const rel = resolveInputPath(input);
  if (rel === null) {
    showGotoPathHint(t("gotoPathRootMismatch"));
    return;
  }
  const parts = rel.split("\\").filter(Boolean);
  if (!parts.length) {
    // 输入即扫描根：顶层已展示，把第一行滚到视野内即可
    closeGotoPathDialog();
    const first = $("#tree .node");
    if (first) first.scrollIntoView({ block: "start", behavior: "smooth" });
    return;
  }
  for (let i = parts.length; i > 0; i--) {
    const prefix = parts.slice(0, i).join("\\");
    const ok = await locateTreePath(prefix, { silent: true });
    if (ok) {
      closeGotoPathDialog();
      if (i < parts.length) {
        toastWarn(t("gotoPathPartial", prefix));
      }
      return;
    }
  }
  showGotoPathHint(
    isBrowseMode()
      ? t("gotoPathNotFound", rel)
      : t("gotoPathNotFound", rel) + "\n" + t("gotoPathNotFoundCompareHint")
  );
}

/** 在对话框 hint 区显示错误，不关闭对话框，方便用户修改后重试。 */
function showGotoPathHint(text) {
  const hint = $("#gotoPathHint");
  if (hint) hint.textContent = text;
  const input = $("#gotoPathInput");
  if (input) {
    input.disabled = false;
    try { input.focus(); } catch (e) {}
  }
}

/** 对话框「定位」按钮 / 回车：取输入后执行 gotoPath。 */
async function submitGotoPath() {
  const input = $("#gotoPathInput");
  const value = input ? String(input.value || "").trim() : "";
  if (!value) {
    showGotoPathHint(t("gotoPathEmpty"));
    return;
  }
  if (input) input.disabled = true;
  await gotoPath(value);
  if (input) input.disabled = false;
}

// ---- 右键菜单 ----

function openCtxMenu(e, node) {
  state.ctxNode = node;
  const menu = $("#ctxMenu");
  const isSkipped = !!(node && node._revealRoot);
  // skipped 项只保留 reveal，其余用 ctx-skipped-hide 临时隐藏（不破坏原有 hidden 状态）
  menu.querySelectorAll('[data-cmd]').forEach((el) => {
    el.classList.toggle("ctx-skipped-hide", isSkipped && el.dataset.cmd !== "reveal");
  });
  if (!isSkipped) {
    const collapse = menu.querySelector('[data-cmd="collapse"]');
    if (collapse) collapse.classList.toggle("hidden", !(node && node.is_dir && node.has_children));
    const migrate = menu.querySelector('[data-cmd="migrate"]');
    if (migrate) {
      // 只有普通目录可迁移；链接本身已经是目录链接，迁移没有意义
      migrate.classList.toggle("hidden", !(node && node.is_dir && !node.link_kind));
    }
    const findLinks = menu.querySelector('[data-cmd="link-find"]');
    if (findLinks) {
      // 反查的目标是目录，文件行不给这一项
      findLinks.classList.toggle("hidden", !(node && node.is_dir));
    }
    const dirWatch = menu.querySelector('[data-cmd="dir-watch"]');
    if (dirWatch) {
      dirWatch.classList.toggle("hidden", !(node && node.is_dir));
    }
    const bulk = menu.querySelector('[data-cmd="delete-selected"]');
    if (bulk) {
      const n = treeSelectionCount();
      bulk.classList.toggle("hidden", n <= 1);
    }
  }
  // 动态隐藏连续或首尾孤立的分组分隔线（如跳过目录仅保留 reveal 时）
  let sawVisibleBeforeSep = false;
  let lastSep = null;
  for (const child of menu.children) {
    if (child.classList.contains("ctx-sep")) {
      if (sawVisibleBeforeSep) {
        child.classList.remove("hidden");
        lastSep = child;
        sawVisibleBeforeSep = false;
      } else {
        child.classList.add("hidden");
      }
    } else if (child.classList.contains("ctx-item")) {
      const visible =
        !child.classList.contains("hidden") &&
        !child.classList.contains("ctx-skipped-hide");
      if (visible) {
        sawVisibleBeforeSep = true;
        lastSep = null;
      }
    }
  }
  if (lastSep) lastSep.classList.add("hidden");
  menu.classList.remove("hidden");
  // 贴着鼠标放，出界则往回收。
  const mw = menu.offsetWidth, mh = menu.offsetHeight;
  menu.style.left = `${Math.min(e.clientX, window.innerWidth - mw - 6)}px`;
  menu.style.top = `${Math.min(e.clientY, window.innerHeight - mh - 6)}px`;
}

function closeCtxMenu() {
  $("#ctxMenu").classList.add("hidden");
  state.ctxNode = null;
}

async function ctxCommand(cmd) {
  const node = state.ctxNode;
  closeCtxMenu();
  if (!node) return;
  if (cmd === "reveal") {
    const root = (node && node._revealRoot) || state.compareRoot;
    const res = await state.api.reveal_path(root, node.path);
    if (res.error) toast(res.error, true);
    else if (res.message) toastWarn(res.message);
  } else if (cmd === "copy") {
    const p = fullPath(state.compareRoot, node.path);
    if (await copyText(p)) toast(t("copied", p));
    else toastWarn(t("copyFailed"));
  } else if (cmd === "collapse") {
    collapseNodeSubtree(node.path);
  } else if (cmd === "migrate") {
    const abs = fullPath(state.compareRoot, node.path);
    if (typeof openMigrateTab === "function") {
      openMigrateTab(abs);
    } else {
      toast(t("migrateNeedCompare"), true);
    }
  } else if (cmd === "link-find") {
    openLinkFindDialog(fullPath(state.compareRoot, node.path));
  } else if (cmd === "dir-watch") {
    if (typeof openDirWatchDialogForPath === "function") {
      openDirWatchDialogForPath(fullPath(state.compareRoot, node.path));
    }
  } else if (cmd === "delete") {
    if (typeof addCompareNodeToPending === "function") {
      addCompareNodeToPending(node);
    } else {
      toast(t("deleteFail"), true);
    }
  } else if (cmd === "delete-selected") {
    const nodes = selectedTreeNodes();
    if (!nodes.length) {
      toastWarn(t("treeSelectNeed"));
    } else if (typeof addCompareNodesToPending === "function") {
      addCompareNodesToPending(nodes);
      clearTreeSelection();
      exitTreeMultiSelectAfterPendingAdd();
    } else {
      toast(t("deleteFail"), true);
    }
  }
}

async function toggleDir(node, row, children, depth) {
  const twisty = row.querySelector(".twisty");
  const isOpen = !children.classList.contains("hidden") && !children.classList.contains("is-closing");
  if (isOpen) {
    // 双向物理平滑合拢后再藏 DOM，不卸子节点、不清 cache —— 再展开零请求
    if (twisty) twisty.classList.remove("open");
    row.classList.remove("expanded");
    markPathOpen(node.path, false);
    if (window.WsmcTreeEnhancer && typeof window.WsmcTreeEnhancer.collapseDirAnimated === "function") {
      window.WsmcTreeEnhancer.collapseDirAnimated(row.parentElement, row, children);
    } else {
      children.classList.add("hidden");
      if (window.WsmcTreeEnhancer && typeof window.WsmcTreeEnhancer.onDirToggled === "function") {
        window.WsmcTreeEnhancer.onDirToggled(row.parentElement, row, children, false);
      }
    }
    return;
  }

  if (children._v2CloseTimer) {
    clearTimeout(children._v2CloseTimer);
    children._v2CloseTimer = 0;
  }
  children.classList.remove("hidden", "is-closing", "is-anim-collapsed");
  if (twisty) twisty.classList.add("open");
  row.classList.add("expanded", "is-open");
  if (row.parentElement) row.parentElement.classList.add("is-open-group");
  markPathOpen(node.path, true);

  // 已在 DOM 装过：直接显示
  if (children.dataset.loaded === "1") {
    if (window.WsmcTreeEnhancer && typeof window.WsmcTreeEnhancer.onDirToggled === "function") {
      window.WsmcTreeEnhancer.onDirToggled(row.parentElement, row, children, true);
    }
    return;
  }

  // 会话 cache 命中：填 DOM，不打后端
  const hit = cachedChildren(node.path);
  if (hit) {
    children.innerHTML = "";
    children.appendChild(buildLevel(hit, depth + 1));
    children.dataset.loaded = "1";
    if (!children.querySelector(".node")) {
      children.innerHTML = `<div class="child-loading">${t("noMatchChild")}</div>`;
    } else {
      hydrateOpenDirs(children, depth);
    }
    if (window.WsmcTreeEnhancer && typeof window.WsmcTreeEnhancer.onDirToggled === "function") {
      window.WsmcTreeEnhancer.onDirToggled(row.parentElement, row, children, true);
    }
    return;
  }

  // 慢请求才显示「加载中」，避免本地几十 ms 闪一下
  let loadingTimer = setTimeout(() => {
    if (children.dataset.loaded === "1") return;
    if (
      !children.querySelector(".child-loading") &&
      !children.querySelector(".node") &&
      !children.querySelector(".child-error")
    ) {
      const ph = document.createElement("div");
      ph.className = "child-loading loading";
      // 对齐到下一级目录行缩进
      ph.style.paddingLeft = `${14 + (depth + 1) * 20}px`;
      ph.textContent = t("loading");
      children.appendChild(ph);
    }
  }, 150);

  try {
    const nodes = await fetchChildrenNodes(node.path);
    clearTimeout(loadingTimer);
    // 等待期间若已收起或进入合拢动画：数据留 cache，DOM 保持收起
    if (
      children.classList.contains("hidden") ||
      children.classList.contains("is-closing") ||
      !row.classList.contains("expanded")
    ) {
      return;
    }
    children.innerHTML = "";
    children.appendChild(buildLevel(nodes, depth + 1));
    children.dataset.loaded = "1";
    if (!children.querySelector(".node")) {
      const ph = document.createElement("div");
      ph.className = "child-loading";
      ph.style.paddingLeft = `${14 + (depth + 1) * 20}px`;
      ph.textContent = t("noMatchChild");
      children.appendChild(ph);
    }
    if (window.WsmcTreeEnhancer && typeof window.WsmcTreeEnhancer.onDirToggled === "function") {
      window.WsmcTreeEnhancer.onDirToggled(row.parentElement, row, children, true);
    }
  } catch (err) {
    clearTimeout(loadingTimer);
    if (
      children.classList.contains("hidden") ||
      children.classList.contains("is-closing") ||
      !row.classList.contains("expanded")
    ) {
      return;
    }
    const msg = err && err.message ? err.message : String(err);
    const errEl = document.createElement("div");
    errEl.className = "child-error";
    errEl.style.paddingLeft = `${14 + (depth + 1) * 20}px`;
    errEl.textContent = t("loadFailed", msg);
    children.innerHTML = "";
    children.appendChild(errEl);
    children.dataset.loaded = "";
  }
}

// ---- 悬停分组框（UI 设置「对比树悬停分组框」可开关）----

let _hoverGroupTimer = 0;
let _hoverGroupTarget = null;

/** 行所在的子级块（当前目录+兄弟目录整块）；最顶级行返回 null。 */
function _hoverGroupOf(el) {
  const group = el && el.closest ? el.closest(".node-group") : null;
  const parent = group ? group.parentElement : null;
  return parent && parent.classList && parent.classList.contains("children")
    ? parent
    : null;
}

function _clearHoverGroup() {
  clearTimeout(_hoverGroupTimer);
  if (_hoverGroupTarget) {
    _hoverGroupTarget.classList.remove("hover-group");
    _hoverGroupTarget = null;
  }
}

function _hoverGroupEnabled() {
  const s = state._settings;
  return !!s && s.ui_hover_group_outline === true;
}

/** 块内行数（自己+兄弟）需超过设置的阈值才显示分组框；0 = 总是显示。 */
function _hoverGroupBigEnough(box) {
  const s = state._settings;
  const min = s && Number.isFinite(Number(s.ui_hover_group_min))
    ? Math.max(0, Number(s.ui_hover_group_min))
    : 10;
  if (min <= 0) return true;
  const rows = box.querySelectorAll(":scope > .node-group").length;
  return rows > min;
}

/** 树上事件委托：悬停行 → 60ms 防抖 → 描边该行所在块；划过别处平滑换框。 */
(function bindTreeHoverGroup() {
  const tree = $("#tree");
  if (!tree) return;
  tree.addEventListener("mouseover", (e) => {
    if (!_hoverGroupEnabled()) {
      _clearHoverGroup();
      return;
    }
    const row = e.target && e.target.closest ? e.target.closest(".node") : null;
    if (!row || !tree.contains(row)) return;
    const box = _hoverGroupOf(row);
    const next = box && _hoverGroupBigEnough(box) ? box : null;
    if (next === _hoverGroupTarget) return;
    clearTimeout(_hoverGroupTimer);
    _hoverGroupTimer = setTimeout(() => {
      if (next === _hoverGroupTarget) return;
      _clearHoverGroup();
      if (next) {
        next.classList.add("hover-group");
        _hoverGroupTarget = next;
      }
    }, 60);
  });
  tree.addEventListener("mouseleave", _clearHoverGroup);
})();

// ---- 唯一后台活跃对比会话同步（启动询问 + 实时事件复用） ----

function _normComparePath(p) {
  return String(p || "").trim().replace(/\//g, "\\").toLowerCase();
}

function _pathBasename(p) {
  const s = String(p || "").trim().replace(/[\\/]+$/, "");
  if (!s) return "";
  const idx = Math.max(s.lastIndexOf("\\"), s.lastIndexOf("/"));
  return idx >= 0 ? s.slice(idx + 1) : s;
}

function _findSnapshotInsensitive(path) {
  const key = _normComparePath(path);
  if (!key) return null;
  for (const s of state.snapshots || []) {
    if (s && _normComparePath(s.path) === key) return s;
  }
  return null;
}

/**
 * 确保后台活跃对比所涉及的快照已登记在当前界面快照列表中，
 * 以便顶部「基准 / 当前」选择器与侧栏选中态完整展示（兼容外部目录快照）。
 */
async function _ensureSnapshotsImportedForCompare(paths) {
  const unique = [];
  const seen = new Set();
  for (const raw of paths || []) {
    const p = String(raw || "").trim();
    const k = _normComparePath(p);
    if (!k || seen.has(k)) continue;
    seen.add(k);
    unique.push(p);
  }
  const missing = unique.filter((p) => !_findSnapshotInsensitive(p));
  if (missing.length && state.api && typeof state.api.read_snapshot_infos === "function") {
    try {
      const res = await state.api.read_snapshot_infos(missing);
      const items = (res && Array.isArray(res.items) && res.items) || [];
      if (items.length) {
        state.importedPaths = state.importedPaths || {};
        for (const item of items) {
          if (item && item.path) {
            state.importedPaths[_normPath(item.path)] = item.path;
          }
        }
        if (typeof mergeSnapshotLists === "function") {
          state.snapshots = mergeSnapshotLists(state.snapshots || [], items);
        } else {
          state.snapshots = [...(state.snapshots || []), ...items];
        }
        if (typeof renderSnapshotList === "function") renderSnapshotList();
      }
    } catch (e) {}
  }
  return (paths || []).map((raw) => {
    const hit = _findSnapshotInsensitive(raw);
    return hit ? hit.path : String(raw || "").trim();
  });
}

let _queuedBackendSync = null;

function _flushQueuedBackendSync() {
  if (!_queuedBackendSync || state.comparing) return;
  const next = _queuedBackendSync;
  _queuedBackendSync = null;
  Promise.resolve().then(() => {
    syncCompareFromBackend(next.active, next.opts);
  });
}

/** 将后台活跃对比会话同步到主界面（对比或单快照浏览均复用后台已有缓存）。 */
async function syncCompareFromBackend(active, opts) {
  const o = opts || {};
  if (!active || !active.old_path || !active.new_path) return false;
  if (state.comparing) {
    // 当前正在对比/浏览时先排队，待当前操作结束后再同步，避免改乱顶栏并丢弃本次同步
    _queuedBackendSync = { active, opts: o };
    return false;
  }
  const job = (async () => {
    const resolved = await _ensureSnapshotsImportedForCompare([
      active.old_path,
      active.new_path,
    ]);
    const oldPath = resolved[0] || String(active.old_path || "");
    const newPath = resolved[1] || String(active.new_path || "");
    if (!oldPath || !newPath) return false;
    if (state.comparing) {
      _queuedBackendSync = { active, opts: o };
      return false;
    }

    const sameAsCurrent =
      state.compared &&
      _normComparePath(state.oldPath) === _normComparePath(oldPath) &&
      _normComparePath(state.newPath) === _normComparePath(newPath);
    if (sameAsCurrent && !o.force) {
      if (typeof updatePickers === "function") updatePickers();
      if (typeof renderSnapshotList === "function") renderSnapshotList();
      return true;
    }

    if (typeof clearPendingList === "function") clearPendingList();
    state.oldPath = oldPath;
    state.newPath = newPath;
    if (typeof updatePickers === "function") updatePickers();
    if (typeof renderSnapshotList === "function") renderSnapshotList();
    await doCompare();
    const synced =
      !!state.compared &&
      _normComparePath(state.oldPath) === _normComparePath(oldPath) &&
      _normComparePath(state.newPath) === _normComparePath(newPath);
    if (o.toastText && synced && typeof toast === "function") {
      toast(o.toastText);
    }
    return synced;
  })();
  state._activeCompareSyncPromise = job;
  try {
    return await job;
  } finally {
    if (state._activeCompareSyncPromise === job) {
      state._activeCompareSyncPromise = null;
    }
  }
}

function _formatCompareSyncSide(scannedAt, totalSize, fallbackPath) {
  const ts = Number(scannedAt) || 0;
  const sz = Number(totalSize);
  const parts = [];
  if (ts > 0) {
    const ago = escapeHtml(fmtAgo(ts));
    const isZh = typeof LANG === "string" ? LANG === "zh" : true;
    parts.push(
      isZh
        ? `${escapeHtml(fmtTime(ts))}（${ago}）`
        : `${escapeHtml(fmtTime(ts))} (${ago})`
    );
  } else {
    parts.push(escapeHtml(_pathBasename(fallbackPath) || fallbackPath || ""));
  }
  if (Number.isFinite(sz) && sz > 0) {
    parts.push(
      `<span class="compare-sync-size">· ${escapeHtml(t("compareSyncSnapTotal", fmtBytes(sz)))}</span>`
    );
  }
  return parts.join(" ");
}

function _populateCompareSyncDialog(info) {
  if (!info) return;
  const oldSnap = _findSnapshotInsensitive(info.old_path);
  const newSnap = _findSnapshotInsensitive(info.new_path);
  const isBrowse =
    info.is_browse === true ||
    (_normComparePath(info.old_path) &&
      _normComparePath(info.old_path) === _normComparePath(info.new_path));

  const subEl = $("#compareSyncSubtitle");
  if (subEl) {
    const src = String(info.source || "").toLowerCase();
    subEl.textContent =
      src && src !== "gui" ? t("compareSyncSubCli") : t("compareSyncSubPrev");
  }

  const rootText =
    String(info.root || "").trim() ||
    (newSnap && newSnap.root) ||
    (oldSnap && oldSnap.root) ||
    _pathBasename(info.new_path || info.old_path);
  const rootEl = $("#compareSyncRoot");
  if (rootEl) {
    rootEl.textContent = rootText || "";
    rootEl.title = rootText || "";
  }

  const modeEl = $("#compareSyncModeTag");
  if (modeEl) {
    modeEl.textContent = isBrowse
      ? t("compareSyncModeBrowse")
      : t("compareSyncModeCompare");
  }

  const oldTs = Number(info.old_scanned_at) || (oldSnap ? Number(oldSnap.scanned_at) || 0 : 0);
  const newTs = Number(info.new_scanned_at) || (newSnap ? Number(newSnap.scanned_at) || 0 : 0);
  const oldSize =
    info.old_total_size != null
      ? Number(info.old_total_size)
      : oldSnap
        ? snapshotDisplaySize(oldSnap)
        : 0;
  const newSize =
    info.new_total_size != null
      ? Number(info.new_total_size)
      : newSnap
        ? snapshotDisplaySize(newSnap)
        : 0;
  const oldNote = String(
    info.old_note != null ? info.old_note : (oldSnap && oldSnap.note) || ""
  ).trim();
  const newNote = String(
    info.new_note != null ? info.new_note : (newSnap && newSnap.note) || ""
  ).trim();

  const deltaEl = $("#compareSyncDelta");
  if (deltaEl) {
    deltaEl.classList.remove("is-grow", "is-shrink");
    if (isBrowse) {
      const sz = newSize || oldSize;
      deltaEl.textContent = sz > 0 ? t("compareSyncBrowseSize", fmtBytes(sz)) : "";
    } else if (info.total_delta != null && Number.isFinite(Number(info.total_delta))) {
      const d = Number(info.total_delta);
      deltaEl.textContent = fmtDelta(d);
      if (d > 0) deltaEl.classList.add("is-grow");
      else if (d < 0) deltaEl.classList.add("is-shrink");
    } else {
      deltaEl.textContent = "";
    }
  }

  const oldRoleEl = $("#compareSyncOldRole");
  if (oldRoleEl) {
    oldRoleEl.textContent = isBrowse ? t("compareSyncRoleSingle") : t("pickOldLabel");
  }
  const oldCard = $("#compareSyncOldCard");
  if (oldCard) oldCard.title = String(info.old_path || "");
  const oldLine = $("#compareSyncOldLine");
  if (oldLine) oldLine.innerHTML = _formatCompareSyncSide(oldTs, oldSize, info.old_path);
  const oldNoteEl = $("#compareSyncOldNote");
  if (oldNoteEl) {
    if (oldNote) {
      oldNoteEl.textContent = oldNote;
      oldNoteEl.title = oldNote;
      oldNoteEl.classList.remove("hidden");
    } else {
      oldNoteEl.textContent = "";
      oldNoteEl.classList.add("hidden");
    }
  }

  const newCard = $("#compareSyncNewCard");
  if (newCard) {
    newCard.classList.toggle("hidden", isBrowse);
    newCard.title = String(info.new_path || "");
  }
  const newLine = $("#compareSyncNewLine");
  if (newLine) newLine.innerHTML = _formatCompareSyncSide(newTs, newSize, info.new_path);
  const newNoteEl = $("#compareSyncNewNote");
  if (newNoteEl) {
    if (!isBrowse && newNote) {
      newNoteEl.textContent = newNote;
      newNoteEl.title = newNote;
      newNoteEl.classList.remove("hidden");
    } else {
      newNoteEl.textContent = "";
      newNoteEl.classList.add("hidden");
    }
  }
}

/** 兼容尚不支持 <dialog closedby="any"> 的内核：要求按下与抬起均落在弹窗外部才轻触关闭。 */
function _wireCompareSyncLightDismiss(dialog) {
  if (!dialog || dialog.dataset.lightDismissBound === "1") return;
  dialog.dataset.lightDismissBound = "1";
  if ("closedBy" in HTMLDialogElement.prototype) return;
  const isOutside = (e) => {
    const r = dialog.getBoundingClientRect();
    return (
      e.clientX < r.left ||
      e.clientX > r.right ||
      e.clientY < r.top ||
      e.clientY > r.bottom
    );
  };
  let pressedOutside = false;
  dialog.addEventListener("pointerdown", (e) => {
    pressedOutside = isOutside(e);
  });
  dialog.addEventListener("pointerup", (e) => {
    if (pressedOutside && isOutside(e) && dialog.open) {
      dialog.close("skip");
    }
    pressedOutside = false;
  });
}

/** 弹出原生模态对话框询问用户是否将后台已打开的对比树同步到主界面。 */
async function promptSyncActiveCompare(active) {
  if (!active || !active.old_path || !active.new_path) return "skip";
  const dialog = $("#compareSyncDialog");
  if (!dialog || typeof dialog.showModal !== "function") {
    return "skip";
  }
  if (dialog.open) return "skip";

  let currentInfo = Object.assign({}, active);
  _populateCompareSyncDialog(currentInfo);
  _wireCompareSyncLightDismiss(dialog);

  const closeBtn = $("#compareSyncCloseBtn");
  if (closeBtn) {
    closeBtn.onclick = () => {
      if (dialog.open) dialog.close("skip");
    };
  }
  dialog.returnValue = "";

  const choice = await new Promise((resolve) => {
    let settled = false;

    function cleanup() {
      dialog.removeEventListener("close", onClose);
      if (typeof offEvents === "function") offEvents();
    }

    const offEvents =
      window.wsmcEvents && typeof window.wsmcEvents.on === "function"
        ? window.wsmcEvents.on((event, payload) => {
            if (settled || !dialog.open) return;
            if (event === "compare-changed" && payload && payload.old_path && payload.new_path) {
              currentInfo = Object.assign({}, payload);
              _populateCompareSyncDialog(currentInfo);
            } else if (event === "compare-closed") {
              settled = true;
              cleanup();
              if (dialog.open) dialog.close("closed");
              dialog.returnValue = "";
              if (typeof toast === "function") toast(t("compareSyncClosed"));
              resolve("closed");
            }
          })
        : null;

    function onClose() {
      const val = dialog.returnValue;
      dialog.returnValue = "";
      if (settled) return;
      settled = true;
      cleanup();
      resolve(val === "sync" ? "sync" : "skip");
    }

    dialog.addEventListener("close", onClose);
    if (typeof window.wsmcOpenDialogModal === "function") {
      window.wsmcOpenDialogModal(dialog);
    } else {
      dialog.showModal();
    }
  });

  if (choice === "sync") {
    await syncCompareFromBackend(currentInfo, { toastText: t("compareSyncDone") });
  }
  return choice;
}

/** 启动完成后检查唯一后台是否已有活跃对比会话，若有则询问是否同步到主界面。 */
async function checkActiveCompareAtStartup() {
  if (state.compared) return false;
  let active = null;
  let autoSyncForAi = false;
  if (state.api && typeof state.api.get_backend_status === "function") {
    try {
      const st = await state.api.get_backend_status();
      if (st && !st.error && st.active_compare && st.active_compare.old_path && st.active_compare.new_path) {
        active = st.active_compare;
        autoSyncForAi = st.gui_auto_sync_compare === true;
      }
    } catch (e) {}
  }
  if (!active && state._initialActiveCompare && state._initialActiveCompare.old_path && state._initialActiveCompare.new_path) {
    active = state._initialActiveCompare;
  }
  if (!active) return false;
  const sameAsCurrent =
    state.compared &&
    _normComparePath(state.oldPath) === _normComparePath(active.old_path) &&
    _normComparePath(state.newPath) === _normComparePath(active.new_path);
  if (sameAsCurrent) return false;
  if (autoSyncForAi) {
    await syncCompareFromBackend(active, { toastText: t("compareSyncDone") });
    return true;
  }
  await promptSyncActiveCompare(active);
  return true;
}
