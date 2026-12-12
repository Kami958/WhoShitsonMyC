/* 新版对比树增强引擎：5 套展示风格、3 套 GPU 友好原地动效、按需完整名悬浮提示与多选增强 */
"use strict";

(function initV2TreeEnhancer(global) {
  const STAGGER_CAP = 60; // 子项超过 60 条自动跳过逐行级联，保护低端机 CPU/GPU

  let _style = "segmented";
  let _anim = "accordion";
  let _uiVersion = "v2";
  let _reduceMotion = false;
  let _drillPath = ""; // 面包屑下钻当前路径（空表示根）
  let _millerPath = ""; // 左右分栏当前左侧选中目录路径
  let _millerCollapsed = {}; // 左右分栏左侧大纲折叠状态表

  let _tipEl = null;
  let _tipNameEl = null;
  let _tipPathEl = null;
  let _tipDetailEl = null;
  let _tipArrowEl = null;
  let _tipHideTimer = 0;
  let _tipShowTimer = 0;
  let _tipLeaveDelay = 0;
  let _tipHovered = false;
  let _tipActiveRow = null;
  let _stickyRaf = 0;
  let _lastStickyKey = "";

  function getState() {
    if (global.state) return global.state;
    try {
      if (typeof state !== "undefined" && state) return state;
    } catch (_) {}
    return null;
  }

  function getApi() {
    const st = getState();
    if (st && st.api) return st.api;
    if (global.pywebview && global.pywebview.api) return global.pywebview.api;
    return null;
  }

  function isV2() {
    return _uiVersion === "v2";
  }

  function hasCompareData() {
    const st = getState();
    return !!(st && st.compared);
  }

  function getCompareRoot() {
    const st = getState();
    return String((st && st.compareRoot) || "").trim();
  }

  function getTopNodes() {
    const st = getState();
    return (st && Array.isArray(st._topNodes)) ? st._topNodes : [];
  }

  function getTreeEl() {
    return document.getElementById("tree");
  }

  function getTreeWrapEl() {
    return document.getElementById("treeWrap");
  }

  function ensureTipDom() {
    if (_tipEl) return _tipEl;
    const el = document.createElement("div");
    el.id = "v2NameTip";
    el.className = "v2-name-tip";
    el.hidden = true;
    el.setAttribute("role", "tooltip");
    const nameEl = document.createElement("div");
    nameEl.className = "v2-name-tip-name";
    const pathEl = document.createElement("div");
    pathEl.className = "v2-name-tip-path";
    const detailEl = document.createElement("div");
    detailEl.className = "v2-name-tip-detail";
    const arrowEl = document.createElement("span");
    arrowEl.className = "v2-name-tip-arrow";
    arrowEl.setAttribute("aria-hidden", "true");
    el.append(nameEl, pathEl, detailEl, arrowEl);
    el.addEventListener("pointerenter", () => {
      _tipHovered = true;
      clearTimeout(_tipLeaveDelay);
      clearTimeout(_tipHideTimer);
    });
    el.addEventListener("pointerleave", () => {
      _tipHovered = false;
      scheduleHideNameTip();
    });
    document.body.appendChild(el);
    _tipEl = el;
    _tipNameEl = nameEl;
    _tipPathEl = pathEl;
    _tipDetailEl = detailEl;
    _tipArrowEl = arrowEl;
    return el;
  }

  function scheduleHideNameTip() {
    clearTimeout(_tipShowTimer);
    _tipShowTimer = 0;
    clearTimeout(_tipLeaveDelay);
    _tipLeaveDelay = setTimeout(() => {
      if (!_tipHovered) hideNameTip(false);
    }, 95);
  }

  function hideNameTip(immediate) {
    clearTimeout(_tipShowTimer);
    _tipShowTimer = 0;
    clearTimeout(_tipLeaveDelay);
    clearTimeout(_tipHideTimer);
    _tipHovered = false;
    if (!_tipEl) return;
    _tipActiveRow = null;
    _tipEl.classList.remove("is-visible");
    if (immediate) {
      _tipEl.hidden = true;
    } else {
      _tipHideTimer = setTimeout(() => {
        if (!_tipActiveRow && !_tipHovered && _tipEl) _tipEl.hidden = true;
      }, 150);
    }
  }

  function scheduleShowNameTip(rowEl) {
    clearTimeout(_tipShowTimer);
    _tipShowTimer = 0;
    if (!isV2() || !rowEl) return;
    _tipShowTimer = setTimeout(() => {
      _tipShowTimer = 0;
      if (rowEl.isConnected && rowEl.matches(":hover")) {
        showNameTipForRow(rowEl);
      }
    }, 65);
  }

  function formatRowDetail(rowEl) {
    if (!rowEl) return "";
    if (rowEl.dataset && rowEl.dataset.v2Detail) return rowEl.dataset.v2Detail;
    const relPath = (rowEl.dataset && rowEl.dataset.path) || "";
    const st = getState();
    const key = typeof global._treePathKey === "function" ? global._treePathKey(relPath) : relPath;
    const node = rowEl._v2Node || (st && st._pathNodeMap && st._pathNodeMap[key]);
    if (!node || typeof global.fmtBytes !== "function") return "";
    const browse = typeof global.isBrowseMode === "function" && global.isBrowseMode();
    const mtimeStr =
      node.mtime && typeof global.t === "function" && typeof global.fmtTime === "function"
        ? global.t("mtimeLine", global.fmtTime(node.mtime))
        : "";
    if (browse) {
      const sz = typeof global.nodeSize === "function" ? global.nodeSize(node) : (node.new_size || 0);
      return `${global.fmtBytes(sz)}${mtimeStr}`;
    }
    return `${global.fmtBytes(node.old_size)} → ${global.fmtBytes(node.new_size)}${mtimeStr}`;
  }

  /* 仅当名称被省略号截断，或右侧悬停浮现的操作条真的压到名称/标签时才弹完整名气泡 */
  function isNameTruncated(rowEl) {
    const nameNode = rowEl && rowEl.querySelector(".node-name");
    if (!nameNode) return false;
    if (nameNode.scrollWidth > nameNode.clientWidth + 1) return true;
    const acts = document.getElementById("v2SharedRowActions") || rowEl.querySelector(".v2-row-actions");
    if (acts && acts.classList.contains("is-visible") && !rowEl.closest(".is-multi-mode")) {
      const actRect = acts.getBoundingClientRect();
      if (actRect.width > 8) {
        const coveredLimit = actRect.left + 20; // 左侧 24px 羽化渐变过渡区留出安全余量
        let rightEdge = nameNode.getBoundingClientRect().right;
        rowEl.querySelectorAll(".node-tag").forEach((tag) => {
          const tr = tag.getBoundingClientRect();
          if (tr.width > 0 && tr.right > rightEdge) rightEdge = tr.right;
        });
        if (rightEdge > coveredLimit) return true;
      }
    }
    return false;
  }

  function showNameTipForRow(rowEl) {
    if (!isV2() || !rowEl) return;
    if (!isNameTruncated(rowEl)) {
      hideNameTip(true);
      return;
    }
    const nameNode = rowEl.querySelector(".node-name");
    const fullName = (nameNode && nameNode.textContent) || "";
    const relPath = rowEl.dataset.path || "";
    const rootPath = getCompareRoot();
    const fullPath = rootPath && relPath
      ? `${rootPath.replace(/[\\/]+$/, "")}\\${relPath.replace(/^[\\/]+/, "")}`
      : (relPath || fullName);
    if (!fullName && !fullPath) return;

    const tip = ensureTipDom();
    clearTimeout(_tipLeaveDelay);
    clearTimeout(_tipHideTimer);
    _tipActiveRow = rowEl;
    _tipNameEl.textContent = fullName;
    _tipPathEl.textContent = fullPath;
    if (_tipDetailEl) _tipDetailEl.textContent = formatRowDetail(rowEl);
    tip.hidden = false;
    tip.classList.remove("is-flipped");

    const nameRect = nameNode.getBoundingClientRect();
    const rowRect = rowEl.getBoundingClientRect();
    const tipRect = tip.getBoundingClientRect();
    const vw = window.innerWidth;

    const left = Math.round(Math.max(12, Math.min(nameRect.left, vw - tipRect.width - 14)));
    let top = Math.round(rowRect.top - tipRect.height - 8);
    let flipped = false;
    if (top < 12 || rowRect.top < 76) {
      top = Math.round(rowRect.bottom + 8);
      flipped = true;
    }
    const arrowX = Math.round(Math.max(14, Math.min(nameRect.left - left + 22, tipRect.width - 24)));
    tip.style.left = `${left}px`;
    tip.style.top = `${top}px`;
    _tipArrowEl.style.setProperty("--arrow-x", `${arrowX}px`);
    tip.classList.toggle("is-flipped", flipped);
    requestAnimationFrame(() => {
      if (_tipActiveRow === rowEl) tip.classList.add("is-visible");
    });
  }

  /* 分段汇总：在父行原 6px .node-bar 内纯展示增长（淡红）与缩小（淡绿）双段构成，单快照浏览展示单段柔蓝 */
  function syncSegmentedBar(row, children, isOpen) {
    if (!row) return;
    const bar = row.querySelector(".node-bar");
    if (!bar) return;
    const solidFill = bar.querySelector(":scope > i");
    const oldSeg = bar.querySelector(".v2-segbar");

    if (!isV2() || _style !== "segmented" || !isOpen || !children) {
      if (oldSeg) oldSeg.remove();
      bar.classList.remove("has-segbar");
      if (solidFill) solidFill.style.display = "";
      return;
    }

    const childRows = Array.from(children.querySelectorAll(":scope > .node-group > .node"));
    if (!childRows.length) {
      if (oldSeg) oldSeg.remove();
      bar.classList.remove("has-segbar");
      if (solidFill) solidFill.style.display = "";
      return;
    }

    const parentRatioStr =
      (bar.style && bar.style.getPropertyValue("--bar-w")) ||
      (solidFill && solidFill.style.width) ||
      "100%";
    const st = getState();
    const pathMap = (st && st._pathNodeMap) || {};
    const browse = typeof global.isBrowseMode === "function" && global.isBrowseMode();

    let segments;
    if (browse) {
      segments = [{ cls: "is-browse", flex: 100 }];
    } else {
      let growSum = 0;
      let shrinkSum = 0;
      for (const cr of childRows) {
        const p = cr.dataset.path || "";
        const key = typeof global._treePathKey === "function" ? global._treePathKey(p) : p;
        const nd = pathMap[key];
        if (!nd) continue;
        const delta = Number(nd.delta) || 0;
        if (delta > 0) growSum += delta;
        else if (delta < 0) shrinkSum += Math.abs(delta);
      }

      if (growSum > 0 && shrinkSum > 0) {
        const total = growSum + shrinkSum;
        const growPct = Math.max(8, Math.min(92, Math.round((growSum / total) * 100)));
        segments = [
          { cls: "is-grow", flex: growPct },
          { cls: "is-shrink", flex: 100 - growPct },
        ];
      } else if (growSum > 0 || shrinkSum > 0) {
        segments = [{ cls: growSum > 0 ? "is-grow" : "is-shrink", flex: 100 }];
      } else if (row.classList.contains("grow") || row.classList.contains("shrink")) {
        segments = [{ cls: row.classList.contains("shrink") ? "is-shrink" : "is-grow", flex: 100 }];
      } else {
        if (oldSeg) oldSeg.remove();
        bar.classList.remove("has-segbar");
        if (solidFill) solidFill.style.display = "";
        return;
      }
    }

    if (oldSeg) oldSeg.remove();
    bar.classList.add("has-segbar");
    if (solidFill) solidFill.style.display = "none";

    const segWrap = document.createElement("div");
    segWrap.className = "v2-segbar";
    const segFill = document.createElement("div");
    segFill.className = "v2-segbar-fill";
    segFill.style.setProperty("--seg-total", parentRatioStr);

    for (const seg of segments) {
      const piece = document.createElement("span");
      piece.className = `v2-segbar-piece ${seg.cls}`;
      piece.style.flex = String(seg.flex);
      segFill.appendChild(piece);
    }

    segWrap.appendChild(segFill);
    bar.appendChild(segWrap);
  }

  function refreshAllOpenGroups() {
    const tree = getTreeEl();
    if (!tree) return;
    const touched = new Set();
    tree.querySelectorAll(".node-group.is-open-group").forEach((g) => touched.add(g));
    tree.querySelectorAll(".children:not(.hidden)").forEach((ch) => {
      if (ch.parentElement && ch.parentElement.classList.contains("node-group")) {
        touched.add(ch.parentElement);
      }
    });
    tree.querySelectorAll(".node-bar.has-segbar").forEach((bar) => {
      const grp = bar.closest(".node-group");
      if (grp) touched.add(grp);
    });
    touched.forEach((grp) => {
      const row = grp.querySelector(":scope > .node");
      const kids = grp.querySelector(":scope > .children");
      const open = !!(row && kids && !kids.classList.contains("hidden"));
      grp.classList.toggle("is-open-group", open);
      if (row) row.classList.toggle("is-open", open);
      syncSegmentedBar(row, kids, open);
    });
  }

  /* 彻底清除面包屑下钻写入的内联显隐样式，保证切回任何风格或旧版 v1 零残留 */
  function clearDrillInlineStyles(tree) {
    if (!tree) return;
    tree.querySelectorAll(".node-group, .node, .children").forEach((el) => {
      if (el.style.display) el.style.display = "";
    });
  }

  /** 将某个 .node-group 下所有已展开子分支同步归位为折叠态（DOM + markPathOpen 双一致）。 */
  function collapseDrillSubtree(groupEl) {
    if (!groupEl) return;
    groupEl.classList.remove("v2-is-open", "is-open-group");
    groupEl.querySelectorAll(".node-group.v2-is-open, .node-group.is-open-group").forEach((g) => {
      g.classList.remove("v2-is-open", "is-open-group");
    });
    groupEl.querySelectorAll(".children").forEach((ch) => {
      if (ch._v2CloseTimer) {
        clearTimeout(ch._v2CloseTimer);
        ch._v2CloseTimer = 0;
      }
      ch.style.display = "";
      ch.classList.add("hidden");
      ch.classList.remove("is-anim-collapsed", "is-closing", "v2-just-opened");
    });
    groupEl.querySelectorAll(".twisty.open").forEach((tw) => tw.classList.remove("open"));
    groupEl.querySelectorAll(".node.is-open").forEach((r) => r.classList.remove("is-open"));
    groupEl.querySelectorAll(".node.expanded").forEach((r) => {
      r.classList.remove("expanded");
      if (r.dataset && r.dataset.path != null && typeof global.markPathOpen === "function") {
        global.markPathOpen(r.dataset.path, false);
      }
    });
  }

  /* 面包屑下钻：基于现有 DOM 原地过滤呈现单层下钻（含各级数值、#137 推入转场与返回闪光） */
  function renderDrillBar(pushDir, flashChildPath) {
    const bar = document.getElementById("v2DrillBar");
    const tree = getTreeEl();
    if (!bar || !tree) return;

    const hasNodes = !!tree.querySelector(".node");
    const active = isV2() && _style === "breadcrumb" && hasCompareData() && hasNodes;
    bar.classList.toggle("hidden", !active);

    if (!active) {
      clearDrillInlineStyles(tree);
      return;
    }

    const rootLabel = getCompareRoot() || "Root";
    const st = getState();
    const pathMap = (st && st._pathNodeMap) || {};
    const sumValText = (document.getElementById("summaryDelta") || {}).textContent || "";
    const lookupVal = (relPath) => {
      if (!relPath) return sumValText;
      const k = typeof global._treePathKey === "function" ? global._treePathKey(relPath) : relPath;
      const nd = pathMap[k];
      return nd ? formatMillerNodeVal(nd) : "";
    };

    bar.textContent = "";
    const parts = _drillPath ? _drillPath.split(/[\\/]+/).filter(Boolean) : [];

    const makeCrumb = (label, targetPath, isLast) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `v2-drill-crumb${isLast ? " is-current" : ""}`;
      const lblSpan = document.createElement("span");
      lblSpan.textContent = label;
      btn.appendChild(lblSpan);
      const valText = lookupVal(targetPath);
      if (valText) {
        const valSpan = document.createElement("span");
        valSpan.className = "v2-drill-crumb-val";
        valSpan.textContent = valText;
        btn.appendChild(valSpan);
      }
      if (!isLast) {
        btn.addEventListener("click", () => {
          const prev = _drillPath;
          // 找到从当前路径退回到 targetPath 这一层的直接子目录用于定位闪光
          const prevParts = prev ? prev.split(/[\\/]+/).filter(Boolean) : [];
          const tgtParts = targetPath ? targetPath.split(/[\\/]+/).filter(Boolean) : [];
          const childFlash = prevParts.length > tgtParts.length
            ? prevParts.slice(0, tgtParts.length + 1).join("\\")
            : "";
          _drillPath = targetPath;
          renderDrillBar("left", childFlash);
        });
      }
      return btn;
    };

    bar.appendChild(makeCrumb(rootLabel, "", parts.length === 0));
    let acc = "";
    parts.forEach((seg, idx) => {
      const sep = document.createElement("span");
      sep.className = "v2-drill-sep";
      sep.textContent = "›";
      bar.appendChild(sep);
      acc = acc ? `${acc}\\${seg}` : seg;
      bar.appendChild(makeCrumb(seg, acc, idx === parts.length - 1));
    });

    const topGroups = Array.from(tree.querySelectorAll(":scope > .node-group"));
    if (!_drillPath) {
      topGroups.forEach((g) => {
        g.style.display = "";
        const row = g.querySelector(":scope > .node");
        if (row) row.style.display = "";
        // 退回根目录时将之前下钻展开的子树真实归位折叠，切回其他风格时不会幽灵展开
        collapseDrillSubtree(g);
      });
    } else {
      const norm = (p) => String(p || "").replace(/\\/g, "/").replace(/^\/+|\/+$/g, "").toLowerCase();
      const targetNorm = norm(_drillPath);

      const applyWalk = (container) => {
        let matched = false;
        const groups = Array.from(container.querySelectorAll(":scope > .node-group"));
        for (const g of groups) {
          const gp = norm(g.dataset.path);
          const row = g.querySelector(":scope > .node");
          const kids = g.querySelector(":scope > .children");
          if (gp === targetNorm) {
            g.style.display = "";
            if (row) {
              row.style.display = "none";
              row.classList.add("expanded");
              const tw = row.querySelector(".twisty");
              if (tw) tw.classList.add("open");
              if (row.dataset && row.dataset.path != null && typeof global.markPathOpen === "function") {
                global.markPathOpen(row.dataset.path, true);
              }
            }
            if (kids) {
              kids.style.display = "";
              kids.classList.remove("hidden", "is-anim-collapsed", "is-closing");
              Array.from(kids.querySelectorAll(":scope > .node-group")).forEach((cg) => {
                cg.style.display = "";
                const cr = cg.querySelector(":scope > .node");
                if (cr) cr.style.display = "";
                // 收起该层之下曾经展开过又退回的更深子目录
                collapseDrillSubtree(cg);
              });
            }
            matched = true;
          } else if (targetNorm.startsWith(gp + "/") && kids) {
            g.style.display = "";
            if (row) {
              row.style.display = "none";
              row.classList.add("expanded");
              const tw = row.querySelector(".twisty");
              if (tw) tw.classList.add("open");
              if (row.dataset && row.dataset.path != null && typeof global.markPathOpen === "function") {
                global.markPathOpen(row.dataset.path, true);
              }
            }
            kids.style.display = "";
            kids.classList.remove("hidden", "is-anim-collapsed", "is-closing");
            if (applyWalk(kids)) matched = true;
          } else {
            g.style.display = "none";
            collapseDrillSubtree(g);
          }
        }
        return matched;
      };

      if (!applyWalk(tree)) {
        _drillPath = "";
        renderDrillBar();
        return;
      }
    }

    if (pushDir && typeof global.playPushTransition === "function") {
      global.playPushTransition(tree, pushDir);
    }
    if (flashChildPath) {
      const escAttr = (s) => (window.CSS && typeof CSS.escape === "function"
        ? CSS.escape(s)
        : String(s).replace(/\\/g, "\\\\").replace(/"/g, '\\"'));
      const row = tree.querySelector(`.node[data-path="${escAttr(flashChildPath)}"]`);
      if (row) {
        row.classList.remove("flash-hit");
        void row.offsetWidth;
        row.classList.add("flash-hit");
      }
    }
  }

  /* 所有原地纵向展开风格（容器卡片/分段汇总/吸顶聚光灯/传统经典）共用吸顶路径条；面包屑与左右分栏已有独立顶栏 */
  function supportsStickyBar() {
    return isV2() && _style !== "breadcrumb" && _style !== "columns";
  }

  /* 分级面包屑吸顶路径条 + 一键收起当前分支（锚定真实滚动容器 #treeWrap，rAF 节流） */
  function updateStickyBarD() {
    const bar = document.getElementById("v2StickyBar");
    const tree = getTreeEl();
    const wrap = getTreeWrapEl();
    if (!bar || !tree || !wrap) return;
    if (!supportsStickyBar() || !hasCompareData()) {
      if (!bar.classList.contains("hidden")) bar.classList.add("hidden");
      _lastStickyKey = "";
      return;
    }
    const wrapTop = wrap.getBoundingClientRect().top;
    const isShowing = !bar.classList.contains("hidden");
    const enterTopEdge = isShowing ? wrapTop - 2 : wrapTop - 6;
    const exitBottomEdge = isShowing ? wrapTop + 40 : wrapTop + 48;
    const chain = [];
    tree.querySelectorAll(".node-group.is-open-group").forEach((grp) => {
      const gr = grp.getBoundingClientRect();
      const row = grp.querySelector(":scope > .node");
      if (!row) return;
      const rr = row.getBoundingClientRect();
      if (rr.top < enterTopEdge && gr.bottom > exitBottomEdge) {
        chain.push({ grp, row });
      }
    });
    if (!chain.length) {
      if (!bar.classList.contains("hidden")) bar.classList.add("hidden");
      _lastStickyKey = "";
      return;
    }
    const stickyKey = chain.map((c) => c.row.dataset.path || "").join("\n");
    if (stickyKey === _lastStickyKey && !bar.classList.contains("hidden")) {
      return;
    }
    _lastStickyKey = stickyKey;
    bar.textContent = "";
    const innerEl = document.createElement("div");
    innerEl.className = "v2-sticky-inner";
    const chainEl = document.createElement("div");
    chainEl.className = "v2-sticky-chain";
    const isZh = typeof global.LANG === "string" ? global.LANG !== "en" : true;
    chain.forEach((item, idx) => {
      if (idx > 0) {
        const sep = document.createElement("span");
        sep.className = "v2-drill-sep";
        sep.textContent = "›";
        chainEl.appendChild(sep);
      }
      const seg = document.createElement("button");
      seg.type = "button";
      seg.className = "v2-sticky-seg";
      const nm = (item.row.querySelector(".node-name") || {}).textContent || item.row.dataset.path || "";
      const dv = (item.row.querySelector(".delta-val") || {}).textContent || "";
      seg.title = isZh ? `定位到 ${item.row.dataset.path || nm}` : `Jump to ${item.row.dataset.path || nm}`;
      const nmEl = document.createElement("strong");
      nmEl.textContent = nm;
      seg.appendChild(nmEl);
      if (dv) {
        const valEl = document.createElement("span");
        valEl.className = "v2-sticky-seg-val";
        valEl.textContent = dv;
        seg.appendChild(valEl);
      }
      seg.addEventListener("click", () => {
        if (!item.row || !item.row.isConnected) return;
        const wRect = wrap.getBoundingClientRect();
        const rRect = item.row.getBoundingClientRect();
        const padTop = idx > 0 ? 48 : 8;
        const targetTop = Math.max(0, Math.round(wrap.scrollTop + (rRect.top - wRect.top) - padTop));
        const reduced = _reduceMotion || (typeof global.isMotionReduced === "function" && global.isMotionReduced());
        wrap.scrollTo({ top: targetTop, behavior: reduced ? "auto" : "smooth" });
        item.row.classList.remove("flash-hit");
        void item.row.offsetWidth;
        item.row.classList.add("flash-hit");
      });
      chainEl.appendChild(seg);
    });
    const deepest = chain[chain.length - 1];
    const hasParentAbove = chain.length > 1;
    const collapseBtn = document.createElement("button");
    collapseBtn.type = "button";
    collapseBtn.className = "v2-sticky-collapse-btn";
    collapseBtn.textContent = isZh ? "收起此分支" : "Collapse branch";
    collapseBtn.addEventListener("click", () => {
      const targetRow = deepest && deepest.row;
      const targetGrp = deepest && deepest.grp;
      if (!targetRow || !targetRow.isConnected || !targetGrp) return;
      const kids = targetGrp.querySelector(":scope > .children");
      if (typeof global.detachSharedRowActions === "function") {
        global.detachSharedRowActions();
      }
      // 瞬时收起目标分支（跳过高度过渡，避免大分支折叠期间滚动条漂移/抽搐）
      if (kids) {
        if (kids._v2CloseTimer) {
          clearTimeout(kids._v2CloseTimer);
          kids._v2CloseTimer = 0;
        }
        if (kids._v2AnimTimer) {
          clearTimeout(kids._v2AnimTimer);
          kids._v2AnimTimer = 0;
        }
        kids.classList.remove("is-closing", "is-anim-collapsed", "v2-just-opened", "is-fast-reveal");
        kids.classList.add("hidden");
      }
      const twisty = targetRow.querySelector(".twisty");
      if (twisty) twisty.classList.remove("open");
      targetRow.classList.remove("expanded", "is-open");
      targetGrp.classList.remove("is-open-group");
      if (targetRow.dataset && targetRow.dataset.path != null && typeof global.markPathOpen === "function") {
        global.markPathOpen(targetRow.dataset.path, false);
      }
      syncSegmentedBar(targetRow, kids, false);

      // 精准将视口滚回被收起的父行处，避免大分支折叠后滚动条漂移到无关位置
      const wRect = wrap.getBoundingClientRect();
      const rRect = targetRow.getBoundingClientRect();
      const padTop = hasParentAbove ? 48 : 8;
      if (rRect.top < wRect.top + padTop || rRect.bottom > wRect.bottom) {
        wrap.scrollTop = Math.max(0, Math.round(wrap.scrollTop + (rRect.top - wRect.top) - padTop));
      }
      _lastStickyKey = "";
      updateStickyBarD();
      targetRow.classList.remove("flash-hit");
      void targetRow.offsetWidth;
      targetRow.classList.add("flash-hit");
    });
    innerEl.append(chainEl, collapseBtn);
    bar.appendChild(innerEl);
    bar.classList.remove("hidden");
  }

  function millerValClass(node) {
    if (!node) return "muted";
    const browse = typeof global.isBrowseMode === "function" && global.isBrowseMode();
    if (browse) return "size";
    if (node.kind === "incomparable") return "muted";
    const d = Number(node.delta || 0);
    if (d > 0) return "grow";
    if (d < 0) return "shrink";
    return "muted";
  }

  function formatMillerNodeVal(node) {
    if (!node) return "";
    const browse = typeof global.isBrowseMode === "function" && global.isBrowseMode();
    if (browse) {
      const sz = typeof global.nodeSize === "function" ? global.nodeSize(node) : (node.new_size || 0);
      return typeof global.fmtBytes === "function" ? global.fmtBytes(sz) : String(sz);
    }
    if (node.kind === "incomparable") return typeof global.t === "function" ? global.t("incomparable") : "--";
    return typeof global.fmtDelta === "function" ? global.fmtDelta(node.delta || 0) : String(node.delta || 0);
  }

  function millerKey(p) {
    return String(p || "").replace(/\//g, "\\").replace(/^\\+|\\+$/g, "").toLowerCase();
  }

  function expandMillerAncestors(path, includeSelf) {
    delete _millerCollapsed[""];
    const norm = String(path || "").replace(/\//g, "\\").replace(/^\\+|\\+$/g, "");
    if (!norm) return;
    const parts = norm.split("\\").filter(Boolean);
    const limit = includeSelf ? parts.length : Math.max(0, parts.length - 1);
    let anc = "";
    for (let i = 0; i < limit; i++) {
      anc = anc ? `${anc}\\${parts[i]}` : parts[i];
      delete _millerCollapsed[millerKey(anc)];
    }
  }

  function collapseAllMillerSubdirs(rootPath) {
    const st = getState();
    const cache = st && st._childrenCache && typeof st._childrenCache === "object" ? st._childrenCache : null;
    if (rootPath) {
      const targetKey = millerKey(rootPath);
      if (targetKey) _millerCollapsed[targetKey] = true;
      const prefix = targetKey ? `${targetKey}\\` : "";
      if (cache) {
        for (const k of Object.keys(cache)) {
          const nk = millerKey(k);
          if (nk && (!prefix || nk === targetKey || nk.startsWith(prefix))) {
            _millerCollapsed[nk] = true;
          }
        }
      }
      return;
    }
    // 全局收起到顶层：保留根目录展开使一级目录可见，收起全部一级及更深子目录
    delete _millerCollapsed[""];
    const visit = (list, depth) => {
      if (!Array.isArray(list) || depth > 10) return;
      for (const nd of list) {
        if (!nd || !nd.is_dir) continue;
        const p = nd.path || "";
        const k = millerKey(p);
        if (k) _millerCollapsed[k] = true;
        const sub = p && typeof global.cachedChildren === "function" ? global.cachedChildren(p) : null;
        if (Array.isArray(sub) && sub.length) visit(sub, depth + 1);
      }
    };
    visit(getTopNodes(), 1);
    if (cache) {
      for (const k of Object.keys(cache)) {
        const nk = millerKey(k);
        if (nk) _millerCollapsed[nk] = true;
      }
    }
  }

  async function enterMillerDir(path) {
    _millerPath = path || "";
    expandMillerAncestors(_millerPath, true);
    if (_millerPath && typeof global.fetchChildrenNodes === "function") {
      const c = typeof global.cachedChildren === "function" ? global.cachedChildren(_millerPath) : null;
      if (!c) {
        try { await global.fetchChildrenNodes(_millerPath); } catch (_) {}
      }
    }
    renderMillerView();
  }

  function ensureMillerLeftDelegated(left) {
    if (!left || left.dataset.v2MillerLeftWired === "1") return;
    left.dataset.v2MillerLeftWired = "1";
    left.addEventListener("click", (ev) => {
      const caret = ev.target && ev.target.closest ? ev.target.closest(".v2-miller-caret") : null;
      const btn = ev.target && ev.target.closest ? ev.target.closest(".v2-miller-item") : null;
      if (!btn) return;
      const path = btn.dataset.path || "";
      if (caret && !caret.classList.contains("is-leaf")) {
        ev.stopPropagation();
        const mKey = millerKey(path);
        if (_millerCollapsed[mKey]) delete _millerCollapsed[mKey];
        else _millerCollapsed[mKey] = true;
        renderMillerView();
        return;
      }
      enterMillerDir(path);
    });
  }

  /* 左右主从分栏（直接基于 state._topNodes 与 state._childrenCache 驱动，右侧下钻同步更新左侧大纲） */
  function renderMillerView() {
    const wrap = document.getElementById("v2MillerWrap");
    const left = document.getElementById("v2MillerLeft");
    const right = document.getElementById("v2MillerRight");
    const tree = getTreeEl();
    if (!wrap || !left || !right || !tree) return;

    const topNodes = getTopNodes();
    const active = isV2() && _style === "columns" && hasCompareData() && topNodes.length > 0;
    wrap.classList.toggle("hidden", !active);
    tree.style.display = active ? "none" : "";
    if (!active) return;

    if (typeof global.detachSharedRowActions === "function") {
      global.detachSharedRowActions();
    }
    ensureMillerLeftDelegated(left);

    const rootPath = getCompareRoot() || "Root";
    const isZh = typeof global.LANG === "string" ? global.LANG !== "en" : true;
    const browse = typeof global.isBrowseMode === "function" && global.isBrowseMode();
    left.textContent = "";
    right.textContent = "";

    const leftFrag = document.createDocumentFragment();
    const makeOutlineBtn = (label, valText, valCls, path, depth, hasSubDirs) => {
      const mKey = millerKey(path);
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `v2-miller-item${millerKey(_millerPath) === mKey ? " is-selected" : ""}`;
      btn.dataset.path = path;
      btn.style.setProperty("--depth", String(depth));
      const isExpanded = hasSubDirs && !_millerCollapsed[mKey];
      const caret = document.createElement("span");
      caret.className = `v2-miller-caret${hasSubDirs ? (isExpanded ? " is-open" : "") : " is-leaf"}`;
      caret.setAttribute("aria-hidden", "true");
      const ico = document.createElement("span");
      ico.className = "v2-miller-folder-ico";
      ico.setAttribute("aria-hidden", "true");
      const nameSpan = document.createElement("span");
      nameSpan.className = "v2-miller-item-name";
      nameSpan.textContent = label;
      const valSpan = document.createElement("span");
      valSpan.className = `v2-miller-item-val${valCls ? " " + valCls : ""}`;
      valSpan.textContent = valText;
      btn.append(caret, ico, nameSpan, valSpan);
      return btn;
    };

    const sumDeltaEl = document.getElementById("summaryDelta");
    const sumDelta = (sumDeltaEl && sumDeltaEl.textContent) || "";
    const sumValCls = browse
      ? "size"
      : (sumDeltaEl && sumDeltaEl.classList.contains("shrink")) || sumDelta.trim().startsWith("-")
      ? "shrink"
      : (sumDeltaEl && sumDeltaEl.classList.contains("grow")) || sumDelta.trim().startsWith("+")
      ? "grow"
      : "muted";
    const matchFn = typeof global.matchFilter === "function" ? global.matchFilter : (() => true);
    const hasRootDirs = topNodes.some((n) => n && n.is_dir && matchFn(n));
    leftFrag.appendChild(makeOutlineBtn(rootPath, sumDelta, sumValCls, "", 0, hasRootDirs));

    const walkDirs = (nodesList, depth) => {
      if (!Array.isArray(nodesList) || depth > 8) return;
      for (const nd of nodesList) {
        if (!nd || !nd.is_dir || !matchFn(nd)) continue;
        const p = nd.path || "";
        const nm = nd.name || p;
        const sub = p && typeof global.cachedChildren === "function" ? global.cachedChildren(p) : null;
        const subDirs = Array.isArray(sub) ? sub.filter((x) => x && x.is_dir && matchFn(x)) : [];
        leftFrag.appendChild(makeOutlineBtn(nm, formatMillerNodeVal(nd), millerValClass(nd), p, depth, subDirs.length > 0));
        if (subDirs.length && !_millerCollapsed[millerKey(p)]) {
          walkDirs(sub, depth + 1);
        }
      }
    };
    if (!_millerCollapsed[""]) walkDirs(topNodes, 1);
    left.appendChild(leftFrag);

    let nodes = [];
    if (!_millerPath) {
      nodes = topNodes;
    } else if (typeof global.cachedChildren === "function") {
      nodes = global.cachedChildren(_millerPath) || [];
    }
    const visibleNodes = nodes.filter(matchFn);

    const head = document.createElement("div");
    head.className = "v2-miller-head";
    const headStrong = document.createElement("span");
    headStrong.className = "v2-miller-head-path";
    headStrong.textContent = _millerPath || rootPath;
    const countSpan = document.createElement("span");
    countSpan.className = "v2-miller-head-count";
    countSpan.textContent = isZh ? `直属 ${visibleNodes.length} 项` : `${visibleNodes.length} direct items`;
    const headVal = document.createElement("span");
    let curValText = sumDelta;
    let curValCls = sumValCls;
    if (_millerPath) {
      const st = getState();
      const pm = (st && st._pathNodeMap) || {};
      const k = typeof global._treePathKey === "function" ? global._treePathKey(_millerPath) : _millerPath;
      const nd = pm[k];
      if (nd) {
        curValText = formatMillerNodeVal(nd);
        curValCls = millerValClass(nd);
      } else {
        curValText = "";
        curValCls = "muted";
      }
    }
    headVal.className = `v2-miller-head-val ${curValCls}`;
    headVal.textContent = curValText;
    head.append(headStrong, countSpan, headVal);

    const body = document.createElement("div");
    body.className = "v2-miller-body";

    if (nodes.length && typeof global.buildLevel === "function") {
      const frag = global.buildLevel(nodes, 0);
      body.appendChild(frag);
      const kidGrps = Array.from(body.querySelectorAll(":scope > .node-group"));
      const reduced = _reduceMotion || (typeof global.isMotionReduced === "function" && global.isMotionReduced());
      if (!reduced && kidGrps.length <= STAGGER_CAP) {
        kidGrps.forEach((g, idx) => g.style.setProperty("--stagger-i", String(Math.min(idx, 14))));
        body.classList.add("is-staggering");
        const scale = typeof global.getMpScale === "function" ? global.getMpScale() : 1;
        setTimeout(() => body.classList.remove("is-staggering"), Math.max(160, Math.ceil(660 * scale)));
      }
    } else {
      const empty = document.createElement("div");
      empty.className = "child-loading";
      empty.textContent = typeof global.t === "function" ? global.t("noMatchChild") : "无子项";
      body.appendChild(empty);
    }

    right.append(head, body);
  }

  function applyTreeClasses() {
    if (typeof global.detachSharedRowActions === "function") {
      global.detachSharedRowActions();
    }
    const tree = getTreeEl();
    if (!tree) return;
    tree.classList.remove(
      "is-style-segmented", "is-style-card", "is-style-breadcrumb", "is-style-spotlight", "is-style-columns", "is-style-legacy",
      "is-anim-accordion", "is-anim-stagger", "is-anim-none",
      "has-focus-branch"
    );
    if (isV2()) {
      tree.classList.add(`is-style-${_style}`, `is-anim-${_anim}`);
    }
    refreshAllOpenGroups();
    renderDrillBar();
    updateStickyBarD();
    renderMillerView();
  }

  function applyAppearance(opts) {
    const o = opts || {};
    let changed = false;
    if (o.uiVersion && o.uiVersion !== _uiVersion) {
      _uiVersion = o.uiVersion;
      changed = true;
    }
    if (o.treeStyle && o.treeStyle !== _style) {
      _drillPath = "";
      _style = o.treeStyle;
      changed = true;
    }
    if (o.treeAnim && o.treeAnim !== _anim) {
      _anim = o.treeAnim;
      changed = true;
    }
    if (typeof o.reduceMotion === "boolean" && o.reduceMotion !== _reduceMotion) {
      _reduceMotion = o.reduceMotion;
      changed = true;
    }
    const tree = getTreeEl();
    const expectedStyleCls = `is-style-${_style}`;
    const expectedAnimCls = `is-anim-${_anim}`;
    const missingClass = !!(
      tree &&
      isV2() &&
      (!tree.classList.contains(expectedStyleCls) || !tree.classList.contains(expectedAnimCls))
    );
    if (changed || missingClass) {
      applyTreeClasses();
    }
  }

  const FAST_REVEAL_THRESHOLD = 40;

  /* 双向平滑收起子目录（常规 ≤40 项走物理合拢，超大目录走零回流立即收起） */
  function collapseDirAnimated(group, row, children) {
    if (!children) return;
    if (typeof global.detachSharedRowActions === "function") {
      const activeRow = typeof global.getSharedRowActionsRow === "function" ? global.getSharedRowActionsRow() : null;
      if (activeRow && children.contains(activeRow)) {
        global.detachSharedRowActions();
      }
    }
    if (children._v2CloseTimer) {
      clearTimeout(children._v2CloseTimer);
      children._v2CloseTimer = 0;
    }
    if (group) group.classList.remove("is-open-group");
    if (row) row.classList.remove("is-open");
    syncSegmentedBar(row, children, false);

    const noAnim = !isV2() || _reduceMotion || _anim === "none" ||
      (typeof global.isMotionReduced === "function" && global.isMotionReduced());
    if (noAnim || _style === "breadcrumb" || children.childElementCount > FAST_REVEAL_THRESHOLD) {
      children.classList.remove("is-closing", "is-anim-collapsed", "v2-just-opened", "is-fast-reveal");
      children.classList.add("hidden");
      if (supportsStickyBar()) updateStickyBarD();
      return;
    }

    children.classList.remove("v2-just-opened", "is-fast-reveal");
    children.classList.add("is-closing");
    void children.offsetHeight;
    children.classList.add("is-anim-collapsed");

    const finish = () => {
      if (!children.classList.contains("is-closing")) return;
      children.classList.remove("is-closing", "is-anim-collapsed");
      children.classList.add("hidden");
      children._v2CloseTimer = 0;
      if (supportsStickyBar()) updateStickyBarD();
    };
    const scale = typeof global.getMpScale === "function" ? global.getMpScale() : 1;
    children._v2CloseTimer = setTimeout(finish, Math.max(80, Math.ceil(260 * scale)));
  }

  function onDirToggled(group, row, children, isOpen) {
    const tree = getTreeEl();
    if (isOpen && tree && tree.classList.contains("is-staggering")) {
      tree.classList.remove("is-staggering");
    }
    if (children && children._v2CloseTimer) {
      clearTimeout(children._v2CloseTimer);
      children._v2CloseTimer = 0;
    }
    if (children) children.classList.remove("is-closing");
    if (group) group.classList.toggle("is-open-group", !!isOpen);
    if (row) row.classList.toggle("is-open", !!isOpen);

    if (!isV2()) return;

    if (_style === "breadcrumb" && isOpen && row && row.dataset.path) {
      _drillPath = row.dataset.path;
      renderDrillBar("right");
      return;
    }

    syncSegmentedBar(row, children, isOpen);

    if (children && children._v2AnimTimer) {
      clearTimeout(children._v2AnimTimer);
      children._v2AnimTimer = 0;
    }

    const reduced = _reduceMotion || (typeof global.isMotionReduced === "function" && global.isMotionReduced());
    if (isOpen && children && !reduced && _anim !== "none") {
      const scale = typeof global.getMpScale === "function" ? global.getMpScale() : 1;
      if (children.childElementCount > FAST_REVEAL_THRESHOLD) {
        // 超大目录走纯 GPU 合成器平滑揭幕，零逐帧 block-size 重排
        children.classList.remove("v2-just-opened", "is-anim-collapsed");
        children.classList.add("is-fast-reveal");
        children._v2AnimTimer = setTimeout(() => {
          children.classList.remove("is-fast-reveal");
          children._v2AnimTimer = 0;
        }, Math.max(120, Math.ceil(230 * scale)));
      } else {
        // 常规目录保留双向物理高度推开（#052：从 0 平滑展开到 auto）
        children.classList.remove("is-fast-reveal");
        children.classList.add("is-anim-collapsed");
        void children.offsetHeight;
        children.classList.remove("is-anim-collapsed");

        if (_anim === "stagger") {
          const kidGroups = Array.from(children.querySelectorAll(":scope > .node-group"));
          if (kidGroups.length <= STAGGER_CAP) {
            kidGroups.forEach((kg, i) => kg.style.setProperty("--kid-i", String(Math.min(i, 12))));
            children.classList.remove("v2-just-opened");
            void children.offsetWidth;
            children.classList.add("v2-just-opened");
            const dur = Math.ceil(980 * scale);
            children._v2AnimTimer = setTimeout(() => {
              children.classList.remove("v2-just-opened");
              children._v2AnimTimer = 0;
            }, Math.max(140, dur));
          }
        }
      }
    } else if (children) {
      children.classList.remove("v2-just-opened", "is-anim-collapsed", "is-fast-reveal");
    }
    if (supportsStickyBar()) updateStickyBarD();
  }

  function onTreeRendered() {
    _drillPath = "";
    _millerPath = "";
    _lastStickyKey = "";
    hideNameTip(true);
    applyTreeClasses();
  }

  function onCollapsed(collapsedPath) {
    if (typeof global.detachSharedRowActions === "function") {
      global.detachSharedRowActions();
    }
    if (collapsedPath) {
      const norm = (p) => String(p || "").replace(/\\/g, "/").replace(/^\/+|\/+$/g, "").toLowerCase();
      const cp = norm(collapsedPath);
      if (_drillPath && (norm(_drillPath) === cp || norm(_drillPath).startsWith(cp + "/"))) {
        const segs = String(collapsedPath).replace(/\//g, "\\").replace(/^\\+|\\+$/g, "").split("\\");
        segs.pop();
        _drillPath = segs.join("\\");
      }
      if (_style === "columns") {
        collapseAllMillerSubdirs(collapsedPath);
        if (_millerPath && (norm(_millerPath) === cp || norm(_millerPath).startsWith(cp + "/"))) {
          const segs = String(collapsedPath).replace(/\//g, "\\").replace(/^\\+|\\+$/g, "").split("\\");
          segs.pop();
          _millerPath = segs.join("\\");
        }
        renderMillerView();
      }
    } else {
      _drillPath = "";
      if (_style === "columns") {
        _millerPath = "";
        collapseAllMillerSubdirs();
        renderMillerView();
        const left = document.getElementById("v2MillerLeft");
        if (left) left.scrollTop = 0;
        const rightBody = document.querySelector("#v2MillerRight .v2-miller-body");
        if (rightBody) rightBody.scrollTop = 0;
      }
    }
    hideNameTip(true);
    refreshAllOpenGroups();
    renderDrillBar();
    updateStickyBarD();
  }

  function onCompareReset() {
    if (typeof global.detachSharedRowActions === "function") {
      global.detachSharedRowActions();
    }
    _drillPath = "";
    _millerPath = "";
    _millerCollapsed = {};
    _lastStickyKey = "";
    hideNameTip(true);
    const drill = document.getElementById("v2DrillBar");
    if (drill) drill.classList.add("hidden");
    const sticky = document.getElementById("v2StickyBar");
    if (sticky) sticky.classList.add("hidden");
    const miller = document.getElementById("v2MillerWrap");
    if (miller) miller.classList.add("hidden");
    const tree = getTreeEl();
    if (tree) {
      tree.style.display = "";
      tree.classList.remove("has-focus-branch");
    }
    onMultiSelectChanged(false);
  }

  function onMultiSelectChanged(on) {
    const wrap = getTreeWrapEl();
    if (wrap) wrap.classList.toggle("is-multi-mode", !!on);
    const tree = getTreeEl();
    if (tree) tree.classList.toggle("is-multi-mode", !!on);
  }

  /* 面包屑 / 左右分栏下同步搜索跳转与「跳转到路径」的高亮定位；
   * 返回 true 表示已定位高亮，"not_found" 表示已接管但目标行不可见/被截断耗尽，false 表示未接管。 */
  async function focusLocatedPath(targetPath) {
    if (!isV2() || !targetPath) return false;
    if (_style !== "breadcrumb" && _style !== "columns") return false;
    const norm = String(targetPath).replace(/\//g, "\\").replace(/^\\+|\\+$/g, "");
    const idx = norm.lastIndexOf("\\");
    const parentPath = idx > 0 ? norm.slice(0, idx) : "";
    const escAttr = (s) => (window.CSS && typeof CSS.escape === "function"
      ? CSS.escape(s)
      : String(s).replace(/\\/g, "\\\\").replace(/"/g, '\\"'));
    const selector = `.node[data-path="${escAttr(norm)}"]`;
    const highlightRow = (row) => {
      row.classList.remove("flash-hit");
      void row.offsetWidth;
      row.classList.add("flash-hit");
      row.scrollIntoView({
        block: "center",
        behavior: (typeof global.isMotionReduced === "function" && global.isMotionReduced()) ? "auto" : "smooth",
      });
    };

    if (_style === "breadcrumb") {
      _drillPath = parentPath;
      renderDrillBar();
      const tree = getTreeEl();
      let row = tree && tree.querySelector(selector);
      if (!row && tree && typeof global.revealCappedNode === "function") {
        row = await global.revealCappedNode(tree, norm);
      }
      if (!row) return "not_found";
      highlightRow(row);
      return true;
    }

    if (_style === "columns") {
      _millerPath = parentPath;
      expandMillerAncestors(parentPath, true);
      if (parentPath) {
        if (typeof global.fetchChildrenNodes === "function") {
          const cached = typeof global.cachedChildren === "function" ? global.cachedChildren(parentPath) : null;
          if (!cached) {
            try { await global.fetchChildrenNodes(parentPath); } catch (_) {}
          }
        }
      }
      renderMillerView();
      const right = document.getElementById("v2MillerRight");
      let row = right && right.querySelector(selector);
      if (!row && right && typeof global.revealCappedNode === "function") {
        row = await global.revealCappedNode(right, norm);
      }
      if (!row) return "not_found";
      highlightRow(row);
      return true;
    }
    return false;
  }

  function wireTreeEnhancer() {
    const wrap = getTreeWrapEl();
    const tree = getTreeEl();
    if (!wrap || !tree || wrap.dataset.v2Wired === "1") return;
    wrap.dataset.v2Wired = "1";

    // 单一事件委托挂在 #treeWrap，同时覆盖常规树与左右分栏（支持悬停与键盘聚焦 WCAG 1.4.13）
    wrap.addEventListener("pointerover", (e) => {
      if (!isV2()) return;
      const row = e.target && e.target.closest ? e.target.closest(".node") : null;
      if (!row) return;
      if (typeof global.scheduleShowSharedRowActions === "function") {
        global.scheduleShowSharedRowActions(row);
      }
      if (row !== _tipActiveRow) {
        scheduleShowNameTip(row);
      }
    });
    wrap.addEventListener("pointerout", (e) => {
      const row = e.target && e.target.closest ? e.target.closest(".node") : null;
      if (!row) return;
      const rel = e.relatedTarget;
      const acts = document.getElementById("v2SharedRowActions");
      if (rel && (row.contains(rel) || (acts && acts.contains(rel)) || (_tipEl && _tipEl.contains(rel)))) return;
      if (typeof global.scheduleHideSharedRowActions === "function") {
        global.scheduleHideSharedRowActions();
      }
      scheduleHideNameTip();
    });
    wrap.addEventListener("focusin", (e) => {
      if (!isV2()) return;
      const row = e.target && e.target.closest ? e.target.closest(".node") : null;
      if (!row) return;
      if (typeof global.attachSharedRowActions === "function") {
        global.attachSharedRowActions(row);
      }
      if (row.matches(":focus-visible")) {
        showNameTipForRow(row);
      }
    });
    wrap.addEventListener("focusout", (e) => {
      const row = e.target && e.target.closest ? e.target.closest(".node") : null;
      const acts = document.getElementById("v2SharedRowActions");
      const fromActs = !!(acts && e.target && acts.contains(e.target));
      if (!row && !fromActs) return;
      const rel = e.relatedTarget;
      const curRow = row || (typeof global.getSharedRowActionsRow === "function" ? global.getSharedRowActionsRow() : null);
      if (rel && ((curRow && curRow.contains(rel)) || (acts && acts.contains(rel)))) return;
      if (typeof global.detachSharedRowActions === "function") {
        global.detachSharedRowActions();
      }
      if (!rel || !(_tipEl && _tipEl.contains(rel))) {
        hideNameTip(false);
      }
    });

    // 吸顶聚光灯委托
    tree.addEventListener("pointerover", (e) => {
      if (!isV2() || _style !== "spotlight") return;
      const topGrp = e.target && e.target.closest ? e.target.closest("#tree > .node-group") : null;
      if (!topGrp) return;
      tree.querySelectorAll("#tree > .node-group.is-focus-branch").forEach((g) => {
        if (g !== topGrp) g.classList.remove("is-focus-branch");
      });
      topGrp.classList.add("is-focus-branch");
      tree.classList.add("has-focus-branch");
    });
    tree.addEventListener("pointerleave", () => {
      tree.querySelectorAll("#tree > .node-group.is-focus-branch").forEach((g) => g.classList.remove("is-focus-branch"));
      tree.classList.remove("has-focus-branch");
      hideNameTip(false);
    });

    // 真正滚动容器是 #treeWrap（捕获阶段同时覆盖左右分栏右侧滚动）：滚动时立刻收起气泡与浮层操作条
    wrap.addEventListener("scroll", () => {
      hideNameTip(true);
      if (typeof global.detachSharedRowActions === "function") {
        global.detachSharedRowActions();
      }
      if (!supportsStickyBar()) return;
      if (_stickyRaf) return;
      _stickyRaf = requestAnimationFrame(() => {
        _stickyRaf = 0;
        updateStickyBarD();
      });
    }, { passive: true, capture: true });

    if (global.wsmcEvents && typeof global.wsmcEvents.on === "function") {
      global.wsmcEvents.on((ev) => {
        if (ev === "escape-pressed") hideNameTip(true);
      });
    }

    global.addEventListener("resize", () => {
      if (typeof global.detachSharedRowActions === "function") {
        global.detachSharedRowActions();
      }
      hideNameTip(true);
    }, { passive: true });
  }

  if (typeof global.wsmcRegisterShellInit === "function") {
    global.wsmcRegisterShellInit(wireTreeEnhancer);
  }

  global.WsmcTreeEnhancer = {
    applyAppearance,
    onDirToggled,
    collapseDirAnimated,
    onTreeRendered,
    onCollapsed,
    onCompareReset,
    onMultiSelectChanged,
    focusLocatedPath,
    enterMillerDir,
    wireTreeEnhancer,
    hideNameTip,
    syncSegmentedBar,
  };
})(window);
