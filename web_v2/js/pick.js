/* 对比对象选择 */
"use strict";

// ---- 对比对象选择 ----

// 当前下拉打开的 anchor；同一 anchor 再次点击时收起，点另一个则切换
let _ddAnchor = null;

function selectSnapshot(which, path) {
  if (state.comparing) return;
  const peer = snapByPath(which === "old" ? state.newPath : state.oldPath);
  const reason = _getIncompatibleReason(snapByPath(path), null, peer);
  if (reason) return toast(reason, true);
  if (which === "old") state.oldPath = path;
  else state.newPath = path;
  updatePickers();
  renderSnapshotList();
  if (state.oldPath && state.newPath) doCompare();
}

function snapshotTitle(snapshot) {
  return snapshot.note?.trim() || snapshot.root;
}

function compareWithA(s) {
  if (state.comparing) return;
  const base = snapByPath(state.oldPath);
  if (!base) return browseSnapshot(s.path);
  if (sameWinPath(base.path, s.path) || sameWinPath(state.newPath, s.path)) return;
  const reason = _getIncompatibleReason(s, base, null);
  if (reason) return toast(reason, true);
  state.newPath = s.path;
  state.treeMode = "compare";
  updatePickers();
  renderSnapshotList();
  return doCompare();
}

/** 交换「基准」与「当前」；若已出过结果则立即按新方向重新对比。 */
function swapPick() {
  if (state.comparing) return;
  [state.oldPath, state.newPath] = [state.newPath, state.oldPath];
  const swapBtn = $("#swapBtn");
  if (swapBtn) swapBtn.classList.toggle("is-flipped");
  updatePickers();
  renderSnapshotList();
  if (state.oldPath && state.newPath) doCompare();
}

/** 退出对比，浏览当前侧快照。 */
function clearPick() {
  if (state.comparing) return;
  if (state.newPath && state.oldPath !== state.newPath) return browseSnapshot(state.newPath);
  state.oldPath = "";
  state.newPath = "";
  state.searchIncludeUnchanged = false;
  updatePickers();
  renderSnapshotList();
  if (state.compared) resetCompareView();
  else {
    if (typeof resetSearchPreheatUi === "function") resetSearchPreheatUi();
    if (typeof syncSearchOptionsChrome === "function") syncSearchOptionsChrome();
  }
}

function snapByPath(path) {
  if (!path) return undefined;
  if (typeof sameWinPath === "function") {
    return state.snapshots.find((s) => s && sameWinPath(s.path, path));
  }
  return state.snapshots.find((s) => s && s.path === path);
}

function updatePickers() {
  const pair = state.oldPath && state.newPath && !sameWinPath(state.oldPath, state.newPath);
  $(".comparebar").classList.toggle("hidden", !pair);
  const setPick = (role, path, pickId) => {
    const el = document.querySelector(`[data-role="${role}-value"]`);
    const pick = document.getElementById(pickId);
    const s = snapByPath(path);
    pick.classList.toggle("is-filled", !!s);
    pick.dataset.tip = s ? [s.note, s.root, fmtTime(s.scanned_at)].filter(Boolean).join("\n") : "";
    el.textContent = s ? snapshotTitle(s) : t("pickPlaceholder");
    pick.querySelector(".pick-time").textContent = s ? fmtShortTime(s.scanned_at) : "";
  };
  setPick("old", state.oldPath, "pickOld");
  setPick("new", state.newPath, "pickNew");

  $("#swapBtn").disabled = state.comparing || !(state.oldPath || state.newPath);
  $("#clearPickBtn").disabled = state.comparing || !(state.oldPath || state.newPath);
}

/** 关闭快照选择下拉，并复位触发槽位的展开态箭头。 */
function closeDropdown() {
  const dd = $("#dropdown");
  if (dd) dd.classList.add("hidden");
  if (_ddAnchor) {
    _ddAnchor.classList.remove("is-open");
    _ddAnchor.setAttribute("aria-expanded", "false");
    _ddAnchor = null;
  }
}

