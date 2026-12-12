/* 应用内路径选择器（支持快照路径前缀树与单页原地树形展开，并保留系统原生回退） */
"use strict";

(function initWsmcPathPicker() {
  let _activeResolve = null;
  let _activeCancelVal = { path: "" };
  let _lastBrowseDir = "";
  let _loadSeq = 0;
  let _sessionSeq = 0;
  let _activeSessionId = 0;
  let _wired = false;

  const _state = {
    mode: "folder",
    allowMultiple: true,
    extensions: [],
    allExtFilter: false,
    viewMode: "dir", // "snapshots" | "dir"
    currentPath: "",
    parentPath: "",
    breadcrumbs: [],
    places: [],
    snapshotRoots: [], // [{ path, snapshot_count, last_scanned_at }]
    treeRoots: [], // 顶层树节点列表
    truncated: false,
    totalCount: 0,
    selectedDirPath: "",
    selectedFiles: new Map(), // normPathKey -> original path
    showHidden: false,
    sortBy: "name", // "name" | "mtime"
    sortDir: "asc", // "asc" | "desc"
    lastSyncedInput: "",
    nativeFallback: null,
  };

  function _t(key, ...args) {
    if (typeof t === "function") return t(key, ...args);
    return args.length ? `${key}: ${args[0]}` : key;
  }

  function _el(id) {
    return typeof document !== "undefined" && typeof document.getElementById === "function"
      ? document.getElementById(id)
      : null;
  }

  function _normCasePath(p) {
    const s = String(p || "").trim().replace(/\//g, "\\");
    if (!s) return "";
    if (/^[a-zA-Z]:\\*$/.test(s)) return `${s.slice(0, 2).toLowerCase()}\\`;
    if (s === "\\") return "\\";
    return s.replace(/\\+$/, "").toLowerCase();
  }

  function _samePath(a, b) {
    const ka = _normCasePath(a);
    const kb = _normCasePath(b);
    return Boolean(ka && ka === kb);
  }

  function _normalizeDisplayPath(p) {
    let s = String(p || "").trim().replace(/\//g, "\\");
    if (!s) return "";
    if (/^[a-zA-Z]:\\*$/.test(s)) return `${s.slice(0, 2).toUpperCase()}\\`;
    if (/^[a-zA-Z]:[^\\]/.test(s)) s = `${s[0].toUpperCase()}:\\${s.slice(2)}`;
    else if (/^[a-zA-Z]:\\/.test(s)) s = `${s[0].toUpperCase()}${s.slice(1)}`;
    if (s.length > 3) s = s.replace(/\\+$/, "");
    return s;
  }

  function _parentDirOf(p) {
    const raw = String(p || "").trim();
    if (!raw) return "";
    const trimmed = raw.replace(/[\\/]+$/, "");
    const sep = Math.max(trimmed.lastIndexOf("\\"), trimmed.lastIndexOf("/"));
    if (sep < 0) return "";
    if (sep <= 2 && /^[a-zA-Z]:/.test(trimmed)) {
      return `${trimmed.slice(0, 2)}\\`;
    }
    return sep === 0 ? "/" : trimmed.slice(0, sep);
  }

  /** 将绝对路径拆分为从根到末端的分段数组，供构造快照前缀树与面包屑。 */
  function _splitPathSegments(rawPath) {
    const raw = String(rawPath || "").trim();
    if (!raw) return [];
    const norm = raw.replace(/\//g, "\\");
    const segs = [];

    if (/^[a-zA-Z]:/.test(norm)) {
      const drive = `${norm.slice(0, 2).toUpperCase()}\\`;
      segs.push({ name: drive, path: drive });
      const rest = norm.slice(2).replace(/^\\+|\\+$/g, "");
      if (rest) {
        let cur = drive;
        for (const part of rest.split("\\").filter(Boolean)) {
          cur = cur.endsWith("\\") ? `${cur}${part}` : `${cur}\\${part}`;
          segs.push({ name: part, path: cur });
        }
      }
      return segs;
    }

    if (norm.startsWith("\\\\")) {
      const parts = norm.slice(2).split("\\").filter(Boolean);
      if (parts.length >= 2) {
        let cur = `\\\\${parts[0]}\\${parts[1]}`;
        segs.push({ name: cur, path: cur });
        for (let i = 2; i < parts.length; i++) {
          cur = `${cur}\\${parts[i]}`;
          segs.push({ name: parts[i], path: cur });
        }
        return segs;
      }
    }

    if (raw.startsWith("/")) {
      let cur = "/";
      segs.push({ name: "/", path: "/" });
      const parts = raw.replace(/^\/+|\/+$/g, "").split("/").filter(Boolean);
      for (const part of parts) {
        cur = cur === "/" ? `/${part}` : `${cur}/${part}`;
        segs.push({ name: part, path: cur });
      }
      return segs;
    }

    return [{ name: raw, path: raw }];
  }

  function _fmtSize(n) {
    if (typeof fmtBytes === "function") return fmtBytes(n);
    const v = Math.abs(Number(n) || 0);
    if (v < 1024) return `${v} B`;
    if (v < 1024 * 1024) return `${(v / 1024).toFixed(1)} KB`;
    if (v < 1024 * 1024 * 1024) return `${(v / (1024 * 1024)).toFixed(1)} MB`;
    return `${(v / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  }

  function _fmtMtime(ts) {
    if (!ts) return "";
    if (typeof fmtTime === "function") return fmtTime(ts);
    const d = new Date(Number(ts) * 1000);
    const pad = (x) => String(x).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function _setError(msg) {
    const box = _el("pathPickerError");
    if (!box) return;
    const text = String(msg || "").trim();
    box.textContent = text;
    box.classList.toggle("hidden", !text);
  }

  function _syncPathInput(p) {
    const pathInput = _el("pathPickerPathInput");
    const val = String(p || "");
    if (pathInput) pathInput.value = val;
    _state.lastSyncedInput = val;
  }

  function _placeLabel(place) {
    if (!place) return "";
    const keyMap = {
      desktop: "pathPickerPlaceDesktop",
      downloads: "pathPickerPlaceDownloads",
      documents: "pathPickerPlaceDocuments",
      home: "pathPickerPlaceHome",
      snapshots: "pathPickerPlaceSnapshots",
      snapshot_storage: "pathPickerPlaceSnapshotStorage",
    };
    if (place.kind === "place" && keyMap[place.key]) {
      return _t(keyMap[place.key]);
    }
    return String(place.label || place.path || "");
  }

  function _activeExtensions() {
    if (_state.mode !== "files" || _state.allExtFilter) return [];
    return Array.isArray(_state.extensions) ? _state.extensions.slice() : [];
  }

  function _extFilterLabel(exts) {
    const cleaned = (Array.isArray(exts) ? exts : [])
      .map((x) => {
        const s = String(x || "").trim().toLowerCase().replace(/^\*/, "");
        return s.startsWith(".") ? s : s ? `.${s}` : "";
      })
      .filter(Boolean);
    const unique = Array.from(new Set(cleaned)).sort();
    if (unique.length === 2 && unique[0] === ".db" && unique[1] === ".dbz") {
      return _t("pathPickerExtSnapshots");
    }
    return _t("pathPickerExtCustom", unique.join(", "));
  }

  /** 合并后端快照根记录与前端已加载/导入快照列表，按规范路径去重聚合。 */
  function _collectMergedSnapshotRoots(backendRoots) {
    const beMap = new Map();
    for (const r of Array.isArray(backendRoots) ? backendRoots : []) {
      const p = _normalizeDisplayPath(r && r.path);
      const k = _normCasePath(p);
      if (!k) continue;
      const cnt = Math.max(1, Number(r.snapshot_count || 1));
      const ts = Number(r.last_scanned_at || 0);
      const cur = beMap.get(k);
      if (!cur) {
        beMap.set(k, { path: p, snapshot_count: cnt, last_scanned_at: ts });
      } else {
        cur.snapshot_count += cnt;
        if (ts > cur.last_scanned_at) cur.last_scanned_at = ts;
      }
    }

    const feMap = new Map();
    const feSnaps =
      typeof state !== "undefined" && state && Array.isArray(state.snapshots) ? state.snapshots : [];
    for (const s of feSnaps) {
      const p = _normalizeDisplayPath(s && s.root);
      const k = _normCasePath(p);
      if (!k) continue;
      const ts = Number(s.scanned_at || 0);
      const cur = feMap.get(k);
      if (!cur) {
        feMap.set(k, { path: p, snapshot_count: 1, last_scanned_at: ts });
      } else {
        cur.snapshot_count += 1;
        if (ts > cur.last_scanned_at) cur.last_scanned_at = ts;
      }
    }

    const merged = new Map();
    const allKeys = new Set([...beMap.keys(), ...feMap.keys()]);
    for (const k of allKeys) {
      const a = beMap.get(k);
      const b = feMap.get(k);
      merged.set(k, {
        path: (a && a.path) || (b && b.path) || "",
        snapshot_count: Math.max(a ? a.snapshot_count : 0, b ? b.snapshot_count : 0),
        last_scanned_at: Math.max(a ? a.last_scanned_at : 0, b ? b.last_scanned_at : 0),
      });
    }

    return Array.from(merged.values()).sort((x, y) =>
      String(x.path).toLowerCase().localeCompare(String(y.path).toLowerCase())
    );
  }

  function _makeTreeNode(opts = {}) {
    const path = String(opts.path || "");
    return {
      name: String(opts.name || path),
      path,
      key: _normCasePath(path),
      isDir: opts.isDir !== false,
      size: Number(opts.size || 0),
      mtime: Number(opts.mtime || 0),
      isLink: !!opts.isLink,
      isSnapshotRoot: !!opts.isSnapshotRoot,
      snapshotCount: Number(opts.snapshotCount || 0),
      subtreeSnapCount: Number(opts.subtreeSnapCount || 0),
      prefixChildren: Array.isArray(opts.prefixChildren) ? opts.prefixChildren : [],
      diskChildren: Array.isArray(opts.diskChildren) ? opts.diskChildren : [],
      loadedDisk: !!opts.loadedDisk,
      expanded: !!opts.expanded,
      loading: !!opts.loading,
      diskError: String(opts.diskError || ""),
      truncated: !!opts.truncated,
      totalCount: Number(opts.totalCount || 0),
      loadSeq: 0,
    };
  }

  function _sortTreeNodes(nodes) {
    nodes.sort((a, b) => {
      if (a.isDir !== b.isDir) return a.isDir ? -1 : 1;
      return String(a.name || "").toLowerCase().localeCompare(String(b.name || "").toLowerCase());
    });
    return nodes;
  }

  /** 将去重后的快照根路径逐段拆分为不压缩单链的前缀树，允许逐层点击选中与原地展开。 */
  function _buildSnapshotPrefixTree(roots) {
    const topNodes = [];
    const topByKey = new Map();

    for (const item of Array.isArray(roots) ? roots : []) {
      const segs = _splitPathSegments(item.path);
      if (!segs.length) continue;
      let siblings = topNodes;
      let siblingMap = topByKey;
      let curNode = null;

      for (let i = 0; i < segs.length; i++) {
        const seg = segs[i];
        const segKey = _normCasePath(seg.path);
        let node = siblingMap.get(segKey);
        if (!node) {
          node = _makeTreeNode({
            name: seg.name,
            path: seg.path,
            isDir: true,
          });
          siblingMap.set(segKey, node);
          siblings.push(node);
        }
        node.subtreeSnapCount += Number(item.snapshot_count || 1);
        if (Number(item.last_scanned_at || 0) > node.mtime) {
          node.mtime = Number(item.last_scanned_at || 0);
        }
        if (i === segs.length - 1) {
          node.isSnapshotRoot = true;
          node.snapshotCount += Number(item.snapshot_count || 1);
        }
        curNode = node;
        if (!node._childMap) node._childMap = new Map();
        siblings = node.prefixChildren;
        siblingMap = node._childMap;
      }
      void curNode;
    }

    const finalize = (list) => {
      _sortTreeNodes(list);
      for (const n of list) {
        if (n._childMap) delete n._childMap;
        if (n.prefixChildren.length) finalize(n.prefixChildren);
      }
    };
    finalize(topNodes);
    return topNodes;
  }

  function _findNodeByPath(nodes, targetPath) {
    const key = _normCasePath(targetPath);
    if (!key) return null;
    for (const node of Array.isArray(nodes) ? nodes : []) {
      if (node.key === key) return node;
      const inPrefix = _findNodeByPath(node.prefixChildren, targetPath);
      if (inPrefix) return inPrefix;
      const inDisk = _findNodeByPath(node.diskChildren, targetPath);
      if (inDisk) return inDisk;
    }
    return null;
  }

  function _mergedChildrenOf(node) {
    const prefix = Array.isArray(node.prefixChildren) ? node.prefixChildren : [];
    const disk = node.loadedDisk && Array.isArray(node.diskChildren) ? node.diskChildren : [];
    if (!disk.length) return prefix;
    if (!prefix.length) return disk;
    const byKey = new Map();
    for (const ch of prefix) byKey.set(ch.key, ch);
    const out = prefix.slice();
    for (const ch of disk) {
      if (!byKey.has(ch.key)) out.push(ch);
    }
    return _sortTreeNodes(out);
  }

  function _syncSelectionSummary() {
    const selEl = _el("pathPickerSelection");
    const okBtn = _el("pathPickerOkBtn");
    if (_state.mode === "files") {
      const cnt = _state.selectedFiles.size;
      if (selEl) selEl.textContent = cnt > 0 ? _t("pathPickerSelectedFiles", cnt) : "";
      if (okBtn) okBtn.textContent = _t("pathPickerConfirmFiles", cnt);
      return;
    }
    const chosen =
      _state.selectedDirPath || (_state.viewMode === "dir" ? _state.currentPath : "") || "";
    if (selEl) selEl.textContent = chosen ? _t("pathPickerSelectedFolder", chosen) : "";
    if (okBtn) okBtn.textContent = _t("pathPickerConfirmFolder");
  }

  /**
   * 原地更新树列表行的选中态与勾选图标，确保文件双击时 DOM 节点不销毁重建。
   */
  function _syncRowSelectionDom() {
    const listEl = _el("pathPickerList");
    if (listEl) {
      const rows =
        typeof listEl.querySelectorAll === "function"
          ? Array.from(listEl.querySelectorAll(".pp-row"))
          : Array.from(listEl.children || []).filter(
              (ch) => ch && ch.classList && ch.classList.contains("pp-row")
            );
      for (const row of rows) {
        const p = (row.dataset && row.dataset.path) || "";
        const isDir = !!(row.dataset && row.dataset.isDir === "1");
        const selected = isDir
          ? _state.mode === "folder" && _samePath(p, _state.selectedDirPath)
          : _state.selectedFiles.has(_normCasePath(p));
        if (row.classList) row.classList.toggle("is-selected", selected);
        if (typeof row.setAttribute === "function") {
          row.setAttribute("aria-selected", selected ? "true" : "false");
        }
        const chk = Array.from(row.children || []).find(
          (ch) => ch && ch.classList && ch.classList.contains("pp-row-check")
        );
        if (chk) chk.textContent = selected ? "✓" : "";
      }
    }
    _syncSelectionSummary();
  }

  function _renderCrumbs() {
    const wrap = _el("pathPickerCrumbs");
    if (!wrap) return;
    while (wrap.firstChild) wrap.removeChild(wrap.firstChild);
    if (typeof document.createElement !== "function") return;

    const appendCrumb = (label, title, isCurrent, onClick, needSep) => {
      if (needSep) {
        const sep = document.createElement("span");
        sep.className = "pp-crumb-sep";
        sep.textContent = "›";
        wrap.appendChild(sep);
      }
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `pp-crumb-btn${isCurrent ? " is-current" : ""}`;
      btn.textContent = label;
      btn.title = title;
      btn.addEventListener("click", onClick);
      wrap.appendChild(btn);
    };

    if (_state.viewMode === "snapshots") {
      const activePath = _state.selectedDirPath;
      const segs = activePath ? _splitPathSegments(activePath) : [];
      appendCrumb(
        _t("pathPickerSnapshotSection"),
        _t("pathPickerSnapshotAll"),
        segs.length === 0,
        () => _enterSnapshotTreeView({ preserveState: true })
      );
      segs.forEach((seg, idx) => {
        appendCrumb(
          String(seg.name || seg.path),
          String(seg.path || ""),
          idx === segs.length - 1,
          () => {
            const matched = _findNodeByPath(_state.treeRoots, seg.path);
            if (matched) {
              _selectSnapshotTreeNode(matched);
            } else {
              _navigateTo(seg.path);
            }
          },
          true
        );
      });
      return;
    }

    const activePath = _state.selectedDirPath || _state.currentPath;
    const segs = activePath ? _splitPathSegments(activePath) : [];
    const list = segs.length
      ? segs.map((s) => ({ label: s.name, path: s.path }))
      : Array.isArray(_state.breadcrumbs)
        ? _state.breadcrumbs
        : [];
    list.forEach((crumb, idx) => {
      appendCrumb(
        String(crumb.label || crumb.path || ""),
        String(crumb.path || ""),
        idx === list.length - 1,
        () => _navigateTo(crumb.path),
        idx > 0
      );
    });
  }

  function _renderShortcuts() {
    const wrap = _el("pathPickerShortcuts");
    if (!wrap) return;
    while (wrap.firstChild) wrap.removeChild(wrap.firstChild);
    if (typeof document.createElement !== "function") return;

    const all = Array.isArray(_state.places) ? _state.places : [];
    const drives = all.filter((p) => p.kind === "drive");

    if (_state.mode === "folder") {
      const snapHd = document.createElement("div");
      snapHd.className = "pp-side-section";
      snapHd.textContent = _t("pathPickerSnapshotSection");
      wrap.appendChild(snapHd);

      const snapBtn = document.createElement("button");
      snapBtn.type = "button";
      snapBtn.className = `pp-side-btn${_state.viewMode === "snapshots" ? " is-active" : ""}`;
      snapBtn.title = _t("pathPickerSnapshotAll");
      const snapLbl = document.createElement("span");
      snapLbl.className = "pp-side-label";
      snapLbl.textContent = _t("pathPickerSnapshotAll");
      snapBtn.appendChild(snapLbl);
      if (_state.snapshotRoots.length > 0) {
        const snapMeta = document.createElement("span");
        snapMeta.className = "pp-side-meta";
        snapMeta.textContent = String(_state.snapshotRoots.length);
        snapBtn.appendChild(snapMeta);
      }
      snapBtn.addEventListener("click", () => _enterSnapshotTreeView());
      wrap.appendChild(snapBtn);
    }

    let quick = all.filter((p) => p.kind === "place");
    if (_state.mode === "folder") {
      quick = quick.filter((p) => p.key !== "snapshot_storage" && p.key !== "snapshots");
    } else {
      const stor = quick.filter((p) => p.key === "snapshot_storage" || p.key === "snapshots");
      const others = quick.filter((p) => p.key !== "snapshot_storage" && p.key !== "snapshots");
      quick = [...stor, ...others];
    }

    const appendGroup = (titleKey, list) => {
      if (!list.length) return;
      const hd = document.createElement("div");
      hd.className = "pp-side-section";
      hd.textContent = _t(titleKey);
      wrap.appendChild(hd);
      for (const item of list) {
        const isActive = _state.viewMode === "dir" && _samePath(item.path, _state.currentPath);
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = `pp-side-btn${isActive ? " is-active" : ""}`;
        btn.title = String(item.path || "");
        const lbl = document.createElement("span");
        lbl.className = "pp-side-label";
        lbl.textContent = _placeLabel(item);
        btn.appendChild(lbl);
        if (item.kind === "drive" && item.free_bytes > 0) {
          const meta = document.createElement("span");
          meta.className = "pp-side-meta";
          meta.textContent = _t("pathPickerDriveFree", _fmtSize(item.free_bytes));
          btn.appendChild(meta);
        }
        btn.addEventListener("click", () => _navigateTo(item.path));
        wrap.appendChild(btn);
      }
    };

    appendGroup("pathPickerQuickPlaces", quick);
    appendGroup("pathPickerDrives", drives);
  }

  function _canNodeExpand(node) {
    if (!node || !node.isDir) return false;
    if (_state.viewMode === "snapshots") {
      return Array.isArray(node.prefixChildren) && node.prefixChildren.length > 0;
    }
    return true;
  }

  function _compareTreeNodes(a, b) {
    if (a.isDir !== b.isDir) return a.isDir ? -1 : 1;
    const cmpName = (x, y) =>
      String(x.name || "").localeCompare(String(y.name || ""), undefined, {
        numeric: true,
        sensitivity: "base",
      });
    const dir = _state.sortDir === "desc" ? -1 : 1;
    if (_state.sortBy === "mtime") {
      const ta = Number(a.mtime || 0);
      const tb = Number(b.mtime || 0);
      if (ta !== tb) return (ta - tb) * dir;
      return cmpName(a, b);
    }
    return cmpName(a, b) * dir;
  }

  function _sortedCopy(nodes) {
    const arr = Array.isArray(nodes) ? nodes.slice() : [];
    arr.sort(_compareTreeNodes);
    return arr;
  }

  function _syncSortHeaders() {
    const defs = [
      { id: "pathPickerSortNameBtn", key: "name" },
      { id: "pathPickerSortTimeBtn", key: "mtime" },
    ];
    for (const item of defs) {
      const btn = _el(item.id);
      if (!btn) continue;
      const active = _state.sortBy === item.key;
      if (btn.classList) btn.classList.toggle("is-active", active);
      if (typeof btn.setAttribute === "function") {
        btn.setAttribute(
          "aria-sort",
          active ? (_state.sortDir === "desc" ? "descending" : "ascending") : "none"
        );
      }
      const ind =
        typeof btn.querySelector === "function"
          ? btn.querySelector(".pp-sort-ind")
          : Array.from(btn.children || []).find(
              (ch) => ch && ch.classList && ch.classList.contains("pp-sort-ind")
            );
      if (ind) {
        ind.textContent = active ? (_state.sortDir === "desc" ? "↓" : "↑") : "";
      }
    }
  }

  function _toggleSort(key) {
    const k = key === "mtime" ? "mtime" : "name";
    if (_state.sortBy === k) {
      _state.sortDir = _state.sortDir === "desc" ? "asc" : "desc";
    } else {
      _state.sortBy = k;
      _state.sortDir = k === "mtime" ? "desc" : "asc";
    }
    _syncSortHeaders();
    _renderList();
  }

  /** 根据搜索框关键字递归过滤树并记录需自动展开的祖先，不破坏原始展开状态。 */
  function _filterTreeEntries(nodes, queryLower) {
    const out = [];
    for (const node of _sortedCopy(nodes)) {
      const nameHit = String(node.name || "").toLowerCase().includes(queryLower);
      const pathHit =
        _state.viewMode === "snapshots" && String(node.path || "").toLowerCase().includes(queryLower);
      const children = _canNodeExpand(node) ? _mergedChildrenOf(node) : [];
      const matchedChildren = children.length ? _filterTreeEntries(children, queryLower) : [];
      if (nameHit || pathHit || matchedChildren.length > 0) {
        out.push({ node, matchedChildren, autoExpand: matchedChildren.length > 0 });
      }
    }
    return out;
  }

  function _appendMetaLine(listEl, depth, text, isError = false) {
    const el = document.createElement("div");
    el.className = `pp-row-meta-line${isError ? " is-error" : ""}`;
    el.style.paddingLeft = `${12 + depth * 18 + 16}px`;
    el.textContent = text;
    listEl.appendChild(el);
  }

  function _selectSnapshotTreeNode(node) {
    _setError("");
    _state.selectedDirPath = node.path;
    _syncPathInput(node.path);
    _renderCrumbs();
    _syncRowSelectionDom();
  }

  async function _loadNodeDiskChildren(node, sid) {
    if (!node || !node.isDir || _state.viewMode === "snapshots") return null;
    if (typeof state === "undefined" || !state || !state.api || typeof state.api.fs_list_dir !== "function") {
      return null;
    }
    const seq = ++node.loadSeq;
    node.loading = true;
    node.diskError = "";
    _renderList();

    let res;
    try {
      res = await state.api.fs_list_dir({
        path: String(node.path || ""),
        base_dir: _state.currentPath || node.path || "",
        mode: _state.mode,
        extensions: _activeExtensions(),
        show_hidden: _state.showHidden,
        limit: 500,
      });
    } catch (err) {
      if (seq !== node.loadSeq || sid !== _activeSessionId || !_activeResolve) return null;
      node.loading = false;
      node.diskError = String(err && err.message ? err.message : err);
      _renderList();
      return null;
    }
    if (seq !== node.loadSeq || sid !== _activeSessionId || !_activeResolve) return null;

    node.loading = false;
    if (!res || res.ok === false) {
      node.diskError = (res && res.error) || _t("pathPickerListFailed");
      _renderList();
      return res;
    }

    const rawItems = Array.isArray(res.items) ? res.items : [];
    const oldByKey = new Map();
    for (const prev of node.diskChildren) oldByKey.set(prev.key, prev);

    node.diskChildren = rawItems.map((it) => {
      const k = _normCasePath(it.path);
      const prev = oldByKey.get(k);
      if (prev && prev.isDir === !!it.is_dir) {
        prev.size = Number(it.size || 0);
        prev.mtime = Number(it.mtime || 0);
        prev.isLink = !!it.is_link;
        return prev;
      }
      return _makeTreeNode({
        name: it.name,
        path: it.path,
        isDir: !!it.is_dir,
        size: it.size,
        mtime: it.mtime,
        isLink: !!it.is_link,
      });
    });
    node.loadedDisk = true;
    node.diskError = "";
    node.truncated = !!res.truncated;
    node.totalCount = Number(res.total_count || rawItems.length);
    _renderList();
    return res;
  }

  function _toggleTreeNode(node, sid) {
    if (!_canNodeExpand(node)) return;
    if (node.expanded) {
      node.expanded = false;
      _renderList();
      return;
    }
    node.expanded = true;
    const hasPrefixKids = node.prefixChildren.length > 0;
    if (!hasPrefixKids && !node.loadedDisk && !node.loading) {
      _loadNodeDiskChildren(node, sid);
      return;
    }
    _renderList();
  }

  function _renderTreeNode(listEl, node, depth, filteredEntry, isFiltering) {
    const isDir = !!node.isDir;
    const canExpand = _canNodeExpand(node);
    const isLeafSnap = isDir && !canExpand;
    const isSelected = isDir
      ? _state.mode === "folder" && _samePath(node.path, _state.selectedDirPath)
      : _state.selectedFiles.has(node.key);
    const expanded = canExpand
      ? isFiltering
        ? !!(filteredEntry && (filteredEntry.autoExpand || node.expanded))
        : !!node.expanded
      : false;

    const row = document.createElement("button");
    row.type = "button";
    row.className = `pp-row${isDir ? " is-dir" : " is-file"}${isLeafSnap ? " is-leaf-snap" : ""}${
      expanded ? " is-expanded" : ""
    }${isSelected ? " is-selected" : ""}`;
    row.style.paddingLeft = `${12 + depth * 18}px`;
    row.setAttribute("aria-selected", isSelected ? "true" : "false");
    if (canExpand) row.setAttribute("aria-expanded", expanded ? "true" : "false");
    if (row.dataset) {
      row.dataset.path = String(node.path || "");
      row.dataset.isDir = isDir ? "1" : "0";
      row.dataset.depth = String(depth);
    }
    row.title = String(node.path || "");
    row._ppNode = node;

    if (_state.mode === "files" && !isDir) {
      const chk = document.createElement("span");
      chk.className = "pp-row-check";
      chk.textContent = isSelected ? "✓" : "";
      row.appendChild(chk);
    }

    const ico = document.createElement("span");
    ico.className = "pp-row-icon";
    ico.textContent = canExpand ? (expanded ? "▾" : "▸") : "•";
    row.appendChild(ico);

    const nameEl = document.createElement("span");
    nameEl.className = "pp-row-name";
    nameEl.textContent = String(node.name || "");
    row.appendChild(nameEl);

    if (node.isSnapshotRoot && node.snapshotCount > 0) {
      const snapTag = document.createElement("span");
      snapTag.className = "pp-row-tag is-snap";
      snapTag.textContent = _t("pathPickerSnapshotCountTag", node.snapshotCount);
      row.appendChild(snapTag);
    }

    if (node.isLink) {
      const tagEl = document.createElement("span");
      tagEl.className = "pp-row-tag";
      tagEl.textContent = _t("pathPickerLinkTag");
      row.appendChild(tagEl);
    }

    const timeEl = document.createElement("span");
    timeEl.className = "pp-row-time";
    timeEl.textContent = _fmtMtime(node.mtime);
    row.appendChild(timeEl);

    row.addEventListener("click", (ev) => {
      _setError("");
      if (isDir) {
        if (_state.mode === "folder") {
          _state.selectedDirPath = node.path;
          _syncPathInput(node.path);
          _renderCrumbs();
        } else {
          _syncPathInput(_state.currentPath || node.path);
        }
        if (!canExpand) {
          _syncRowSelectionDom();
          return;
        }
        const fromIcon = Boolean(
          ev && ev.target && ev.target.classList && ev.target.classList.contains("pp-row-icon")
        );
        const isInertialDblClick = Boolean(ev && Number(ev.detail) >= 2 && node.expanded && !fromIcon);
        if (!isInertialDblClick) {
          _toggleTreeNode(node, _activeSessionId);
        } else {
          _syncRowSelectionDom();
        }
        return;
      }

      _syncPathInput(_state.currentPath || _state.selectedDirPath || "");
      if (_state.allowMultiple) {
        if (_state.selectedFiles.has(node.key)) _state.selectedFiles.delete(node.key);
        else _state.selectedFiles.set(node.key, node.path);
      } else {
        _state.selectedFiles.clear();
        _state.selectedFiles.set(node.key, node.path);
      }
      _syncRowSelectionDom();
    });

    row.addEventListener("dblclick", () => {
      if (isDir) return;
      if (_state.mode === "files") {
        if (!_state.allowMultiple || _state.selectedFiles.size === 0) {
          _state.selectedFiles.clear();
        }
        _state.selectedFiles.set(node.key, node.path);
        _confirmSelection();
      }
    });

    listEl.appendChild(row);

    if (!canExpand || !expanded) return;

    if (isFiltering) {
      const subEntries = filteredEntry ? filteredEntry.matchedChildren : [];
      for (const childEntry of subEntries) {
        _renderTreeNode(listEl, childEntry.node, depth + 1, childEntry, true);
      }
      return;
    }

    const children = _sortedCopy(_mergedChildrenOf(node));
    for (const child of children) {
      _renderTreeNode(listEl, child, depth + 1, null, false);
    }

    if (node.loading) {
      _appendMetaLine(listEl, depth + 1, _t("pathPickerLoading"));
    } else if (node.diskError) {
      _appendMetaLine(listEl, depth + 1, node.diskError, true);
    } else if (node.loadedDisk && children.length === 0) {
      _appendMetaLine(
        listEl,
        depth + 1,
        _state.mode === "folder" ? _t("pathPickerEmptySubdirs") : _t("pathPickerEmpty")
      );
    } else if (node.loadedDisk && node.truncated) {
      _appendMetaLine(
        listEl,
        depth + 1,
        _t("pathPickerTruncated", node.diskChildren.length, node.totalCount || node.diskChildren.length)
      );
    }
  }

  function _renderList() {
    const listEl = _el("pathPickerList");
    if (!listEl) return;
    while (listEl.firstChild) listEl.removeChild(listEl.firstChild);
    if (typeof document.createElement !== "function") return;

    const filterInput = _el("pathPickerFilterInput");
    const q = String((filterInput && filterInput.value) || "").trim().toLowerCase();
    const roots = Array.isArray(_state.treeRoots) ? _state.treeRoots : [];

    if (q) {
      const entries = _filterTreeEntries(roots, q);
      if (!entries.length) {
        const empty = document.createElement("div");
        empty.className = "pp-empty";
        empty.textContent = roots.length ? _t("pathPickerNoMatch") : _t("pathPickerEmpty");
        listEl.appendChild(empty);
        _syncSelectionSummary();
        return;
      }
      for (const entry of entries) {
        _renderTreeNode(listEl, entry.node, 0, entry, true);
      }
      _syncSelectionSummary();
      return;
    }

    if (!roots.length) {
      const empty = document.createElement("div");
      empty.className = "pp-empty";
      empty.textContent =
        _state.viewMode === "snapshots" ? _t("pathPickerSnapshotEmpty") : _t("pathPickerEmpty");
      listEl.appendChild(empty);
      _syncSelectionSummary();
      return;
    }

    for (const node of _sortedCopy(roots)) {
      _renderTreeNode(listEl, node, 0, null, false);
    }

    if (_state.viewMode === "dir" && _state.truncated) {
      const note = document.createElement("div");
      note.className = "pp-trunc-note";
      note.textContent = _t("pathPickerTruncated", roots.length, _state.totalCount || roots.length);
      listEl.appendChild(note);
    }
    _syncSelectionSummary();
  }

  function _enterSnapshotTreeView({ preserveState = false } = {}) {
    _setError("");
    _loadSeq++;
    _state.viewMode = "snapshots";
    if (!preserveState || !_state.treeRoots.length) {
      _state.treeRoots = _buildSnapshotPrefixTree(_state.snapshotRoots);
    }
    _state.currentPath = "";
    _state.parentPath = "";
    _state.breadcrumbs = [];
    _state.truncated = false;
    _state.totalCount = _state.snapshotRoots.length;
    _state.selectedDirPath = "";
    _syncPathInput("");
    const filterInput = _el("pathPickerFilterInput");
    if (filterInput && !preserveState) filterInput.value = "";
    const upBtn = _el("pathPickerUpBtn");
    if (upBtn) upBtn.disabled = true;

    _renderCrumbs();
    _renderShortcuts();
    _renderList();
  }

  async function _navigateTo(
    targetPath,
    { clearFilter = true, fallbackToDefaultOnError = false, sessionId = _activeSessionId } = {}
  ) {
    if (typeof state === "undefined" || !state || !state.api || typeof state.api.fs_list_dir !== "function") {
      return null;
    }
    const seq = ++_loadSeq;
    const listEl = _el("pathPickerList");
    if (listEl && typeof document.createElement === "function" && !_state.treeRoots.length) {
      while (listEl.firstChild) listEl.removeChild(listEl.firstChild);
      const loading = document.createElement("div");
      loading.className = "pp-empty";
      loading.textContent = _t("pathPickerLoading");
      listEl.appendChild(loading);
    }

    const baseDir =
      _state.viewMode === "dir"
        ? _state.currentPath || ""
        : _state.selectedDirPath || "";

    let res;
    try {
      res = await state.api.fs_list_dir({
        path: String(targetPath || ""),
        base_dir: baseDir,
        mode: _state.mode,
        extensions: _activeExtensions(),
        show_hidden: _state.showHidden,
        limit: 500,
      });
    } catch (err) {
      if (seq !== _loadSeq || sessionId !== _activeSessionId || !_activeResolve) return null;
      _setError(String(err && err.message ? err.message : err));
      return null;
    }
    if (seq !== _loadSeq || sessionId !== _activeSessionId || !_activeResolve) return null;

    if (!res || res.ok === false) {
      if (fallbackToDefaultOnError && String(targetPath || "").trim()) {
        return _navigateTo("", { clearFilter, fallbackToDefaultOnError: false, sessionId });
      }
      _setError((res && res.error) || _t("pathPickerListFailed"));
      return res;
    }

    _setError("");
    const nextPath = String(res.path || "");
    const dirChanged = Boolean(
      _state.viewMode !== "dir" || (_state.currentPath && !_samePath(_state.currentPath, nextPath))
    );
    if (dirChanged) {
      _state.selectedFiles.clear();
    }
    _state.viewMode = "dir";
    _state.currentPath = nextPath;
    _state.parentPath = String(res.parent || "");
    _state.breadcrumbs = Array.isArray(res.breadcrumbs) ? res.breadcrumbs : [];
    const rawItems = Array.isArray(res.items) ? res.items : [];
    _state.treeRoots = rawItems.map((it) =>
      _makeTreeNode({
        name: it.name,
        path: it.path,
        isDir: !!it.is_dir,
        size: it.size,
        mtime: it.mtime,
        isLink: !!it.is_link,
      })
    );
    _state.truncated = !!res.truncated;
    _state.totalCount = Number(res.total_count || rawItems.length);
    _state.selectedDirPath = "";

    if (res.resolved_file && _state.mode === "files") {
      if (!_state.allowMultiple || dirChanged || _state.selectedFiles.size === 0) {
        _state.selectedFiles.clear();
      }
      _state.selectedFiles.set(_normCasePath(res.resolved_file), res.resolved_file);
    }

    _syncPathInput(_state.currentPath);
    if (clearFilter) {
      const filterInput = _el("pathPickerFilterInput");
      if (filterInput) filterInput.value = "";
    }
    const upBtn = _el("pathPickerUpBtn");
    if (upBtn) upBtn.disabled = !_state.parentPath;

    _renderCrumbs();
    _renderShortcuts();
    _renderList();
    return res;
  }

  function _invalidateExpandedDiskNodes(nodes) {
    const refreshed = [];
    const walk = (list) => {
      for (const n of Array.isArray(list) ? list : []) {
        if (n.isDir && n.loadedDisk) {
          n.loadedDisk = false;
          n.diskError = "";
          if (n.expanded) refreshed.push(n);
        }
        walk(n.prefixChildren);
        walk(n.diskChildren);
      }
    };
    walk(nodes);
    return refreshed;
  }

  function _refreshCurrentView() {
    if (_state.viewMode === "snapshots") {
      _enterSnapshotTreeView();
      return;
    }
    _navigateTo(_state.currentPath, { clearFilter: false });
  }

  function _finishDialog(result, returnValue) {
    const dlg = _el("pathPickerDialog");
    const resolve = _activeResolve;
    _activeResolve = null;
    if (dlg) {
      if (typeof window.wsmcCloseDialogModal === "function") {
        try {
          window.wsmcCloseDialogModal(dlg, returnValue || "");
        } catch (_) {
          dlg.open = false;
        }
      } else if (typeof dlg.close === "function" && dlg.open) {
        try {
          dlg.close(returnValue || "");
        } catch (_) {
          dlg.open = false;
        }
      } else {
        dlg.open = false;
        if (typeof dlg.returnValue === "string") dlg.returnValue = "";
      }
    }
    if (resolve) resolve(result);
  }

  async function _confirmSelection() {
    _setError("");
    const pathInput = _el("pathPickerPathInput");
    const typed = String((pathInput && pathInput.value) || "").trim();
    const userEditedAddress = Boolean(typed && !_samePath(typed, _state.lastSyncedInput));

    if (_state.mode === "files") {
      if (userEditedAddress) {
        const res = await _navigateTo(typed, { clearFilter: true });
        if (!res || !res.ok) return;
        if (res.resolved_file) {
          const parentDir = _parentDirOf(res.resolved_file);
          if (parentDir) _lastBrowseDir = parentDir;
          _finishDialog({ paths: [res.resolved_file] }, "ok");
          return;
        }
        return;
      }
      if (_state.selectedFiles.size > 0) {
        const chosenFiles = Array.from(_state.selectedFiles.values());
        const parentDir = _parentDirOf(chosenFiles[0]);
        if (parentDir) _lastBrowseDir = parentDir;
        _finishDialog({ paths: chosenFiles }, "ok");
        return;
      }
      _setError(_t("pathPickerNeedFile"));
      return;
    }

    if (userEditedAddress) {
      const res = await _navigateTo(typed, { clearFilter: true });
      if (!res || !res.ok || !res.path) return;
      _lastBrowseDir = res.path;
      _finishDialog({ path: res.path }, "ok");
      return;
    }

    const picked = _state.selectedDirPath || (_state.viewMode === "dir" ? _state.currentPath : "");
    if (!picked) {
      _setError(_t("pathPickerNeedFolder"));
      return;
    }
    _lastBrowseDir = picked;
    _finishDialog({ path: picked }, "ok");
  }

  async function _triggerNativeFallback() {
    const fallback = _state.nativeFallback;
    if (typeof fallback !== "function") return;
    const cancelVal = _activeCancelVal;
    const resolve = _activeResolve;
    _activeResolve = null;
    const dlg = _el("pathPickerDialog");
    if (dlg) {
      if (typeof window.wsmcCloseDialogModal === "function") {
        try {
          window.wsmcCloseDialogModal(dlg, "native");
        } catch (_) {
          dlg.open = false;
        }
      } else if (typeof dlg.close === "function" && dlg.open) {
        try {
          dlg.close("native");
        } catch (_) {
          dlg.open = false;
        }
      } else {
        dlg.open = false;
      }
    }
    try {
      const res = await fallback();
      if (res && res.path) _lastBrowseDir = res.path;
      else if (res && Array.isArray(res.paths) && res.paths.length) {
        const pDir = _parentDirOf(res.paths[0]);
        if (pDir) _lastBrowseDir = pDir;
      }
      if (resolve) resolve(res || cancelVal);
    } catch (err) {
      if (resolve) resolve({ error: String(err && err.message ? err.message : err) });
    }
  }

  function _visibleRowElements() {
    const listEl = _el("pathPickerList");
    if (!listEl) return [];
    return typeof listEl.querySelectorAll === "function"
      ? Array.from(listEl.querySelectorAll(".pp-row"))
      : Array.from(listEl.children || []).filter(
          (ch) => ch && ch.classList && ch.classList.contains("pp-row")
        );
  }

  function _moveRowFocus(delta) {
    const rows = _visibleRowElements();
    if (!rows.length) return false;
    const active = typeof document !== "undefined" ? document.activeElement : null;
    const curIdx = rows.indexOf(active);
    let nxtIdx = 0;
    if (curIdx >= 0) {
      nxtIdx = Math.max(0, Math.min(rows.length - 1, curIdx + delta));
    } else {
      nxtIdx = delta < 0 ? rows.length - 1 : 0;
    }
    const target = rows[nxtIdx];
    if (target && typeof target.focus === "function") target.focus();
    return true;
  }

  function _handleHorizontalArrow(expandDir) {
    const rows = _visibleRowElements();
    const active = typeof document !== "undefined" ? document.activeElement : null;
    const idx = rows.indexOf(active);
    if (idx < 0) return false;
    const row = rows[idx];
    const node = row && row._ppNode;
    if (!node) return false;
    if (expandDir) {
      if (_canNodeExpand(node) && !node.expanded) {
        _toggleTreeNode(node, _activeSessionId);
      } else if (_canNodeExpand(node) && node.expanded && idx + 1 < rows.length) {
        const nextRow = rows[idx + 1];
        if (nextRow && typeof nextRow.focus === "function") nextRow.focus();
      }
      return true;
    }
    if (_canNodeExpand(node) && node.expanded) {
      _toggleTreeNode(node, _activeSessionId);
      return true;
    }
    const curDepth = Number((row.dataset && row.dataset.depth) || 0);
    if (curDepth > 0) {
      for (let i = idx - 1; i >= 0; i--) {
        const candidate = rows[i];
        const d = Number((candidate.dataset && candidate.dataset.depth) || 0);
        if (d < curDepth && candidate._ppNode && _canNodeExpand(candidate._ppNode)) {
          candidate._ppNode.expanded = false;
          _renderList();
          const updated = _visibleRowElements().find((el) => el._ppNode === candidate._ppNode);
          if (updated && typeof updated.focus === "function") updated.focus();
          return true;
        }
      }
    }
    return false;
  }

  function _wireDialogOnce() {
    if (_wired || typeof document === "undefined") return;
    const dlg = _el("pathPickerDialog");
    if (!dlg) return;
    _wired = true;

    const closeBtn = _el("pathPickerCloseBtn");
    if (closeBtn) closeBtn.addEventListener("click", () => _finishDialog(_activeCancelVal, "cancel"));

    const sortNameBtn = _el("pathPickerSortNameBtn");
    if (sortNameBtn) sortNameBtn.addEventListener("click", () => _toggleSort("name"));

    const sortTimeBtn = _el("pathPickerSortTimeBtn");
    if (sortTimeBtn) sortTimeBtn.addEventListener("click", () => _toggleSort("mtime"));

    const upBtn = _el("pathPickerUpBtn");
    if (upBtn) {
      upBtn.addEventListener("click", () => {
        if (_state.viewMode === "dir" && _state.parentPath) {
          _navigateTo(_state.parentPath);
        }
      });
    }

    const refreshBtn = _el("pathPickerRefreshBtn");
    if (refreshBtn) {
      refreshBtn.addEventListener("click", () => _refreshCurrentView());
    }

    const goBtn = _el("pathPickerGoBtn");
    const pathInput = _el("pathPickerPathInput");
    if (goBtn && pathInput) {
      goBtn.addEventListener("click", () => _navigateTo(pathInput.value));
    }
    if (pathInput) {
      pathInput.addEventListener("keydown", (e) => {
        if (e.isComposing || e.keyCode === 229) return;
        if (e.key === "Enter") {
          e.preventDefault();
          _navigateTo(pathInput.value);
        }
      });
    }

    const filterInput = _el("pathPickerFilterInput");
    if (filterInput) {
      filterInput.addEventListener("input", () => _renderList());
    }

    const hiddenChk = _el("pathPickerHiddenChk");
    if (hiddenChk) {
      hiddenChk.addEventListener("change", () => {
        _state.showHidden = !!hiddenChk.checked;
        if (_state.viewMode === "dir") {
          _navigateTo(_state.currentPath, { clearFilter: false });
        } else {
          const toReload = _invalidateExpandedDiskNodes(_state.treeRoots);
          if (toReload.length) {
            toReload.forEach((n) => _loadNodeDiskChildren(n, _activeSessionId));
          } else {
            _renderList();
          }
        }
      });
    }

    const extSel = _el("pathPickerExtSel");
    if (extSel) {
      extSel.addEventListener("change", () => {
        _state.allExtFilter = extSel.value === "all";
        if (_state.viewMode === "dir") {
          _navigateTo(_state.currentPath, { clearFilter: false });
        } else {
          const toReload = _invalidateExpandedDiskNodes(_state.treeRoots);
          if (toReload.length) {
            toReload.forEach((n) => _loadNodeDiskChildren(n, _activeSessionId));
          } else {
            _renderList();
          }
        }
      });
    }

    const nativeBtn = _el("pathPickerNativeBtn");
    if (nativeBtn) {
      nativeBtn.addEventListener("click", () => _triggerNativeFallback());
    }

    const okBtn = _el("pathPickerOkBtn");
    if (okBtn) {
      okBtn.addEventListener("click", () => _confirmSelection());
    }

    if (typeof dlg.addEventListener === "function") {
      dlg.addEventListener("keydown", (e) => {
        if (!e) return;
        if (e.altKey && e.key === "ArrowUp") {
          if (typeof e.preventDefault === "function") e.preventDefault();
          if (_state.viewMode === "dir" && _state.parentPath) _navigateTo(_state.parentPath);
          return;
        }
        const tag = String((e.target && e.target.tagName) || "").toUpperCase();
        const inInput = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
        if (inInput) return;
        if (e.key === "Backspace" && _state.viewMode === "dir" && _state.parentPath) {
          if (typeof e.preventDefault === "function") e.preventDefault();
          _navigateTo(_state.parentPath);
        } else if (e.key === "ArrowDown") {
          if (typeof e.preventDefault === "function") e.preventDefault();
          _moveRowFocus(1);
        } else if (e.key === "ArrowUp") {
          if (typeof e.preventDefault === "function") e.preventDefault();
          _moveRowFocus(-1);
        } else if (e.key === "ArrowRight") {
          if (_handleHorizontalArrow(true) && typeof e.preventDefault === "function") e.preventDefault();
        } else if (e.key === "ArrowLeft") {
          if (_handleHorizontalArrow(false) && typeof e.preventDefault === "function") e.preventDefault();
        }
      });

      dlg.addEventListener("close", () => {
        dlg.returnValue = "";
        if (dlg.open || !_activeResolve) return;
        const resolve = _activeResolve;
        _activeResolve = null;
        resolve(_activeCancelVal);
      });

      const supportsClosedBy =
        typeof HTMLDialogElement !== "undefined" &&
        HTMLDialogElement.prototype &&
        "closedBy" in HTMLDialogElement.prototype;
      if (!supportsClosedBy) {
        let pressedOutside = false;
        const isOutside = (ev) => {
          if (typeof dlg.getBoundingClientRect !== "function") return false;
          const r = dlg.getBoundingClientRect();
          if (!r || r.width <= 0 || r.height <= 0) return false;
          return ev.clientX < r.left || ev.clientX > r.right || ev.clientY < r.top || ev.clientY > r.bottom;
        };
        dlg.addEventListener("pointerdown", (ev) => {
          pressedOutside = isOutside(ev);
        });
        dlg.addEventListener("pointerup", (ev) => {
          if (pressedOutside && isOutside(ev) && dlg.getAttribute("closedby") === "any") {
            _finishDialog(_activeCancelVal, "cancel");
          }
          pressedOutside = false;
        });
      }
    }
  }

  async function openPathPicker(opts = {}) {
    const mode = String(opts.mode || "").toLowerCase() === "files" ? "files" : "folder";
    const nativeFallback = typeof opts.nativeFallback === "function" ? opts.nativeFallback : null;
    const cancelRes = mode === "files" ? { paths: [] } : { path: "" };

    const dlg = _el("pathPickerDialog");
    if (
      !dlg ||
      typeof state === "undefined" ||
      !state ||
      !state.api ||
      typeof state.api.fs_list_dir !== "function"
    ) {
      if (nativeFallback) return nativeFallback();
      return cancelRes;
    }

    _wireDialogOnce();
    const sid = ++_sessionSeq;
    _activeSessionId = sid;

    if (_activeResolve) {
      const prevResolve = _activeResolve;
      const prevCancel = _activeCancelVal;
      _activeResolve = null;
      prevResolve(prevCancel);
    }

    _state.mode = mode;
    _state.allowMultiple = opts.allowMultiple !== false;
    _state.extensions = Array.isArray(opts.extensions) ? opts.extensions.slice() : mode === "files" ? [".db", ".dbz"] : [];
    _state.allExtFilter = false;
    _state.viewMode = "dir";
    _state.currentPath = "";
    _state.parentPath = "";
    _state.breadcrumbs = [];
    _state.treeRoots = [];
    _state.truncated = false;
    _state.totalCount = 0;
    _state.selectedDirPath = "";
    _state.selectedFiles.clear();
    _state.snapshotRoots = _collectMergedSnapshotRoots([]);
    _state.sortBy = "name";
    _state.sortDir = "asc";
    _state.lastSyncedInput = "";
    _state.nativeFallback = nativeFallback;

    _syncSortHeaders();

    const titleEl = _el("pathPickerTitle");
    if (titleEl) {
      titleEl.textContent = opts.title || _t(mode === "files" ? "pathPickerTitleFiles" : "pathPickerTitleFolder");
    }
    const subEl = _el("pathPickerSubtitle");
    if (subEl) {
      subEl.textContent = opts.subtitle || _t(mode === "files" ? "pathPickerSubtitleFiles" : "pathPickerSubtitleFolder");
    }
    const extSel = _el("pathPickerExtSel");
    if (extSel) {
      if (mode === "files" && _state.extensions.length > 0 && typeof document.createElement === "function") {
        while (extSel.firstChild) extSel.removeChild(extSel.firstChild);
        const optSnap = document.createElement("option");
        optSnap.value = "filtered";
        optSnap.textContent = _extFilterLabel(_state.extensions);
        const optAll = document.createElement("option");
        optAll.value = "all";
        optAll.textContent = _t("pathPickerExtAll");
        extSel.appendChild(optSnap);
        extSel.appendChild(optAll);
        extSel.value = "filtered";
        extSel.classList.remove("hidden");
      } else {
        extSel.classList.add("hidden");
      }
    }
    const hiddenChk = _el("pathPickerHiddenChk");
    if (hiddenChk) hiddenChk.checked = _state.showHidden;
    const nativeBtn = _el("pathPickerNativeBtn");
    if (nativeBtn) nativeBtn.classList.toggle("hidden", !nativeFallback);

    _setError("");
    _syncPathInput("");
    _syncSelectionSummary();

    const promise = new Promise((resolve) => {
      _activeResolve = resolve;
      _activeCancelVal = cancelRes;
    });

    dlg.returnValue = "";
    if (!dlg.open) {
      if (typeof window.wsmcOpenDialogModal === "function") {
        try {
          window.wsmcOpenDialogModal(dlg);
        } catch (_) {
          dlg.open = true;
        }
      } else if (typeof dlg.showModal === "function") {
        try {
          dlg.showModal();
        } catch (_) {
          dlg.open = true;
        }
      } else {
        dlg.open = true;
      }
    }

    const rawInitial = String(opts.initialPath || "").trim();
    const hasQuickApi = typeof state.api.fs_quick_places === "function";
    const quickPromise = hasQuickApi
      ? Promise.resolve()
          .then(() => state.api.fs_quick_places())
          .catch(() => null)
      : Promise.resolve(null);

    if (mode === "folder" && !rawInitial) {
      const qr = await quickPromise;
      if (_activeSessionId !== sid || !_activeResolve) return promise;
      if (qr) {
        if (Array.isArray(qr.places)) _state.places = qr.places;
        _state.snapshotRoots = _collectMergedSnapshotRoots(qr.snapshot_roots);
      }
      if (_state.snapshotRoots.length > 0) {
        _enterSnapshotTreeView();
        return promise;
      }
      await _navigateTo(_lastBrowseDir, {
        clearFilter: true,
        fallbackToDefaultOnError: true,
        sessionId: sid,
      });
      return promise;
    }

    quickPromise.then((qr) => {
      if (_activeSessionId !== sid || !_activeResolve || !qr) return;
      if (Array.isArray(qr.places)) _state.places = qr.places;
      if (Array.isArray(qr.snapshot_roots) || _state.snapshotRoots.length) {
        _state.snapshotRoots = _collectMergedSnapshotRoots(qr.snapshot_roots);
      }
      _renderShortcuts();
    });

    let startPath = rawInitial || _lastBrowseDir;
    if (!startPath && mode === "files") {
      const qr = await quickPromise;
      if (_activeSessionId !== sid || !_activeResolve) return promise;
      if (qr && Array.isArray(qr.places)) {
        _state.places = qr.places;
        const stor = qr.places.find((p) => p.key === "snapshot_storage" || p.key === "snapshots");
        if (stor && stor.path) startPath = stor.path;
      }
    }

    await _navigateTo(startPath, { clearFilter: true, fallbackToDefaultOnError: true, sessionId: sid });
    return promise;
  }

  function closePathPicker() {
    if (_activeResolve) _finishDialog(_activeCancelVal, "cancel");
  }

  if (typeof window !== "undefined") {
    window.openPathPicker = openPathPicker;
    window.closePathPicker = closePathPicker;
  }
})();
