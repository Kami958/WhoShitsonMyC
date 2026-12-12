/* 全站现代自定义下拉框增强器：
 * 解决 Windows WebView2 (<135) 不支持 CSS appearance: base-select 时退回老旧系统下拉框的问题。
 * 保留原生 <select> 为唯一权威数据源，通过 popover="manual" 顶层渲染（穿透 <dialog> 与 overflow 容器），
 * 拦截 value/selectedIndex setter 与 MutationObserver 自动同步切语言、隐藏、禁用和动态选项。
 */
"use strict";

(function initWsmcSelectEnhancer(global) {
  if (global.WsmcSelectEnhancer) return;

  const _map = new WeakMap(); // HTMLSelectElement -> record
  const _btnToSel = new WeakMap(); // HTMLButtonElement -> HTMLSelectElement
  let _activeRec = null;
  let _menuEl = null;
  let _idSeq = 0;
  let _protoPatched = false;
  let _globalWired = false;
  let _hostWatchMo = null;
  let _suppressLabelClickId = "";
  let _suppressLabelClickAt = 0;
  let _escClosedDialog = null;
  let _escClosedAt = 0;
  const _guardedDialogs = new WeakSet();
  const _pendingSync = new Set();
  let _syncScheduled = false;

  const _LAYOUT_CLASSES = new Set([
    "sort-sel",
    "worker-sel",
    "pp-ext-sel",
    "link-history-op-sel",
    "dw-filter-sel",
    "dw-proc-sel",
    "dw-time-sel",
    "panel-input-grow",
    "blacklist-mode-sel",
    "filter-select",
    "rd-select",
    "hidden",
  ]);

  const _INLINE_STYLE_ALLOWLIST = [
    "width",
    "min-width",
    "max-width",
    "height",
    "min-height",
    "max-height",
    "flex",
    "flex-grow",
    "flex-shrink",
    "flex-basis",
    "font-size",
    "margin",
    "margin-top",
    "margin-right",
    "margin-bottom",
    "margin-left",
    "margin-inline",
    "margin-inline-start",
    "margin-inline-end",
    "margin-block",
    "margin-block-start",
    "margin-block-end",
    "align-self",
    "justify-self",
    "order",
  ];

  const _CHEVRON_SVG =
    '<svg class="rd-cselect-arrow" viewBox="0 0 16 16" fill="none" stroke="currentColor" ' +
    'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">' +
    '<path d="m4 6 4 4 4-4"/></svg>';

  const _CHECK_SVG =
    '<svg class="rd-cselect-check" viewBox="0 0 16 16" fill="none" stroke="currentColor" ' +
    'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">' +
    '<path d="M3.2 8.4 6.5 11.6 12.8 4.8"/></svg>';

  function _shouldEnhance(el) {
    if (!el || el.tagName !== "SELECT") return false;
    if (el.multiple) return false;
    const sz = Number(el.getAttribute("size") || 0);
    if (sz > 1) return false;
    if (el.hasAttribute("data-native-select")) return false;
    return true;
  }

  function _supportsPopover(el) {
    return !!(
      el &&
      typeof HTMLElement !== "undefined" &&
      Object.prototype.hasOwnProperty.call(HTMLElement.prototype, "popover") &&
      typeof el.showPopover === "function" &&
      typeof el.hidePopover === "function"
    );
  }

  function _findAssociatedLabelText(sel) {
    if (!sel) return "";
    if (sel.id && typeof document.querySelector === "function") {
      try {
        const escaped =
          typeof CSS !== "undefined" && typeof CSS.escape === "function"
            ? CSS.escape(sel.id)
            : String(sel.id).replace(/"/g, '\\"');
        const lbl = document.querySelector(`label[for="${escaped}"]`);
        if (lbl) {
          const txt = String(lbl.textContent || "").replace(/\s+/g, " ").trim();
          if (txt) return txt;
        }
      } catch (_) {}
    }
    if (typeof sel.closest === "function") {
      const wrap = sel.closest("label");
      if (wrap) {
        const clone = wrap.cloneNode(true);
        clone.querySelectorAll("select, button, .rd-cselect-btn").forEach((n) => n.remove());
        const txt = String(clone.textContent || "").replace(/\s+/g, " ").trim();
        if (txt) return txt;
      }
    }
    return "";
  }

  function _isHiddenSelect(sel) {
    if (!sel || !sel.isConnected) return true;
    if (sel.hidden || sel.classList.contains("hidden")) return true;
    const inlineDisp = (sel.style && sel.style.display) || "";
    if (inlineDisp === "none") return true;
    const rec = _map.get(sel);
    const btn = rec && rec.btn;
    if (btn && btn.isConnected) {
      if (
        typeof btn.closest === "function" &&
        btn.closest(".hidden, [hidden], dialog:not([open]), #toolPanel.collapsed")
      ) {
        return true;
      }
      if (typeof btn.getClientRects === "function" && btn.getClientRects().length === 0) {
        return true;
      }
    }
    return false;
  }

  function _scheduleSync(sel) {
    if (!sel || !_map.has(sel)) return;
    _pendingSync.add(sel);
    if (_syncScheduled) return;
    _syncScheduled = true;
    queueMicrotask(() => {
      _syncScheduled = false;
      const batch = Array.from(_pendingSync);
      _pendingSync.clear();
      for (const s of batch) {
        if (!s.isConnected) {
          _teardown(s);
          continue;
        }
        _syncButton(s);
        if (_activeRec && _activeRec.sel === s) {
          if (s.disabled || _isHiddenSelect(s)) {
            closeMenu(false);
          } else {
            _renderMenuOptions(_activeRec);
            _positionMenu(_activeRec);
          }
        }
      }
    });
  }

  function _syncButton(sel) {
    const rec = _map.get(sel);
    if (!rec) return;
    const btn = rec.btn;

    // 同步布局与显隐类名
    const nextClasses = ["rd-cselect-btn"];
    if (_activeRec === rec) nextClasses.push("is-open");
    sel.classList.forEach((cls) => {
      if (_LAYOUT_CLASSES.has(cls)) nextClasses.push(cls);
    });
    if (sel.hidden && !nextClasses.includes("hidden")) {
      nextClasses.push("hidden");
    }
    btn.className = nextClasses.join(" ");

    // 仅同步白名单布局/尺寸内联样式及 display === "none" 显隐，避免拷贝无关内联样式破坏自定义按钮排版
    const rawStyle = sel.getAttribute("style") || "";
    if (rec.lastStyle !== rawStyle) {
      rec.lastStyle = rawStyle;
      for (const prop of _INLINE_STYLE_ALLOWLIST) {
        const val = sel.style.getPropertyValue(prop);
        if (val) {
          btn.style.setProperty(prop, val, sel.style.getPropertyPriority(prop));
        } else if (btn.style.getPropertyValue(prop)) {
          btn.style.removeProperty(prop);
        }
      }
      if (sel.style.display === "none") {
        btn.style.display = "none";
      } else if (btn.style.display) {
        btn.style.removeProperty("display");
      }
    }

    // 同步禁用、title 与无障碍字段名（优先继承显式 aria-label 或关联 <label for>）
    btn.disabled = !!sel.disabled;
    const explicitAria = (sel.getAttribute("aria-label") || "").trim();
    const fieldLabel = explicitAria || _findAssociatedLabelText(sel);
    if (fieldLabel) btn.setAttribute("aria-label", fieldLabel);
    else btn.removeAttribute("aria-label");

    const title = sel.getAttribute("title");
    if (title) btn.setAttribute("title", title);
    else btn.removeAttribute("title");

    // 同步选中项文本
    const opt = sel.options && sel.selectedIndex >= 0 ? sel.options[sel.selectedIndex] : null;
    const label = opt ? (opt.textContent || opt.label || "").trim() : "";
    if (rec.labelEl.textContent !== label) {
      rec.labelEl.textContent = label;
    }
    if (!title && label) {
      btn.setAttribute("title", label);
    }
  }

  function _ensureMenuEl() {
    if (_menuEl && _menuEl.isConnected) return _menuEl;
    _menuEl = document.createElement("div");
    _menuEl.className = "rd-cselect-menu hidden";
    _menuEl.setAttribute("role", "listbox");
    _menuEl.setAttribute("tabindex", "-1");
    if (_supportsPopover(_menuEl)) {
      _menuEl.setAttribute("popover", "manual");
    }
    _menuEl.addEventListener("mousedown", (e) => {
      // 阻止抢走按钮焦点或触发外部失焦误判
      e.preventDefault();
    });
    _menuEl.addEventListener("click", (e) => {
      e.stopPropagation();
    });
    document.body.appendChild(_menuEl);
    return _menuEl;
  }

  function _isOptDisabled(opt) {
    if (!opt) return true;
    if (opt.disabled) return true;
    const parent = opt.parentElement;
    return !!(parent && parent.tagName === "OPTGROUP" && parent.disabled);
  }

  function _onDialogCancel(e) {
    if (!e) return;
    if (_activeRec) {
      e.preventDefault();
      if (typeof e.stopImmediatePropagation === "function") e.stopImmediatePropagation();
      closeMenu(true);
      return;
    }
    if (_escClosedDialog && e.target === _escClosedDialog && Date.now() - _escClosedAt < 180) {
      e.preventDefault();
      if (typeof e.stopImmediatePropagation === "function") e.stopImmediatePropagation();
      _escClosedDialog = null;
      _escClosedAt = 0;
    }
  }

  function _guardAncestorDialog(btn) {
    if (!btn || typeof btn.closest !== "function") return;
    const dlg = btn.closest("dialog");
    if (dlg && !_guardedDialogs.has(dlg)) {
      _guardedDialogs.add(dlg);
      dlg.addEventListener("cancel", _onDialogCancel);
    }
  }

  function _mountMenuHost(btn) {
    _guardAncestorDialog(btn);
    const menu = _ensureMenuEl();
    // 若在原生 <dialog open> 内且不支持 popover，需挂进 <dialog> 内避免被 top-layer 遮挡
    const host = !_supportsPopover(menu) && btn ? (btn.closest("dialog[open]") || document.body) : document.body;
    if (menu.parentElement !== host) {
      host.appendChild(menu);
    }
    return menu;
  }

  function _renderMenuOptions(rec) {
    const menu = _ensureMenuEl();
    const sel = rec.sel;
    menu.textContent = "";
    const opts = Array.from(sel.options || []);
    if (!opts.length) {
      const empty = document.createElement("div");
      empty.className = "rd-cselect-empty";
      empty.textContent = "—";
      menu.appendChild(empty);
      return;
    }

    let focusedBtn = null;
    opts.forEach((opt, idx) => {
      const item = document.createElement("button");
      item.type = "button";
      item.className = "rd-cselect-opt";
      item.setAttribute("role", "option");
      item.dataset.idx = String(idx);
      const isSelected = idx === sel.selectedIndex;
      item.setAttribute("aria-selected", isSelected ? "true" : "false");
      if (isSelected) {
        item.classList.add("is-selected");
        focusedBtn = item;
      }
      if (_isOptDisabled(opt)) {
        item.disabled = true;
        item.classList.add("is-disabled");
      }

      const txt = document.createElement("span");
      txt.className = "rd-cselect-opt-text";
      txt.textContent = (opt.textContent || opt.label || "").trim();
      item.appendChild(txt);

      if (isSelected) {
        item.insertAdjacentHTML("beforeend", _CHECK_SVG);
      }

      item.addEventListener("mouseenter", () => {
        if (item.disabled) return;
        _setHighlight(menu, item);
      });
      item.addEventListener("click", (e) => {
        e.preventDefault();
        e.stopPropagation();
        if (_isOptDisabled(opt)) return;
        _commitSelection(rec, idx);
      });
      menu.appendChild(item);
    });

    if (focusedBtn) {
      _setHighlight(menu, focusedBtn);
    } else {
      const firstEnabled = menu.querySelector(".rd-cselect-opt:not(:disabled)");
      if (firstEnabled) _setHighlight(menu, firstEnabled);
    }
  }

  function _setHighlight(menu, target) {
    menu.querySelectorAll(".rd-cselect-opt.is-highlighted").forEach((el) => {
      el.classList.remove("is-highlighted");
    });
    if (target) {
      target.classList.add("is-highlighted");
    }
  }

  function _positionMenu(rec) {
    const menu = _ensureMenuEl();
    const r = rec.btn.getBoundingClientRect();
    if (!r || (r.width <= 0 && r.height <= 0)) {
      closeMenu(false);
      return;
    }
    const vw = window.innerWidth || document.documentElement.clientWidth || 1024;
    const vh = window.innerHeight || document.documentElement.clientHeight || 768;
    const pad = 8;
    const gap = 4;

    const minW = Math.max(Math.round(r.width), 88);
    const maxW = Math.min(360, vw - pad * 2);
    // 测量自然宽高前先重置上次残留坐标与最大高度限制
    menu.style.left = "0px";
    menu.style.top = "0px";
    menu.style.minWidth = `${Math.min(minW, maxW)}px`;
    menu.style.maxWidth = `${maxW}px`;
    menu.style.maxHeight = "280px";

    const mw = Math.min(Math.max(menu.offsetWidth || minW, minW), maxW);
    const mh = menu.offsetHeight || 180;

    const spaceBelow = vh - r.bottom - pad - gap;
    const spaceAbove = r.top - pad - gap;
    const openUp = spaceBelow < Math.min(mh, 220) && spaceAbove > spaceBelow;

    menu.classList.toggle("is-up", openUp);

    let top;
    if (openUp) {
      const avail = Math.max(84, Math.min(280, spaceAbove));
      menu.style.maxHeight = `${avail}px`;
      const actualH = Math.min(mh, avail);
      top = Math.max(pad, r.top - actualH - gap);
    } else {
      const avail = Math.max(84, Math.min(280, spaceBelow));
      menu.style.maxHeight = `${avail}px`;
      top = Math.min(vh - pad - Math.min(mh, avail), r.bottom + gap);
    }

    let left = r.left;
    if (left + mw > vw - pad) {
      left = Math.max(pad, r.right - mw);
    }
    if (left < pad) left = pad;

    menu.style.left = `${Math.round(left)}px`;
    menu.style.top = `${Math.round(top)}px`;
  }

  function _startHostVisibilityWatch(rec) {
    _stopHostVisibilityWatch();
    if (!rec || !rec.btn || typeof MutationObserver !== "function") return;
    const mo = new MutationObserver(() => {
      if (!_activeRec) {
        _stopHostVisibilityWatch();
        return;
      }
      if (_isHiddenSelect(_activeRec.sel)) {
        closeMenu(false);
      }
    });
    let cur = rec.btn.parentElement;
    while (cur && cur !== document.documentElement) {
      mo.observe(cur, {
        attributes: true,
        attributeFilter: ["class", "hidden", "open", "style"],
      });
      cur = cur.parentElement;
    }
    _hostWatchMo = mo;
  }

  function _stopHostVisibilityWatch() {
    if (_hostWatchMo) {
      try {
        _hostWatchMo.disconnect();
      } catch (_) {}
      _hostWatchMo = null;
    }
  }

  function openMenu(rec) {
    if (!rec || rec.sel.disabled || _isHiddenSelect(rec.sel)) return;
    if (_activeRec === rec) {
      closeMenu(false);
      return;
    }
    closeMenu(false);

    _activeRec = rec;
    const menu = _mountMenuHost(rec.btn);
    menu.id = rec.menuId;
    rec.btn.classList.add("is-open");
    rec.btn.setAttribute("aria-expanded", "true");
    rec.btn.setAttribute("aria-controls", rec.menuId);

    _renderMenuOptions(rec);
    menu.classList.remove("hidden");

    if (_supportsPopover(menu)) {
      try {
        if (!menu.matches(":popover-open")) menu.showPopover();
      } catch (_) {}
    }

    _positionMenu(rec);
    _startHostVisibilityWatch(rec);

    const selItem = menu.querySelector(".rd-cselect-opt.is-selected");
    if (selItem && typeof selItem.scrollIntoView === "function") {
      try {
        selItem.scrollIntoView({ block: "nearest" });
      } catch (_) {}
    }
  }

  function closeMenu(restoreFocus) {
    _stopHostVisibilityWatch();
    const prev = _activeRec;
    _activeRec = null;
    if (prev && prev.btn) {
      prev.btn.classList.remove("is-open");
      prev.btn.setAttribute("aria-expanded", "false");
      if (restoreFocus && prev.btn.isConnected && !prev.btn.disabled) {
        try {
          prev.btn.focus({ preventScroll: true });
        } catch (_) {}
      }
    }
    if (_menuEl) {
      if (_supportsPopover(_menuEl)) {
        try {
          if (_menuEl.matches(":popover-open")) _menuEl.hidePopover();
        } catch (_) {}
      }
      _menuEl.classList.add("hidden");
      _menuEl.classList.remove("is-up");
    }
  }

  function _commitSelection(rec, idx) {
    const sel = rec.sel;
    const changed = sel.selectedIndex !== idx;
    closeMenu(true);
    if (changed) {
      sel.selectedIndex = idx;
      _syncButton(sel);
      sel.dispatchEvent(new Event("input", { bubbles: true }));
      sel.dispatchEvent(new Event("change", { bubbles: true }));
    }
  }

  function _moveHighlight(delta) {
    if (!_activeRec || !_menuEl) return;
    const items = Array.from(_menuEl.querySelectorAll(".rd-cselect-opt:not(:disabled)"));
    if (!items.length) return;
    const cur = _menuEl.querySelector(".rd-cselect-opt.is-highlighted");
    let idx = cur ? items.indexOf(cur) : -1;
    if (delta === "home") idx = 0;
    else if (delta === "end") idx = items.length - 1;
    else idx = (idx + delta + items.length) % items.length;
    const next = items[idx];
    _setHighlight(_menuEl, next);
    if (next && typeof next.scrollIntoView === "function") {
      try {
        next.scrollIntoView({ block: "nearest" });
      } catch (_) {}
    }
  }

  function _handleButtonKeydown(rec, e) {
    const isOpen = _activeRec === rec;
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      if (!isOpen) {
        openMenu(rec);
      } else if (_menuEl) {
        const hi = _menuEl.querySelector(".rd-cselect-opt.is-highlighted:not(:disabled)");
        if (hi) _commitSelection(rec, Number(hi.dataset.idx));
        else closeMenu(true);
      }
      return;
    }
    if (e.key === "ArrowDown") {
      e.preventDefault();
      if (!isOpen) openMenu(rec);
      else _moveHighlight(1);
      return;
    }
    if (e.key === "ArrowUp") {
      e.preventDefault();
      if (!isOpen) openMenu(rec);
      else _moveHighlight(-1);
      return;
    }
    if (isOpen && e.key === "Home") {
      e.preventDefault();
      _moveHighlight("home");
      return;
    }
    if (isOpen && e.key === "End") {
      e.preventDefault();
      _moveHighlight("end");
      return;
    }
    if (isOpen && e.key === "Tab") {
      closeMenu(false);
    }
  }

  function _enhance(sel) {
    if (!_shouldEnhance(sel) || _map.has(sel)) return;

    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "rd-cselect-btn";
    btn.setAttribute("role", "combobox");
    btn.setAttribute("aria-haspopup", "listbox");
    btn.setAttribute("aria-expanded", "false");
    if (sel.id) btn.dataset.forSelect = sel.id;

    const labelEl = document.createElement("span");
    labelEl.className = "rd-cselect-label";
    btn.appendChild(labelEl);
    btn.insertAdjacentHTML("beforeend", _CHEVRON_SVG);

    const rec = {
      sel,
      btn,
      labelEl,
      menuId: `rdCselectMenu_${++_idSeq}`,
      lastStyle: null,
      mo: null,
    };

    sel.classList.add("rd-cselect-native");
    sel.setAttribute("tabindex", "-1");
    sel.setAttribute("aria-hidden", "true");
    if (sel.parentNode) {
      sel.parentNode.insertBefore(btn, sel.nextSibling);
    }

    btn.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      openMenu(rec);
    });
    btn.addEventListener("keydown", (e) => _handleButtonKeydown(rec, e));

    sel.addEventListener("change", () => _syncButton(sel));
    sel.addEventListener("input", () => _syncButton(sel));

    const mo = new MutationObserver(() => _scheduleSync(sel));
    mo.observe(sel, {
      childList: true,
      subtree: true,
      characterData: true,
      attributes: true,
      attributeFilter: ["class", "disabled", "style", "hidden", "title", "aria-label"],
    });
    rec.mo = mo;

    _map.set(sel, rec);
    _btnToSel.set(btn, sel);
    _syncButton(sel);
  }

  function _teardown(sel) {
    const rec = _map.get(sel);
    if (!rec) return;
    if (_activeRec === rec) closeMenu(false);
    if (rec.mo) {
      try {
        rec.mo.disconnect();
      } catch (_) {}
    }
    if (rec.btn) {
      _btnToSel.delete(rec.btn);
      if (rec.btn.parentNode) rec.btn.remove();
    }
    _map.delete(sel);
  }

  function _patchSelectPrototype() {
    if (_protoPatched || typeof HTMLSelectElement === "undefined") return;
    _protoPatched = true;
    for (const prop of ["value", "selectedIndex"]) {
      const desc = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, prop);
      if (!desc || !desc.set || !desc.get) continue;
      Object.defineProperty(HTMLSelectElement.prototype, prop, {
        configurable: true,
        enumerable: desc.enumerable,
        get() {
          return desc.get.call(this);
        },
        set(v) {
          desc.set.call(this, v);
          if (_map.has(this)) _scheduleSync(this);
        },
      });
    }
  }

  function teardownAll(root) {
    const scope = root && root.querySelectorAll ? root : document;
    if (root && root.tagName === "SELECT") {
      _teardown(root);
      return;
    }
    scope.querySelectorAll("select").forEach((sel) => _teardown(sel));
  }

  function enhanceAll(root) {
    const scope = root && root.querySelectorAll ? root : document;
    if (root && root.tagName === "SELECT") {
      _enhance(root);
      return;
    }
    scope.querySelectorAll("select").forEach((sel) => _enhance(sel));
  }

  function _wireGlobal() {
    if (_globalWired) return;
    _globalWired = true;

    // 捕获阶段拦截 Esc 与原生 <dialog> 的 cancel（CloseWatcher）：优先关闭打开中的下拉菜单，不误关外层弹窗
    document.addEventListener(
      "keydown",
      (e) => {
        if (e.key === "Escape" && _activeRec) {
          _escClosedDialog =
            _activeRec.btn && typeof _activeRec.btn.closest === "function"
              ? _activeRec.btn.closest("dialog[open]")
              : null;
          _escClosedAt = _escClosedDialog ? Date.now() : 0;
          e.preventDefault();
          e.stopPropagation();
          closeMenu(true);
        }
      },
      true
    );
    document.addEventListener("cancel", _onDialogCancel, true);

    // 点菜单与触发按钮外关闭；若点的是当前展开项关联的 <label for>，标记跳过随后的 click 重开
    document.addEventListener(
      "pointerdown",
      (e) => {
        if (!_activeRec) return;
        const target = e.target;
        if (_menuEl && _menuEl.contains(target)) return;
        if (_activeRec.btn && _activeRec.btn.contains(target)) return;
        const lbl = target && target.closest ? target.closest("label[for]") : null;
        if (lbl && _activeRec.sel && _activeRec.sel.id && lbl.getAttribute("for") === _activeRec.sel.id) {
          _suppressLabelClickId = _activeRec.sel.id;
          _suppressLabelClickAt = Date.now();
        }
        closeMenu(false);
      },
      true
    );

    // 点击 <label for="selectId"> 时把焦点导向自定义按钮并展开（若刚因点击该标签而关闭则不再秒开）
    document.addEventListener("click", (e) => {
      const lbl = e.target && e.target.closest ? e.target.closest("label[for]") : null;
      if (!lbl) return;
      const fid = lbl.getAttribute("for");
      if (!fid) return;
      if (_suppressLabelClickId === fid && Date.now() - _suppressLabelClickAt < 450) {
        _suppressLabelClickId = "";
        e.preventDefault();
        return;
      }
      const target = document.getElementById(fid);
      const rec = target && _map.get(target);
      if (rec && rec.btn && !rec.btn.disabled) {
        e.preventDefault();
        rec.btn.focus();
        openMenu(rec);
      }
    });

    // 外层容器滚动或窗口缩放/失焦时关闭弹层，避免错位漂浮
    document.addEventListener(
      "scroll",
      (e) => {
        if (!_activeRec) return;
        if (_menuEl && (e.target === _menuEl || _menuEl.contains(e.target))) return;
        closeMenu(false);
      },
      true
    );
    window.addEventListener("resize", () => {
      if (_activeRec) closeMenu(false);
    });
    window.addEventListener("blur", () => {
      if (_activeRec) closeMenu(false);
    });
  }

  function init() {
    _patchSelectPrototype();
    _wireGlobal();
    enhanceAll(document);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init, { once: true });
  } else {
    init();
  }

  global.WsmcSelectEnhancer = {
    enhanceAll,
    teardownAll,
    close: () => closeMenu(false),
    sync: (sel) => _scheduleSync(sel),
    getVisualTarget: (el) => {
      if (!el) return el;
      const rec = _map.get(el);
      return rec && rec.btn && rec.btn.isConnected ? rec.btn : el;
    },
    getNativeSelect: (el) => {
      if (!el) return null;
      if (el.tagName === "SELECT") return el;
      return _btnToSel.get(el) || null;
    },
    getOpenMenu: () => (_activeRec && _menuEl && !_menuEl.classList.contains("hidden") ? _menuEl : null),
  };
})(window);