/** 打开快照选择下拉。同一 anchor 再次点击则收起，点另一个则切换内容。 */
function openDropdown(which, anchor, opts) {
  const o = opts || {};
  const dd = $("#dropdown");
  if (!dd.classList.contains("hidden") && _ddAnchor === anchor) {
    closeDropdown();
    return;
  }
  if (_ddAnchor && _ddAnchor !== anchor) {
    _ddAnchor.classList.remove("is-open");
    _ddAnchor.setAttribute("aria-expanded", "false");
  }
  _ddAnchor = anchor;
  if (anchor) {
    anchor.classList.add("is-open");
    anchor.setAttribute("aria-expanded", "true");
  }
  dd.innerHTML = "";
  // 已选中项：对比条看两侧的 old/new，其它调用方用 opts.current 给路径
  const curOld = o.current !== undefined ? "" : state.oldPath;
  const curNew = o.current !== undefined ? o.current : state.newPath;
  const normKey = typeof normWinPathKey === "function"
    ? normWinPathKey
    : (p) => String(p || "").trim().replace(/\//g, "\\").replace(/\\+$/, "").toLowerCase();
  const peerSnap = o.current !== undefined
    ? null
    : (which === "old" ? snapByPath(state.newPath) : snapByPath(state.oldPath));
  const peerRootKey = peerSnap && peerSnap.root ? normKey(peerSnap.root) : "";
  if (state.snapshots.length === 0) {
    dd.innerHTML = `<div class="dd-empty">${t("noSnapshots")}</div>`;
  } else {
    for (const s of state.snapshots) {
      const item = document.createElement("div");
      item.className = "dd-item";
      const same = typeof sameWinPath === "function" ? sameWinPath : (a, b) => a === b;
      if (curOld && same(s.path, curOld)) {
        item.classList.add("is-current-old");
      }
      if (curNew && same(s.path, curNew)) {
        item.classList.add("is-current-new");
      }
      const sRootKey = s && s.root ? normKey(s.root) : "";
      let reason = "";
      if (peerRootKey && sRootKey && sRootKey !== peerRootKey) {
        item.classList.add("is-incompatible");
        reason = t("snapIncompatibleWithRole", s.root || "", peerSnap.root || "");
      }
      item.innerHTML = `<div class="t">${escapeHtml(snapshotTitle(s))}</div>
        <div class="m">${fmtTime(s.scanned_at)}  ${fmtBytes(snapshotDisplaySize(s))}</div>`;
      item.dataset.tip = [s.root, reason].filter(Boolean).join("\n");
      item.onclick = () => {
        if (o.onPick) o.onPick(s);
        else selectSnapshot(which, s.path);
        closeDropdown();
      };
      dd.appendChild(item);
    }
  }
  const r = anchor.getBoundingClientRect();
  dd.style.minWidth = `${r.width}px`;
  // 先占位再量尺寸，量完才定位置，所以量的时候先藏起来免得闪一下
  dd.style.visibility = "hidden";
  dd.classList.remove("hidden");
  const gap = 4;
  const edge = 8;
  const dh = dd.offsetHeight;
  const dw = Math.max(r.width, dd.offsetWidth);
  let top = r.bottom + gap;
  if (top + dh > window.innerHeight - edge) {
    // 下方放不下就翻到上方；两边都放不下（窗口太矮）时贴住下边
    const above = r.top - dh - gap;
    top = above >= edge ? above : Math.max(edge, window.innerHeight - dh - edge);
  }
  let left = r.left;
  if (left + dw > window.innerWidth - edge) {
    left = Math.max(edge, window.innerWidth - dw - edge);
  }
  dd.style.left = `${left}px`;
  dd.style.top = `${top}px`;
  dd.style.visibility = "";
}
