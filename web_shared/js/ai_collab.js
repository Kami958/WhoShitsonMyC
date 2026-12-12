/* AI 原生页面语义感知、悬浮虚拟光标与人机实时让权打断引擎 */
"use strict";

(function initWsmcAiCollab() {
  // 1) 始终锁定的安全门禁、窗口控制与原生文件框逃生口：无论任何开关，严禁 AI 借 GUI 身份点击或修改
  const _ALWAYS_PROTECTED_CONTROL_IDS = new Set([
    "cliAutoApproveDangerChk",
    "aiGuiAllowDangerChk",
    "safetyRiskPromptChk",
    "safetyRiskDontRemindChk",
    "safetyRiskAcceptBtn",
    "safetyRiskRejectBtn",
    "pathPickerNativeBtn",
    "v2Titlebar",
    "v2TitlebarDrag",
    "v2WinMinBtn",
    "v2WinMaxBtn",
    "v2WinCloseBtn",
  ]);
  // 2) 业务级高风险操作按钮：默认禁止 AI 点击，仅在用户在设置页手动开启 ai_gui_allow_danger 后放行
  const _DANGER_PROTECTED_CONTROL_IDS = new Set([
    // 不可逆删除、卸载与重置配置
    "pendingPermanentChk",
    "pendingExecuteBtn",
    "pendingHistoryClearBtn",
    "confirmOkBtn",
    "uninstallBtn",
    "uninstallDeleteDataChk",
    "uninstallConfirmBtn",
    "uninstallDoneOkBtn",
    "resetSettingsBtn",
    "blacklistResetBtn",
    "cliConfirmTimeoutInput",
    "dwClearConfirmBtn",
    // 迁移写盘与强制切换
    "migrateAskOkBtn",
    "migrateAskForceBtn",
    "queueStartBtn",
    "remigrateStartBtn",
    // 系统开机自启任务与关闭退出确认
    "autoStartChk",
    "autoStartFixPathBtn",
    "autoStartRemoveBtn",
    "taskConfirmOkBtn",
    "closeChoiceOkBtn",
    "storageRecoveryQuitBtn",
  ]);
  const _MODAL_IDS = [
    "pathPickerDialog",
    "dirWatchDialog",
    "safetyRiskDialog",
    "compareSyncDialog",
    "v2WelcomeDialog",
    "v2WelcomeOverlay",
    "confirmOverlay",
    "migrateAskOverlay",
    "taskConfirmOverlay",
    "closeChoiceOverlay",
    "uninstallOverlay",
    "uninstallDoneOverlay",
    "storageRecoveryOverlay",
    "legacyConflictOverlay",
    "legacyDataOverlay",
    "perfPromptOverlay",
    "remigrateOverlay",
    "linkFindDetailOverlay",
    "linkImportOverlay",
    "linkFindOverlay",
    "importOverlay",
    "scanOverlay",
    "migrateOverlay",
    "noteOverlay",
    "folderOverlay",
    "gotoPathOverlay",
    "scheduleOverlay",
    "settingsOverlay",
  ];
  const _IDLE_DIM_MS = 10000;
  const _IDLE_CURSOR_HIDE_MS = 30000;
  const _THINKING_FALLBACK_DONE_MS = 45000;
  const _DEFAULT_POINT_WAIT_MS = 320;
  const _DEFAULT_CLICK_WAIT_MS = 140;
  const _MAX_LOG_GROUPS = 30;
  const _GROUP_GAP_MS = 90000;
  const _SPEED_MODES = [
    { key: "0.5x", factor: 1.8 },
    { key: "1x", factor: 1.0 },
    { key: "1.5x", factor: 0.65 },
    { key: "2x", factor: 0.45 },
  ];

  function _defaultPointWaitMs(label) {
    const text = String(label || "").trim();
    if (!text) return _DEFAULT_POINT_WAIT_MS;
    return Math.min(3500, 900 + text.length * 70);
  }

  let _refSeq = 0;
  const _refMap = new Map();
  let _idleDimTimer = 0;
  let _idleHideTimer = 0;
  let _thinkingFallbackTimer = 0;
  let _rippleTimer = 0;
  let _activeRun = null;
  let _supportsDisplayTransition;
  let _cursorPos = null;
  let _cursorVisible = false;
  let _cursorHovered = false;
  let _barHovered = false;
  let _barDragging = false;
  let _barResizing = false;
  let _barCustomWidth = 0;
  let _barHasCustomPos = false;
  let _barMinimized = false;
  let _abortBarInteraction = null;
  let _ignoreBarHoverUntilLeave = false;
  let _hoverPaused = false;
  let _lastPointerPos = null;
  const _lastRaisedDialogMap = new WeakMap();
  let _barMode = "hidden";
  let _pendingResumeConfirm = null;

  // 播放器节奏、暂停态、回看态与内存操作日志状态（纯会话内存，不持久化）
  let _speedIndex = 1;
  let _speedMenuOpen = false;
  let _paused = false;
  let _reviewIndex = -1;
  let _roundSeq = 0;
  let _entrySeq = 0;
  const _logGroups = [];
  const _flatEntries = [];
  let _roundClosed = true;
  let _lastActFinishedAt = 0;
  let _logPanelOpen = false;
  let _lastScrolledActiveId = "";
  let _lastPreviewedEntryId = "";
  let _changesOnlyFilter = false;
  let _pausedHandbackNotice = false;
  let _pendingIncomingWaiter = null;
  let _recallDismissed = false;
  let _doneBarText = "";
  let _activeStepProgress = null; // { stepNo, totalSteps, summary, label, meta, danger }
  let _localTailSteps = null;
  let _localTailRunning = false;
  let _replaySession = null;
  const _pauseWaiters = new Set();
  const _skipWaiters = new Set();
  const _pauseWatchdogCallbacks = new Set();

  function _t(key, ...args) {
    if (typeof t === "function") return t(key, ...args);
    return args.length ? `${key}: ${args[0]}` : key;
  }

  function _byId(id) {
    return typeof document.getElementById === "function" ? document.getElementById(id) : null;
  }

  function _canTransitionDisplay() {
    if (_supportsDisplayTransition !== undefined) return _supportsDisplayTransition;
    try {
      if (
        !window.CSS ||
        typeof window.CSS.supports !== "function" ||
        !window.CSS.supports("transition-behavior", "allow-discrete") ||
        !document.body ||
        typeof document.createElement !== "function"
      ) {
        _supportsDisplayTransition = false;
        return false;
      }
      const probe = document.createElement("div");
      probe.style.cssText = "transition: display 1s allow-discrete !important; display: block;";
      document.body.appendChild(probe);
      if (typeof window.getComputedStyle === "function") {
        window.getComputedStyle(probe).display;
        probe.style.display = "none";
        _supportsDisplayTransition = window.getComputedStyle(probe).display === "block";
      } else {
        _supportsDisplayTransition = false;
      }
      probe.remove();
      return _supportsDisplayTransition;
    } catch (_) {
      _supportsDisplayTransition = false;
      return false;
    }
  }

  function _supportsPopover(el) {
    return Boolean(
      el &&
        typeof el.showPopover === "function" &&
        typeof el.hidePopover === "function" &&
        (typeof el.hasAttribute !== "function" || el.hasAttribute("popover"))
    );
  }

  function _supportsTopLayerExit() {
    return Boolean(
      window.CSS &&
        typeof window.CSS.supports === "function" &&
        window.CSS.supports("overlay", "auto") &&
        _canTransitionDisplay()
    );
  }

  function _isPopoverOpen(el) {
    if (!el || typeof el.matches !== "function") return false;
    try {
      return el.matches(":popover-open");
    } catch (_) {
      return false;
    }
  }

  function _showEl(el) {
    if (!el) return;
    if (typeof el.removeAttribute === "function") el.removeAttribute("data-closing");
    el.hidden = false;
  }

  function _hideEl(el) {
    if (!el || el.hidden) return;
    if (_canTransitionDisplay() || typeof el.getAnimations !== "function") {
      el.hidden = true;
      return;
    }
    el.setAttribute("data-closing", "");
    const finish = () => {
      if (el.hasAttribute("data-closing")) {
        el.removeAttribute("data-closing");
        el.hidden = true;
      }
    };
    try {
      const anims = el.getAnimations() || [];
      if (!anims.length) {
        finish();
        return;
      }
      Promise.race([
        Promise.allSettled(anims.map((a) => a.finished)),
        new Promise((r) => setTimeout(r, 320)),
      ]).then(finish);
    } catch (_) {
      finish();
    }
  }

  function _showTopLayer(el, { raiseAboveModal = false } = {}) {
    if (!el) return;
    if (typeof el.removeAttribute === "function") el.removeAttribute("data-closing");
    el.hidden = false;
    if (_supportsPopover(el)) {
      try {
        const isOpen = _isPopoverOpen(el);
        let openDialog = null;
        if (raiseAboveModal && typeof document.querySelectorAll === "function") {
          const openDialogs = Array.from(document.querySelectorAll("dialog[open]"));
          if (openDialogs.length === 1) {
            openDialog = openDialogs[0];
          } else if (openDialogs.length > 1) {
            // 多层原生 <dialog> 同开时按 _MODAL_IDS 优先级挑最上层（如 pathPickerDialog 叠在 dirWatchDialog 上）
            openDialog =
              _MODAL_IDS.map((id) => openDialogs.find((d) => d.id === id)).find(Boolean) ||
              openDialogs[openDialogs.length - 1];
          }
        }
        if (!openDialog) {
          _lastRaisedDialogMap.delete(el);
          if (!isOpen) el.showPopover();
        } else if (isOpen && _lastRaisedDialogMap.get(el) !== openDialog) {
          el.hidePopover();
          el.showPopover();
          _lastRaisedDialogMap.set(el, openDialog);
        } else if (!isOpen) {
          el.showPopover();
          _lastRaisedDialogMap.set(el, openDialog);
        }
      } catch (_) {}
    }
  }

  function _hideTopLayer(el) {
    if (!el) return;
    if (!_supportsPopover(el)) {
      _hideEl(el);
      return;
    }
    const finishClose = () => {
      if (typeof el.removeAttribute === "function") el.removeAttribute("data-closing");
      try {
        if (_isPopoverOpen(el) || typeof el.matches !== "function") {
          el.hidePopover();
        }
      } catch (_) {}
      el.hidden = true;
    };
    if (_supportsTopLayerExit() || typeof el.getAnimations !== "function") {
      finishClose();
      return;
    }
    if (typeof el.setAttribute === "function") el.setAttribute("data-closing", "");
    try {
      const anims = el.getAnimations({ subtree: true }) || [];
      if (!anims.length) {
        finishClose();
        return;
      }
      Promise.race([
        Promise.allSettled(anims.map((a) => a.finished)),
        new Promise((r) => setTimeout(r, 320)),
      ]).then(() => {
        if (typeof el.hasAttribute !== "function" || el.hasAttribute("data-closing")) {
          finishClose();
        }
      });
    } catch (_) {
      finishClose();
    }
  }

  function _isHiddenElem(el) {
    if (!el) return true;
    if (el.hidden) return true;
    if (typeof el.getAttribute === "function" && el.getAttribute("aria-hidden") === "true") return true;
    if (el.classList && (el.classList.contains("hidden") || el.classList.contains("ctx-skipped-hide") || el.classList.contains("snap-skeleton") || el.classList.contains("boot-skeleton"))) return true;
    if (el.style && el.style.display === "none") return true;
    if (typeof el.closest === "function") {
      if (
        el.closest(
          ".hidden, [hidden], [aria-hidden='true'], #bootSkeleton, .boot-skeleton, .snap-skeleton, #aiCursorLayer, #aiStopBar, #aiSpeedMenu, #aiLogPanel, #aiLogRecallBtn, .snap-folder-body.is-collapsed, .rd-smooth-box.is-collapsed, .settings-help-panel.is-collapsed"
        )
      ) {
        return true;
      }
      const collapsedPanel = el.closest("#toolPanel.collapsed");
      if (collapsedPanel) return true;
    }
    if (typeof window.getComputedStyle === "function") {
      try {
        const cs = window.getComputedStyle(el);
        if (cs && (cs.display === "none" || cs.visibility === "hidden")) {
          return true;
        }
        if (cs && cs.opacity === "0") {
          // 未置顶卡片的图钉按钮常态 opacity:0（悬停卡片才显现），所属卡片本身可见时允许暴露和点击
          if (el.classList && el.classList.contains("snap-pin")) {
            const card = typeof el.closest === "function" ? el.closest(".snap, .snap-item") : null;
            if (card && !_isHiddenElem(card)) {
              return false;
            }
          }
          return true;
        }
      } catch (_) {}
    }
    return false;
  }

  function _detectActiveModal() {
    for (const id of _MODAL_IDS) {
      const el = _byId(id);
      if (!el || _isHiddenElem(el)) continue;
      if (el.tagName === "DIALOG" && !el.open) continue;
      const titleEl = el.querySelector ? el.querySelector("h2, h3, .note-title, .settings-title, .safety-risk-title, .compare-sync-title, .pp-title, .v2-welcome-title") : null;
      return {
        el,
        id,
        title: titleEl ? String(titleEl.textContent || "").trim() : "",
      };
    }
    if (typeof document.querySelectorAll === "function") {
      for (const dlg of document.querySelectorAll("dialog[open], .overlay:not(.hidden)")) {
        if (!dlg || _isHiddenElem(dlg)) continue;
        const titleEl = dlg.querySelector ? dlg.querySelector("h2, h3, .note-title, .settings-title, .safety-risk-title, .compare-sync-title, .pp-title, .v2-welcome-title") : null;
        return {
          el: dlg,
          id: dlg.id || "",
          title: titleEl ? String(titleEl.textContent || "").trim() : "",
        };
      }
    }
    return null;
  }

  function _isInsideContainer(el, container) {
    if (!el || !container) return false;
    if (el === container) return true;
    if (typeof container.contains === "function") {
      try {
        if (container.contains(el)) return true;
      } catch (_) {}
    }
    let cur = el;
    while (cur) {
      if (cur === container) return true;
      cur = cur.parentElement;
    }
    return false;
  }

  function _isAiOverlayElem(el) {
    if (!el) return false;
    const layer = _byId("aiCursorLayer");
    const bar = _byId("aiStopBar");
    const speedMenu = _byId("aiSpeedMenu");
    const logPanel = _byId("aiLogPanel");
    const recallBtn = _byId("aiLogRecallBtn");
    if (
      (layer && _isInsideContainer(el, layer)) ||
      (bar && _isInsideContainer(el, bar)) ||
      (speedMenu && _isInsideContainer(el, speedMenu)) ||
      (logPanel && _isInsideContainer(el, logPanel)) ||
      (recallBtn && _isInsideContainer(el, recallBtn))
    ) {
      return true;
    }
    if (
      typeof el.closest === "function" &&
      el.closest("#aiCursorLayer, #aiStopBar, #aiSpeedMenu, #aiLogPanel, #aiLogRecallBtn")
    ) {
      return true;
    }
    return false;
  }

  /** 判断是否为新版自绘窗口标题栏及最小化/最大化/关闭等窗口控制元素（不对 AI 暴露且严禁误触）。 */
  function _isWindowChromeElem(el) {
    if (!el) return false;
    const id = String(el.id || "");
    if (
      id === "v2Titlebar" ||
      id === "v2TitlebarDrag" ||
      id === "v2WinMinBtn" ||
      id === "v2WinMaxBtn" ||
      id === "v2WinCloseBtn"
    ) {
      return true;
    }
    const bar = _byId("v2Titlebar");
    if (bar && _isInsideContainer(el, bar)) return true;
    if (typeof el.closest === "function" && el.closest("#v2Titlebar")) return true;
    return false;
  }

  function _elementArea(el) {
    if (!el || typeof el.closest !== "function") return "main";
    if (el.closest(".overlay, dialog")) return "dialog";
    if (el.closest("#sidebar")) return "sidebar";
    if (el.closest(".comparebar, #summaryBar, #treeSelectBar")) return "toolbar";
    if (el.closest("#searchPanel")) return "search";
    if (el.closest("#treeWrap, #v2MillerWrap")) return "tree";
    if (el.closest("#toolPanel")) return "toolpanel";
    return "main";
  }

  function _cleanInlineText(s) {
    return String(s || "").replace(/\s+/g, " ").trim();
  }

  function _cselectVisualEl(el) {
    if (!el) return el;
    if (
      typeof window !== "undefined" &&
      window.WsmcSelectEnhancer &&
      typeof window.WsmcSelectEnhancer.getVisualTarget === "function"
    ) {
      const mapped = window.WsmcSelectEnhancer.getVisualTarget(el);
      if (mapped) return mapped;
    }
    if (
      el.tagName === "SELECT" &&
      el.classList &&
      el.classList.contains("rd-cselect-native") &&
      el.nextElementSibling &&
      el.nextElementSibling.classList &&
      el.nextElementSibling.classList.contains("rd-cselect-btn")
    ) {
      return el.nextElementSibling;
    }
    return el;
  }

  function _cselectNativeEl(el) {
    if (!el) return null;
    if (
      typeof window !== "undefined" &&
      window.WsmcSelectEnhancer &&
      typeof window.WsmcSelectEnhancer.getNativeSelect === "function"
    ) {
      const mapped = window.WsmcSelectEnhancer.getNativeSelect(el);
      if (mapped) return mapped;
    }
    if (el.tagName === "SELECT") return el;
    if (el.classList && el.classList.contains("rd-cselect-btn")) {
      const prev = el.previousElementSibling;
      if (prev && prev.tagName === "SELECT") return prev;
      const fid = el.dataset && el.dataset.forSelect;
      if (fid) {
        const byId = _byId(fid);
        if (byId && byId.tagName === "SELECT") return byId;
      }
    }
    return null;
  }

  function _radioNativeEl(el) {
    if (!el) return null;
    if (el.tagName === "INPUT" && String(el.type || "").toLowerCase() === "radio") return el;
    if (
      el.classList &&
      (el.classList.contains("migrate-radio") || el.classList.contains("close-choice-item")) &&
      typeof el.querySelector === "function"
    ) {
      return el.querySelector('input[type="radio"]');
    }
    return null;
  }

  function _radioVisualEl(el) {
    if (!el) return el;
    if (el.tagName === "INPUT" && String(el.type || "").toLowerCase() === "radio" && typeof el.closest === "function") {
      const host = el.closest(".migrate-radio, .close-choice-item");
      if (host && !_isHiddenElem(host)) {
        const hr = typeof host.getBoundingClientRect === "function" ? host.getBoundingClientRect() : null;
        if (hr && hr.width > 1 && hr.height > 1) return host;
      }
    }
    return el;
  }

  function _elementLabel(el) {
    if (!el) return "";
    let raw = "";
    const nativeSel =
      el.classList && el.classList.contains("rd-cselect-btn") ? _cselectNativeEl(el) : null;
    const radioCtrl = _radioNativeEl(el);
    if (el.classList && el.classList.contains("node")) {
      const nameEl = el.querySelector ? el.querySelector(".node-name, .name") : null;
      const deltaEl = el.querySelector ? el.querySelector(".delta-val") : null;
      const name = nameEl ? _cleanInlineText(nameEl.textContent) : _cleanInlineText(el.dataset && el.dataset.path);
      const delta = deltaEl ? _cleanInlineText(deltaEl.textContent) : "";
      raw = delta ? `${name} (${delta})` : name;
    } else if (el.classList && el.classList.contains("v2-miller-item")) {
      const nameEl = el.querySelector ? el.querySelector(".v2-miller-item-name") : null;
      const valEl = el.querySelector ? el.querySelector(".v2-miller-item-val") : null;
      const name = nameEl ? _cleanInlineText(nameEl.textContent) : _cleanInlineText(el.innerText || el.textContent);
      const val = valEl ? _cleanInlineText(valEl.textContent) : "";
      raw = val ? `${name} (${val})` : name;
    } else if (el.classList && el.classList.contains("snap")) {
      const rootEl = el.querySelector ? el.querySelector(".snap-root-path") : null;
      const agoEl = el.querySelector ? el.querySelector(".snap-ago") : null;
      const noteEl = el.querySelector ? el.querySelector(".snap-note:not(.snap-note-empty)") : null;
      const parts = [
        rootEl ? _cleanInlineText(rootEl.textContent) : "",
        agoEl ? _cleanInlineText(agoEl.textContent) : "",
        noteEl ? _cleanInlineText(noteEl.textContent) : "",
      ].filter(Boolean);
      raw = parts.join(" · ") || _cleanInlineText((el.dataset && el.dataset.path) || "");
    } else if (el.classList && (el.classList.contains("migrate-radio") || el.classList.contains("close-choice-item")) && radioCtrl) {
      const titleEl = el.querySelector ? el.querySelector(".close-choice-title") : null;
      raw = titleEl ? _cleanInlineText(titleEl.textContent) : _cleanInlineText(el.innerText || el.textContent);
    } else if (el.tagName === "INPUT" || el.tagName === "TEXTAREA" || el.tagName === "SELECT" || nativeSel) {
      const src = nativeSel || el;
      let lblText = "";
      if (src.id && typeof document.querySelector === "function") {
        const lbl = document.querySelector(`label[for="${src.id}"]`);
        if (lbl) lblText = _cleanInlineText(lbl.textContent);
      }
      if (!lblText && typeof src.closest === "function") {
        const wrapLbl = src.closest("label");
        if (wrapLbl) lblText = _cleanInlineText(wrapLbl.textContent);
      }
      const cleanTitle = _cleanInlineText(src.title);
      const cleanPlaceholder = _cleanInlineText(src.placeholder);
      const cleanAria = _cleanInlineText(
        (typeof el.getAttribute === "function" ? el.getAttribute("aria-label") : "") ||
          (typeof src.getAttribute === "function" ? src.getAttribute("aria-label") : "")
      );
      const cleanBtnText = nativeSel ? _cleanInlineText(el.innerText || el.textContent) : "";
      raw = lblText || cleanAria || cleanTitle || cleanPlaceholder || cleanBtnText || _cleanInlineText(src.id);
    } else {
      const cleanInner = _cleanInlineText(el.innerText || el.textContent);
      const cleanTitle = _cleanInlineText(el.title);
      const rawAria = _cleanInlineText(typeof el.getAttribute === "function" ? el.getAttribute("aria-label") : "");
      const cleanAria = rawAria === "?" ? "" : rawAria;
      raw = cleanInner || cleanTitle || cleanAria || _cleanInlineText(el.value) || _cleanInlineText(el.id);
    }
    raw = _cleanInlineText(raw);
    return raw.length > 90 ? `${raw.slice(0, 87)}...` : raw;
  }

  function _elementRole(el) {
    if (!el) return "element";
    if (el.classList && el.classList.contains("snap-note")) return "snapshot-note";
    if (el.classList && el.classList.contains("snap-auto-tag")) return "snapshot-auto-tag";
    if (el.classList && el.classList.contains("dd-item")) return "snapshot-option";
    const explicit = typeof el.getAttribute === "function" ? el.getAttribute("role") : "";
    if (explicit) return explicit;
    const tag = String(el.tagName || "").toLowerCase();
    if (tag === "input") return `input-${el.type || "text"}`;
    if (el.classList && (el.classList.contains("migrate-radio") || el.classList.contains("close-choice-item")) && _radioNativeEl(el)) {
      return "radio";
    }
    if (el.classList && el.classList.contains("ctx-item")) return "menuitem";
    if (el.classList && el.classList.contains("snap-folder-toggle")) return "folder-toggle";
    if (el.classList && el.classList.contains("snap-folder-head")) return "folder-header";
    if (el.classList && el.classList.contains("snap-pin")) return "snapshot-pin";
    if (el.classList && el.classList.contains("pp-row")) {
      return el.dataset && el.dataset.isDir === "1" ? "directory-item" : "file-item";
    }
    if (el.classList && el.classList.contains("v2-miller-item")) return "tree-outline-item";
    if (el.classList && el.classList.contains("node")) return "tree-node";
    if (el.classList && (el.classList.contains("snap") || el.classList.contains("snap-item"))) return "snapshot-item";
    if (el.classList && el.classList.contains("pick")) return "snapshot-picker";
    if (el.classList && el.classList.contains("search-item")) return "search-item";
    if (el.classList && el.classList.contains("pending-item")) return "pending-item";
    return tag || "element";
  }

  function _collectPathPickerContext(modal) {
    if (!modal || modal.id !== "pathPickerDialog") return null;
    const pathInputEl = _byId("pathPickerPathInput");
    const selEl = _byId("pathPickerSelection");
    const errEl = _byId("pathPickerError");
    const nameSortBtn = _byId("pathPickerSortNameBtn");
    const timeSortBtn = _byId("pathPickerSortTimeBtn");
    const listEl = _byId("pathPickerList");

    let sort = "";
    for (const [key, btn] of [["name", nameSortBtn], ["mtime", timeSortBtn]]) {
      if (!btn || typeof btn.getAttribute !== "function") continue;
      const ariaSort = String(btn.getAttribute("aria-sort") || "");
      if (ariaSort === "ascending" || ariaSort === "descending") {
        sort = `${key}:${ariaSort}`;
        break;
      }
    }

    const notices = [];
    if (listEl && typeof listEl.querySelectorAll === "function") {
      for (const noteEl of listEl.querySelectorAll(".pp-row-meta-line, .pp-empty, .pp-trunc-note")) {
        if (notices.length >= 5) break;
        if (!noteEl || _isHiddenElem(noteEl)) continue;
        const txt = _cleanInlineText(noteEl.textContent);
        if (txt && !notices.includes(txt)) notices.push(txt);
      }
    }

    return {
      path_input: pathInputEl && pathInputEl.value !== undefined ? String(pathInputEl.value) : "",
      selection: selEl ? _cleanInlineText(selEl.textContent) : "",
      error: errEl && !_isHiddenElem(errEl) ? _cleanInlineText(errEl.textContent) : "",
      sort,
      notices,
    };
  }

  function _isInScrollViewport(el, rect) {
    const vw = Number(window.innerWidth || 1280);
    const vh = Number(window.innerHeight || 800);
    if (rect.bottom < -40 || rect.top > vh + 40 || rect.right < -40 || rect.left > vw + 40) {
      return false;
    }
    if (typeof el.closest !== "function") return true;
    const scroller = el.closest(
      "#treeWrap, #v2MillerLeft, #v2MillerRight, .v2-miller-body, #snapshotList, #searchList, #pendingList, #pathPickerList"
    );
    if (!scroller || typeof scroller.getBoundingClientRect !== "function") return true;
    const sr = scroller.getBoundingClientRect();
    if (sr.width <= 0 || sr.height <= 0) return true;
    return rect.bottom >= sr.top - 40 && rect.top <= sr.bottom + 40;
  }

  function collectSnapshot({ maxElements = 160 } = {}) {
    const cap = Math.max(10, Math.min(300, Number(maxElements) || 160));
    const modal = _detectActiveModal();
    const scope = (modal && modal.el) || document;
    const st = typeof state !== "undefined" ? state : {};
    const pend = typeof _pending !== "undefined" ? _pending : null;

    _refMap.clear();
    const elements = [];
    const seen = new Set();
    const sel =
      "button, a[href], input, select, textarea, [role='tab'], [role='menuitem'], [role='option'], " +
      "[role='radio'], [role='checkbox'], [role='switch'], " +
      ".ctx-item, .snap-folder-toggle, .snap-folder-head, .snap-note, .snap-pin, " +
      ".snap-auto-tag[data-run-id], .snap-auto-tag[data-schedule-run-id], .snap-auto-tag.is-clickable, .dd-item, " +
      ".migrate-radio, .close-choice-item, .pick, .snap, .snap-item, .v2-miller-item, .node, " +
      ".search-item, .pending-item, .show-more, [role='separator']";
    const candidates = typeof scope.querySelectorAll === "function" ? Array.from(scope.querySelectorAll(sel)) : [];
    let openCtxMenu = null;
    for (const menuId of ["ctxMenu", "folderCtxMenu"]) {
      const m = _byId(menuId);
      if (!m || _isHiddenElem(m)) continue;
      openCtxMenu = { id: menuId };
      if (scope !== document && typeof m.querySelectorAll === "function") {
        for (const mi of m.querySelectorAll(".ctx-item, [role='menuitem'], button")) {
          candidates.push(mi);
        }
      }
      break;
    }

    // 打开中的自定义下拉菜单或顶部基准/当前快照下拉挂在顶层，即使弹窗打开时也要纳入可检视候选
    if (typeof document.querySelectorAll === "function") {
      for (const cm of document.querySelectorAll(".rd-cselect-menu:not(.hidden)")) {
        if (!cm || _isHiddenElem(cm)) continue;
        for (const optBtn of cm.querySelectorAll(".rd-cselect-opt")) {
          candidates.push(optBtn);
        }
      }
    }
    const dropdownEl = _byId("dropdown");
    const dropdownOpen = Boolean(dropdownEl && !_isHiddenElem(dropdownEl));
    if (dropdownOpen && scope !== document && typeof dropdownEl.querySelectorAll === "function") {
      for (const ddi of dropdownEl.querySelectorAll(".dd-item, [role='option'], button")) {
        candidates.push(ddi);
      }
    }

    for (const rawEl of candidates) {
      if (elements.length >= cap) break;
      if (!rawEl) continue;
      // 折叠按钮与外层文件夹头同名歧义：存在内层 .snap-folder-toggle 时跳过外层 .snap-folder-head
      if (
        rawEl.classList &&
        rawEl.classList.contains("snap-folder-head") &&
        typeof rawEl.querySelector === "function" &&
        rawEl.querySelector(".snap-folder-toggle")
      ) {
        continue;
      }
      // 包裹 checkbox（非 radio）的 .migrate-radio 容器交给内部原生 checkbox 暴露，避免重复
      if (
        rawEl.classList &&
        (rawEl.classList.contains("migrate-radio") || rawEl.classList.contains("close-choice-item")) &&
        !_radioNativeEl(rawEl)
      ) {
        continue;
      }
      const el =
        rawEl.tagName === "INPUT" && String(rawEl.type || "").toLowerCase() === "radio"
          ? _radioVisualEl(rawEl)
          : rawEl;
      if (!el || seen.has(el)) continue;
      seen.add(el);
      if (el.tagName === "SELECT" && el.classList && el.classList.contains("rd-cselect-native")) {
        continue;
      }
      if (_isWindowChromeElem(el)) continue;
      if (_isHiddenElem(el)) continue;
      const rect = typeof el.getBoundingClientRect === "function" ? el.getBoundingClientRect() : null;
      if (!rect || rect.width <= 1 || rect.height <= 1) continue;
      if (!_isInScrollViewport(el, rect)) continue;

      const ref = `e${++_refSeq}`;
      _refMap.set(ref, el);

      const nativeSel =
        el.classList && el.classList.contains("rd-cselect-btn") ? _cselectNativeEl(el) : null;
      const radioNative = _radioNativeEl(el);
      const item = {
        ref,
        role: _elementRole(el),
        tag: nativeSel ? "select" : radioNative ? "input" : String(el.tagName || "").toLowerCase(),
        label: _elementLabel(el),
        area: _elementArea(el),
      };
      const effId = el.id || (nativeSel && nativeSel.id) || (radioNative && radioNative.id) || "";
      if (effId) item.id = effId;
      if (item.role === "separator" && typeof el.getAttribute === "function") {
        const ori = el.getAttribute("aria-orientation");
        if (ori) item.orientation = String(ori);
      }
      if (el.disabled || (nativeSel && nativeSel.disabled) || (radioNative && radioNative.disabled)) {
        item.disabled = true;
      }
      if (nativeSel) {
        if (nativeSel.value !== undefined && nativeSel.value !== "") {
          const val = String(nativeSel.value);
          item.value = val.length > 80 ? `${val.slice(0, 77)}...` : val;
        }
      } else if (radioNative) {
        item.checked = !!radioNative.checked;
        if (radioNative.name) item.name = String(radioNative.name);
        if (radioNative.value !== undefined && radioNative.value !== "") {
          item.value = String(radioNative.value);
        }
      } else if (el.tagName === "INPUT" || el.tagName === "TEXTAREA" || el.tagName === "SELECT") {
        if (el.type === "checkbox" || el.type === "radio") {
          item.checked = !!el.checked;
        } else if (el.value !== undefined && el.value !== "") {
          const val = String(el.value);
          item.value = val.length > 80 ? `${val.slice(0, 77)}...` : val;
        }
      }
      if (el.classList && el.classList.contains("node")) {
        item.path = (el.dataset && el.dataset.path) || "";
        item.dir = el.classList.contains("dir");
        if (el.classList.contains("expanded")) item.expanded = true;
        if (el.classList.contains("is-selected")) item.selected = true;
      } else if (el.classList && el.classList.contains("v2-miller-item")) {
        item.path = (el.dataset && el.dataset.path !== undefined) ? String(el.dataset.path) : "";
        item.dir = true;
        item.pane = "master";
        if (el.classList.contains("is-selected")) item.selected = true;
      } else if (el.classList && el.classList.contains("snap-folder-toggle")) {
        const folderHost = typeof el.closest === "function" ? el.closest(".snap-folder") : null;
        if (folderHost && folderHost.dataset) {
          item.folder = String(folderHost.dataset.folder || "");
        }
        const ariaExp = typeof el.getAttribute === "function" ? el.getAttribute("aria-expanded") : "";
        if (ariaExp === "true" || ariaExp === "false") {
          item.expanded = ariaExp === "true";
        } else if (folderHost && typeof folderHost.querySelector === "function") {
          const bodyEl = folderHost.querySelector(".snap-folder-body");
          item.expanded = Boolean(bodyEl && !bodyEl.classList.contains("is-collapsed"));
        }
      } else if (el.classList && (el.classList.contains("snap-note") || el.classList.contains("snap-pin") || el.classList.contains("snap-auto-tag"))) {
        const snapCard = typeof el.closest === "function" ? el.closest(".snap, .snap-item") : null;
        if (snapCard && snapCard.dataset && snapCard.dataset.path) {
          item.path = snapCard.dataset.path;
        }
        if (el.classList.contains("snap-pin")) {
          item.pinned = el.classList.contains("is-on") || (typeof el.getAttribute === "function" && el.getAttribute("aria-pressed") === "true");
        } else if (el.classList.contains("snap-auto-tag")) {
          const rawRunId =
            (el.dataset && (el.dataset.runId || el.dataset.scheduleRunId)) ||
            (typeof el.getAttribute === "function"
              ? el.getAttribute("data-run-id") || el.getAttribute("data-schedule-run-id")
              : "");
          const parsedRunId = Number(rawRunId);
          if (Number.isFinite(parsedRunId) && parsedRunId > 0) {
            item.run_id = parsedRunId;
          }
        } else {
          item.empty = el.classList.contains("snap-note-empty");
        }
      } else if (el.classList && el.classList.contains("dd-item")) {
        if (el.classList.contains("is-current-old") || el.classList.contains("is-current-new")) {
          item.selected = true;
        }
        if (el.classList.contains("is-incompatible") || el.classList.contains("is-incomparable")) {
          item.incompatible = true;
        }
      } else if (el.classList && el.classList.contains("pp-row")) {
        item.path = (el.dataset && el.dataset.path) || "";
        if (el.dataset && el.dataset.depth !== undefined && el.dataset.depth !== "") {
          item.depth = Number(el.dataset.depth) || 0;
        }
        const ariaExp = typeof el.getAttribute === "function" ? el.getAttribute("aria-expanded") : "";
        if (ariaExp === "true" || ariaExp === "false") {
          item.expanded = ariaExp === "true";
        }
        if (el.classList.contains("is-leaf-snap")) {
          item.leaf = true;
        }
      } else if (el.classList && (el.classList.contains("snap") || el.classList.contains("snap-item"))) {
        if (el.dataset && el.dataset.path) item.path = el.dataset.path;
        if (el.draggable === true) item.draggable = true;
        if (el.classList.contains("is-pinned")) item.pinned = true;
        if (el.classList.contains("is-incompatible") || el.classList.contains("is-incomparable")) {
          item.incompatible = true;
        }
        const folderHost = typeof el.closest === "function" ? el.closest(".snap-folder") : null;
        if (folderHost && folderHost.dataset) {
          item.folder = String(folderHost.dataset.folder || "");
        }
      } else if (el.dataset && el.dataset.path) {
        item.path = el.dataset.path;
      }
      if (typeof el.getAttribute === "function") {
        if (el.getAttribute("aria-selected") === "true") {
          item.selected = true;
        }
        const ariaChecked = el.getAttribute("aria-checked");
        if (item.checked === undefined && (ariaChecked === "true" || ariaChecked === "false")) {
          item.checked = ariaChecked === "true";
        }
        const ariaSort = el.getAttribute("aria-sort");
        if (ariaSort === "ascending" || ariaSort === "descending") {
          item.sort = ariaSort;
        }
      }
      if (_isProtectedControl(el)) {
        item.protected_confirm = true;
      }
      elements.push(item);
    }

    const searchWrap = _byId("treeSearchWrap");
    const searchInput = _byId("treeSearchInput");
    const linkListView = _byId("linkListView");
    const linkQueueView = _byId("linkQueueView");
    const linkHistoryView = _byId("linkHistoryView");
    let linkView = "";
    if (linkListView && !_isHiddenElem(linkListView)) linkView = "list";
    else if (linkQueueView && !_isHiddenElem(linkQueueView)) linkView = "queue";
    else if (linkHistoryView && !_isHiddenElem(linkHistoryView)) linkView = "history";

    const toasts = [];
    const stack = _byId("toastStack");
    if (stack && typeof stack.querySelectorAll === "function") {
      for (const node of stack.querySelectorAll(".toast")) {
        if (toasts.length >= 5) break;
        const txt = String(node.textContent || "").trim();
        if (txt) toasts.push(txt);
      }
    }

    const visibleRows = [];
    const millerWrap = _byId("v2MillerWrap");
    const isMillerActive = Boolean(millerWrap && !_isHiddenElem(millerWrap));
    let millerCurrentPath = "";
    const pMap = st._pathNodeMap;
    if (isMillerActive) {
      const mLeft = _byId("v2MillerLeft");
      const mRight = _byId("v2MillerRight");
      const headPathEl =
        mRight && typeof mRight.querySelector === "function" ? mRight.querySelector(".v2-miller-head-path") : null;
      millerCurrentPath = headPathEl ? _cleanInlineText(headPathEl.textContent) : "";
      if (mLeft && typeof mLeft.querySelectorAll === "function") {
        let leftCount = 0;
        for (const row of mLeft.querySelectorAll(".v2-miller-item")) {
          if (leftCount >= 30 || visibleRows.length >= 70) break;
          if (_isHiddenElem(row)) continue;
          const rect = typeof row.getBoundingClientRect === "function" ? row.getBoundingClientRect() : null;
          if (!rect || rect.width <= 0 || rect.height <= 0 || !_isInScrollViewport(row, rect)) continue;
          const rowPath = row.dataset && row.dataset.path !== undefined ? String(row.dataset.path) : "";
          const nameEl = typeof row.querySelector === "function" ? row.querySelector(".v2-miller-item-name") : null;
          const valEl = typeof row.querySelector === "function" ? row.querySelector(".v2-miller-item-val") : null;
          const entry = {
            pane: "master",
            path: rowPath,
            name: nameEl ? _cleanInlineText(nameEl.textContent) : "",
            val_text: valEl ? _cleanInlineText(valEl.textContent) : "",
            dir: true,
            expanded: false,
            selected: row.classList.contains("is-selected"),
          };
          const meta = pMap && rowPath ? pMap[String(rowPath).replace(/\//g, "\\").toLowerCase()] : null;
          if (meta) {
            entry.delta = Number(meta.delta || 0);
            entry.new_size = Number(meta.new_size || 0);
          }
          visibleRows.push(entry);
          leftCount += 1;
        }
      }
      if (mRight && typeof mRight.querySelectorAll === "function") {
        for (const row of mRight.querySelectorAll(".node")) {
          if (visibleRows.length >= 70) break;
          if (_isHiddenElem(row)) continue;
          const rect = typeof row.getBoundingClientRect === "function" ? row.getBoundingClientRect() : null;
          if (!rect || rect.width <= 0 || rect.height <= 0 || !_isInScrollViewport(row, rect)) continue;
          const rowPath = (row.dataset && row.dataset.path) || "";
          const nameEl = typeof row.querySelector === "function" ? row.querySelector(".node-name, .name") : null;
          const valEl = typeof row.querySelector === "function" ? row.querySelector(".delta-val") : null;
          const entry = {
            pane: "detail",
            path: rowPath,
            name: nameEl ? _cleanInlineText(nameEl.textContent) : "",
            val_text: valEl ? _cleanInlineText(valEl.textContent) : "",
            dir: row.classList.contains("dir"),
            expanded: row.classList.contains("expanded"),
            selected: row.classList.contains("is-selected"),
          };
          const meta = pMap && rowPath ? pMap[String(rowPath).replace(/\//g, "\\").toLowerCase()] : null;
          if (meta) {
            entry.delta = Number(meta.delta || 0);
            entry.new_size = Number(meta.new_size || 0);
          }
          visibleRows.push(entry);
        }
      }
    } else {
      const tree = _byId("tree");
      if (tree && typeof tree.querySelectorAll === "function") {
        for (const row of tree.querySelectorAll(".node")) {
          if (visibleRows.length >= 50) break;
          if (_isHiddenElem(row)) continue;
          const rect = typeof row.getBoundingClientRect === "function" ? row.getBoundingClientRect() : null;
          if (!rect || rect.width <= 0 || rect.height <= 0 || !_isInScrollViewport(row, rect)) continue;
          const rowPath = (row.dataset && row.dataset.path) || "";
          const nameEl = typeof row.querySelector === "function" ? row.querySelector(".node-name, .name") : null;
          const valEl = typeof row.querySelector === "function" ? row.querySelector(".delta-val") : null;
          const entry = {
            path: rowPath,
            dir: row.classList.contains("dir"),
            expanded: row.classList.contains("expanded"),
            selected: row.classList.contains("is-selected"),
          };
          if (nameEl) entry.name = _cleanInlineText(nameEl.textContent);
          if (valEl) entry.val_text = _cleanInlineText(valEl.textContent);
          const meta = pMap && rowPath ? pMap[String(rowPath).replace(/\//g, "\\").toLowerCase()] : null;
          if (meta) {
            entry.delta = Number(meta.delta || 0);
            entry.new_size = Number(meta.new_size || 0);
          }
          visibleRows.push(entry);
        }
      }
    }

    const selectedNodes = st.treeSelected ? Object.values(st.treeSelected) : [];
    const expandedPaths = st._openPaths ? Object.keys(st._openPaths).slice(0, 40) : [];
    const pathPickerCtx = _collectPathPickerContext(modal);
    const contextObj = {
      lang: typeof LANG === "string" ? LANG : "zh",
      theme: document.documentElement ? (document.documentElement.getAttribute("data-theme") || "light") : "light",
      ai_gui_allow_danger: _isGuiDangerAllowed(),
      window_size: {
        width: Number(window.innerWidth || 0),
        height: Number(window.innerHeight || 0),
      },
      active_modal: modal ? { id: modal.id, title: modal.title } : null,
      context_menu: openCtxMenu ? { id: openCtxMenu.id } : null,
      compare: {
        compared: !!st.compared,
        mode: st.treeMode || "compare",
        root: st.compareRoot || "",
        old_path: st.oldPath || "",
        new_path: st.newPath || "",
        sort: typeof currentTreeSort === "function" ? currentTreeSort() : st.sort || "delta-desc",
        filter: st.filter || "all",
        filter_time: st.filterTime || "",
        filter_delta: st.filterDeltaVal ? `${st.filterDeltaOp || "gt"} ${st.filterDeltaVal}${st.filterDeltaUnit || "MB"}` : "",
        search_open: !!(searchWrap && searchWrap.classList && searchWrap.classList.contains("is-open")),
        search_query: searchInput ? String(searchInput.value || "") : "",
      },
      tool_panel: {
        open: typeof isToolOpen === "function" ? isToolOpen() : false,
        tab: typeof _toolPanel !== "undefined" ? _toolPanel.tab : "",
        link_view: linkView,
      },
      toasts,
    };
    if (pathPickerCtx) {
      contextObj.path_picker = pathPickerCtx;
    }

    return {
      context: contextObj,
      focus: {
        expanded_paths: expandedPaths,
        selected_tree_paths: selectedNodes.map((n) => n && n.path).filter(Boolean).slice(0, 40),
        tree_multi_select: !!st.treeMultiSelect,
        pending_delete: pend
          ? {
              count: Array.isArray(pend.items) ? pend.items.length : 0,
              permanent: !!pend.permanent,
              executing: !!pend.executing,
              items: (Array.isArray(pend.items) ? pend.items : []).slice(0, 30).map((it) => ({
                root: it.root,
                rel: it.rel,
                size: it.size,
                delta: it.delta,
                is_dir: !!it.isDir,
              })),
            }
          : { count: 0, permanent: false, executing: false, items: [] },
        visible_tree_rows: visibleRows,
        ...(isMillerActive ? { tree_style: "columns", miller_current_path: millerCurrentPath } : {}),
      },
      elements,
      element_count: elements.length,
    };
  }

  function _isGuiDangerAllowed() {
    try {
      if (typeof state === "object" && state && state._settings && state._settings.ai_gui_allow_danger === true) {
        return true;
      }
    } catch (_) {}
    if (typeof window !== "undefined" && window.state && window.state._settings && window.state._settings.ai_gui_allow_danger === true) {
      return true;
    }
    return false;
  }

  function _isProtectedControl(el, _depth = 0) {
    if (!el || _depth > 3) return false;
    if (_isWindowChromeElem(el)) return true;
    if (el.id && _ALWAYS_PROTECTED_CONTROL_IDS.has(el.id)) return true;
    if (el.classList && el.classList.contains("rd-cselect-btn")) {
      const nativeSel = _cselectNativeEl(el);
      if (nativeSel && nativeSel !== el && _isProtectedControl(nativeSel, _depth + 1)) {
        return true;
      }
    }
    if (el.classList && el.classList.contains("rd-num-btn") && typeof el.closest === "function") {
      const wrap = el.closest(".rd-num-wrap");
      const nativeNum = wrap && typeof wrap.querySelector === "function" ? wrap.querySelector("input") : null;
      if (nativeNum && nativeNum !== el && _isProtectedControl(nativeNum, _depth + 1)) {
        return true;
      }
    }
    const canClosest = typeof el.closest === "function";
    if (canClosest) {
      // 防止通过 <button> 内部子元素（span/svg）或 <label for="..."> 间接切换安全/高危开关
      const hostCtrl = el.closest("button, input, select, textarea");
      if (hostCtrl && hostCtrl !== el && _isProtectedControl(hostCtrl, _depth + 1)) {
        return true;
      }
      const lbl = el.closest("label");
      if (lbl) {
        if (lbl.closest("#safetyRiskDialog")) return true;
        const forId =
          (lbl.htmlFor && String(lbl.htmlFor).trim()) ||
          (typeof lbl.getAttribute === "function" && String(lbl.getAttribute("for") || "").trim()) ||
          "";
        if (forId) {
          const targetCtrl = _byId(forId);
          if (targetCtrl && _isProtectedControl(targetCtrl, _depth + 1)) return true;
        }
        if (typeof lbl.querySelectorAll === "function") {
          for (const inner of lbl.querySelectorAll("input, select, textarea, button")) {
            if (_isProtectedControl(inner, _depth + 1)) return true;
          }
        }
      }
      if (el.closest("#safetyRiskDialog")) {
        const tag = String(el.tagName || "").toUpperCase();
        if (
          (tag === "BUTTON" || tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA" || tag === "LABEL") &&
          !el.classList.contains("settings-close")
        ) {
          return true;
        }
      }
    }
    if (_isGuiDangerAllowed()) return false;
    if (el.id && _DANGER_PROTECTED_CONTROL_IDS.has(el.id)) return true;
    if (!canClosest) return false;
    const dangerOverlay = el.closest(
      "#confirmOverlay, #uninstallOverlay, #uninstallDoneOverlay, #migrateAskOverlay, #taskConfirmOverlay, #closeChoiceOverlay"
    );
    if (dangerOverlay) {
      const tag = String(el.tagName || "").toUpperCase();
      if (tag === "INPUT") return true;
      if (tag === "BUTTON") {
        if (el.classList.contains("btn-danger") || el.classList.contains("btn-primary")) return true;
        const idLow = String(el.id || "").toLowerCase();
        if (idLow.includes("confirm") || idLow.includes("ok") || idLow.includes("continue") || idLow.includes("force")) {
          return true;
        }
      }
    }
    return false;
  }

  function _clearCursorFadeTimers() {
    if (_idleDimTimer) {
      clearTimeout(_idleDimTimer);
      _idleDimTimer = 0;
    }
    if (_idleHideTimer) {
      clearTimeout(_idleHideTimer);
      _idleHideTimer = 0;
    }
  }

  function _clearIdleTimers() {
    _clearCursorFadeTimers();
    if (_thinkingFallbackTimer) {
      clearTimeout(_thinkingFallbackTimer);
      _thinkingFallbackTimer = 0;
    }
  }

  function _setCursorIdleStyle(idle) {
    const cursor = _byId("aiCursor");
    const hl = _byId("aiTargetHighlight");
    const bar = _byId("aiStopBar");
    if (cursor && !cursor.hidden) cursor.classList.toggle("is-idle", !!idle);
    if (hl && !hl.hidden) hl.classList.toggle("is-idle", !!idle);
    if (bar && _barMode !== "hidden") bar.classList.toggle("is-idle", !!idle);
  }

  function _hitRect(el, x, y, pad = 4) {
    if (!el || el.hidden || typeof el.getBoundingClientRect !== "function") return false;
    const r = el.getBoundingClientRect();
    if (!r || r.width <= 0 || r.height <= 0) return false;
    return x >= r.left - pad && x <= r.right + pad && y >= r.top - pad && y <= r.bottom + pad;
  }

  function _isPointOverAiCursor(x, y) {
    if (!_cursorVisible || !Number.isFinite(x) || !Number.isFinite(y)) return false;
    const cursor = _byId("aiCursor");
    const bubble = _byId("aiCursorBubble");
    if (!cursor || cursor.hidden) return false;
    return _hitRect(cursor, x, y, 4) || _hitRect(bubble, x, y, 4);
  }

  function _isPointOverStopBar(x, y) {
    if (!Number.isFinite(x) || !Number.isFinite(y)) return false;
    if (_logPanelOpen && _hitRect(_byId("aiLogPanel"), x, y, 4)) return true;
    if (_barMode === "hidden") return false;
    return _hitRect(_byId("aiStopBar"), x, y, 2) || (_speedMenuOpen && _hitRect(_byId("aiSpeedMenu"), x, y, 4));
  }

  function _currentSpeed() {
    return _SPEED_MODES[_speedIndex] || _SPEED_MODES[1] || _SPEED_MODES[0];
  }

  function _effectiveWaitMs(ms) {
    const raw = Math.max(0, Number(ms) || 0);
    if (!raw) return 0;
    return Math.max(1, Math.round(raw * _currentSpeed().factor));
  }

  function _isManualFrozen() {
    return Boolean(_paused || _reviewIndex >= 0);
  }

  function _isPlaybackFrozen() {
    return Boolean(_paused || _hoverPaused || _reviewIndex >= 0);
  }

  function _isStepCountdownFrozen() {
    return _isPlaybackFrozen();
  }

  function _resolvePendingIncomingWaiter(reason) {
    const w = _pendingIncomingWaiter;
    if (!w) return false;
    _pendingIncomingWaiter = null;
    if (w.timer) {
      clearTimeout(w.timer);
      w.timer = 0;
    }
    try {
      w.resolve(reason);
    } catch (_) {}
    return true;
  }

  function _notifyPauseListeners() {
    _syncPlayerUi();
    if (_activeRun && typeof _activeRun.syncHandbackTimer === "function") {
      _activeRun.syncHandbackTimer();
    }
    if (!_isManualFrozen() && _pendingIncomingWaiter) {
      _resolvePendingIncomingWaiter("resumed");
    }
    for (const cb of Array.from(_pauseWatchdogCallbacks)) {
      try {
        cb();
      } catch (_) {}
    }
    if (!_isPlaybackFrozen()) {
      for (const fn of Array.from(_pauseWaiters)) {
        try {
          fn();
        } catch (_) {}
      }
      _pauseWaiters.clear();
    }
  }

  function _triggerSkipStepWait() {
    for (const fn of Array.from(_skipWaiters)) {
      try {
        fn();
      } catch (_) {}
    }
    _skipWaiters.clear();
  }

  function _updateStepProgressBar(ratio) {
    const wrap = _byId("aiStepProgress");
    const fill = _byId("aiStepProgressFill");
    if (!wrap || !fill) return;
    if (ratio == null || ratio <= 0) {
      wrap.classList.add("hidden");
      fill.style.transform = "scaleX(0)";
      return;
    }
    const clamped = Math.max(0, Math.min(1, Number(ratio) || 0));
    wrap.classList.remove("hidden");
    fill.style.transform = `scaleX(${clamped.toFixed(4)})`;
  }

  function _syncHoverPause() {
    const barHoverActive = Boolean(_barHovered && !_barDragging && !_barResizing && !_ignoreBarHoverUntilLeave);
    const want = Boolean(
      ((_activeRun || _localTailRunning || _replaySession) && (_cursorHovered || barHoverActive))
    );
    if (want === _hoverPaused) return;
    _hoverPaused = want;
    _notifyPauseListeners();
  }

  function _startCursorFadeTimers() {
    _clearCursorFadeTimers();
    if (!_cursorVisible || _activeRun || _localTailRunning || _cursorHovered || _reviewIndex >= 0 || _paused) {
      return;
    }
    _idleDimTimer = setTimeout(() => {
      _setCursorIdleStyle(true);
    }, _IDLE_DIM_MS);

    _idleHideTimer = setTimeout(() => {
      hideCursor();
    }, _IDLE_CURSOR_HIDE_MS);
  }

  function _setCursorHovered(hovered) {
    const next = !!hovered;
    if (next !== _cursorHovered) {
      _cursorHovered = next;
    }
    _syncHoverPause();
    if (!_cursorVisible || _activeRun || _localTailRunning || _reviewIndex >= 0 || _paused) return;
    if (_cursorHovered) {
      _clearCursorFadeTimers();
      _setCursorIdleStyle(false);
    } else {
      _startCursorFadeTimers();
    }
  }

  function _setBarHovered(hovered) {
    const next = !!hovered;
    if (!next) _ignoreBarHoverUntilLeave = false;
    if (next === _barHovered) return;
    _barHovered = next;
    _syncHoverPause();
  }

  /** 计算把 #aiStopText 缩成 0px 时，播控条容纳其余可见固定控件所需的最小宽度。 */
  function _calcStopBarMinWidth(bar) {
    if (!bar) return 180;
    let fixedWidth = 0;
    let flowCount = 0;
    const children = bar.children || [];
    const barCs =
      typeof window !== "undefined" && typeof window.getComputedStyle === "function"
        ? window.getComputedStyle(bar)
        : null;
    const numPx = (v, fallback) => {
      const n = parseFloat(v);
      return Number.isFinite(n) ? n : fallback;
    };
    for (const ch of children) {
      if (!ch || ch.hidden) continue;
      const cid = String(ch.id || "");
      if (cid === "aiStepProgress" || cid === "aiStopStepProgress") continue;
      if (ch.classList && ch.classList.contains("ai-stop-resize-handle")) continue;
      const isText = cid === "aiStopText";
      const chHidden = Boolean(ch.classList && ch.classList.contains("hidden"));
      if (!isText && chHidden) continue;
      if (typeof window !== "undefined" && typeof window.getComputedStyle === "function") {
        try {
          const chCs = window.getComputedStyle(ch);
          if (chCs && chCs.display === "none") continue;
        } catch (_) {}
      }
      flowCount += 1;
      if (isText) continue;
      const cr = typeof ch.getBoundingClientRect === "function" ? ch.getBoundingClientRect() : null;
      if (cr && cr.width > 0) fixedWidth += cr.width;
    }
    const padX = barCs ? numPx(barCs.paddingLeft, 12) + numPx(barCs.paddingRight, 12) : 24;
    const borderX = barCs ? numPx(barCs.borderLeftWidth, 1) + numPx(barCs.borderRightWidth, 1) : 2;
    const gap = barCs ? numPx(barCs.columnGap || barCs.gap, 6) : 6;
    if (fixedWidth > 0) {
      return Math.max(120, Math.ceil(fixedWidth + Math.max(0, flowCount - 1) * gap + padX + borderX));
    }
    const br = typeof bar.getBoundingClientRect === "function" ? bar.getBoundingClientRect() : null;
    const txt = _byId("aiStopText");
    const tr = txt && typeof txt.getBoundingClientRect === "function" ? txt.getBoundingClientRect() : null;
    if (br && br.width > 0 && tr && tr.width > 0) {
      return Math.max(120, Math.ceil(br.width - tr.width));
    }
    return 180;
  }

  function _syncStopBarMinUi() {
    const bar = _byId("aiStopBar");
    const minBtn = _byId("aiMinBtn");
    if (bar && bar.classList) {
      bar.classList.toggle("is-minimized", !!_barMinimized);
    }
    if (!minBtn) return;
    const minIco = minBtn.querySelector ? minBtn.querySelector(".ai-ico-min") : null;
    const expIco = minBtn.querySelector ? minBtn.querySelector(".ai-ico-expand") : null;
    if (minIco && minIco.classList) minIco.classList.toggle("hidden", !!_barMinimized);
    if (expIco && expIco.classList) expIco.classList.toggle("hidden", !_barMinimized);
    const tip = _t(_barMinimized ? "aiControlExpandTitle" : "aiControlMinimizeTitle");
    if (tip) {
      minBtn.title = tip;
      if (typeof minBtn.setAttribute === "function") {
        minBtn.setAttribute("aria-label", tip);
      }
    }
    if (typeof minBtn.setAttribute === "function") {
      minBtn.setAttribute("aria-pressed", _barMinimized ? "true" : "false");
    }
  }

  function _setStopBarMinimized(on) {
    const next = !!on;
    const bar = _byId("aiStopBar");
    _barMinimized = next;
    if (next) _closeSpeedMenu();
    _syncStopBarMinUi();
    if (bar && bar.style) {
      if (next) {
        bar.style.width = "";
      } else if (_barCustomWidth > 0) {
        bar.style.width = `${Math.round(_barCustomWidth)}px`;
      }
    }
    if (bar && !bar.hidden) {
      _clampStopBarBounds(bar);
    }
    _syncStopBarBottomSignal();
  }

  /** 将播控条自定义宽度与位置统一钳制在当前视口边界内。 */
  function _clampStopBarBounds(bar) {
    if (!bar || bar.hidden || !bar.style) return;
    const vw = Number(window.innerWidth || 1280);
    const vh = Number(window.innerHeight || 800);
    if (_barMinimized) {
      bar.style.width = "";
    } else {
      const minW = Math.min(_calcStopBarMinWidth(bar), Math.max(120, vw - 16));
      const maxW = Math.max(minW, vw - 16);
      if (_barCustomWidth > 0) {
        const clampedW = Math.max(minW, Math.min(maxW, Math.round(_barCustomWidth)));
        bar.style.width = `${clampedW}px`;
      }
    }
    if (!_barHasCustomPos) return;
    const styledW = parseFloat(bar.style.width);
    const br = typeof bar.getBoundingClientRect === "function" ? bar.getBoundingClientRect() : null;
    const curW =
      Number.isFinite(styledW) && styledW > 0
        ? styledW
        : br && br.width > 0
          ? br.width
          : Math.min(520, vw - 24);
    const curH = br && br.height > 0 ? br.height : 38;
    const curLeft = parseFloat(bar.style.left);
    if (Number.isFinite(curLeft)) {
      const clampedLeft = Math.max(8, Math.min(Math.max(8, vw - curW - 8), Math.round(curLeft)));
      bar.style.left = `${clampedLeft}px`;
    }
    const curTop = parseFloat(bar.style.top);
    if (Number.isFinite(curTop)) {
      const clampedTop = Math.max(8, Math.min(Math.max(8, vh - curH - 8), Math.round(curTop)));
      bar.style.top = `${clampedTop}px`;
    }
    _syncStopBarBottomSignal();
  }

  /** 同步底部 AI 播控条与 Toast 避让信号（仅当播控条可见且位于视口底部安全区时生效）。 */
  function _syncStopBarBottomSignal() {
    const root = typeof document !== "undefined" ? document.documentElement : null;
    if (!root) return;
    const clearSignal = () => {
      if (typeof root.removeAttribute === "function") root.removeAttribute("data-ai-bar-bottom");
      if (root.style && typeof root.style.removeProperty === "function") {
        root.style.removeProperty("--ai-bar-safe-bottom");
      }
    };
    const bar = _byId("aiStopBar");
    if (!bar || bar.hidden || _barMode === "hidden" || (bar.classList && bar.classList.contains("hidden")) || (_barMinimized && !_barHasCustomPos)) {
      clearSignal();
      return;
    }
    const vh = Number((typeof window !== "undefined" && window.innerHeight) || 800);
    const rect = typeof bar.getBoundingClientRect === "function" ? bar.getBoundingClientRect() : null;
    let inBottomZone = false;
    let safePx = 68;
    if (rect && Number.isFinite(rect.top) && Number.isFinite(rect.bottom) && rect.height > 0) {
      const distFromBottom = vh - rect.bottom;
      if (!_barHasCustomPos || (distFromBottom <= 140 && rect.top >= vh * 0.45)) {
        inBottomZone = true;
        safePx = Math.max(48, Math.min(Math.round(vh * 0.45), Math.ceil(vh - rect.top)));
      }
    } else if (!_barHasCustomPos) {
      inBottomZone = true;
      safePx = 68;
    } else {
      const styledTop = parseFloat(bar.style && bar.style.top);
      if (Number.isFinite(styledTop) && vh - (styledTop + 42) <= 140 && styledTop >= vh * 0.45) {
        inBottomZone = true;
        safePx = Math.max(48, Math.min(Math.round(vh * 0.45), Math.ceil(vh - styledTop)));
      }
    }
    if (!inBottomZone) {
      clearSignal();
      return;
    }
    if (typeof root.setAttribute === "function") {
      root.setAttribute("data-ai-bar-bottom", "1");
    }
    if (root.style && typeof root.style.setProperty === "function") {
      root.style.setProperty("--ai-bar-safe-bottom", `${safePx}px`);
    }
  }

  function _resetStopBarPosition(bar) {
    if (!bar || !bar.style) return;
    bar.style.left = "";
    bar.style.top = "";
    bar.style.bottom = "";
    bar.style.right = "";
    bar.style.translate = "";
    _barHasCustomPos = false;
    if (bar.classList) bar.classList.remove("is-dragging", "is-resizing", "is-positioned");
  }

  function _formatClockTime(ts) {
    const d = new Date(Number(ts) || Date.now());
    const p = (n) => String(n).padStart(2, "0");
    return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  }

  function _activeGroup() {
    return _logGroups.length ? _logGroups[_logGroups.length - 1] : null;
  }

  function _ensureActiveGroup() {
    const cur = _activeGroup();
    const now = Date.now();
    const expired = _lastActFinishedAt > 0 && now - _lastActFinishedAt > _GROUP_GAP_MS;
    if (cur && !_roundClosed && !expired) {
      return cur;
    }
    for (const g of _logGroups) {
      g.collapsed = true;
    }
    const group = {
      id: ++_roundSeq,
      index: _logGroups.length + 1,
      startedAt: now,
      status: "running",
      summary: "",
      collapsed: false,
      presented: false,
      entries: [],
    };
    _logGroups.push(group);
    while (_logGroups.length > _MAX_LOG_GROUPS) {
      const removed = _logGroups.shift();
      if (removed && removed.entries.length) {
        for (let i = _flatEntries.length - 1; i >= 0; i -= 1) {
          if (_flatEntries[i].roundId === removed.id) {
            _flatEntries.splice(i, 1);
          }
        }
        if (_reviewIndex >= _flatEntries.length) {
          _reviewIndex = _flatEntries.length - 1;
        }
      }
      _logGroups.forEach((g, idx) => {
        g.index = idx + 1;
      });
    }
    _roundClosed = false;
    return group;
  }

  function _closeActiveGroup(status, summary) {
    const cur = _activeGroup();
    if (cur) {
      if (status) cur.status = status;
      if (summary) cur.summary = String(summary);
    }
    _roundClosed = true;
    _lastActFinishedAt = Date.now();
    _renderLogPanel();
    _syncPlayerUi();
  }

  function _describeElementContext(el, modal) {
    if (modal && modal.id === "settingsOverlay") {
      const activeTab =
        modal.el && typeof modal.el.querySelector === "function"
          ? modal.el.querySelector(".settings-tab.active[data-settings-tab]")
          : null;
      const tabId = activeTab && typeof activeTab.getAttribute === "function" ? activeTab.getAttribute("data-settings-tab") || "" : "";
      const tabLabel = activeTab ? String(activeTab.textContent || "").trim() : "";
      const base = modal.title || _t("settings");
      return {
        label: tabLabel ? `${base} · ${tabLabel}` : base,
        modalId: "settingsOverlay",
        settingsTab: tabId,
        toolTab: "",
      };
    }
    if (modal && modal.id === "scheduleOverlay") {
      const activeTab =
        modal.el && typeof modal.el.querySelector === "function"
          ? modal.el.querySelector("[role='tab'][aria-selected='true'], .sched-tab.active, .dw-tab.active")
          : null;
      const tabLabel = activeTab ? String(activeTab.textContent || "").trim() : "";
      const base = modal.title || _t("schedListTitle");
      return {
        label: tabLabel ? `${base} · ${tabLabel}` : base,
        modalId: "scheduleOverlay",
        settingsTab: "",
        toolTab: "",
      };
    }
    if (modal && modal.id) {
      return {
        label: modal.title || modal.id || _t("aiCtxDialog"),
        modalId: modal.id,
        settingsTab: "",
        toolTab: "",
      };
    }
    const area = el ? _elementArea(el) : "main";
    if (area === "toolpanel") {
      const panel = _byId("toolPanel");
      const activeTab =
        panel && typeof panel.querySelector === "function"
          ? panel.querySelector(".tool-tab.active[data-tool-tab]")
          : null;
      const tabId = activeTab && typeof activeTab.getAttribute === "function" ? activeTab.getAttribute("data-tool-tab") || "" : "";
      const tabLabel = activeTab ? String(activeTab.textContent || "").trim() : "";
      const base = _t("aiCtxToolPanel");
      return {
        label: tabLabel ? `${base} · ${tabLabel}` : base,
        modalId: "",
        settingsTab: "",
        toolTab: tabId,
      };
    }
    const map = {
      tree: _t("aiCtxTree"),
      toolbar: _t("aiCtxToolbar"),
      sidebar: _t("aiCtxSidebar"),
      search: _t("aiCtxSearch"),
      dialog: _t("aiCtxDialog"),
      main: _t("aiCtxMain"),
    };
    return {
      label: map[area] || _t("aiCtxMain"),
      modalId: "",
      settingsTab: "",
      toolTab: "",
    };
  }

  function _captureControlState(el) {
    if (!el) return null;
    const nativeSel =
      el.classList && el.classList.contains("rd-cselect-btn") ? _cselectNativeEl(el) : null;
    const radioCtrl = _radioNativeEl(el);
    const src = nativeSel || radioCtrl || el;
    const tag = String(src.tagName || "").toUpperCase();
    const type = String(src.type || "").toLowerCase();
    return {
      tag,
      type,
      checked: typeof src.checked === "boolean" ? !!src.checked : null,
      value: src.value !== undefined ? String(src.value) : null,
      expanded: !!(el.classList && (el.classList.contains("expanded") || el.classList.contains("is-open"))),
      selected: !!(el.classList && el.classList.contains("is-selected")),
      ariaPressed: typeof el.getAttribute === "function" ? el.getAttribute("aria-pressed") : null,
    };
  }

  function _verbLabel(verbKey) {
    const keys = {
      point: "aiLogVerbPoint",
      click: "aiLogVerbClick",
      right_click: "aiLogVerbRightClick",
      input: "aiLogVerbInput",
      scroll: "aiLogVerbScroll",
      drag: "aiLogVerbDrag",
      confirm: "aiLogVerbConfirm",
      failed: "aiLogVerbFailed",
    };
    return _t(keys[verbKey] || "aiLogVerbPoint");
  }

  function _formatChangeSummary(act, before, el, step, res) {
    if (res && res.requires_user_confirm) {
      return { verbKey: "confirm", changeText: _t("aiChangeConfirmBlocked"), isStateChange: true };
    }
    if (!res || res.ok === false) {
      return {
        verbKey: "failed",
        changeText: String((res && res.error) || "step_failed"),
        isStateChange: true,
      };
    }
    if (act === "point") {
      return { verbKey: "point", changeText: "", isStateChange: false };
    }
    if (act === "right_click") {
      return { verbKey: "right_click", changeText: "", isStateChange: true };
    }
    if (act === "scroll") {
      return {
        verbKey: "scroll",
        changeText: _t("aiChangeScroll", Number(step.delta_y || 240)),
        isStateChange: false,
      };
    }
    if (act === "drag") {
      return {
        verbKey: "drag",
        changeText: _t("aiChangeDrag", Number(res.dx || 0), Number(res.dy || 0)),
        isStateChange: true,
      };
    }
    if (act === "click") {
      if (step.add_pending) {
        return { verbKey: "click", changeText: _t("aiChangePendingAdded"), isStateChange: true };
      }
      const radioNow = _radioNativeEl(el) || el;
      if (radioNow && before && (before.type === "checkbox" || before.type === "radio") && typeof radioNow.checked === "boolean" && radioNow.checked !== before.checked) {
        return {
          verbKey: "click",
          changeText: radioNow.checked ? _t("aiChangeCheckedOn") : _t("aiChangeCheckedOff"),
          isStateChange: true,
        };
      }
      if (el && before && el.classList && el.classList.contains("dir")) {
        const nowExpanded = el.classList.contains("expanded");
        if (nowExpanded !== before.expanded) {
          return {
            verbKey: "click",
            changeText: nowExpanded ? _t("aiChangeExpanded") : _t("aiChangeCollapsed"),
            isStateChange: true,
          };
        }
      }
      return { verbKey: "click", changeText: "", isStateChange: true };
    }
    if (act === "input") {
      const radioNow = _radioNativeEl(el) || el;
      if (radioNow && (radioNow.type === "checkbox" || radioNow.type === "radio")) {
        return {
          verbKey: "input",
          changeText: radioNow.checked ? _t("aiChangeCheckedOn") : _t("aiChangeCheckedOff"),
          isStateChange: true,
        };
      }
      const rawVal = res.text != null ? String(res.text) : String(step.text || "");
      const clipped = rawVal.length > 40 ? `${rawVal.slice(0, 37)}...` : rawVal;
      return { verbKey: "input", changeText: _t("aiChangeInput", clipped), isStateChange: true };
    }
    return { verbKey: "point", changeText: "", isStateChange: false };
  }

  function _recordLogEntry({ act, targetName, bubbleText, context, changeInfo, locator, waitMs, danger }) {
    const group = _ensureActiveGroup();
    const entry = {
      id: `log-${++_entrySeq}`,
      roundId: group.id,
      time: Date.now(),
      action: act,
      verbKey: changeInfo.verbKey,
      targetName: String(targetName || ""),
      bubbleText: String(bubbleText || targetName || ""),
      context: context || { label: _t("aiCtxMain"), modalId: "", settingsTab: "", toolTab: "" },
      changeText: String(changeInfo.changeText || ""),
      isStateChange: !!changeInfo.isStateChange,
      locator: locator || {},
      waitMs: Number(waitMs || _DEFAULT_POINT_WAIT_MS),
      danger: !!danger,
    };
    group.entries.push(entry);
    _flatEntries.push(entry);
    _recallDismissed = false;
    _renderLogPanel();
    _syncPlayerUi();
    return entry;
  }

  function _locateEntryElement(entry) {
    if (!entry || !entry.locator) return null;
    const loc = entry.locator;
    const modal = _detectActiveModal();
    const tryCandidate = (rawEl) => {
      const el = _cselectVisualEl(rawEl);
      if (!el || _isHiddenElem(el) || _isAiOverlayElem(el)) return null;
      const inOpenPopMenu =
        typeof el.closest === "function" &&
        (() => {
          const m = el.closest(".ctx-menu, .rd-cselect-menu, #dropdown");
          return Boolean(m && !_isHiddenElem(m));
        })();
      if (modal && modal.el && !inOpenPopMenu && !_isInsideContainer(el, modal.el)) return null;
      if (typeof el.getBoundingClientRect === "function") {
        const r = el.getBoundingClientRect();
        if (!r || r.width <= 1 || r.height <= 1) return null;
      }
      return el;
    };
    if (loc.id) {
      const hit = tryCandidate(_byId(loc.id));
      if (hit) return hit;
    }
    if (loc.path) {
      const hit = tryCandidate(_findTreeRowByPath(loc.path));
      if (hit) return hit;
    }
    if (loc.selector && typeof document.querySelector === "function") {
      try {
        const hit = tryCandidate(document.querySelector(loc.selector));
        if (hit) return hit;
      } catch (_) {}
    }
    if (loc.area) {
      const areaMap = {
        tree: "#treeWrap",
        sidebar: "#snapshotList",
        toolpanel: "#toolPanel",
        search: "#searchList",
      };
      const selArea = areaMap[loc.area];
      if (selArea && typeof document.querySelector === "function") {
        const hit = tryCandidate(document.querySelector(selArea));
        if (hit) return hit;
      }
    }
    return null;
  }

  function _canSwitchTabForEntry(entry) {
    if (!entry || !entry.context) return null;
    const ctx = entry.context;
    const modal = _detectActiveModal();
    if (ctx.modalId === "settingsOverlay" && ctx.settingsTab && modal && modal.id === "settingsOverlay") {
      const active =
        modal.el && typeof modal.el.querySelector === "function"
          ? modal.el.querySelector(".settings-tab.active[data-settings-tab]")
          : null;
      const curTab = active && typeof active.getAttribute === "function" ? active.getAttribute("data-settings-tab") : "";
      if (curTab !== ctx.settingsTab) {
        return { kind: "settings", tab: ctx.settingsTab };
      }
    }
    if (ctx.toolTab && !modal) {
      const panel = _byId("toolPanel");
      if (panel && !_isHiddenElem(panel)) {
        const active =
          typeof panel.querySelector === "function"
            ? panel.querySelector(".tool-tab.active[data-tool-tab]")
            : null;
        const curTab = active && typeof active.getAttribute === "function" ? active.getAttribute("data-tool-tab") : "";
        if (curTab !== ctx.toolTab) {
          return { kind: "tool", tab: ctx.toolTab };
        }
      }
    }
    return null;
  }

  function _setReplayNotice(entry) {
    const notice = _byId("aiLogReplayNotice");
    if (!notice) return;
    if (!entry) {
      notice.classList.add("hidden");
      notice.textContent = "";
      return;
    }
    notice.classList.remove("hidden");
    while (notice.firstChild) notice.removeChild(notice.firstChild);
    if (typeof document.createElement === "function") {
      const span = document.createElement("span");
      span.className = "ai-log-notice-text";
      span.textContent = _t("aiReplayNotVisible", (entry.context && entry.context.label) || _t("aiCtxMain"));
      notice.appendChild(span);
      const sw = _canSwitchTabForEntry(entry);
      if (sw) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn-plain ai-log-switch-btn";
        btn.textContent = _t("aiReplaySwitchTab");
        btn.addEventListener("click", (e) => {
          if (e && typeof e.stopPropagation === "function") e.stopPropagation();
          if (sw.kind === "settings") {
            if (typeof switchSettingsTab === "function") {
              switchSettingsTab(sw.tab);
            } else if (typeof document.querySelector === "function") {
              const tBtn = document.querySelector(`.settings-tab[data-settings-tab="${sw.tab}"]`);
              if (tBtn && typeof tBtn.click === "function") tBtn.click();
            }
          } else if (sw.kind === "tool") {
            if (typeof switchToolTab === "function") {
              switchToolTab(sw.tab);
            } else if (typeof document.querySelector === "function") {
              const tBtn = document.querySelector(`.tool-tab[data-tool-tab="${sw.tab}"]`);
              if (tBtn && typeof tBtn.click === "function") tBtn.click();
            }
          }
          _previewLogEntry(entry, { instant: false });
        });
        notice.appendChild(btn);
      }
    } else {
      notice.textContent = _t("aiReplayNotVisible", (entry.context && entry.context.label) || _t("aiCtxMain"));
    }
  }

  async function _previewLogEntry(entry, { instant = false } = {}) {
    if (!entry) return;
    _lastPreviewedEntryId = entry.id || "";
    _clearCursorFadeTimers();
    const metaParts = [];
    if (entry.context && entry.context.label) metaParts.push(entry.context.label);
    if (entry.changeText) metaParts.push(entry.changeText);
    const metaText = metaParts.join(" · ");

    const el = _locateEntryElement(entry);
    if (el) {
      _setReplayNotice(null);
      if (typeof el.scrollIntoView === "function") {
        const rect0 = typeof el.getBoundingClientRect === "function" ? el.getBoundingClientRect() : null;
        if (_isOutsideViewportRect(el, rect0)) {
          try {
            el.scrollIntoView({ block: "center", behavior: "instant" });
          } catch (_) {}
        }
      }
      const rect = typeof el.getBoundingClientRect === "function" ? el.getBoundingClientRect() : null;
      await _animateCursorTo(rect, {
        label: entry.bubbleText,
        meta: metaText,
        danger: !!entry.danger || entry.verbKey === "confirm" || entry.verbKey === "failed",
        replay: true,
        ghost: false,
        ripple: false,
        instant,
      });
      _renderLogPanel();
      return;
    }

    // 目标不在当前可见界面：绝不自动切页或开窗，仅显示原坐标残影或居中说明
    _setReplayNotice(entry);
    const savedRect = entry.locator && entry.locator.rect;
    const hasSavedRect = savedRect && savedRect.width > 0 && savedRect.height > 0;
    await _animateCursorTo(hasSavedRect ? savedRect : null, {
      label: entry.bubbleText,
      meta: metaText,
      danger: !!entry.danger || entry.verbKey === "confirm" || entry.verbKey === "failed",
      replay: true,
      ghost: !!hasSavedRect,
      ripple: false,
      center: !hasSavedRect,
      instant,
    });
    _renderLogPanel();
  }

  function _positionLogPanel() {
    const panel = _byId("aiLogPanel");
    if (!panel || panel.hidden || !panel.style) return;
    const vw = Number(window.innerWidth || 1280);
    const vh = Number(window.innerHeight || 800);
    const panelRect = typeof panel.getBoundingClientRect === "function" ? panel.getBoundingClientRect() : null;
    const pw = panelRect && panelRect.width > 0 ? panelRect.width : Math.min(600, vw - 24);
    const ph = panelRect && panelRect.height > 0 ? panelRect.height : Math.min(480, Math.round(vh * 0.56));

    const anchorEl =
      _barMode !== "hidden" && _byId("aiStopBar") && !_byId("aiStopBar").hidden
        ? _byId("aiStopBar")
        : _byId("aiLogRecallBtn");
    const anchorRect =
      anchorEl && typeof anchorEl.getBoundingClientRect === "function" ? anchorEl.getBoundingClientRect() : null;
    const toggleBtn = _byId("aiLogToggleBtn");
    const toggleRect =
      toggleBtn && !toggleBtn.classList.contains("hidden") && typeof toggleBtn.getBoundingClientRect === "function"
        ? toggleBtn.getBoundingClientRect()
        : null;

    let left = Math.round((vw - pw) * 0.5);
    let top = Math.max(8, vh - ph - 68);
    if (anchorRect && anchorRect.width > 0 && anchorRect.height > 0) {
      if (anchorRect.top - ph - 10 >= 8) {
        top = Math.round(anchorRect.top - ph - 10);
      } else {
        top = Math.round(anchorRect.bottom + 10);
      }
      const refRight = toggleRect && toggleRect.width > 0 ? toggleRect.right : anchorRect.right;
      left = Math.round(refRight - pw);
    }
    left = Math.max(12, Math.min(Math.max(12, vw - pw - 12), left));
    top = Math.max(8, Math.min(Math.max(8, vh - ph - 8), top));
    panel.style.left = `${left}px`;
    panel.style.top = `${top}px`;
    panel.style.right = "auto";
    panel.style.bottom = "auto";
  }

  function _positionSpeedMenu() {
    const menu = _byId("aiSpeedMenu");
    if (!menu || menu.hidden || !menu.style) return;
    const vw = Number(window.innerWidth || 1280);
    const vh = Number(window.innerHeight || 800);
    const mr = typeof menu.getBoundingClientRect === "function" ? menu.getBoundingClientRect() : null;
    const mw = mr && mr.width > 0 ? mr.width : 116;
    const mh = mr && mr.height > 0 ? mr.height : 124;

    const btn = _byId("aiSpeedBtn") || _byId("aiStopBar");
    const br = btn && typeof btn.getBoundingClientRect === "function" ? btn.getBoundingClientRect() : null;
    let left = Math.round((vw - mw) * 0.5);
    let top = Math.max(8, vh - mh - 64);
    if (br && br.width > 0 && br.height > 0) {
      top = br.top - mh - 6 >= 8 ? Math.round(br.top - mh - 6) : Math.round(br.bottom + 6);
      left = Math.round(br.left + br.width * 0.5 - mw * 0.5);
    }
    left = Math.max(8, Math.min(Math.max(8, vw - mw - 8), left));
    top = Math.max(8, Math.min(Math.max(8, vh - mh - 8), top));
    menu.style.left = `${left}px`;
    menu.style.top = `${top}px`;
    menu.style.right = "auto";
    menu.style.bottom = "auto";
  }

  function _openSpeedMenu() {
    const menu = _byId("aiSpeedMenu");
    if (!menu) return false;
    _speedMenuOpen = true;
    _showTopLayer(menu, { raiseAboveModal: true });
    _positionSpeedMenu();
    _syncPlayerUi();
    if (typeof window !== "undefined" && typeof window.requestAnimationFrame === "function") {
      window.requestAnimationFrame(() => {
        if (_speedMenuOpen) _positionSpeedMenu();
      });
    }
    return true;
  }

  function _closeSpeedMenu() {
    const menu = _byId("aiSpeedMenu");
    const wasOpen = _speedMenuOpen || Boolean(menu && !menu.hidden);
    _speedMenuOpen = false;
    if (menu && !menu.hidden) {
      _hideTopLayer(menu);
    }
    if (wasOpen) _syncPlayerUi();
  }

  function _toggleSpeedMenu(forceOpen) {
    const want = forceOpen === undefined ? !_speedMenuOpen : !!forceOpen;
    if (want) return _openSpeedMenu();
    _closeSpeedMenu();
    return false;
  }

  function _scrollActiveLogIntoView(activeEntryId, { force = false } = {}) {
    if (!_logPanelOpen || !activeEntryId) return;
    if (!force && activeEntryId === _lastScrolledActiveId) return;
    const panel = _byId("aiLogPanel");
    if (panel && panel.hidden) return;
    const body = _byId("aiLogBody");
    if (!body || typeof body.querySelector !== "function") return;
    if (typeof body.clientHeight === "number" && body.clientHeight === 0 && !force) return;
    const activeEl = body.querySelector(".ai-log-item.is-active");
    if (!activeEl) return;
    _lastScrolledActiveId = activeEntryId;
    if (typeof activeEl.scrollIntoView === "function") {
      try {
        activeEl.scrollIntoView({ block: _reviewIndex < 0 ? "end" : "nearest" });
      } catch (_) {}
    }
    // 最新一轮在最顶部、轮内最新一条在底部：若非回看历史，确保最新条目完整呈现在视口内
    if (_reviewIndex < 0 && typeof activeEl.offsetTop === "number" && typeof body.clientHeight === "number" && body.clientHeight > 0) {
      const targetBottom = activeEl.offsetTop + (activeEl.offsetHeight || 40) + 12;
      if (targetBottom > body.scrollTop + body.clientHeight || activeEl.offsetTop < body.scrollTop) {
        body.scrollTop = Math.max(0, targetBottom - body.clientHeight);
      }
    }
  }

  function _openLogPanel() {
    const panel = _byId("aiLogPanel");
    if (!panel) return;
    _closeSpeedMenu();
    _logPanelOpen = true;
    _lastScrolledActiveId = "";
    _showTopLayer(panel, { raiseAboveModal: true });
    _renderLogPanel();
    _positionLogPanel();
    _syncPlayerUi();
    const cur = _reviewIndex >= 0 ? _flatEntries[_reviewIndex] : _flatEntries[_flatEntries.length - 1];
    if (cur) _scrollActiveLogIntoView(cur.id, { force: true });
    if (typeof window !== "undefined" && typeof window.requestAnimationFrame === "function") {
      window.requestAnimationFrame(() => {
        if (!_logPanelOpen) return;
        _positionLogPanel();
        const latest = _reviewIndex >= 0 ? _flatEntries[_reviewIndex] : _flatEntries[_flatEntries.length - 1];
        if (latest) _scrollActiveLogIntoView(latest.id, { force: true });
      });
    }
  }

  function _closeLogPanel() {
    const panel = _byId("aiLogPanel");
    _logPanelOpen = false;
    _setReplayNotice(null);
    if (panel && !panel.hidden) {
      _hideTopLayer(panel);
    }
    _syncPlayerUi();
  }

  function _toggleLogPanel(forceOpen) {
    const want = forceOpen === undefined ? !_logPanelOpen : !!forceOpen;
    if (want) _openLogPanel();
    else _closeLogPanel();
  }

  function _dismissLogRecall() {
    _recallDismissed = true;
    _closeSpeedMenu();
    _closeLogPanel();
    _syncPlayerUi();
  }

  function _stripLeadingOrnament(text) {
    return String(text || "")
      .replace(/^[＋+⚙✕×🌙☀️▾▸●•]+\s*/u, "")
      .trim();
  }

  function _looksLikeCodeId(text) {
    const s = String(text || "").trim();
    if (!s || /\s/.test(s)) return false;
    return /^[a-z][a-zA-Z0-9_-]{3,}$/.test(s) && /[A-Z_-]/.test(s);
  }

  function _resolveLogDisplay(item) {
    const rawTarget = String((item && item.targetName) || "").trim();
    const rawBubble = String((item && item.bubbleText) || "").trim();
    let title = _stripLeadingOrnament(rawTarget);
    let desc = rawBubble;

    if ((!title || _looksLikeCodeId(title)) && rawBubble) {
      const m = /^([^：:]{1,20})\s*[：:]\s*(.+)$/s.exec(rawBubble);
      if (m) {
        const candidate = _stripLeadingOrnament(m[1]);
        if (candidate) {
          title = candidate;
          desc = m[2].trim();
        }
      }
    }

    if (!title) {
      title = _stripLeadingOrnament(rawBubble) || rawTarget;
    }

    const prefixes = [rawTarget, title].filter(Boolean);
    if (desc && prefixes.length) {
      for (const p of prefixes) {
        if (desc === p) {
          desc = "";
          break;
        }
        let matched = false;
        for (const sep of ["：", ":"]) {
          const full = `${p}${sep}`;
          if (desc.startsWith(full)) {
            desc = desc.slice(full.length).trim();
            matched = true;
            break;
          }
        }
        if (matched) break;
      }
    }

    return { title, desc };
  }

  function _renderLogPanel() {
    const body = _byId("aiLogBody");
    if (!body) return;
    if (!_logPanelOpen && body.childElementCount === 0 && _flatEntries.length === 0) return;

    while (body.firstChild) body.removeChild(body.firstChild);
    if (typeof document.createElement !== "function") return;

    const groupsToShow = _logGroups
      .map((g) => ({
        group: g,
        items: _changesOnlyFilter ? g.entries.filter((it) => it.isStateChange) : g.entries,
      }))
      .filter((pair) => pair.items.length > 0);

    if (!groupsToShow.length) {
      const empty = document.createElement("div");
      empty.className = "ai-log-empty";
      empty.textContent = _flatEntries.length && _changesOnlyFilter ? _t("aiLogNoChanges") : _t("aiLogEmpty");
      body.appendChild(empty);
      return;
    }

    const activeEntry = _reviewIndex >= 0 ? _flatEntries[_reviewIndex] : _flatEntries[_flatEntries.length - 1];
    for (let gi = groupsToShow.length - 1; gi >= 0; gi -= 1) {
      const { group, items } = groupsToShow[gi];
      const stepNumMap = new Map();
      for (let idx = 0; idx < group.entries.length; idx += 1) {
        stepNumMap.set(group.entries[idx].id, idx + 1);
      }

      const box = document.createElement("div");
      box.className = `ai-log-group${group.collapsed ? " is-collapsed" : ""}`;

      const head = document.createElement("button");
      head.type = "button";
      head.className = "ai-log-group-head";
      head.setAttribute("aria-expanded", group.collapsed ? "false" : "true");
      head.addEventListener("click", (e) => {
        if (e && typeof e.stopPropagation === "function") e.stopPropagation();
        group.collapsed = !group.collapsed;
        _renderLogPanel();
      });

      const left = document.createElement("span");
      left.className = "ai-log-group-left";
      const caret = document.createElement("span");
      caret.className = "ai-log-group-caret";
      caret.textContent = group.collapsed ? "▸" : "▾";
      const gTitle = document.createElement("span");
      gTitle.className = "ai-log-group-title";
      gTitle.textContent = _t("aiLogRoundTitle", group.index);
      const gTime = document.createElement("span");
      gTime.className = "ai-log-group-time";
      gTime.textContent = _formatClockTime(group.startedAt);
      left.appendChild(caret);
      left.appendChild(gTitle);
      left.appendChild(gTime);

      const meta = document.createElement("span");
      meta.className = "ai-log-group-meta";
      const cntEl = document.createElement("span");
      cntEl.className = "ai-log-group-time";
      cntEl.textContent = _t("aiLogStepsCount", items.length);
      const statusEl = document.createElement("span");
      const stCls =
        group.status === "done"
          ? "is-done"
          : group.status === "stopped"
            ? "is-stopped"
            : group.status === "paused"
              ? "is-paused"
              : "is-running";
      const stKey =
        group.status === "done"
          ? "aiLogStatusDone"
          : group.status === "stopped"
            ? "aiLogStatusStopped"
            : group.status === "paused"
              ? "aiLogStatusPaused"
              : "aiLogStatusRunning";
      statusEl.className = `ai-log-status ${stCls}`;
      statusEl.textContent = _t(stKey);
      meta.appendChild(cntEl);
      meta.appendChild(statusEl);

      head.appendChild(left);
      head.appendChild(meta);
      box.appendChild(head);

      if (group.summary) {
        const sumEl = document.createElement("div");
        sumEl.className = "ai-log-group-summary";
        sumEl.textContent = group.summary;
        box.appendChild(sumEl);
      }

      const listEl = document.createElement("div");
      listEl.className = "ai-log-group-list";
      let lastCtx = "";
      for (const item of items) {
        const ctxText = item.context && item.context.label ? String(item.context.label).trim() : "";
        if (ctxText && ctxText !== lastCtx) {
          const ctxSep = document.createElement("div");
          ctxSep.className = "ai-log-ctx-sep";
          ctxSep.textContent = ctxText;
          listEl.appendChild(ctxSep);
          lastCtx = ctxText;
        }

        const btn = document.createElement("button");
        btn.type = "button";
        const isCurrent = activeEntry && activeEntry.id === item.id;
        btn.className = `ai-log-item${isCurrent ? " is-active" : ""}`;
        btn.addEventListener("click", (e) => {
          if (e && typeof e.stopPropagation === "function") e.stopPropagation();
          previewLogEntryById(item.id);
        });

        const numEl = document.createElement("span");
        const numMod =
          item.verbKey === "confirm"
            ? " is-confirm"
            : item.verbKey === "failed"
              ? " is-failed"
              : item.isStateChange
                ? " is-change"
                : "";
        numEl.className = `ai-log-num${numMod}`;
        numEl.textContent = String(stepNumMap.get(item.id) || "");
        btn.appendChild(numEl);

        const content = document.createElement("div");
        content.className = "ai-log-content";

        const disp = _resolveLogDisplay(item);
        const rowHead = document.createElement("div");
        rowHead.className = "ai-log-row-head";
        const tgtEl = document.createElement("span");
        tgtEl.className = "ai-log-target";
        tgtEl.textContent = disp.title || item.bubbleText;
        rowHead.appendChild(tgtEl);

        const tEl = document.createElement("span");
        tEl.className = "ai-log-time";
        tEl.textContent = _formatClockTime(item.time);
        rowHead.appendChild(tEl);
        content.appendChild(rowHead);

        if (disp.desc) {
          const desc = document.createElement("div");
          desc.className = "ai-log-desc";
          desc.textContent = disp.desc;
          content.appendChild(desc);
        }

        if (item.changeText) {
          const chRow = document.createElement("div");
          const chMod =
            item.verbKey === "confirm"
              ? " is-confirm"
              : item.verbKey === "failed"
                ? " is-failed"
                : item.verbKey === "scroll"
                  ? " is-scroll"
                  : "";
          chRow.className = `ai-log-change${chMod}`;
          const tagKey =
            item.verbKey === "confirm"
              ? "aiLogChangeTagConfirm"
              : item.verbKey === "failed"
                ? "aiLogChangeTagFailed"
                : item.verbKey === "scroll"
                  ? "aiLogChangeTagScroll"
                  : "aiLogChangeTagEdit";
          const tagEl = document.createElement("span");
          tagEl.className = "ai-log-change-tag";
          tagEl.textContent = _t(tagKey);
          const chTextEl = document.createElement("span");
          chTextEl.className = "ai-log-change-text";
          chTextEl.textContent = item.changeText;
          chRow.appendChild(tagEl);
          chRow.appendChild(chTextEl);
          content.appendChild(chRow);
        }

        btn.appendChild(content);
        listEl.appendChild(btn);
      }
      box.appendChild(listEl);
      body.appendChild(box);
    }

    if (_logPanelOpen && activeEntry) {
      _scrollActiveLogIntoView(activeEntry.id);
    }
  }

  function _clearLogHistory() {
    _cancelReplayLoop();
    _logGroups.length = 0;
    _flatEntries.length = 0;
    _roundClosed = true;
    _lastActFinishedAt = 0;
    _reviewIndex = -1;
    _localTailSteps = null;
    _localTailRunning = false;
    _recallDismissed = false;
    _lastScrolledActiveId = "";
    _setReplayNotice(null);
    _renderLogPanel();
    _syncPlayerUi();
  }

  function _cancelReplayLoop() {
    if (!_replaySession) return;
    const rs = _replaySession;
    rs.cancelled = true;
    if (rs.timer) {
      clearTimeout(rs.timer);
      rs.timer = 0;
    }
    _replaySession = null;
    for (const fn of Array.from(rs.waiters)) {
      try {
        fn();
      } catch (_) {}
    }
    rs.waiters.clear();
    if (!_activeRun) {
      _updateStepProgressBar(0);
    }
    _syncHoverPause();
  }

  function _restoreCurrentStepVisual({ instant = true } = {}) {
    if (!_activeStepProgress) return;
    const p = _activeStepProgress;
    _lastPreviewedEntryId = "";
    const el = _locateEntryElement({ locator: p.locator });
    if (el) {
      const rect = typeof el.getBoundingClientRect === "function" ? el.getBoundingClientRect() : p.rect;
      _animateCursorTo(rect, {
        label: p.label,
        meta: p.meta || "",
        danger: !!p.danger,
        replay: false,
        ghost: false,
        ripple: false,
        instant,
      });
    } else if (p.rect) {
      _animateCursorTo(p.rect, {
        label: p.label,
        meta: p.meta || "",
        danger: !!p.danger,
        replay: false,
        ghost: false,
        ripple: false,
        instant,
      });
    }
  }

  function _waitReplayDuration(rawMs, rs) {
    const totalDur = _effectiveWaitMs(rawMs);
    if (!totalDur || !rs || rs.cancelled || _paused) return Promise.resolve();

    return new Promise((resolve) => {
      let remaining = totalDur;
      let startedAt = 0;
      let tickTimer = 0;
      let settled = false;
      const useBar = Boolean(totalDur >= 120 && _byId("aiStepProgressFill"));

      const clearTimers = () => {
        if (rs.timer) {
          clearTimeout(rs.timer);
          rs.timer = 0;
        }
        if (tickTimer) {
          clearTimeout(tickTimer);
          tickTimer = 0;
        }
      };

      const finish = () => {
        if (settled) return;
        settled = true;
        clearTimers();
        _pauseWatchdogCallbacks.delete(syncTimers);
        rs.waiters.delete(onCancel);
        if (useBar && (_replaySession === rs || (!_activeRun && !_replaySession))) {
          _updateStepProgressBar(0);
        }
        resolve();
      };

      const onCancel = () => finish();

      const scheduleTick = () => {
        if (!useBar || settled || rs.cancelled || _paused || _hoverPaused) return;
        const left = Math.max(0, remaining - Math.max(0, Date.now() - startedAt));
        _updateStepProgressBar(left / totalDur);
        if (left > 0) {
          tickTimer = setTimeout(scheduleTick, 48);
        }
      };

      const syncTimers = () => {
        if (settled) return;
        if (rs.cancelled || _paused) {
          finish();
          return;
        }
        if (_hoverPaused) {
          if (rs.timer) {
            remaining = Math.max(0, remaining - Math.max(0, Date.now() - startedAt));
            clearTimers();
          }
          if (useBar) _updateStepProgressBar(remaining / totalDur);
          return;
        }
        if (!rs.timer) {
          if (remaining <= 0) {
            finish();
            return;
          }
          startedAt = Date.now();
          rs.timer = setTimeout(() => {
            remaining = 0;
            finish();
          }, remaining);
          if (useBar) {
            _updateStepProgressBar(remaining / totalDur);
            tickTimer = setTimeout(scheduleTick, 48);
          }
        }
      };

      _pauseWatchdogCallbacks.add(syncTimers);
      rs.waiters.add(onCancel);
      syncTimers();
    });
  }

  async function _startReplayFrom(startIndex) {
    _cancelReplayLoop();
    if (!_flatEntries.length) return;
    const idx0 = Math.max(0, Math.min(_flatEntries.length - 1, Number(startIndex) || 0));
    const hasLive = Boolean(_activeRun || (_localTailSteps && _localTailSteps.length));
    let endIdx = _flatEntries.length - 1;
    if (!hasLive && _flatEntries[idx0]) {
      const targetRoundId = _flatEntries[idx0].roundId;
      for (let k = _flatEntries.length - 1; k >= idx0; k -= 1) {
        if (_flatEntries[k].roundId === targetRoundId) {
          endIdx = k;
          break;
        }
      }
    }
    if (_barHovered) {
      _ignoreBarHoverUntilLeave = true;
    }
    const rs = { cancelled: false, timer: 0, waiters: new Set() };
    _replaySession = rs;
    _paused = false;
    _reviewIndex = idx0;
    _syncHoverPause();
    _syncPlayerUi();

    for (let i = idx0; i <= endIdx; i += 1) {
      if (rs.cancelled || _paused) break;
      const entry = _flatEntries[i];
      if (!entry) break;
      if (_activeRun && _activeStepProgress && _activeStepProgress.entryId === entry.id) {
        break;
      }
      _reviewIndex = i;
      _syncPlayerUi();
      const instantFirst = Boolean(i === idx0 && _cursorVisible && _lastPreviewedEntryId === entry.id);
      await _previewLogEntry(entry, { instant: instantFirst });
      if (rs.cancelled || _paused) break;
      const rawDur = Math.min(4000, Math.max(600, entry.waitMs || 1200));
      await _waitReplayDuration(rawDur, rs);
    }

    if (_replaySession === rs) _replaySession = null;
    _syncHoverPause();
    if (rs.cancelled || _paused) return;

    // 已播放完所有历史记录：若还有未完成的实时或本地残余步骤，立刻无缝接续
    if (_activeRun || (_localTailSteps && _localTailSteps.length)) {
      _reviewIndex = -1;
      _paused = false;
      _setReplayNotice(null);
      _restoreCurrentStepVisual({ instant: false });
      _notifyPauseListeners();
      if (_localTailSteps && _localTailSteps.length && !_activeRun && !_localTailRunning) {
        _runLocalTailSteps();
      }
      return;
    }

    // 已经没有后续未播步骤：退出回看标志，进入正常的空闲淡出计时
    _reviewIndex = -1;
    _setReplayNotice(null);
    _updateStepProgressBar(0);
    _syncPlayerUi();
    if (_barMode !== "done" && _barMode !== "disconnected") {
      _scheduleCursorIdle();
    } else {
      _startCursorFadeTimers();
    }
  }

  function previewLogEntryById(entryId) {
    const idx = _flatEntries.findIndex((it) => it.id === entryId);
    if (idx < 0) return false;
    const entry = _flatEntries[idx];
    _cancelReplayLoop();
    const wokeFromHidden = _barMode === "hidden";
    if (wokeFromHidden) {
      const grp = _logGroups.find((g) => g.id === entry.roundId) || _activeGroup();
      _setStopBarState("done", (grp && grp.summary) || "");
    }
    if (wokeFromHidden || _activeRun || _localTailRunning) {
      _paused = true;
    }
    _reviewIndex = idx;
    _notifyPauseListeners();
    if (wokeFromHidden && _logPanelOpen) _positionLogPanel();
    _previewLogEntry(entry, { instant: false });
    return true;
  }

  function prevStep() {
    _closeSpeedMenu();
    if (!_flatEntries.length) return false;
    _cancelReplayLoop();
    const isPlayingLive = Boolean((_activeRun || _localTailRunning) && _reviewIndex < 0);
    let nextIdx;
    if (_reviewIndex >= 0) {
      nextIdx = Math.max(0, _reviewIndex - 1);
    } else if (isPlayingLive) {
      nextIdx = _flatEntries.length >= 2 ? _flatEntries.length - 2 : 0;
    } else {
      nextIdx = _cursorVisible && _flatEntries.length >= 2 ? _flatEntries.length - 2 : _flatEntries.length - 1;
    }
    _paused = true;
    _reviewIndex = nextIdx;
    _notifyPauseListeners();
    _previewLogEntry(_flatEntries[nextIdx], { instant: false });
    return true;
  }

  /** 一键退出回看/暂停，回到实时进度继续执行（供「继续」主按钮与活跃会话点播放复用）。 */
  function continueLivePlayback() {
    _closeSpeedMenu();
    _cancelReplayLoop();
    if (_barHovered) {
      _ignoreBarHoverUntilLeave = true;
    }
    _reviewIndex = -1;
    _paused = false;
    _pausedHandbackNotice = false;
    _setReplayNotice(null);
    _syncHoverPause();
    if (_pendingIncomingWaiter) {
      _notifyPauseListeners();
      return true;
    }
    if (_activeRun) {
      _restoreCurrentStepVisual({ instant: true });
      _notifyPauseListeners();
      return true;
    }
    if (_localTailSteps && _localTailSteps.length && !_localTailRunning) {
      _notifyPauseListeners();
      _runLocalTailSteps();
      return true;
    }
    if (_barMode === "thinking") {
      _setStopBarState("thinking");
      _notifyPauseListeners();
      return true;
    }
    _notifyPauseListeners();
    _startCursorFadeTimers();
    return true;
  }

  function togglePlayPause() {
    _closeSpeedMenu();
    // 正在历史逐条复播时，按一下切换为暂停在当前回看条
    if (_replaySession) {
      _cancelReplayLoop();
      _paused = true;
      _notifyPauseListeners();
      return;
    }
    const isPlayingLive = Boolean((_activeRun || _localTailRunning || _barMode === "thinking") && !_paused && _reviewIndex < 0);
    if (isPlayingLive) {
      _paused = true;
      if (!_activeRun && !_localTailRunning) {
        _pausedHandbackNotice = true;
      }
      _notifyPauseListeners();
      return;
    }
    if (_barHovered) {
      _ignoreBarHoverUntilLeave = true;
    }
    if (_reviewIndex >= 0 && _pendingIncomingWaiter) {
      continueLivePlayback();
      return;
    }
    if (_reviewIndex >= 0) {
      const curEntry = _flatEntries[_reviewIndex];
      if (_activeRun && _activeStepProgress && curEntry && _activeStepProgress.entryId === curEntry.id) {
        // 回看正好停在当前正在实时等待的那一步：解除回看并继续走完当前步剩余倒数
        _reviewIndex = -1;
        _paused = false;
        _setReplayNotice(null);
        _syncHoverPause();
        _notifyPauseListeners();
        return;
      }
      if (_activeRun) {
        _startReplayFrom(_reviewIndex);
        return;
      }
      let roundEndIdx = _flatEntries.length - 1;
      if (curEntry) {
        for (let k = _flatEntries.length - 1; k >= _reviewIndex; k -= 1) {
          if (_flatEntries[k].roundId === curEntry.roundId) {
            roundEndIdx = k;
            break;
          }
        }
      }
      if (_reviewIndex < roundEndIdx) {
        _startReplayFrom(_reviewIndex);
        return;
      }
      if (_localTailSteps && _localTailSteps.length) {
        _reviewIndex = -1;
        _paused = false;
        _setReplayNotice(null);
        _syncHoverPause();
        _notifyPauseListeners();
        _runLocalTailSteps();
        return;
      }
      // 已停在本轮最后一条且无后续未播步：从该轮第 1 条重播
      if (curEntry) {
        const roundStart = _flatEntries.findIndex((it) => it.roundId === curEntry.roundId);
        if (roundStart >= 0) {
          _startReplayFrom(roundStart);
          return;
        }
      }
    }
    if (_paused) {
      _paused = false;
      _pausedHandbackNotice = false;
      _setReplayNotice(null);
      _syncHoverPause();
      if (_activeRun) {
        _restoreCurrentStepVisual({ instant: true });
        _notifyPauseListeners();
        return;
      }
      if (_localTailSteps && _localTailSteps.length && !_localTailRunning) {
        _notifyPauseListeners();
        _runLocalTailSteps();
        return;
      }
      if (_barMode === "thinking") {
        _setStopBarState("thinking");
        _notifyPauseListeners();
        return;
      }
      _notifyPauseListeners();
      _startCursorFadeTimers();
      return;
    }
    // 本轮已彻底结束且不在回看态：重播当前所在轮次
    const g = _activeGroup();
    const targetRoundId = g ? g.id : 0;
    if (targetRoundId) {
      const roundStart = _flatEntries.findIndex((it) => it.roundId === targetRoundId);
      if (roundStart >= 0) {
        if (_barMode === "hidden" && g) _setStopBarState("done", g.summary || "");
        _startReplayFrom(roundStart);
      }
    }
  }

  function nextOrSkip() {
    _closeSpeedMenu();
    _cancelReplayLoop();
    if (_reviewIndex >= 0) {
      if (_reviewIndex < _flatEntries.length - 1) {
        _reviewIndex += 1;
        _paused = true;
        _notifyPauseListeners();
        _previewLogEntry(_flatEntries[_reviewIndex], { instant: false });
        return true;
      }
      if (_activeRun || (_localTailSteps && _localTailSteps.length)) {
        _reviewIndex = -1;
        _paused = false;
        _setReplayNotice(null);
        if (_activeRun) {
          _restoreCurrentStepVisual();
          _notifyPauseListeners();
          _triggerSkipStepWait();
          return true;
        }
        _notifyPauseListeners();
        _runLocalTailSteps();
        return true;
      }
      return false;
    }
    if (_paused) {
      _paused = false;
      _setReplayNotice(null);
      _restoreCurrentStepVisual();
      _notifyPauseListeners();
      if (_localTailSteps && _localTailSteps.length && !_activeRun && !_localTailRunning) {
        _runLocalTailSteps();
        return true;
      }
    }
    _triggerSkipStepWait();
    return true;
  }

  function setSpeed(key) {
    const idx = _SPEED_MODES.findIndex((m) => m.key === String(key || "").trim());
    if (idx < 0) return _currentSpeed().key;
    _speedIndex = idx;
    _closeSpeedMenu();
    _syncPlayerUi();
    return _currentSpeed().key;
  }

  function cycleSpeed() {
    _speedIndex = (_speedIndex + 1) % _SPEED_MODES.length;
    _syncPlayerUi();
    return _currentSpeed().key;
  }

  function _syncPlayerUi() {
    const bar = _byId("aiStopBar");
    const controls = _byId("aiPlayerControls");
    const prevBtn = _byId("aiPrevBtn");
    const playBtn = _byId("aiPlayPauseBtn");
    const nextBtn = _byId("aiNextBtn");
    const speedBtn = _byId("aiSpeedBtn");
    const stepBadge = _byId("aiStepBadge");
    const logBtn = _byId("aiLogToggleBtn");
    const logCount = _byId("aiLogCountBadge");
    const recallBtn = _byId("aiLogRecallBtn");
    const recallCount = _byId("aiLogRecallCount");
    const changesBtn = _byId("aiLogChangesOnlyBtn");
    const titleEl = _byId("aiStopTitle");
    const txtEl = _byId("aiStopText");
    const continueBtn = _byId("aiContinueBtn");
    const stopBtn = _byId("aiStopBtn");
    const closeBtn = _byId("aiCloseBtn");

    const hasHistory = _flatEntries.length > 0;
    const isPlaying = Boolean((_activeRun || _localTailRunning || _replaySession || _barMode === "thinking") && !_paused);
    const isPausedVisual = Boolean((_paused || _reviewIndex >= 0) && !_replaySession);

    if (logCount) logCount.textContent = String(_flatEntries.length);
    if (recallCount) recallCount.textContent = String(_flatEntries.length);

    if (logBtn) {
      logBtn.classList.toggle("hidden", !hasHistory);
      logBtn.classList.toggle("is-open", !!_logPanelOpen);
      logBtn.setAttribute("aria-expanded", _logPanelOpen ? "true" : "false");
    }

    if (controls) {
      const showControls =
        (_barMode !== "hidden" && _barMode !== "disconnected" && _barMode !== "requesting") &&
        (hasHistory || !!_activeRun || !!_localTailRunning);
      controls.classList.toggle("hidden", !showControls);
    }

    if (prevBtn) {
      prevBtn.disabled = !hasHistory || (_reviewIndex === 0 && !isPlaying);
    }
    if (playBtn) {
      const showPauseIcon = isPlaying;
      const pauseSvg = playBtn.querySelector ? playBtn.querySelector(".ai-ico-pause") : null;
      const playSvg = playBtn.querySelector ? playBtn.querySelector(".ai-ico-play") : null;
      if (pauseSvg) pauseSvg.classList.toggle("hidden", !showPauseIcon);
      if (playSvg) playSvg.classList.toggle("hidden", showPauseIcon);
      playBtn.setAttribute("aria-pressed", showPauseIcon ? "false" : "true");
      playBtn.title = showPauseIcon ? _t("aiPauseTitle") : _t("aiPlayTitle");
      playBtn.disabled = !hasHistory && !_activeRun && !_localTailRunning;
    }
    if (nextBtn) {
      const atReviewEnd =
        _reviewIndex >= 0 &&
        _reviewIndex >= _flatEntries.length - 1 &&
        !_activeRun &&
        !(_localTailSteps && _localTailSteps.length);
      nextBtn.disabled = (!hasHistory && !_activeRun && !_localTailRunning) || atReviewEnd;
    }
    if (speedBtn) {
      const sp = _currentSpeed().key;
      const spLbl = _byId("aiSpeedBtnLabel");
      if (spLbl) spLbl.textContent = sp;
      else speedBtn.textContent = sp;
      speedBtn.title = _t("aiSpeedTitle", sp);
      speedBtn.classList.toggle("is-open", !!_speedMenuOpen);
      speedBtn.setAttribute("aria-expanded", _speedMenuOpen ? "true" : "false");
    }
    const speedMenu = _byId("aiSpeedMenu");
    if (speedMenu && typeof speedMenu.querySelectorAll === "function") {
      const curSp = _currentSpeed().key;
      for (const opt of speedMenu.querySelectorAll("[data-speed]")) {
        const active = opt.getAttribute("data-speed") === curSp;
        if (opt.classList) opt.classList.toggle("is-active", active);
        if (typeof opt.setAttribute === "function") {
          opt.setAttribute("aria-checked", active ? "true" : "false");
        }
      }
    }
    if (changesBtn) {
      changesBtn.classList.toggle("is-active", !!_changesOnlyFilter);
      changesBtn.setAttribute("aria-pressed", _changesOnlyFilter ? "true" : "false");
    }

    if (stepBadge) {
      let badgeText = "";
      if (_reviewIndex >= 0 && _flatEntries.length > 0) {
        const curEnt = _flatEntries[_reviewIndex];
        const grp = curEnt ? _logGroups.find((g) => g.id === curEnt.roundId) : null;
        const idxInGroup = grp && curEnt ? grp.entries.findIndex((it) => it.id === curEnt.id) : -1;
        if (grp && idxInGroup >= 0) {
          badgeText = `${idxInGroup + 1}/${grp.entries.length}`;
        } else {
          badgeText = `${_reviewIndex + 1}/${_flatEntries.length}`;
        }
      } else if (_activeStepProgress && _activeStepProgress.totalSteps > 0) {
        badgeText = `${_activeStepProgress.stepNo}/${_activeStepProgress.totalSteps}`;
      }
      stepBadge.textContent = badgeText;
      stepBadge.classList.toggle("hidden", !badgeText);
    }

    if (bar && _barMode !== "hidden") {
      const isReplayingNow = Boolean(_replaySession && !_paused && _barMode !== "disconnected" && _barMode !== "requesting");
      bar.classList.toggle("is-paused", isPausedVisual && _barMode !== "disconnected" && _barMode !== "requesting");
      bar.classList.toggle("is-replaying", isReplayingNow);
      if (_barMode !== "disconnected" && _barMode !== "requesting") {
        if (_reviewIndex >= 0 && _flatEntries[_reviewIndex]) {
          const ent = _flatEntries[_reviewIndex];
          if (titleEl) titleEl.textContent = _t("aiControlReplay");
          if (txtEl) {
            const sub = ent.bubbleText || ent.targetName || "";
            txtEl.textContent = sub;
            txtEl.classList.toggle("hidden", !sub);
          }
        } else if (_barMode === "done") {
          if (titleEl) titleEl.textContent = _t("aiControlDone");
          if (txtEl) {
            const sub = _doneBarText || _t("aiControlDoneHint");
            txtEl.textContent = sub;
            txtEl.classList.toggle("hidden", !sub);
          }
        } else if (_paused) {
          if (titleEl) titleEl.textContent = _t("aiControlPaused");
          if (txtEl) {
            const sub = _pausedHandbackNotice
              ? _t("aiPauseHandbackHint")
              : (_activeStepProgress && _activeStepProgress.summary) || "";
            txtEl.textContent = sub;
            txtEl.classList.toggle("hidden", !sub);
          }
        } else if (_barMode === "acting" && _activeStepProgress) {
          if (titleEl) titleEl.textContent = _t("aiControlActive");
          if (txtEl) {
            const sub = String(_activeStepProgress.summary || "");
            txtEl.textContent = sub;
            txtEl.classList.toggle("hidden", !sub);
          }
        } else if (_barMode === "thinking") {
          if (titleEl) titleEl.textContent = _t("aiControlActive");
          if (txtEl) {
            const sub = _t("aiControlThinking");
            txtEl.textContent = sub;
            txtEl.classList.toggle("hidden", !sub);
          }
        }
        if (_barMode !== "done") {
          if (stopBtn) stopBtn.classList.remove("hidden");
          if (closeBtn) closeBtn.classList.add("hidden");
        }
        if (continueBtn) {
          const canContinueLive = Boolean(
            (_paused || _reviewIndex >= 0) &&
            !_replaySession &&
            (_barMode !== "done" || _activeRun || _pendingIncomingWaiter || (_localTailSteps && _localTailSteps.length))
          );
          continueBtn.classList.toggle("hidden", !canContinueLive);
        }
      } else if (continueBtn) {
        continueBtn.classList.add("hidden");
      }
    } else if (continueBtn) {
      continueBtn.classList.add("hidden");
    }

    const recallOpenBtn = _byId("aiLogRecallOpenBtn");
    if (recallBtn) {
      const showRecall = _barMode === "hidden" && hasHistory && !_recallDismissed;
      const expandedVal = _logPanelOpen ? "true" : "false";
      if (recallOpenBtn) recallOpenBtn.setAttribute("aria-expanded", expandedVal);
      else recallBtn.setAttribute("aria-expanded", expandedVal);
      if (showRecall && recallBtn.hidden) {
        _showTopLayer(recallBtn, { raiseAboveModal: true });
      } else if (!showRecall && !recallBtn.hidden) {
        _hideTopLayer(recallBtn);
      }
    }
    if (bar && !bar.hidden && _barMode !== "hidden") {
      _clampStopBarBounds(bar);
    }
    _syncStopBarBottomSignal();
  }

  function _setStopBarState(mode, text) {
    const bar = _byId("aiStopBar");
    const titleEl = _byId("aiStopTitle");
    const txtEl = _byId("aiStopText");
    const stopBtn = _byId("aiStopBtn");
    const resumeBtn = _byId("aiResumeBtn");
    const closeBtn = _byId("aiCloseBtn");
    const minBtn = _byId("aiMinBtn");
    if (!bar) return;

    _barMode = mode;
    bar.classList.remove("is-disconnected", "is-requesting", "is-done", "is-paused");
    if (mode === "disconnected") {
      bar.classList.add("is-disconnected");
      if (titleEl) titleEl.textContent = _t("aiControlDisconnected");
      if (txtEl) {
        txtEl.textContent = "";
        txtEl.classList.add("hidden");
      }
      if (stopBtn) stopBtn.classList.add("hidden");
      if (resumeBtn) resumeBtn.classList.remove("hidden");
      if (closeBtn) closeBtn.classList.remove("hidden");
    } else if (mode === "requesting") {
      if (_barMinimized) _setStopBarMinimized(false);
      bar.classList.add("is-requesting");
      if (titleEl) titleEl.textContent = _t("aiControlReconnectPrompt");
      if (txtEl) {
        txtEl.textContent = "";
        txtEl.classList.add("hidden");
      }
      if (stopBtn) {
        stopBtn.classList.remove("hidden");
        stopBtn.textContent = _t("aiControlKeepOff");
      }
      if (resumeBtn) resumeBtn.classList.remove("hidden");
      if (closeBtn) closeBtn.classList.add("hidden");
    } else if (mode === "done") {
      bar.classList.add("is-done");
      if (titleEl) titleEl.textContent = _t("aiControlDone");
      const doneSub = String(text || _t("aiControlDoneHint"));
      _doneBarText = doneSub;
      if (txtEl) {
        txtEl.textContent = doneSub;
        txtEl.classList.toggle("hidden", !doneSub);
      }
      if (stopBtn) stopBtn.classList.add("hidden");
      if (resumeBtn) resumeBtn.classList.add("hidden");
      if (closeBtn) closeBtn.classList.remove("hidden");
    } else {
      // acting 或 thinking 均显示 AI 正在操控界面，差异只在呼吸副文案
      if (titleEl) titleEl.textContent = _t("aiControlActive");
      if (txtEl) {
        const sub = mode === "thinking" ? _t("aiControlThinking") : String(text || "");
        txtEl.textContent = sub;
        txtEl.classList.toggle("hidden", !sub);
      }
      if (stopBtn) {
        stopBtn.classList.remove("hidden");
        stopBtn.textContent = _t("aiStopAction");
      }
      if (resumeBtn) resumeBtn.classList.add("hidden");
      if (closeBtn) closeBtn.classList.add("hidden");
    }
    _showTopLayer(bar, { raiseAboveModal: true });
    _syncPlayerUi();
    _clampStopBarBounds(bar);
    if (_logPanelOpen) _positionLogPanel();
  }

  function _showStopBar(text) {
    _clearIdleTimers();
    _recallDismissed = false;
    _setStopBarState("acting", text);
  }

  function _hideStopBar() {
    _clearIdleTimers();
    _barMode = "hidden";
    _barHovered = false;
    if (typeof _abortBarInteraction === "function") _abortBarInteraction();
    _barDragging = false;
    _barResizing = false;
    _ignoreBarHoverUntilLeave = false;
    _paused = false;
    _reviewIndex = -1;
    _activeStepProgress = null;
    _pausedHandbackNotice = false;
    _resolvePendingIncomingWaiter("interrupted");
    _lastPreviewedEntryId = "";
    _updateStepProgressBar(0);
    _closeSpeedMenu();
    _closeLogPanel();
    const bar = _byId("aiStopBar");
    if (bar) {
      _resetStopBarPosition(bar);
      _hideTopLayer(bar);
    }
    _syncPlayerUi();
    _syncStopBarBottomSignal();
  }

  function _scheduleCursorIdle() {
    _clearIdleTimers();
    _updateStepProgressBar(0);
    if (_paused || _reviewIndex >= 0) {
      _syncPlayerUi();
      return;
    }
    _setStopBarState("thinking");
    _cursorHovered = Boolean(
      _lastPointerPos && _isPointOverAiCursor(_lastPointerPos.x, _lastPointerPos.y)
    );
    if (_cursorHovered) {
      _setCursorIdleStyle(false);
    } else {
      _startCursorFadeTimers();
    }

    _thinkingFallbackTimer = setTimeout(() => {
      if (!_activeRun && !_localTailRunning && _barMode === "thinking" && !_paused && _reviewIndex < 0) {
        _closeActiveGroup("done", _t("aiControlIdleFallback"));
        _setStopBarState("done", _t("aiControlIdleFallback"));
      }
    }, _THINKING_FALLBACK_DONE_MS);
  }

  function hideCursor() {
    _clearCursorFadeTimers();
    _cursorVisible = false;
    _cursorPos = null;
    _lastPreviewedEntryId = "";
    _cursorHovered = false;
    _syncHoverPause();
    const layer = _byId("aiCursorLayer");
    const cursor = _byId("aiCursor");
    const hl = _byId("aiTargetHighlight");
    const metaEl = _byId("aiCursorMeta");
    const badgeEl = _byId("aiCursorBadge");
    if (badgeEl) badgeEl.textContent = _t("aiCursorBadge");
    if (metaEl) {
      metaEl.textContent = "";
      metaEl.classList.add("hidden");
    }
    if (cursor) {
      cursor.classList.remove("is-idle", "is-danger", "is-replay", "flip-left", "flip-top");
      _hideEl(cursor);
    }
    if (hl) {
      hl.classList.remove("is-idle", "is-danger", "is-ghost");
      _hideEl(hl);
    }
    if (layer) _hideTopLayer(layer);
  }

  function _prefersReducedMotion() {
    try {
      return Boolean(
        typeof window !== "undefined" &&
          typeof window.matchMedia === "function" &&
          window.matchMedia("(prefers-reduced-motion: reduce)").matches
      );
    } catch (_) {
      return false;
    }
  }

  function _easeInOutCubic(t) {
    return t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;
  }

  async function _animateCursorTo(
    rect,
    { label = "", meta = "", danger = false, replay = false, ghost = false, ripple = false, center = false, instant = false, session = null } = {}
  ) {
    _clearIdleTimers();
    _cursorHovered = false;
    const layer = _byId("aiCursorLayer");
    const cursor = _byId("aiCursor");
    const hl = _byId("aiTargetHighlight");
    const labelEl = _byId("aiCursorLabel");
    const metaEl = _byId("aiCursorMeta");
    const badgeEl = _byId("aiCursorBadge");
    const rippleEl = _byId("aiCursorRipple");
    if (!layer || !cursor) return;

    _showTopLayer(layer, { raiseAboveModal: true });
    _showEl(cursor);
    cursor.classList.remove("is-idle");
    cursor.classList.toggle("is-danger", !!danger);
    cursor.classList.toggle("is-replay", !!replay);
    if (badgeEl) badgeEl.textContent = replay ? _t("aiReplayBadge") : _t("aiCursorBadge");
    if (metaEl) {
      const mStr = String(meta || "").trim();
      metaEl.textContent = mStr;
      metaEl.classList.toggle("hidden", !mStr);
    }
    if (hl) {
      hl.classList.remove("is-ghost");
      _hideEl(hl);
    }

    const vw = Number(window.innerWidth || 1280);
    const vh = Number(window.innerHeight || 800);
    const hasRect = rect && rect.width > 0 && rect.height > 0;
    const tx = hasRect
      ? Math.max(
          10,
          Math.min(
            vw - 24,
            Math.round(rect.left + (center ? rect.width * 0.5 : Math.min(rect.width * 0.55, 160)))
          )
        )
      : Math.round(vw * 0.5);
    const ty = hasRect
      ? Math.max(
          10,
          Math.min(
            vh - 28,
            Math.round(rect.top + (center ? rect.height * 0.5 : Math.min(rect.height * 0.55, 22)))
          )
        )
      : Math.round(vh * 0.35);

    const sx = _cursorVisible && _cursorPos ? _cursorPos.x : Math.round(vw * 0.5);
    const sy = _cursorVisible && _cursorPos ? _cursorPos.y : Math.max(40, vh - 86);
    _cursorVisible = true;
    if (labelEl) labelEl.textContent = String(label || "");

    const dx = tx - sx;
    const dy = ty - sy;
    const dist = Math.hypot(dx, dy);

    if (!instant && typeof window !== "undefined" && typeof window.requestAnimationFrame === "function" && dist > 6) {
      const reduced = _prefersReducedMotion();
      const dur = reduced ? 90 : Math.round(Math.max(280, Math.min(680, 180 + dist * 0.65)));
      const arc = reduced ? 0 : Math.min(28, dist * 0.08) * (dx >= 0 ? -1 : 1);
      cursor.classList.toggle("flip-left", sx > vw - 310);
      cursor.classList.toggle("flip-top", sy > vh - 112);
      cursor.style.translate = `${Math.round(sx)}px ${Math.round(sy)}px`;
      _cursorPos = { x: sx, y: sy };

      await new Promise((resolve) => {
        const start = typeof performance !== "undefined" && typeof performance.now === "function" ? performance.now() : Date.now();
        let rafId = 0;
        let fallbackTimer = 0;
        let settled = false;
        const finishWait = () => {
          if (settled) return;
          settled = true;
          if (fallbackTimer) {
            clearTimeout(fallbackTimer);
            fallbackTimer = 0;
          }
          if (rafId && typeof window.cancelAnimationFrame === "function") {
            window.cancelAnimationFrame(rafId);
            rafId = 0;
          }
          if (session) session.waiters.delete(finishWait);
          resolve();
        };
        if (session) session.waiters.add(finishWait);
        fallbackTimer = setTimeout(() => {
          if (settled) return;
          if (session && !replay && _isPlaybackFrozen()) return;
          if (!session || (!session.interrupted && !session.pausedHandback)) {
            _cursorPos = { x: tx, y: ty };
            cursor.classList.toggle("flip-left", tx > vw - 310);
            cursor.classList.toggle("flip-top", ty > vh - 112);
            cursor.style.translate = `${tx}px ${ty}px`;
          }
          finishWait();
        }, dur + 450);

        let pausedAt = 0;
        let pauseWaiting = false;
        const stepFrame = (now) => {
          if (settled) return;
          if (session && (session.interrupted || session.pausedHandback || (_reviewIndex >= 0 && !replay))) {
            finishWait();
            return;
          }
          const tNow = typeof performance !== "undefined" && typeof performance.now === "function" ? now : Date.now();
          if (session && !replay && _isPlaybackFrozen()) {
            if (!pauseWaiting) {
              pauseWaiting = true;
              pausedAt = tNow;
              if (fallbackTimer) {
                clearTimeout(fallbackTimer);
                fallbackTimer = 0;
              }
              _waitWhilePaused(session).then(() => {
                pauseWaiting = false;
                if (settled) return;
                if (session.interrupted || session.pausedHandback || (_reviewIndex >= 0 && !replay)) {
                  finishWait();
                  return;
                }
                const resumeNow = typeof performance !== "undefined" && typeof performance.now === "function" ? performance.now() : Date.now();
                start += Math.max(0, resumeNow - pausedAt);
                const rem = Math.max(16, dur - Math.max(0, resumeNow - start));
                fallbackTimer = setTimeout(() => {
                  if (settled) return;
                  if (!session || (!session.interrupted && !session.pausedHandback && !_isPlaybackFrozen())) {
                    _cursorPos = { x: tx, y: ty };
                    cursor.classList.toggle("flip-left", tx > vw - 310);
                    cursor.classList.toggle("flip-top", ty > vh - 112);
                    cursor.style.translate = `${tx}px ${ty}px`;
                  }
                  finishWait();
                }, rem + 450);
                rafId = window.requestAnimationFrame(stepFrame);
              });
            }
            return;
          }
          const p = Math.min(1, Math.max(0, (tNow - start) / dur));
          const e = _easeInOutCubic(p);
          const bend = arc * Math.sin(Math.PI * p);
          const cx = Math.round(sx + dx * e);
          const cy = Math.round(sy + dy * e + bend);
          _cursorPos = { x: cx, y: cy };
          cursor.classList.toggle("flip-left", cx > vw - 310);
          cursor.classList.toggle("flip-top", cy > vh - 112);
          cursor.style.translate = `${cx}px ${cy}px`;
          if (p >= 1) {
            finishWait();
            return;
          }
          rafId = window.requestAnimationFrame(stepFrame);
        };
        rafId = window.requestAnimationFrame(stepFrame);
      });
      if (session && (session.interrupted || session.pausedHandback || (_reviewIndex >= 0 && !replay))) return;
    }

    _cursorPos = { x: tx, y: ty };
    cursor.classList.toggle("flip-left", tx > vw - 310);
    cursor.classList.toggle("flip-top", ty > vh - 112);
    cursor.style.translate = `${tx}px ${ty}px`;

    if (hl) {
      if (hasRect) {
        _showEl(hl);
        hl.classList.remove("is-idle");
        hl.classList.toggle("is-danger", !!danger);
        hl.classList.toggle("is-ghost", !!ghost);
        hl.style.translate = `${Math.round(rect.left - 2)}px ${Math.round(rect.top - 2)}px`;
        hl.style.width = `${Math.max(4, Math.round(rect.width + 4))}px`;
        hl.style.height = `${Math.max(4, Math.round(rect.height + 4))}px`;
      } else {
        _hideEl(hl);
      }
    }

    if (ripple && rippleEl) {
      if (_rippleTimer) clearTimeout(_rippleTimer);
      rippleEl.classList.remove("is-pulsing");
      void rippleEl.offsetWidth;
      rippleEl.classList.add("is-pulsing");
      _rippleTimer = setTimeout(() => {
        rippleEl.classList.remove("is-pulsing");
      }, 520);
    }
  }

  function _createSyntheticPointerEvent(type, { clientX, clientY, button = 0, buttons = 0 } = {}) {
    const init = {
      bubbles: true,
      cancelable: true,
      clientX: Number(clientX) || 0,
      clientY: Number(clientY) || 0,
      button,
      buttons,
      pointerId: 1,
      pointerType: "mouse",
      isPrimary: true,
    };
    if (typeof PointerEvent === "function") {
      try {
        return new PointerEvent(type, init);
      } catch (_) {}
    }
    if (typeof MouseEvent === "function") {
      try {
        return Object.assign(new MouseEvent(type, init), {
          pointerId: 1,
          pointerType: "mouse",
          isPrimary: true,
        });
      } catch (_) {}
    }
    const ev = typeof Event === "function" ? new Event(type, { bubbles: true, cancelable: true }) : { type };
    return Object.assign(ev, init);
  }

  function _isValidRect(rect) {
    return Boolean(
      rect && Number.isFinite(rect.width) && Number.isFinite(rect.height) && rect.width > 0 && rect.height > 0
    );
  }

  function _waitLayoutStable(session) {
    if (session && (session.interrupted || session.pausedHandback)) return Promise.resolve();
    if (typeof window !== "undefined" && typeof window.requestAnimationFrame === "function") {
      return new Promise((resolve) => {
        let settled = false;
        const done = () => {
          if (settled) return;
          settled = true;
          resolve();
        };
        const t = setTimeout(done, 24);
        window.requestAnimationFrame(() => {
          clearTimeout(t);
          done();
        });
      });
    }
    return Promise.resolve();
  }

  function _ensureConnectedRect(el, reacquireFn) {
    let cur = el;
    if (!cur || cur.isConnected === false || _isHiddenElem(cur)) {
      cur = typeof reacquireFn === "function" ? reacquireFn() : null;
    }
    if (!cur || cur.isConnected === false || _isHiddenElem(cur)) return null;
    let rect = typeof cur.getBoundingClientRect === "function" ? cur.getBoundingClientRect() : null;
    if (!_isValidRect(rect)) {
      const alt = typeof reacquireFn === "function" ? reacquireFn() : null;
      if (alt && alt !== cur && alt.isConnected !== false && !_isHiddenElem(alt)) {
        const altRect = typeof alt.getBoundingClientRect === "function" ? alt.getBoundingClientRect() : null;
        if (_isValidRect(altRect)) {
          cur = alt;
          rect = altRect;
        }
      }
    }
    if (!cur || cur.isConnected === false || !_isValidRect(rect)) return null;
    return { el: cur, rect };
  }

  async function _smoothDragElement(
    el,
    dx,
    dy,
    { label = "", danger = false, session = null, reacquireSource = null, dropEl = null, reacquireDrop = null } = {}
  ) {
    const vw = Number(window.innerWidth || 1280);
    const vh = Number(window.innerHeight || 800);
    await _waitLayoutStable(session);
    if (session && session.interrupted) {
      return { interrupted: true, dx: 0, dy: 0 };
    }
    const initCheck = _ensureConnectedRect(el, reacquireSource);
    if (!initCheck) {
      return { interrupted: false, failed: true, error: "target_detached", dx: 0, dy: 0 };
    }
    let curEl = initCheck.el;
    let rect = initCheck.rect;

    await _animateCursorTo(rect, { label, danger, ripple: true, center: true, session });
    if (session && session.interrupted) {
      return { interrupted: true, dx: 0, dy: 0 };
    }

    // 光标动画期间可能触发滚动/重绘，派发 pointerdown 前再次验证连通性并采样最新起点坐标
    const postAnimCheck = _ensureConnectedRect(curEl, reacquireSource);
    if (!postAnimCheck) {
      return { interrupted: false, failed: true, error: "target_detached", dx: 0, dy: 0 };
    }
    curEl = postAnimCheck.el;
    rect = postAnimCheck.rect;

    let useDx = Number(dx) || 0;
    let useDy = Number(dy) || 0;
    if (dropEl && useDx === 0 && useDy === 0) {
      await _smoothScrollIntoView(dropEl, session);
      if (session && session.interrupted) {
        return { interrupted: true, dx: 0, dy: 0 };
      }
      const dropCheck = _ensureConnectedRect(dropEl, reacquireDrop);
      if (!dropCheck) {
        return { interrupted: false, failed: true, error: "drop_target_not_found", dx: 0, dy: 0 };
      }
      const dstRect = dropCheck.rect;
      useDx = Math.round(dstRect.left + dstRect.width * 0.5 - (rect.left + rect.width * 0.5));
      useDy = Math.round(dstRect.top + dstRect.height * 0.5 - (rect.top + rect.height * 0.5));
    }

    const sx = Math.max(8, Math.min(vw - 8, Math.round(rect.left + rect.width * 0.5)));
    const sy = Math.max(8, Math.min(vh - 8, Math.round(rect.top + rect.height * 0.5)));
    const ex = Math.max(8, Math.min(vw - 8, Math.round(sx + useDx)));
    const ey = Math.max(8, Math.min(vh - 8, Math.round(sy + useDy)));

    if (typeof curEl.dispatchEvent === "function") {
      curEl.dispatchEvent(_createSyntheticPointerEvent("pointerdown", { clientX: sx, clientY: sy, button: 0, buttons: 1 }));
    }
    const moveTarget =
      typeof window !== "undefined" && typeof window.dispatchEvent === "function" ? window : curEl;
    const cursor = _byId("aiCursor");
    const hl = _byId("aiTargetHighlight");
    let lastX = sx;
    let lastY = sy;

    const syncVisualPos = (cx, cy) => {
      _cursorPos = { x: cx, y: cy };
      if (cursor) {
        cursor.classList.toggle("flip-left", cx > vw - 310);
        cursor.classList.toggle("flip-top", cy > vh - 112);
        cursor.style.translate = `${cx}px ${cy}px`;
      }
      if (hl && typeof curEl.getBoundingClientRect === "function") {
        const curRect = curEl.getBoundingClientRect();
        if (curRect && curRect.width > 0 && curRect.height > 0) {
          hl.style.translate = `${Math.round(curRect.left - 2)}px ${Math.round(curRect.top - 2)}px`;
          hl.style.width = `${Math.max(4, Math.round(curRect.width + 4))}px`;
          hl.style.height = `${Math.max(4, Math.round(curRect.height + 4))}px`;
        }
      }
    };

    try {
      const mx = ex - sx;
      const my = ey - sy;
      const dist = Math.hypot(mx, my);
      if (typeof window !== "undefined" && typeof window.requestAnimationFrame === "function" && dist > 1) {
        const reduced = _prefersReducedMotion();
        const dur = reduced ? 90 : Math.round(Math.max(260, Math.min(720, 220 + dist * 0.9)));
        await new Promise((resolve) => {
          const start =
            typeof performance !== "undefined" && typeof performance.now === "function" ? performance.now() : Date.now();
          let rafId = 0;
          let fallbackTimer = 0;
          let settled = false;
          const finishWait = () => {
            if (settled) return;
            settled = true;
            if (fallbackTimer) {
              clearTimeout(fallbackTimer);
              fallbackTimer = 0;
            }
            if (rafId && typeof window.cancelAnimationFrame === "function") {
              window.cancelAnimationFrame(rafId);
              rafId = 0;
            }
            if (session) session.waiters.delete(finishWait);
            resolve();
          };
          if (session) session.waiters.add(finishWait);
          fallbackTimer = setTimeout(() => {
            if (settled) return;
            if (!session || !session.interrupted) {
              lastX = ex;
              lastY = ey;
              if (typeof moveTarget.dispatchEvent === "function") {
                moveTarget.dispatchEvent(
                  _createSyntheticPointerEvent("pointermove", { clientX: ex, clientY: ey, button: 0, buttons: 1 })
                );
              }
              syncVisualPos(ex, ey);
            }
            finishWait();
          }, dur + 450);

          const stepDrag = (now) => {
            if (settled) return;
            if (session && session.interrupted) {
              finishWait();
              return;
            }
            const tNow =
              typeof performance !== "undefined" && typeof performance.now === "function" ? now : Date.now();
            const p = Math.min(1, Math.max(0, (tNow - start) / dur));
            const e = _easeInOutCubic(p);
            const cx = Math.round(sx + mx * e);
            const cy = Math.round(sy + my * e);
            lastX = cx;
            lastY = cy;
            if (typeof moveTarget.dispatchEvent === "function") {
              moveTarget.dispatchEvent(
                _createSyntheticPointerEvent("pointermove", { clientX: cx, clientY: cy, button: 0, buttons: 1 })
              );
            }
            syncVisualPos(cx, cy);
            if (p >= 1) {
              finishWait();
              return;
            }
            rafId = window.requestAnimationFrame(stepDrag);
          };
          rafId = window.requestAnimationFrame(stepDrag);
        });
      } else {
        const midX = Math.round((sx + ex) * 0.5);
        const midY = Math.round((sy + ey) * 0.5);
        if (typeof moveTarget.dispatchEvent === "function") {
          moveTarget.dispatchEvent(
            _createSyntheticPointerEvent("pointermove", { clientX: midX, clientY: midY, button: 0, buttons: 1 })
          );
          moveTarget.dispatchEvent(
            _createSyntheticPointerEvent("pointermove", { clientX: ex, clientY: ey, button: 0, buttons: 1 })
          );
        }
        lastX = ex;
        lastY = ey;
        syncVisualPos(ex, ey);
      }
    } finally {
      const endType = session && session.interrupted ? "pointercancel" : "pointerup";
      if (typeof moveTarget.dispatchEvent === "function") {
        moveTarget.dispatchEvent(
          _createSyntheticPointerEvent(endType, { clientX: lastX, clientY: lastY, button: 0, buttons: 0 })
        );
      }
    }

    return {
      interrupted: !!(session && session.interrupted),
      dx: lastX - sx,
      dy: lastY - sy,
    };
  }

  function _createSyntheticDataTransfer() {
    const store = new Map();
    return {
      dropEffect: "none",
      effectAllowed: "all",
      files: [],
      items: [],
      get types() {
        return Array.from(store.keys());
      },
      setData(format, data) {
        store.set(String(format || "text/plain"), String(data ?? ""));
      },
      getData(format) {
        const key = String(format || "text/plain");
        if (store.has(key)) return store.get(key);
        if (key === "text" && store.has("text/plain")) return store.get("text/plain");
        return "";
      },
      clearData(format) {
        if (format === undefined) store.clear();
        else store.delete(String(format));
      },
      setDragImage() {},
    };
  }

  function _createSyntheticDragEvent(type, { clientX = 0, clientY = 0, dataTransfer = null } = {}) {
    const init = {
      bubbles: true,
      cancelable: true,
      clientX: Number(clientX) || 0,
      clientY: Number(clientY) || 0,
    };
    let ev = null;
    if (typeof DragEvent === "function") {
      try {
        ev = new DragEvent(type, init);
      } catch (_) {
        ev = null;
      }
    }
    if (!ev && typeof MouseEvent === "function") {
      try {
        ev = new MouseEvent(type, init);
      } catch (_) {
        ev = null;
      }
    }
    if (!ev) {
      ev =
        typeof Event === "function"
          ? new Event(type, { bubbles: true, cancelable: true })
          : {
              type,
              defaultPrevented: false,
              preventDefault() {
                this.defaultPrevented = true;
              },
              stopPropagation() {},
            };
      Object.assign(ev, init);
    }
    if (typeof ev.preventDefault !== "function") {
      ev.preventDefault = function () {
        this.defaultPrevented = true;
      };
    }
    if (typeof ev.stopPropagation !== "function") {
      ev.stopPropagation = function () {};
    }
    if (dataTransfer) {
      try {
        Object.defineProperty(ev, "dataTransfer", {
          configurable: true,
          enumerable: true,
          value: dataTransfer,
        });
      } catch (_) {
        try {
          ev.dataTransfer = dataTransfer;
        } catch (_2) {}
      }
    }
    return ev;
  }

  function _pickHtml5DropPoint(dropEl, position, vw, vh) {
    const r = dropEl && typeof dropEl.getBoundingClientRect === "function" ? dropEl.getBoundingClientRect() : null;
    if (!r || (r.width <= 0 && r.height <= 0)) return null;
    const cx = Math.max(8, Math.min(vw - 8, Math.round(r.left + r.width * 0.5)));
    let rawY = r.top + r.height * 0.5;
    if (position === "before") {
      rawY = r.top + Math.max(2, Math.min(r.height * 0.22, r.height * 0.5 - 2));
    } else if (position === "after") {
      rawY = r.top + Math.min(r.height - 2, Math.max(r.height * 0.78, r.height * 0.5 + 2));
    }
    const cy = Math.max(8, Math.min(vh - 8, Math.round(rawY)));
    return { x: cx, y: cy };
  }

  function _hitElementAtPoint(x, y, fallbackEl) {
    if (typeof document !== "undefined" && typeof document.elementFromPoint === "function") {
      try {
        const hit = document.elementFromPoint(x, y);
        if (hit && !_isAiOverlayElem(hit)) return hit;
      } catch (_) {}
    }
    return fallbackEl || null;
  }

  /** 对原生 draggable 元素（如新版快照卡片）模拟完整 HTML5 拖放生命周期，保留虚拟光标动画与实时插入线。 */
  async function _smoothHtml5DragElement(
    el,
    { dx = 0, dy = 0, dropEl = null, position = "", label = "", danger = false, session = null, reacquireSource = null, reacquireDrop = null, hasDropSpec = false } = {}
  ) {
    const vw = Number(window.innerWidth || 1280);
    const vh = Number(window.innerHeight || 800);
    await _waitLayoutStable(session);
    if (session && session.interrupted) {
      return { interrupted: true, dx: 0, dy: 0, dropped: false };
    }
    const initCheck = _ensureConnectedRect(el, reacquireSource);
    if (!initCheck) {
      return { interrupted: false, failed: true, error: "target_detached", dx: 0, dy: 0, dropped: false };
    }
    let curEl = initCheck.el;
    let rect = initCheck.rect;

    await _animateCursorTo(rect, { label, danger, ripple: true, center: true, session });
    if (session && session.interrupted) {
      return { interrupted: true, dx: 0, dy: 0, dropped: false };
    }

    const postAnimCheck = _ensureConnectedRect(curEl, reacquireSource);
    if (!postAnimCheck) {
      return { interrupted: false, failed: true, error: "target_detached", dx: 0, dy: 0, dropped: false };
    }
    curEl = postAnimCheck.el;
    rect = postAnimCheck.rect;

    const sx = Math.max(8, Math.min(vw - 8, Math.round(rect.left + rect.width * 0.5)));
    const sy = Math.max(8, Math.min(vh - 8, Math.round(rect.top + rect.height * 0.5)));
    let ex = Math.max(8, Math.min(vw - 8, Math.round(sx + (Number(dx) || 0))));
    let ey = Math.max(8, Math.min(vh - 8, Math.round(sy + (Number(dy) || 0))));

    const dt = _createSyntheticDataTransfer();
    const startEv = _createSyntheticDragEvent("dragstart", { clientX: sx, clientY: sy, dataTransfer: dt });
    if (typeof curEl.dispatchEvent === "function") {
      curEl.dispatchEvent(startEv);
    }
    if (startEv && startEv.defaultPrevented) {
      return { interrupted: false, dx: 0, dy: 0, dropped: false, cancelled: true };
    }

    const cursor = _byId("aiCursor");
    let lastX = sx;
    let lastY = sy;
    let dropped = false;
    let curDropEl = dropEl;
    const listFallback = (typeof curEl.closest === "function" && curEl.closest("#snapshotList")) || curEl.parentElement || curEl;

    const syncCursor = (cx, cy) => {
      _cursorPos = { x: cx, y: cy };
      if (cursor) {
        cursor.classList.toggle("flip-left", cx > vw - 310);
        cursor.classList.toggle("flip-top", cy > vh - 112);
        cursor.style.translate = `${cx}px ${cy}px`;
      }
    };

    const emitDragOver = (cx, cy, preferredEl) => {
      const overTarget = preferredEl || _hitElementAtPoint(cx, cy, listFallback);
      if (overTarget && typeof overTarget.dispatchEvent === "function") {
        overTarget.dispatchEvent(_createSyntheticDragEvent("dragover", { clientX: cx, clientY: cy, dataTransfer: dt }));
      }
      return overTarget;
    };

    try {
      // 长列表中落点目标可能位于视口外：先将其滚入可见区再读取矩形计算精确 before/after 坐标，避免视口钳制导致方向反转
      if (curDropEl || hasDropSpec) {
        if (curDropEl) {
          await _smoothScrollIntoView(curDropEl, session);
          if (session && session.interrupted) {
            return { interrupted: true, dx: 0, dy: 0, dropped: false };
          }
          await _waitLayoutStable(session);
        }
        const dropCheck = _ensureConnectedRect(curDropEl, reacquireDrop);
        const pt = dropCheck ? _pickHtml5DropPoint(dropCheck.el, position, vw, vh) : null;
        if (!dropCheck || !pt) {
          return { interrupted: false, failed: true, error: "drop_target_not_found", dx: 0, dy: 0, dropped: false };
        }
        curDropEl = dropCheck.el;
        ex = pt.x;
        ey = pt.y;
      }
      const mx = ex - sx;
      const my = ey - sy;
      const dist = Math.hypot(mx, my);
      if (typeof window !== "undefined" && typeof window.requestAnimationFrame === "function" && dist > 1) {
        const reduced = _prefersReducedMotion();
        const dur = reduced ? 90 : Math.round(Math.max(260, Math.min(720, 220 + dist * 0.9)));
        await new Promise((resolve) => {
          const start =
            typeof performance !== "undefined" && typeof performance.now === "function" ? performance.now() : Date.now();
          let rafId = 0;
          let fallbackTimer = 0;
          let settled = false;
          const finishWait = () => {
            if (settled) return;
            settled = true;
            if (fallbackTimer) {
              clearTimeout(fallbackTimer);
              fallbackTimer = 0;
            }
            if (rafId && typeof window.cancelAnimationFrame === "function") {
              window.cancelAnimationFrame(rafId);
              rafId = 0;
            }
            if (session) session.waiters.delete(finishWait);
            resolve();
          };
          if (session) session.waiters.add(finishWait);
          fallbackTimer = setTimeout(() => {
            if (settled) return;
            if (!session || !session.interrupted) {
              lastX = ex;
              lastY = ey;
              emitDragOver(ex, ey, curDropEl);
              syncCursor(ex, ey);
            }
            finishWait();
          }, dur + 450);

          const stepDrag = (now) => {
            if (settled) return;
            if (session && session.interrupted) {
              finishWait();
              return;
            }
            const tNow =
              typeof performance !== "undefined" && typeof performance.now === "function" ? now : Date.now();
            const p = Math.min(1, Math.max(0, (tNow - start) / dur));
            const eased = _easeInOutCubic(p);
            const cx = Math.round(sx + mx * eased);
            const cy = Math.round(sy + my * eased);
            lastX = cx;
            lastY = cy;
            emitDragOver(cx, cy, p >= 0.9 ? curDropEl : null);
            syncCursor(cx, cy);
            if (p >= 1) {
              finishWait();
              return;
            }
            rafId = window.requestAnimationFrame(stepDrag);
          };
          rafId = window.requestAnimationFrame(stepDrag);
        });
      } else {
        const midX = Math.round((sx + ex) * 0.5);
        const midY = Math.round((sy + ey) * 0.5);
        emitDragOver(midX, midY, curDropEl);
        emitDragOver(ex, ey, curDropEl);
        lastX = ex;
        lastY = ey;
        syncCursor(ex, ey);
      }

      if (!session || !session.interrupted) {
        if (curDropEl && curDropEl.isConnected === false && typeof reacquireDrop === "function") {
          const freshDrop = reacquireDrop();
          if (freshDrop && freshDrop.isConnected !== false) curDropEl = freshDrop;
        }
        const finalTarget = curDropEl || _hitElementAtPoint(lastX, lastY, listFallback);
        if (finalTarget && typeof finalTarget.dispatchEvent === "function") {
          finalTarget.dispatchEvent(
            _createSyntheticDragEvent("dragover", { clientX: lastX, clientY: lastY, dataTransfer: dt })
          );
          finalTarget.dispatchEvent(
            _createSyntheticDragEvent("drop", { clientX: lastX, clientY: lastY, dataTransfer: dt })
          );
          dropped = true;
        }
      }
    } finally {
      if (typeof curEl.dispatchEvent === "function") {
        curEl.dispatchEvent(_createSyntheticDragEvent("dragend", { clientX: lastX, clientY: lastY, dataTransfer: dt }));
      }
    }

    return {
      interrupted: !!(session && session.interrupted),
      dx: lastX - sx,
      dy: lastY - sy,
      dropped,
    };
  }

  function _findSnapCardByPath(targetPath) {
    const list = _byId("snapshotList");
    if (!list || !targetPath || typeof list.querySelectorAll !== "function") return null;
    const norm = String(targetPath).replace(/\//g, "\\").replace(/\\+$/, "").toLowerCase();
    for (const card of list.querySelectorAll(".snap, .snap-item")) {
      const p = String((card.dataset && card.dataset.path) || "")
        .replace(/\//g, "\\")
        .replace(/\\+$/, "")
        .toLowerCase();
      if (p && p === norm) return card;
    }
    return null;
  }

  function _findSnapFolderByName(folderName) {
    const list = _byId("snapshotList");
    if (!list || typeof list.querySelectorAll !== "function") return null;
    const raw = String(folderName ?? "").trim();
    const want = raw === "__unfiled__" || raw === "未归类" || raw === "Unfiled" ? "" : raw;
    for (const sec of list.querySelectorAll(".snap-folder")) {
      const cur = String((sec.dataset && sec.dataset.folder) || "");
      if (cur === want) return sec;
    }
    return null;
  }

  function _hasDragDropTargetSpec(step) {
    return !!(
      step &&
      (step.to_ref ||
        step.to_id ||
        step.to_selector ||
        step.to_path ||
        (step.to_folder !== undefined && step.to_folder !== null))
    );
  }

  function _reacquireSourceTarget(step) {
    if (!step) return null;
    if (step.path) {
      const row = _findTreeRowByPath(step.path);
      if (row) return row;
      const snapCard = _findSnapCardByPath(step.path);
      if (snapCard) return snapCard;
    }
    if (step.id) {
      const byId = _byId(step.id);
      if (byId) return _cselectVisualEl(byId);
    }
    if (step.selector && typeof document.querySelector === "function") {
      try {
        const found = document.querySelector(step.selector);
        if (found) return _cselectVisualEl(found);
      } catch (_) {}
    }
    if (step.ref && _refMap.has(step.ref)) {
      const cached = _refMap.get(step.ref);
      if (cached && cached.isConnected !== false) return cached;
    }
    return null;
  }

  function _resolveDragDropTarget(step) {
    if (!step) return null;
    if (step.to_ref && _refMap.has(step.to_ref)) {
      const cached = _refMap.get(step.to_ref);
      if (cached && cached.isConnected !== false) return cached;
    }
    if (step.to_folder !== undefined && step.to_folder !== null) {
      const folderEl = _findSnapFolderByName(step.to_folder);
      if (folderEl) return folderEl;
    }
    if (step.to_path) {
      const card = _findSnapCardByPath(step.to_path);
      if (card) return card;
      const row = _findTreeRowByPath(step.to_path);
      if (row) return row;
    }
    if (step.to_id) {
      const byId = _byId(step.to_id);
      if (byId) return _cselectVisualEl(byId);
    }
    if (step.to_selector && typeof document.querySelector === "function") {
      try {
        const found = document.querySelector(step.to_selector);
        if (found) return _cselectVisualEl(found);
      } catch (_) {}
    }
    return null;
  }

  function _reacquireDropTarget(step) {
    if (!step) return null;
    if (step.to_folder !== undefined && step.to_folder !== null) {
      const folderEl = _findSnapFolderByName(step.to_folder);
      if (folderEl) return folderEl;
    }
    if (step.to_path) {
      const card = _findSnapCardByPath(step.to_path);
      if (card) return card;
      const row = _findTreeRowByPath(step.to_path);
      if (row) return row;
    }
    if (step.to_id) {
      const byId = _byId(step.to_id);
      if (byId) return _cselectVisualEl(byId);
    }
    if (step.to_selector && typeof document.querySelector === "function") {
      try {
        const found = document.querySelector(step.to_selector);
        if (found) return _cselectVisualEl(found);
      } catch (_) {}
    }
    if (step.to_ref && _refMap.has(step.to_ref)) {
      const cached = _refMap.get(step.to_ref);
      if (cached && cached.isConnected !== false) return cached;
    }
    return null;
  }

  function _normSnapCardPath(p) {
    return String(p || "").replace(/\//g, "\\").replace(/\\+$/, "").toLowerCase();
  }

  function _getSnapCardFolder(card) {
    const f = card && typeof card.closest === "function" ? card.closest(".snap-folder") : null;
    return f && f.dataset ? String(f.dataset.folder || "") : "";
  }

  function _getSnapshotDomOrder(list) {
    if (!list || typeof list.querySelectorAll !== "function") return [];
    const out = [];
    for (const c of list.querySelectorAll(".snap, .snap-item")) {
      const np = _normSnapCardPath(c && c.dataset ? c.dataset.path : "");
      if (np) out.push(np);
    }
    return out;
  }

  function _sameStringList(a, b) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
    for (let i = 0; i < a.length; i += 1) {
      if (a[i] !== b[i]) return false;
    }
    return true;
  }

  function _countErrorToasts() {
    const stack = _byId("toastStack");
    if (!stack || typeof stack.querySelectorAll !== "function") return 0;
    let cnt = 0;
    for (const node of stack.querySelectorAll(".toast")) {
      if (
        node &&
        node.classList &&
        (node.classList.contains("error") || node.classList.contains("is-error") || node.classList.contains("toast-error"))
      ) {
        cnt += 1;
      }
    }
    return cnt;
  }

  function _captureSeparatorDragBaseline(el, effDx, effDy) {
    if (!el) return null;
    const eid = String(el.id || "");
    const role = typeof el.getAttribute === "function" ? el.getAttribute("role") : "";
    let spec = null;
    if (eid === "sidebarResizer") {
      spec = { panel: _byId("sidebar"), cssVar: "--sidebar-w", prop: "width", min: 180, max: 520, dragSign: 1 };
    } else if (eid === "toolPanelResizer") {
      spec = { panel: _byId("toolPanel"), cssVar: "--tool-panel-w", prop: "width", min: 240, max: 640, dragSign: -1 };
    } else if (eid === "searchPanelResizer") {
      const main = typeof document.querySelector === "function" ? document.querySelector(".main") : null;
      const maxH = main && main.clientHeight > 0 ? Math.floor(main.clientHeight * 0.7) : 900;
      spec = { panel: _byId("searchPanel"), cssVar: "--search-panel-h", prop: "height", min: 120, max: maxH, dragSign: 1 };
    } else if (role === "separator") {
      const ctrlId = typeof el.getAttribute === "function" ? el.getAttribute("aria-controls") : "";
      const ctrlEl = ctrlId ? _byId(ctrlId) : null;
      if (ctrlEl) {
        const ori = el.getAttribute("aria-orientation");
        spec = {
          panel: ctrlEl,
          cssVar: "",
          prop: ori === "horizontal" ? "height" : "width",
          min: 0,
          max: Infinity,
          dragSign: 1,
        };
      }
    }
    if (!spec) return null;

    const readMetric = () => {
      const rootStyle = document && document.documentElement && document.documentElement.style;
      const cssVal =
        spec.cssVar && rootStyle && typeof rootStyle.getPropertyValue === "function"
          ? String(rootStyle.getPropertyValue(spec.cssVar) || "").trim()
          : "";
      const inlineVal =
        spec.panel && spec.panel.style ? String(spec.panel.style[spec.prop] || "").trim() : "";
      const r =
        spec.panel && typeof spec.panel.getBoundingClientRect === "function"
          ? spec.panel.getBoundingClientRect()
          : null;
      const rectVal = r && Number.isFinite(r[spec.prop]) ? Number(r[spec.prop]) : 0;
      return { cssVal, inlineVal, rectVal };
    };

    const before = readMetric();
    const hasObservablePanel = Boolean(spec.panel || before.cssVal);
    if (!hasObservablePanel) return null;

    const curNum = parseFloat(before.cssVal) || parseFloat(before.inlineVal) || before.rectVal || 0;
    const axisDelta = (spec.prop === "width" ? Number(effDx || 0) : Number(effDy || 0)) * (spec.dragSign || 1);
    const atBoundary =
      curNum > 0 &&
      Number.isFinite(spec.min) &&
      Number.isFinite(spec.max) &&
      ((curNum <= spec.min + 1 && axisDelta < 0) || (curNum >= spec.max - 1 && axisDelta > 0));

    return { spec, before, readMetric, axisDelta, atBoundary };
  }

  async function _verifySeparatorDragEffect(baseline, session) {
    if (!baseline) return true;
    await _waitLayoutStable(session);
    if (session && session.interrupted) return true;
    const after = baseline.readMetric();
    const b = baseline.before;
    if (Math.abs(after.rectVal - b.rectVal) >= 1) return true;
    if (after.cssVal && after.cssVal !== b.cssVal) return true;
    if (after.inlineVal && after.inlineVal !== b.inlineVal) return true;
    if (baseline.atBoundary) return true;
    return false;
  }

  function _captureSnapDragBaseline(el) {
    if (!el || !el.classList || !(el.classList.contains("snap") || el.classList.contains("snap-item"))) {
      return null;
    }
    const list = _byId("snapshotList");
    const cardPath = _normSnapCardPath(el.dataset && el.dataset.path);
    if (!list || !cardPath) return null;
    const hasAsyncApi = Boolean(
      typeof state === "object" &&
        state &&
        state.api &&
        (typeof state.api.set_snapshot_order === "function" || typeof state.api.move_snapshot_to_folder === "function")
    );
    return {
      cardPath,
      beforeFolder: _getSnapCardFolder(el),
      beforeOrder: _getSnapshotDomOrder(list),
      beforeErrToasts: _countErrorToasts(),
      hasAsyncApi,
    };
  }

  async function _verifySnapDragEffect(baseline, session) {
    if (!baseline) return true;
    const isChanged = () => {
      const curCard = _findSnapCardByPath(baseline.cardPath);
      const afterFolder = curCard ? _getSnapCardFolder(curCard) : baseline.beforeFolder;
      const afterOrder = _getSnapshotDomOrder(_byId("snapshotList"));
      return afterFolder !== baseline.beforeFolder || !_sameStringList(afterOrder, baseline.beforeOrder);
    };
    const hasErrToast = () => _countErrorToasts() > baseline.beforeErrToasts;

    for (let k = 0; k < 4; k += 1) {
      await Promise.resolve();
    }
    if (session && session.interrupted) return true;

    if (baseline.hasAsyncApi) {
      const deadline = Date.now() + 800;
      let sawChanged = isChanged();
      while (!sawChanged && Date.now() < deadline) {
        if (session && session.interrupted) return true;
        if (hasErrToast()) return false;
        await new Promise((r) => setTimeout(r, 20));
        sawChanged = isChanged();
      }
      if (!sawChanged || hasErrToast()) return false;
      // 观察短暂窗口确认异步持久化未触发 rollback 回滚
      await new Promise((r) => setTimeout(r, 50));
      if (session && session.interrupted) return true;
      return isChanged() && !hasErrToast();
    }

    if (isChanged() && !hasErrToast()) return true;
    await new Promise((r) => setTimeout(r, 16));
    if (session && session.interrupted) return true;
    return isChanged() && !hasErrToast();
  }

  function _findTreeRowByPath(targetPath) {
    if (targetPath === undefined || targetPath === null) return null;
    const millerWrap = _byId("v2MillerWrap");
    const isMiller = Boolean(millerWrap && !_isHiddenElem(millerWrap));
    const norm = String(targetPath).replace(/\//g, "\\");
    const want = norm.toLowerCase();
    if (isMiller) {
      const mRight = _byId("v2MillerRight");
      if (mRight && typeof mRight.querySelectorAll === "function" && norm) {
        for (const row of mRight.querySelectorAll(".node")) {
          const p = String((row.dataset && row.dataset.path) || "").replace(/\//g, "\\").toLowerCase();
          if (p === want) return row;
        }
      }
      const mLeft = _byId("v2MillerLeft");
      if (mLeft && typeof mLeft.querySelectorAll === "function") {
        for (const row of mLeft.querySelectorAll(".v2-miller-item")) {
          const rawP = row.dataset && row.dataset.path !== undefined ? String(row.dataset.path) : null;
          if (rawP === null) continue;
          const p = rawP.replace(/\//g, "\\").toLowerCase();
          if (p === want) return row;
        }
      }
    }
    const tree = _byId("tree");
    if (!tree || !norm) return null;
    if (typeof cssEscapeAttr === "function") {
      const exact = tree.querySelector(`.node[data-path="${cssEscapeAttr(norm)}"]`);
      if (exact) return exact;
    }
    for (const row of tree.querySelectorAll(".node")) {
      const p = String((row.dataset && row.dataset.path) || "").replace(/\//g, "\\").toLowerCase();
      if (p === want) return row;
    }
    return null;
  }

  async function _resolveTarget(step, session) {
    if (step.ref && _refMap.has(step.ref)) {
      const cached = _refMap.get(step.ref);
      if (cached && cached.isConnected !== false) return cached;
    }
    if (step.path) {
      let row = _findTreeRowByPath(step.path);
      if (!row) {
        const snapCard = _findSnapCardByPath(step.path);
        if (snapCard) return snapCard;
      }
      if (!row && typeof locateTreePath === "function" && typeof state !== "undefined" && state.compared) {
        await locateTreePath(step.path, { silent: true });
        if (session && session.interrupted) return null;
        row = _findTreeRowByPath(step.path);
      }
      if (row) return row;
    }
    if (step.id) {
      const byId = _byId(step.id);
      if (byId) return _radioVisualEl(_cselectVisualEl(byId));
    }
    if (step.selector && typeof document.querySelector === "function") {
      try {
        const found = document.querySelector(step.selector);
        if (found) return _radioVisualEl(_cselectVisualEl(found));
      } catch (_) {}
    }
    return null;
  }

  function _waitInterruptible(ms, session) {
    const dur = Math.max(0, Number(ms) || 0);
    if (session && (session.interrupted || session.pausedHandback)) return Promise.resolve();
    if (!dur) return _waitWhilePaused(session);
    return new Promise((resolve) => {
      let remaining = dur;
      let startedAt = 0;
      let timer = 0;
      let settled = false;
      const clearT = () => {
        if (timer) {
          clearTimeout(timer);
          timer = 0;
        }
      };
      const done = () => {
        if (settled) return;
        settled = true;
        clearT();
        _pauseWatchdogCallbacks.delete(sync);
        if (session) session.waiters.delete(done);
        resolve();
      };
      const sync = () => {
        if (settled) return;
        if (session && (session.interrupted || session.pausedHandback)) {
          done();
          return;
        }
        if (_isPlaybackFrozen()) {
          if (timer) {
            remaining = Math.max(0, remaining - Math.max(0, Date.now() - startedAt));
            clearT();
          }
          return;
        }
        if (!timer) {
          if (remaining <= 0) {
            done();
            return;
          }
          startedAt = Date.now();
          timer = setTimeout(done, remaining);
        }
      };
      _pauseWatchdogCallbacks.add(sync);
      if (session) session.waiters.add(done);
      sync();
    });
  }

  function _waitWhilePaused(session) {
    if (!_isPlaybackFrozen()) return Promise.resolve();
    if (session && (session.interrupted || session.pausedHandback)) return Promise.resolve();
    return new Promise((resolve) => {
      let settled = false;
      const done = () => {
        if (settled) return;
        if (_isPlaybackFrozen() && !(session && (session.interrupted || session.pausedHandback))) {
          return;
        }
        settled = true;
        _pauseWaiters.delete(done);
        if (session) session.waiters.delete(done);
        resolve();
      };
      _pauseWaiters.add(done);
      if (session) session.waiters.add(done);
    });
  }

  function _waitWithPlayback(rawMs, session, { showProgress = true } = {}) {
    const totalDur = _effectiveWaitMs(rawMs);
    if (session && (session.interrupted || session.pausedHandback)) return Promise.resolve();
    if (!totalDur) return _waitWhilePaused(session);

    return new Promise((resolve) => {
      let remaining = totalDur;
      let startedAt = 0;
      let waitTimer = 0;
      let tickTimer = 0;
      let settled = false;
      const useBar = Boolean(showProgress && totalDur >= 120 && _byId("aiStepProgressFill"));

      const clearTimers = () => {
        if (waitTimer) {
          clearTimeout(waitTimer);
          waitTimer = 0;
        }
        if (tickTimer) {
          clearTimeout(tickTimer);
          tickTimer = 0;
        }
      };

      const finish = () => {
        if (settled) return;
        settled = true;
        clearTimers();
        _pauseWatchdogCallbacks.delete(syncTimers);
        _skipWaiters.delete(onSkip);
        if (session) session.waiters.delete(onAbort);
        if (useBar) _updateStepProgressBar(0);
        resolve();
      };

      const onAbort = () => finish();
      const onSkip = () => {
        remaining = 0;
        finish();
      };

      const scheduleTick = () => {
        if (!useBar || settled || _isStepCountdownFrozen()) return;
        const left = Math.max(0, remaining - Math.max(0, Date.now() - startedAt));
        _updateStepProgressBar(left / totalDur);
        if (left > 0) {
          tickTimer = setTimeout(scheduleTick, 48);
        }
      };

      const syncTimers = () => {
        if (settled) return;
        if (session && (session.interrupted || session.pausedHandback)) {
          finish();
          return;
        }
        if (_isStepCountdownFrozen()) {
          if (waitTimer) {
            remaining = Math.max(0, remaining - Math.max(0, Date.now() - startedAt));
            clearTimers();
          }
          if (useBar && !_replaySession) {
            _updateStepProgressBar(_reviewIndex >= 0 ? 0 : remaining / totalDur);
          }
          return;
        }
        if (!waitTimer) {
          if (remaining <= 0) {
            finish();
            return;
          }
          startedAt = Date.now();
          waitTimer = setTimeout(() => {
            remaining = 0;
            finish();
          }, remaining);
          if (useBar) {
            _updateStepProgressBar(remaining / totalDur);
            tickTimer = setTimeout(scheduleTick, 48);
          }
        }
      };

      _pauseWatchdogCallbacks.add(syncTimers);
      _skipWaiters.add(onSkip);
      if (session) session.waiters.add(onAbort);
      syncTimers();
    });
  }

  function _createPausableTimer(budgetMs, session, onTimeout) {
    let remaining = Math.max(1, Number(budgetMs) || 1);
    let startedAt = 0;
    let timer = 0;
    let destroyed = false;

    const fire = () => {
      timer = 0;
      if (destroyed) return;
      destroy();
      onTimeout();
    };

    const sync = () => {
      if (destroyed) return;
      if (session && (session.interrupted || session.pausedHandback)) {
        destroy();
        return;
      }
      if (_isPlaybackFrozen()) {
        if (timer) {
          remaining = Math.max(1, remaining - Math.max(0, Date.now() - startedAt));
          clearTimeout(timer);
          timer = 0;
        }
        return;
      }
      if (!timer) {
        startedAt = Date.now();
        timer = setTimeout(fire, remaining);
      }
    };

    const destroy = () => {
      if (destroyed) return;
      destroyed = true;
      if (timer) {
        clearTimeout(timer);
        timer = 0;
      }
      _pauseWatchdogCallbacks.delete(sync);
    };

    _pauseWatchdogCallbacks.add(sync);
    sync();
    return { destroy, sync };
  }

  function _interruptActiveRun(reason) {
    _cancelReplayLoop();
    if (!_activeRun || _activeRun.interrupted) return;
    _activeRun.interrupted = true;
    _activeRun.interruptedBy = reason || "user";
    const stepSess = _activeRun.currentStepSession;
    if (stepSess && !stepSess.interrupted) {
      stepSess.interrupted = true;
      stepSess.interruptedBy = _activeRun.interruptedBy;
      for (const fn of Array.from(stepSess.waiters)) {
        try {
          fn();
        } catch (_) {}
      }
      stepSess.waiters.clear();
    }
    for (const fn of Array.from(_activeRun.waiters)) {
      try {
        fn();
      } catch (_) {}
    }
    _activeRun.waiters.clear();
  }

  function _isOutsideViewportRect(el, rect) {
    if (!rect || rect.width <= 0 || rect.height <= 0) return false;
    const vw = Number(window.innerWidth || 1280);
    const vh = Number(window.innerHeight || 800);
    if (rect.top < 24 || rect.bottom > vh - 24 || rect.left < 0 || rect.right > vw) {
      return true;
    }
    const scroller =
      _findScrollParent(el) ||
      (typeof el.closest === "function"
        ? el.closest(
            "#treeWrap, #v2MillerLeft, #v2MillerRight, .v2-miller-body, #snapshotList, #searchList, #pendingList, #pathPickerList"
          )
        : null);
    if (scroller && typeof scroller.getBoundingClientRect === "function") {
      const sr = scroller.getBoundingClientRect();
      if (sr.width > 0 && sr.height > 0 && (rect.top < sr.top + 8 || rect.bottom > sr.bottom - 8)) {
        return true;
      }
    }
    return false;
  }

  function _isSearchPreheatingInput(el) {
    if (!el || el.id !== "treeSearchInput" || !el.readOnly) return false;
    const wrap = _byId("treeSearchWrap");
    const st = typeof state === "object" && state ? state : null;
    return Boolean(
      (el.classList && el.classList.contains("is-preheating")) ||
        (wrap && wrap.classList && wrap.classList.contains("is-preheating")) ||
        (st && st.searchPreheat === "started")
    );
  }

  async function _waitForInputWritable(el, session, { timeoutMs = 8000 } = {}) {
    const budget = Math.max(0, Number(timeoutMs) || 0);
    if (!el || !el.readOnly || !_isSearchPreheatingInput(el)) return true;
    let remaining = budget;
    const pollMs = 50;
    while (remaining > 0) {
      if (session && (session.interrupted || session.pausedHandback)) return false;
      if (_isPlaybackFrozen()) {
        await _waitWhilePaused(session);
        if (session && (session.interrupted || session.pausedHandback)) return false;
      }
      if (!el.readOnly || !_isSearchPreheatingInput(el)) return !el.readOnly;
      const stepWait = Math.min(pollMs, remaining);
      await _waitInterruptible(stepWait, session);
      if (session && (session.interrupted || session.pausedHandback)) return false;
      if (!_isPlaybackFrozen()) remaining -= stepWait;
      if (!el.readOnly || !_isSearchPreheatingInput(el)) return !el.readOnly;
    }
    return !el.readOnly;
  }

  function _validateStepTarget(
    el,
    act,
    { allowHiddenSearchOpen = false, allowPreheatingReadonly = false } = {}
  ) {
    if (!el) return { error: "target_not_found" };
    if (_isAiOverlayElem(el)) return { error: "target_forbidden" };

    const modal = _detectActiveModal();
    const inOpenCtxMenu =
      typeof el.closest === "function" &&
      (() => {
        const m = el.closest(".ctx-menu, .rd-cselect-menu, #dropdown");
        return Boolean(m && !_isHiddenElem(m));
      })();
    if (modal && modal.el && !inOpenCtxMenu && !_isInsideContainer(el, modal.el)) {
      return { error: "blocked_by_modal", modal_id: modal.id || "" };
    }
    if (!allowHiddenSearchOpen && _isHiddenElem(el)) {
      return { error: "target_hidden" };
    }
    const radioCtrl = _radioNativeEl(el);
    if ((act === "click" || act === "right_click" || act === "input" || act === "drag") && (el.disabled || (radioCtrl && radioCtrl.disabled))) {
      return { error: "target_disabled" };
    }
    if (act === "input") {
      const nativeSel = _cselectNativeEl(el);
      const tag = String(el.tagName || "").toUpperCase();
      if (tag !== "INPUT" && tag !== "TEXTAREA" && tag !== "SELECT" && !nativeSel && !radioCtrl) {
        return { error: "not_inputtable" };
      }
      if (nativeSel && nativeSel.disabled) {
        return { error: "target_disabled" };
      }
      if (el.readOnly && !(allowPreheatingReadonly && _isSearchPreheatingInput(el))) {
        return { error: "target_readonly" };
      }
    }
    return null;
  }

  function _findScrollParent(el) {
    let cur = el ? el.parentElement : null;
    while (cur && cur !== document.body && cur !== document.documentElement) {
      const sh = Number(cur.scrollHeight || 0);
      const ch = Number(cur.clientHeight || 0);
      if (sh > ch + 2) {
        if (typeof window.getComputedStyle === "function") {
          try {
            const ov = window.getComputedStyle(cur).overflowY;
            if (ov === "auto" || ov === "scroll" || ov === "overlay") return cur;
          } catch (_) {
            return cur;
          }
        } else {
          return cur;
        }
      }
      cur = cur.parentElement;
    }
    return null;
  }

  async function _smoothScrollContainer(container, deltaY, session) {
    if (!container) return;
    const dy = Number(deltaY || 0);
    if (!dy) return;
    const hasRaf = typeof window !== "undefined" && typeof window.requestAnimationFrame === "function";
    if (!hasRaf || container.scrollTop === undefined) {
      if (typeof container.scrollBy === "function") {
        container.scrollBy({ top: dy, behavior: "smooth" });
      } else {
        container.scrollTop = Number(container.scrollTop || 0) + dy;
      }
      return;
    }
    const startTop = Number(container.scrollTop || 0);
    const maxTop = Math.max(0, Number(container.scrollHeight || 0) - Number(container.clientHeight || 0));
    const targetTop = Math.max(0, Math.min(maxTop || startTop + dy, startTop + dy));
    const actualDelta = targetTop - startTop;
    if (Math.abs(actualDelta) < 2) {
      container.scrollTop = targetTop;
      return;
    }
    const reduced = _prefersReducedMotion();
    const dur = reduced ? 80 : Math.round(Math.max(240, Math.min(460, 180 + Math.abs(actualDelta) * 0.25)));
    await new Promise((resolve) => {
      const t0 = typeof performance !== "undefined" && typeof performance.now === "function" ? performance.now() : Date.now();
      let rafId = 0;
      let fallbackTimer = 0;
      let settled = false;
      const done = () => {
        if (settled) return;
        settled = true;
        if (fallbackTimer) {
          clearTimeout(fallbackTimer);
          fallbackTimer = 0;
        }
        if (rafId && typeof window.cancelAnimationFrame === "function") {
          window.cancelAnimationFrame(rafId);
          rafId = 0;
        }
        if (session) session.waiters.delete(done);
        resolve();
      };
      if (session) session.waiters.add(done);
      fallbackTimer = setTimeout(() => {
        if (settled) return;
        if (!session || !session.interrupted) {
          container.scrollTop = targetTop;
        }
        done();
      }, dur + 450);
      const step = (now) => {
        if (settled) return;
        if (session && session.interrupted) {
          done();
          return;
        }
        const tNow = typeof performance !== "undefined" && typeof performance.now === "function" ? now : Date.now();
        const p = Math.min(1, Math.max(0, (tNow - t0) / dur));
        container.scrollTop = Math.round(startTop + actualDelta * _easeInOutCubic(p));
        if (p >= 1) {
          done();
          return;
        }
        rafId = window.requestAnimationFrame(step);
      };
      rafId = window.requestAnimationFrame(step);
    });
  }

  async function _smoothScrollIntoView(el, session) {
    if (!el) return;
    const rect0 = typeof el.getBoundingClientRect === "function" ? el.getBoundingClientRect() : null;
    if (!_isOutsideViewportRect(el, rect0)) return;
    const scroller = _findScrollParent(el);
    const hasRaf = typeof window !== "undefined" && typeof window.requestAnimationFrame === "function";
    if (scroller && rect0 && hasRaf && typeof scroller.getBoundingClientRect === "function") {
      const sr = scroller.getBoundingClientRect();
      const elCenter = rect0.top + rect0.height * 0.5;
      const srCenter = sr.top + sr.height * 0.5;
      const dy = Math.round(elCenter - srCenter);
      if (Math.abs(dy) > 4) {
        await _smoothScrollContainer(scroller, dy, session);
        return;
      }
    }
    if (typeof el.scrollIntoView === "function") {
      try {
        el.scrollIntoView({ block: "center", behavior: "instant" });
      } catch (_) {
        try {
          el.scrollIntoView({ block: "center" });
        } catch (__) {}
      }
    }
  }

  function _resolvePendingResume(allowed) {
    const pending = _pendingResumeConfirm;
    if (!pending) return false;
    _pendingResumeConfirm = null;
    pending.resolve(!!allowed);
    return true;
  }

  function _disconnectGuiControl() {
    _clearIdleTimers();
    _localTailSteps = null;
    _localTailRunning = false;
    _paused = false;
    _reviewIndex = -1;
    _activeStepProgress = null;
    _pausedHandbackNotice = false;
    _resolvePendingIncomingWaiter("interrupted");
    _updateStepProgressBar(0);
    _closeSpeedMenu();
    _closeLogPanel();
    _interruptActiveRun("user_disconnect");
    _closeActiveGroup("stopped", "");
    hideCursor();
    if (_resolvePendingResume(false)) {
      _setStopBarState("disconnected");
      return;
    }
    if (typeof state !== "undefined" && state.api && typeof state.api.gui_disconnect === "function") {
      try {
        Promise.resolve(state.api.gui_disconnect()).catch(() => {});
      } catch (_) {}
    }
    _setStopBarState("disconnected");
  }

  function _resumeGuiControl() {
    _clearIdleTimers();
    _hideStopBar();
    if (_resolvePendingResume(true)) {
      return;
    }
    if (typeof state !== "undefined" && state.api && typeof state.api.gui_resume === "function") {
      try {
        Promise.resolve(state.api.gui_resume()).catch(() => {});
      } catch (_) {}
    }
  }

  function _closeStopBarByUser() {
    const needDisconnect = Boolean(
      (_paused || _pausedHandbackNotice) &&
      _barMode !== "done" &&
      _barMode !== "disconnected"
    );
    _resolvePendingResume(false);
    _localTailSteps = null;
    _localTailRunning = false;
    _cancelReplayLoop();
    if (needDisconnect && typeof state !== "undefined" && state.api && typeof state.api.gui_disconnect === "function") {
      try {
        Promise.resolve(state.api.gui_disconnect()).catch(() => {});
      } catch (_) {}
    }
    _hideStopBar();
    hideCursor();
  }

  (function _bindPersistentStopBarControls() {
    if (typeof document === "undefined") return;
    const bar = _byId("aiStopBar");
    const continueBtn = _byId("aiContinueBtn");
    const stopBtn = _byId("aiStopBtn");
    const resumeBtn = _byId("aiResumeBtn");
    const closeBtn = _byId("aiCloseBtn");
    const minBtn = _byId("aiMinBtn");
    const prevBtn = _byId("aiPrevBtn");
    const playPauseBtn = _byId("aiPlayPauseBtn");
    const nextBtn = _byId("aiNextBtn");
    const speedBtn = _byId("aiSpeedBtn");
    const speedMenu = _byId("aiSpeedMenu");
    const logToggleBtn = _byId("aiLogToggleBtn");
    const logCloseBtn = _byId("aiLogCloseBtn");
    const logClearBtn = _byId("aiLogClearBtn");
    const logChangesBtn = _byId("aiLogChangesOnlyBtn");
    const recallBtn = _byId("aiLogRecallBtn");
    const recallOpenBtn = _byId("aiLogRecallOpenBtn");
    const recallDismissBtn = _byId("aiLogRecallDismissBtn");

    const bindClick = (el, handler) => {
      if (!el || typeof el.addEventListener !== "function") return;
      el.addEventListener("click", (e) => {
        if (e) {
          if (typeof e.preventDefault === "function") e.preventDefault();
          if (typeof e.stopPropagation === "function") e.stopPropagation();
        }
        handler();
      });
    };

    bindClick(continueBtn, continueLivePlayback);
    bindClick(stopBtn, _disconnectGuiControl);
    bindClick(resumeBtn, _resumeGuiControl);
    bindClick(closeBtn, () => {
      _barMinimized = false;
      _syncStopBarMinUi();
      _closeStopBarByUser();
    });
    bindClick(minBtn, () => _setStopBarMinimized(!_barMinimized));
    bindClick(prevBtn, prevStep);
    bindClick(playPauseBtn, togglePlayPause);
    bindClick(nextBtn, nextOrSkip);
    bindClick(speedBtn, () => {
      if (_byId("aiSpeedMenu")) _toggleSpeedMenu();
      else cycleSpeed();
    });
    if (speedMenu && typeof speedMenu.querySelectorAll === "function") {
      for (const opt of speedMenu.querySelectorAll("[data-speed]")) {
        bindClick(opt, () => setSpeed(opt.getAttribute("data-speed")));
      }
    }
    bindClick(logToggleBtn, () => _toggleLogPanel());
    bindClick(logCloseBtn, _closeLogPanel);
    bindClick(logClearBtn, _clearLogHistory);
    bindClick(logChangesBtn, () => {
      _changesOnlyFilter = !_changesOnlyFilter;
      _renderLogPanel();
      _syncPlayerUi();
    });
    if (recallOpenBtn) bindClick(recallOpenBtn, () => _toggleLogPanel());
    else bindClick(recallBtn, () => _toggleLogPanel());
    bindClick(recallDismissBtn, _dismissLogRecall);

    const _lockStopBarPixelRect = (el) => {
      if (!el || !el.style) return null;
      const rect = typeof el.getBoundingClientRect === "function" ? el.getBoundingClientRect() : null;
      if (!rect || rect.width <= 0) return null;
      const styledLeft = parseFloat(el.style.left);
      const styledTop = parseFloat(el.style.top);
      const styledW = parseFloat(el.style.width);
      const origWidth =
        _barCustomWidth > 0 && Number.isFinite(styledW) && styledW > 0
          ? Math.round(styledW)
          : Math.round(rect.width);
      const origLeft =
        _barHasCustomPos && Number.isFinite(styledLeft) ? Math.round(styledLeft) : Math.round(rect.left);
      const origTop =
        _barHasCustomPos && Number.isFinite(styledTop) ? Math.round(styledTop) : Math.round(rect.top);
      const origRight = origLeft + origWidth;
      const height = Math.round(rect.height || 38);
      if (el.classList) el.classList.add("is-positioned");
      el.style.left = `${origLeft}px`;
      el.style.top = `${origTop}px`;
      el.style.right = "auto";
      el.style.bottom = "auto";
      el.style.translate = "0px 0px";
      el.style.width = `${origWidth}px`;
      _barHasCustomPos = true;
      return { origLeft, origTop, origWidth, origRight, height };
    };

    const _applyResizeFromAnchor = (el, edge, desiredWidth, anchorLeft, anchorRight) => {
      if (!el || !el.style) return 0;
      const vw = Number(window.innerWidth || 1280);
      const minW = Math.min(_calcStopBarMinWidth(el), Math.max(120, vw - 16));
      const maxW =
        edge === "left" ? Math.max(minW, anchorRight - 8) : Math.max(minW, vw - anchorLeft - 8);
      const nextW = Math.max(minW, Math.min(maxW, Math.round(desiredWidth)));
      if (edge === "left") {
        el.style.left = `${Math.round(anchorRight - nextW)}px`;
      }
      el.style.width = `${nextW}px`;
      _barCustomWidth = nextW;
      if (_logPanelOpen) _positionLogPanel();
      if (_speedMenuOpen) _positionSpeedMenu();
      return nextW;
    };

    const _resetStopBarWidth = (el) => {
      if (!el || !el.style) return;
      _barCustomWidth = 0;
      el.style.width = "";
      _clampStopBarBounds(el);
      if (_logPanelOpen) _positionLogPanel();
      if (_speedMenuOpen) _positionSpeedMenu();
    };

    // 底部浮标支持自由拖拽定位（不持久化，关闭或下轮重开自动复位到底部居中）
    if (bar && typeof bar.addEventListener === "function") {
      const abortHooks = [];
      _abortBarInteraction = () => {
        for (const fn of abortHooks) fn();
      };

      let drag = null;
      const endDrag = (e) => {
        if (!drag || (e && e.pointerId != null && drag.pointerId !== e.pointerId)) return;
        const capId = drag.pointerId;
        drag = null;
        _barDragging = false;
        _syncHoverPause();
        if (bar.classList) bar.classList.remove("is-dragging");
        if (typeof bar.releasePointerCapture === "function" && capId != null) {
          try {
            bar.releasePointerCapture(capId);
          } catch (_) {}
        }
        _syncStopBarBottomSignal();
      };
      abortHooks.push(() => endDrag(null));

      bar.addEventListener("pointerdown", (e) => {
        if (!e || (e.button != null && e.button !== 0)) return;
        const tgt = e.target;
        if (tgt && (tgt.id === "aiStopResizeLeft" || tgt.id === "aiStopResizeRight")) return;
        if (tgt && tgt.closest && tgt.closest("button, .ai-stop-resize-handle")) return;
        const rect = typeof bar.getBoundingClientRect === "function" ? bar.getBoundingClientRect() : null;
        if (!rect || rect.width <= 0) return;
        const styledW = parseFloat(bar.style && bar.style.width);
        const curWidth = Number.isFinite(styledW) && styledW > 0 ? styledW : rect.width;
        const styledLeft = parseFloat(bar.style && bar.style.left);
        const styledTop = parseFloat(bar.style.top);
        drag = {
          pointerId: e.pointerId,
          startX: Number(e.clientX || 0),
          startY: Number(e.clientY || 0),
          origLeft: _barHasCustomPos && Number.isFinite(styledLeft) ? styledLeft : rect.left,
          origTop: _barHasCustomPos && Number.isFinite(styledTop) ? styledTop : rect.top,
          width: curWidth,
          height: rect.height || 38,
          active: false,
        };
        if (typeof bar.setPointerCapture === "function" && e.pointerId != null) {
          try {
            bar.setPointerCapture(e.pointerId);
          } catch (_) {}
        }
      });

      bar.addEventListener("pointermove", (e) => {
        if (!drag || (e.pointerId != null && drag.pointerId !== e.pointerId)) return;
        if (bar.hidden || _barMode === "hidden") {
          endDrag(null);
          return;
        }
        const dx = Number(e.clientX || 0) - drag.startX;
        const dy = Number(e.clientY || 0) - drag.startY;
        if (!drag.active) {
          if (Math.hypot(dx, dy) < 4) return;
          drag.active = true;
          _barDragging = true;
          _barHasCustomPos = true;
          _closeSpeedMenu();
          _syncHoverPause();
          if (bar.classList) bar.classList.add("is-dragging", "is-positioned");
          bar.style.right = "auto";
          bar.style.bottom = "auto";
          bar.style.translate = "0px 0px";
        }
        const vw = Number(window.innerWidth || 1280);
        const vh = Number(window.innerHeight || 800);
        const maxLeft = Math.max(8, vw - drag.width - 8);
        const maxTop = Math.max(8, vh - drag.height - 8);
        const nextLeft = Math.max(8, Math.min(maxLeft, Math.round(drag.origLeft + dx)));
        const nextTop = Math.max(8, Math.min(maxTop, Math.round(drag.origTop + dy)));
        bar.style.left = `${nextLeft}px`;
        bar.style.top = `${nextTop}px`;
        _syncStopBarBottomSignal();
        if (_logPanelOpen) _positionLogPanel();
      });

      bar.addEventListener("pointerup", endDrag);
      bar.addEventListener("pointercancel", endDrag);
      bar.addEventListener("lostpointercapture", endDrag);

      // 左右边缘拖拽调宽手柄（与中间区域拖拽移动位置互斥）
      const _bindResizeHandle = (handle, fallbackEdge) => {
        if (!handle || typeof handle.addEventListener !== "function") return;
        const edge =
          (handle.dataset && handle.dataset.resizeEdge) ||
          (typeof handle.getAttribute === "function" && handle.getAttribute("data-resize-edge")) ||
          fallbackEdge;
        let resizeState = null;

        const endResize = (e) => {
          if (!resizeState || (e && e.pointerId != null && resizeState.pointerId !== e.pointerId)) return;
          if (e && typeof e.stopPropagation === "function") e.stopPropagation();
          const capId = resizeState.pointerId;
          resizeState = null;
          _barResizing = false;
          _syncHoverPause();
          if (bar.classList) bar.classList.remove("is-resizing");
          if (typeof window !== "undefined" && typeof window.removeEventListener === "function") {
            window.removeEventListener("pointermove", onMove);
            window.removeEventListener("pointerup", endResize);
            window.removeEventListener("pointercancel", endResize);
          }
          if (typeof handle.releasePointerCapture === "function" && capId != null) {
            try {
              handle.releasePointerCapture(capId);
            } catch (_) {}
          }
        };
        abortHooks.push(() => endResize(null));

        const onMove = (e) => {
          if (!resizeState || !e || (e.pointerId != null && resizeState.pointerId !== e.pointerId)) return;
          if (typeof e.stopPropagation === "function") e.stopPropagation();
          if (bar.hidden || _barMode === "hidden") {
            endResize(null);
            return;
          }
          const dx = Number(e.clientX || 0) - resizeState.startX;
          const desired = edge === "left" ? resizeState.origWidth - dx : resizeState.origWidth + dx;
          _applyResizeFromAnchor(bar, edge, desired, resizeState.origLeft, resizeState.origRight);
        };

        handle.addEventListener("pointerdown", (e) => {
          if (!e || (e.button != null && e.button !== 0)) return;
          if (typeof e.preventDefault === "function") e.preventDefault();
          if (typeof e.stopPropagation === "function") e.stopPropagation();
          const locked = _lockStopBarPixelRect(bar);
          if (!locked) return;
          resizeState = {
            pointerId: e.pointerId,
            startX: Number(e.clientX || 0),
            origLeft: locked.origLeft,
            origRight: locked.origRight,
            origWidth: locked.origWidth,
          };
          _barResizing = true;
          _closeSpeedMenu();
          _syncHoverPause();
          if (bar.classList) bar.classList.add("is-resizing");
          if (typeof handle.setPointerCapture === "function" && e.pointerId != null) {
            try {
              handle.setPointerCapture(e.pointerId);
            } catch (_) {}
          }
          if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
            window.addEventListener("pointermove", onMove);
            window.addEventListener("pointerup", endResize);
            window.addEventListener("pointercancel", endResize);
          }
        });

        handle.addEventListener("pointermove", onMove);
        handle.addEventListener("pointerup", endResize);
        handle.addEventListener("pointercancel", endResize);
        handle.addEventListener("lostpointercapture", endResize);

        handle.addEventListener("dblclick", (e) => {
          if (e) {
            if (typeof e.preventDefault === "function") e.preventDefault();
            if (typeof e.stopPropagation === "function") e.stopPropagation();
          }
          _resetStopBarWidth(bar);
        });

        handle.addEventListener("keydown", (e) => {
          if (!e) return;
          const k = String(e.key || "");
          if (k === "Home" || k === "Enter") {
            if (typeof e.preventDefault === "function") e.preventDefault();
            if (typeof e.stopPropagation === "function") e.stopPropagation();
            _resetStopBarWidth(bar);
            return;
          }
          if (k !== "ArrowLeft" && k !== "ArrowRight") return;
          if (typeof e.preventDefault === "function") e.preventDefault();
          if (typeof e.stopPropagation === "function") e.stopPropagation();
          const locked = _lockStopBarPixelRect(bar);
          if (!locked) return;
          const step = e.shiftKey ? 40 : 16;
          const delta = edge === "left" ? (k === "ArrowLeft" ? step : -step) : (k === "ArrowRight" ? step : -step);
          _applyResizeFromAnchor(bar, edge, locked.origWidth + delta, locked.origLeft, locked.origRight);
        });
      };

      _bindResizeHandle(_byId("aiStopResizeLeft"), "left");
      _bindResizeHandle(_byId("aiStopResizeRight"), "right");
    }
  })();

  function _isUserInteractiveTarget(target) {
    let cur = target;
    let depth = 0;
    const interactiveTags = new Set(["BUTTON", "INPUT", "SELECT", "TEXTAREA", "LABEL", "SUMMARY", "OPTION"]);
    const interactiveRoles = new Set([
      "button",
      "tab",
      "menuitem",
      "menuitemradio",
      "checkbox",
      "radio",
      "switch",
      "option",
      "slider",
      "separator",
      "link",
    ]);
    const interactiveClasses = [
      "node",
      "snap",
      "snap-item",
      "snap-folder-head",
      "snap-folder-toggle",
      "snap-note",
      "snap-pin",
      "dd-item",
      "migrate-radio",
      "close-choice-item",
      "v2-miller-item",
      "pick",
      "ctx-item",
      "search-item",
      "pending-item",
      "show-more",
      "pp-row",
      "pp-crumb-btn",
      "pp-side-btn",
      "pp-sort-btn",
    ];
    while (cur && depth < 12) {
      const tag = String(cur.tagName || "").toUpperCase();
      if (interactiveTags.has(tag)) return true;
      if (tag === "A" && typeof cur.hasAttribute === "function" && cur.hasAttribute("href")) {
        return true;
      }
      if (typeof cur.getAttribute === "function") {
        const role = String(cur.getAttribute("role") || "").toLowerCase();
        if (role && interactiveRoles.has(role)) return true;
        const editable = String(cur.getAttribute("contenteditable") || "").toLowerCase();
        if (editable === "true" || editable === "") {
          if (typeof cur.hasAttribute === "function" && cur.hasAttribute("contenteditable")) {
            return true;
          }
        }
      }
      if (cur.classList) {
        for (const cls of interactiveClasses) {
          if (cur.classList.contains(cls)) return true;
        }
      }
      cur = cur.parentElement;
      depth += 1;
    }
    return false;
  }

  function _pauseActiveRunByUser() {
    if (!(_activeRun || _localTailRunning) || _paused) return false;
    _paused = true;
    _notifyPauseListeners();
    return true;
  }

  function _bindRunInterrupts(session) {
    const onKeyDown = (e) => {
      if (e && e.key === "Escape") {
        if (typeof e.preventDefault === "function") e.preventDefault();
        if (typeof e.stopPropagation === "function") e.stopPropagation();
        if (typeof e.stopImmediatePropagation === "function") e.stopImmediatePropagation();
        _interruptActiveRun("user_esc");
      }
    };
    const onUserPointer = (e) => {
      if (!e || e.isTrusted !== true) return;
      if (_isAiOverlayElem(e.target)) return;
      const inCollabUi =
        e.target &&
        e.target.closest &&
        e.target.closest("#aiStopBar, #aiSpeedMenu, #aiLogPanel, #aiLogRecallBtn, #aiCursorLayer");
      if (inCollabUi) return;
      if (!_isUserInteractiveTarget(e.target)) return;
      _pauseActiveRunByUser();
    };

    document.addEventListener("keydown", onKeyDown, true);
    document.addEventListener("pointerdown", onUserPointer, true);
    document.addEventListener("mousedown", onUserPointer, true);

    return () => {
      document.removeEventListener("keydown", onKeyDown, true);
      document.removeEventListener("pointerdown", onUserPointer, true);
      document.removeEventListener("mousedown", onUserPointer, true);
    };
  }

  function _buildStepLocator(el, step, rect) {
    const nativeSel =
      el && el.classList && el.classList.contains("rd-cselect-btn") ? _cselectNativeEl(el) : null;
    return {
      id: (el && el.id) || (nativeSel && nativeSel.id) || step.id || "",
      path: (el && el.dataset && el.dataset.path) || step.path || "",
      selector: step.selector || "",
      area: step.area || "",
      rect:
        rect && rect.width > 0 && rect.height > 0
          ? {
              left: Math.round(rect.left),
              top: Math.round(rect.top),
              width: Math.round(rect.width),
              height: Math.round(rect.height),
            }
          : null,
    };
  }

  async function _runSingleStep(step, session, { stepNo = 1, totalSteps = 1 } = {}) {
    const rawAct = String(step.action || "").toLowerCase();
    const act = rawAct === "right-click" || rawAct === "contextmenu" ? "right_click" : rawAct;

    if (act === "scroll" && step.area && !step.ref && !step.path && !step.id && !step.selector) {
      const areaMap = {
        tree: "#treeWrap",
        sidebar: "#snapshotList",
        toolpanel: "#toolPanel",
        search: "#searchList",
      };
      const selArea = areaMap[step.area];
      if (!selArea) {
        const failRes = { ok: false, action: act, error: "invalid_scroll_area" };
        _recordLogEntry({
          act,
          targetName: String(step.area || ""),
          bubbleText: step.label || String(step.area || act),
          context: _describeElementContext(null, _detectActiveModal()),
          changeInfo: _formatChangeSummary(act, null, null, step, failRes),
          locator: { area: step.area },
          waitMs: 180,
          danger: true,
        });
        return failRes;
      }
      const container = document.querySelector ? document.querySelector(selArea) : null;
      const modal = _detectActiveModal();
      if (!container) {
        const failRes = { ok: false, action: act, error: "target_not_found" };
        _recordLogEntry({
          act,
          targetName: String(step.area || ""),
          bubbleText: step.label || String(step.area || act),
          context: _describeElementContext(null, modal),
          changeInfo: _formatChangeSummary(act, null, null, step, failRes),
          locator: { area: step.area },
          waitMs: 180,
          danger: true,
        });
        return failRes;
      }
      if (modal && modal.el && !_isInsideContainer(container, modal.el)) {
        const failRes = { ok: false, action: act, error: "blocked_by_modal", modal_id: modal.id || "" };
        _recordLogEntry({
          act,
          targetName: String(step.area || ""),
          bubbleText: step.label || String(step.area || act),
          context: _describeElementContext(container, modal),
          changeInfo: _formatChangeSummary(act, null, container, step, failRes),
          locator: { area: step.area },
          waitMs: 180,
          danger: true,
        });
        return failRes;
      }
      if (_isHiddenElem(container)) {
        const failRes = { ok: false, action: act, error: "target_hidden" };
        _recordLogEntry({
          act,
          targetName: String(step.area || ""),
          bubbleText: step.label || String(step.area || act),
          context: _describeElementContext(container, modal),
          changeInfo: _formatChangeSummary(act, null, container, step, failRes),
          locator: { area: step.area },
          waitMs: 180,
          danger: true,
        });
        return failRes;
      }
      const lbl = step.label || _t("aiActScroll", step.area);
      const rect = typeof container.getBoundingClientRect === "function" ? container.getBoundingClientRect() : null;
      const locator = _buildStepLocator(container, step, rect);
      _activeStepProgress = { stepNo, totalSteps, summary: lbl, label: lbl, danger: !!step.danger, rect, locator };
      _showStopBar(lbl);
      await _animateCursorTo(rect, { label: lbl, danger: !!step.danger, ripple: false, session });
      if (session.interrupted) return { ok: false, action: act, interrupted: true };
      const dy = Number(step.delta_y || 240);
      await _smoothScrollContainer(container, dy, session);
      if (session.interrupted) return { ok: false, action: act, interrupted: true };
      const res = { ok: true, action: act, area: step.area };
      const waitDur = step.wait_ms != null ? step.wait_ms : 180;
      const recEntry = _recordLogEntry({
        act,
        targetName: String(step.area || ""),
        bubbleText: lbl,
        context: _describeElementContext(container, modal),
        changeInfo: _formatChangeSummary(act, null, container, step, res),
        locator,
        waitMs: waitDur,
        danger: !!step.danger,
      });
      if (_activeStepProgress && recEntry) _activeStepProgress.entryId = recEntry.id;
      await _waitWithPlayback(waitDur, session);
      if (session.interrupted) return { ok: false, action: act, interrupted: true };
      return res;
    }

    if (act === "input" && (step.ref === undefined && !step.path && !step.id && !step.selector)) {
      const failRes = { ok: false, action: act, error: "target_missing" };
      _recordLogEntry({
        act,
        targetName: "",
        bubbleText: step.label || _t("aiActInput", ""),
        context: _describeElementContext(null, _detectActiveModal()),
        changeInfo: _formatChangeSummary(act, null, null, step, failRes),
        locator: {},
        waitMs: _DEFAULT_CLICK_WAIT_MS,
        danger: true,
      });
      return failRes;
    }

    const preEl = await _resolveTarget(step, session);
    if (session.interrupted) return { ok: false, action: act, interrupted: true };

    const isAutoSearchTarget = Boolean(act === "input" && preEl && preEl.id === "treeSearchInput");
    const preErr = _validateStepTarget(preEl, act, {
      allowHiddenSearchOpen: isAutoSearchTarget,
      allowPreheatingReadonly: isAutoSearchTarget,
    });
    if (preErr) {
      const failRes = { ok: false, action: act, ...preErr };
      const tName = (preEl && _elementLabel(preEl)) || step.path || step.id || step.selector || "";
      _recordLogEntry({
        act,
        targetName: tName,
        bubbleText: step.label || tName,
        context: _describeElementContext(preEl, _detectActiveModal()),
        changeInfo: _formatChangeSummary(act, null, preEl, step, failRes),
        locator: _buildStepLocator(preEl, step, null),
        waitMs: _DEFAULT_CLICK_WAIT_MS,
        danger: true,
      });
      return failRes;
    }

    // 搜索框处于收起态且未被模态弹窗遮挡时先自动展开
    if (isAutoSearchTarget && typeof openTreeSearch === "function") {
      const wrap = _byId("treeSearchWrap");
      if (wrap && wrap.classList && !wrap.classList.contains("is-open")) {
        await openTreeSearch({ focus: false });
        if (session.interrupted) return { ok: false, action: act, interrupted: true };
      }
    }

    let el = preEl || (await _resolveTarget(step, session));
    if (session.interrupted) return { ok: false, action: act, interrupted: true };
    if (act === "click" && el && el.classList && el.classList.contains("snap-folder-head") && typeof el.querySelector === "function") {
      const innerToggle = el.querySelector(".snap-folder-toggle");
      if (innerToggle) el = innerToggle;
    }
    if (isAutoSearchTarget && el && _isSearchPreheatingInput(el)) {
      const preheatWait = step.preheat_wait_ms != null ? Number(step.preheat_wait_ms) : 8000;
      await _waitForInputWritable(el, session, { timeoutMs: preheatWait });
      if (session.interrupted) return { ok: false, action: act, interrupted: true };
    }
    const postErr = _validateStepTarget(el, act);
    if (postErr) {
      const failRes = { ok: false, action: act, ...postErr };
      const tName = (el && _elementLabel(el)) || step.path || step.id || step.selector || "";
      _recordLogEntry({
        act,
        targetName: tName,
        bubbleText: step.label || tName,
        context: _describeElementContext(el, _detectActiveModal()),
        changeInfo: _formatChangeSummary(act, null, el, step, failRes),
        locator: _buildStepLocator(el, step, null),
        waitMs: _DEFAULT_CLICK_WAIT_MS,
        danger: true,
      });
      return failRes;
    }

    const modalNow = _detectActiveModal();
    const ctxNow = _describeElementContext(el, modalNow);
    const name = _elementLabel(el) || step.path || el.id || "";
    const defaultLabel =
      act === "point"
        ? _t("aiActPoint", name)
        : act === "click"
          ? _t("aiActClick", name)
          : act === "right_click"
            ? _t("aiActRightClick", name)
            : act === "input"
              ? _t("aiActInput", step.text || name)
              : act === "drag"
                ? _t("aiActDrag", name)
                : _t("aiActScroll", name);
    const bubbleLabel = step.label || defaultLabel;

    await _smoothScrollIntoView(el, session);
    if (session.interrupted) return { ok: false, action: act, interrupted: true };
    const rect = typeof el.getBoundingClientRect === "function" ? el.getBoundingClientRect() : null;
    const locator = _buildStepLocator(el, step, rect);
    _activeStepProgress = { stepNo, totalSteps, summary: bubbleLabel, label: bubbleLabel, danger: !!step.danger, rect, locator };
    _showStopBar(bubbleLabel);

    if (act === "point") {
      await _animateCursorTo(rect, { label: bubbleLabel, danger: !!step.danger, ripple: false, session });
      if (session.interrupted) return { ok: false, action: act, interrupted: true };
      const waitDur = step.wait_ms != null ? step.wait_ms : _defaultPointWaitMs(bubbleLabel);
      const res = { ok: true, action: act, label: name };
      const recEntry = _recordLogEntry({
        act,
        targetName: name,
        bubbleText: bubbleLabel,
        context: ctxNow,
        changeInfo: _formatChangeSummary(act, null, el, step, res),
        locator,
        waitMs: waitDur,
        danger: !!step.danger,
      });
      if (_activeStepProgress && recEntry) _activeStepProgress.entryId = recEntry.id;
      await _waitWithPlayback(waitDur, session);
      if (session.interrupted) return { ok: false, action: act, interrupted: true };
      return res;
    }

    if (act === "scroll") {
      await _animateCursorTo(rect, { label: bubbleLabel, danger: !!step.danger, ripple: false, session });
      if (session.interrupted) return { ok: false, action: act, interrupted: true };
      if (step.delta_y) {
        await _smoothScrollContainer(el, Number(step.delta_y), session);
        if (session.interrupted) return { ok: false, action: act, interrupted: true };
      }
      const waitDur = step.wait_ms != null ? step.wait_ms : 180;
      const res = { ok: true, action: act, label: name };
      const recEntry = _recordLogEntry({
        act,
        targetName: name,
        bubbleText: bubbleLabel,
        context: ctxNow,
        changeInfo: _formatChangeSummary(act, null, el, step, res),
        locator,
        waitMs: waitDur,
        danger: !!step.danger,
      });
      if (_activeStepProgress && recEntry) _activeStepProgress.entryId = recEntry.id;
      await _waitWithPlayback(waitDur, session);
      if (session.interrupted) return { ok: false, action: act, interrupted: true };
      return res;
    }

    if (act === "click") {
      const blocked = _isProtectedControl(el);
      const beforeState = _captureControlState(el);
      await _animateCursorTo(rect, {
        label: blocked ? _t("aiConfirmRequired") : bubbleLabel,
        danger: blocked || !!step.danger,
        ripple: true,
        session,
      });
      if (session.interrupted) return { ok: false, action: act, interrupted: true };
      if (session.pausedHandback) return { ok: false, action: act, paused_by_user: true };
      await _waitInterruptible(160, session);
      await _waitWhilePaused(session);
      if (session.interrupted) return { ok: false, action: act, interrupted: true };
      if (session.pausedHandback) return { ok: false, action: act, paused_by_user: true };

      if (blocked) {
        const res = {
          ok: true,
          action: act,
          requires_user_confirm: true,
          label: name,
          ref: step.ref || null,
        };
        _recordLogEntry({
          act,
          targetName: name,
          bubbleText: _t("aiConfirmRequired"),
          context: ctxNow,
          changeInfo: _formatChangeSummary(act, beforeState, el, step, res),
          locator,
          waitMs: step.wait_ms != null ? step.wait_ms : _DEFAULT_CLICK_WAIT_MS,
          danger: true,
        });
        return res;
      }

      const isTreeRow = el.classList && el.classList.contains("node");
      const rowPath = isTreeRow && el.dataset ? el.dataset.path || "" : "";
      const pMap = typeof state !== "undefined" ? state._pathNodeMap : null;
      const treeNode = isTreeRow && pMap && rowPath ? pMap[String(rowPath).replace(/\//g, "\\").toLowerCase()] : null;

      if (isTreeRow && step.add_pending && treeNode && typeof addCompareNodeToPending === "function") {
        addCompareNodeToPending(treeNode);
      } else if (isTreeRow && step.select && treeNode && typeof toggleTreeSelection === "function") {
        toggleTreeSelection(treeNode, { range: !!step.range });
      } else if (typeof el.click === "function") {
        // hover-reveal 按钮（如未置顶卡片图钉）点击前自动聚焦并触发悬停，确保在界面显现后再触发点击
        if (el.classList && (el.classList.contains("snap-pin") || el.classList.contains("snap-act"))) {
          const snapCard = typeof el.closest === "function" ? el.closest(".snap, .snap-item") : null;
          if (snapCard && typeof snapCard.dispatchEvent === "function" && typeof Event === "function") {
            try {
              snapCard.dispatchEvent(new Event("mouseenter", { bubbles: false }));
              snapCard.dispatchEvent(new Event("mouseover", { bubbles: true }));
            } catch (_) {}
          }
          if (typeof el.focus === "function") {
            try {
              el.focus();
            } catch (_) {}
          }
        }
        el.click();
        const radioCtrl = _radioNativeEl(el);
        if (radioCtrl && radioCtrl !== el && !radioCtrl.disabled && !radioCtrl.checked) {
          if (typeof radioCtrl.click === "function") {
            radioCtrl.click();
          }
          if (!radioCtrl.checked) {
            radioCtrl.checked = true;
            if (typeof radioCtrl.dispatchEvent === "function" && typeof Event === "function") {
              radioCtrl.dispatchEvent(new Event("change", { bubbles: true }));
            }
          }
        }
        if (isTreeRow && el.classList.contains("dir")) {
          const grp = el.parentElement;
          const ch = grp && grp.querySelector ? grp.querySelector(":scope > .children") : null;
          if (ch && ch.dataset && ch.dataset.loaded !== "1" && typeof waitForChildrenLoaded === "function") {
            await waitForChildrenLoaded(ch, 5000);
          }
        }
      }
      const res = { ok: true, action: act, label: name };
      const waitDur = step.wait_ms != null ? step.wait_ms : _DEFAULT_CLICK_WAIT_MS;
      const recEntry = _recordLogEntry({
        act,
        targetName: name,
        bubbleText: bubbleLabel,
        context: ctxNow,
        changeInfo: _formatChangeSummary(act, beforeState, el, step, res),
        locator,
        waitMs: waitDur,
        danger: !!step.danger,
      });
      if (_activeStepProgress && recEntry) _activeStepProgress.entryId = recEntry.id;
      await _waitWithPlayback(waitDur, session);
      if (session.interrupted) return { ok: false, action: act, interrupted: true };
      return res;
    }

    if (act === "right_click") {
      const blocked = _isProtectedControl(el);
      const beforeState = _captureControlState(el);
      await _animateCursorTo(rect, {
        label: blocked ? _t("aiConfirmRequired") : bubbleLabel,
        danger: blocked || !!step.danger,
        ripple: true,
        session,
      });
      if (session.interrupted) return { ok: false, action: act, interrupted: true };
      if (session.pausedHandback) return { ok: false, action: act, paused_by_user: true };
      await _waitInterruptible(160, session);
      await _waitWhilePaused(session);
      if (session.interrupted) return { ok: false, action: act, interrupted: true };
      if (session.pausedHandback) return { ok: false, action: act, paused_by_user: true };

      if (blocked) {
        const res = {
          ok: true,
          action: act,
          requires_user_confirm: true,
          label: name,
          ref: step.ref || null,
        };
        _recordLogEntry({
          act,
          targetName: name,
          bubbleText: _t("aiConfirmRequired"),
          context: ctxNow,
          changeInfo: _formatChangeSummary(act, beforeState, el, step, res),
          locator,
          waitMs: step.wait_ms != null ? step.wait_ms : _DEFAULT_CLICK_WAIT_MS,
          danger: true,
        });
        return res;
      }

      const cx = rect ? Math.round(rect.left + rect.width / 2) : 0;
      const cy = rect ? Math.round(rect.top + rect.height / 2) : 0;
      if (typeof el.dispatchEvent === "function") {
        let ev = null;
        const evInit = {
          bubbles: true,
          cancelable: true,
          button: 2,
          buttons: 2,
          clientX: cx,
          clientY: cy,
        };
        if (typeof MouseEvent === "function") {
          try {
            ev = new MouseEvent("contextmenu", evInit);
          } catch (_) {
            ev = null;
          }
        }
        if (!ev && typeof Event === "function") {
          try {
            ev = new Event("contextmenu", { bubbles: true, cancelable: true });
            ev.button = 2;
            ev.buttons = 2;
            ev.clientX = cx;
            ev.clientY = cy;
          } catch (_) {
            ev = null;
          }
        }
        if (!ev) {
          ev = {
            type: "contextmenu",
            bubbles: true,
            cancelable: true,
            button: 2,
            buttons: 2,
            clientX: cx,
            clientY: cy,
            target: el,
            preventDefault() {},
          };
        }
        el.dispatchEvent(ev);
      } else if (typeof el.oncontextmenu === "function") {
        el.oncontextmenu({
          type: "contextmenu",
          bubbles: true,
          cancelable: true,
          button: 2,
          buttons: 2,
          clientX: cx,
          clientY: cy,
          target: el,
          preventDefault() {},
        });
      }

      const res = { ok: true, action: act, label: name };
      const waitDur = step.wait_ms != null ? step.wait_ms : _DEFAULT_CLICK_WAIT_MS;
      const recEntry = _recordLogEntry({
        act,
        targetName: name,
        bubbleText: bubbleLabel,
        context: ctxNow,
        changeInfo: _formatChangeSummary(act, beforeState, el, step, res),
        locator,
        waitMs: waitDur,
        danger: !!step.danger,
      });
      if (_activeStepProgress && recEntry) _activeStepProgress.entryId = recEntry.id;
      await _waitWithPlayback(waitDur, session);
      if (session.interrupted) return { ok: false, action: act, interrupted: true };
      return res;
    }

    if (act === "input") {
      const blocked = _isProtectedControl(el);
      const beforeState = _captureControlState(el);
      await _animateCursorTo(rect, {
        label: blocked ? _t("aiConfirmRequired") : bubbleLabel,
        danger: blocked || !!step.danger,
        ripple: true,
        session,
      });
      if (session.interrupted) return { ok: false, action: act, interrupted: true };
      if (session.pausedHandback) return { ok: false, action: act, paused_by_user: true };
      await _waitInterruptible(160, session);
      await _waitWhilePaused(session);
      if (session.interrupted) return { ok: false, action: act, interrupted: true };
      if (session.pausedHandback) return { ok: false, action: act, paused_by_user: true };

      if (blocked) {
        const res = {
          ok: true,
          action: act,
          requires_user_confirm: true,
          label: name,
          ref: step.ref || null,
        };
        _recordLogEntry({
          act,
          targetName: name,
          bubbleText: _t("aiConfirmRequired"),
          context: ctxNow,
          changeInfo: _formatChangeSummary(act, beforeState, el, step, res),
          locator,
          waitMs: step.wait_ms != null ? step.wait_ms : _DEFAULT_CLICK_WAIT_MS,
          danger: true,
        });
        return res;
      }

      const valStr = step.text != null ? String(step.text) : "";
      const nativeSel = _cselectNativeEl(el);
      const radioCtrl = _radioNativeEl(el);
      if (nativeSel) {
        const opts = Array.from(nativeSel.options || []);
        const isOptDisabled = (o) =>
          !!(o && (o.disabled || (o.parentElement && o.parentElement.tagName === "OPTGROUP" && o.parentElement.disabled)));
        const cleanVal = _cleanInlineText(valStr);
        const matchOpt = (list) =>
          list.find((o) => o && String(o.value) === valStr) ||
          list.find((o) => o && _cleanInlineText(o.textContent) === cleanVal);
        const enabledOpts = opts.filter((o) => o && !isOptDisabled(o));
        const picked = matchOpt(enabledOpts);
        if (opts.length > 0 && !picked) {
          const disabledHit = matchOpt(opts.filter((o) => o && isOptDisabled(o)));
          return {
            ok: false,
            action: act,
            error: disabledHit ? "option_disabled" : "option_not_found",
            label: name,
            text: valStr,
          };
        }
        if (typeof el.focus === "function") {
          try {
            el.focus();
          } catch (_) {}
        }
        nativeSel.value = picked ? picked.value : valStr;
        if (
          typeof window !== "undefined" &&
          window.WsmcSelectEnhancer &&
          typeof window.WsmcSelectEnhancer.sync === "function"
        ) {
          window.WsmcSelectEnhancer.sync(nativeSel);
        }
        if (typeof nativeSel.dispatchEvent === "function" && typeof Event === "function") {
          nativeSel.dispatchEvent(new Event("input", { bubbles: true }));
          nativeSel.dispatchEvent(new Event("change", { bubbles: true }));
        }
      } else if (radioCtrl) {
        const want = valStr === "" ? !radioCtrl.checked : valStr === "true" || valStr === "1";
        radioCtrl.checked = want;
        if (typeof radioCtrl.dispatchEvent === "function" && typeof Event === "function") {
          radioCtrl.dispatchEvent(new Event("change", { bubbles: true }));
        }
      } else if (el.tagName === "INPUT" && (el.type === "checkbox" || el.type === "radio")) {
        const want = valStr === "" ? !el.checked : valStr === "true" || valStr === "1";
        el.checked = want;
        if (typeof el.dispatchEvent === "function" && typeof Event === "function") {
          el.dispatchEvent(new Event("change", { bubbles: true }));
        }
      } else {
        if (typeof el.focus === "function") {
          try {
            el.focus();
          } catch (_) {}
        }
        el.value = valStr;
        if (typeof el.dispatchEvent === "function" && typeof Event === "function") {
          el.dispatchEvent(new Event("input", { bubbles: true }));
          el.dispatchEvent(new Event("change", { bubbles: true }));
        }
        if (step.enter && typeof el.dispatchEvent === "function" && typeof KeyboardEvent === "function") {
          el.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", bubbles: true }));
        }
      }
      const res = { ok: true, action: act, label: name, text: valStr };
      const waitDur = step.wait_ms != null ? step.wait_ms : _DEFAULT_CLICK_WAIT_MS;
      const recEntry = _recordLogEntry({
        act,
        targetName: name,
        bubbleText: bubbleLabel,
        context: ctxNow,
        changeInfo: _formatChangeSummary(act, beforeState, el, step, res),
        locator,
        waitMs: waitDur,
        danger: !!step.danger,
      });
      if (_activeStepProgress && recEntry) _activeStepProgress.entryId = recEntry.id;
      await _waitWithPlayback(waitDur, session);
      if (session.interrupted) return { ok: false, action: act, interrupted: true };
      return res;
    }

    if (act === "drag") {
      const blocked = _isProtectedControl(el);
      const beforeState = _captureControlState(el);
      if (blocked) {
        await _animateCursorTo(rect, {
          label: _t("aiConfirmRequired"),
          danger: true,
          ripple: true,
          center: true,
          session,
        });
        if (session.interrupted) return { ok: false, action: act, interrupted: true };
        await _waitInterruptible(160, session);
        if (session.interrupted) return { ok: false, action: act, interrupted: true };
        const res = {
          ok: true,
          action: act,
          requires_user_confirm: true,
          label: name,
          ref: step.ref || null,
        };
        _recordLogEntry({
          act,
          targetName: name,
          bubbleText: _t("aiConfirmRequired"),
          context: ctxNow,
          changeInfo: _formatChangeSummary(act, beforeState, el, step, res),
          locator,
          waitMs: 220,
          danger: true,
        });
        return res;
      }
      const hasDropSpec = _hasDragDropTargetSpec(step);
      const dropTarget = hasDropSpec ? _resolveDragDropTarget(step) : null;
      if (hasDropSpec && !dropTarget) {
        const failRes = { ok: false, action: act, error: "drop_target_not_found" };
        _recordLogEntry({
          act,
          targetName: name,
          bubbleText: bubbleLabel,
          context: ctxNow,
          changeInfo: _formatChangeSummary(act, beforeState, el, step, failRes),
          locator,
          waitMs: 220,
          danger: true,
        });
        return failRes;
      }
      if (dropTarget && (_isAiOverlayElem(dropTarget) || _isProtectedControl(dropTarget))) {
        const failRes = _isAiOverlayElem(dropTarget)
          ? { ok: false, action: act, error: "target_forbidden" }
          : {
              ok: true,
              action: act,
              requires_user_confirm: true,
              label: _elementLabel(dropTarget) || name,
              ref: step.to_ref || step.ref || null,
            };
        _recordLogEntry({
          act,
          targetName: name,
          bubbleText: failRes.requires_user_confirm ? _t("aiConfirmRequired") : bubbleLabel,
          context: ctxNow,
          changeInfo: _formatChangeSummary(act, beforeState, el, step, failRes),
          locator,
          waitMs: 220,
          danger: true,
        });
        return failRes;
      }
      if (dropTarget && _isHiddenElem(dropTarget)) {
        const failRes = { ok: false, action: act, error: "drop_target_hidden" };
        _recordLogEntry({
          act,
          targetName: name,
          bubbleText: bubbleLabel,
          context: ctxNow,
          changeInfo: _formatChangeSummary(act, beforeState, el, step, failRes),
          locator,
          waitMs: 220,
          danger: true,
        });
        return failRes;
      }
      if (dropTarget && modalNow && modalNow.el && !_isInsideContainer(dropTarget, modalNow.el)) {
        const failRes = { ok: false, action: act, error: "blocked_by_modal", modal_id: modalNow.id || "" };
        _recordLogEntry({
          act,
          targetName: name,
          bubbleText: bubbleLabel,
          context: ctxNow,
          changeInfo: _formatChangeSummary(act, beforeState, el, step, failRes),
          locator,
          waitMs: 220,
          danger: true,
        });
        return failRes;
      }
      const dx = Math.trunc(Number(step.dx ?? step.delta_x ?? 0) || 0);
      const dy = Math.trunc(Number(step.dy ?? step.delta_y ?? 0) || 0);
      if (!dropTarget && dx === 0 && dy === 0) {
        const failRes = { ok: false, action: act, error: "invalid_drag_offset" };
        _recordLogEntry({
          act,
          targetName: name,
          bubbleText: bubbleLabel,
          context: ctxNow,
          changeInfo: _formatChangeSummary(act, beforeState, el, step, failRes),
          locator,
          waitMs: 220,
          danger: true,
        });
        return failRes;
      }
      if (session.interrupted) return { ok: false, action: act, interrupted: true };
      if (session.pausedHandback) return { ok: false, action: act, paused_by_user: true };
      await _waitWhilePaused(session);
      if (session.interrupted) return { ok: false, action: act, interrupted: true };
      if (session.pausedHandback) return { ok: false, action: act, paused_by_user: true };
      const isHtml5Draggable = el.draggable === true;
      const reacquireSource = () => _reacquireSourceTarget(step);
      const reacquireDrop = () => _reacquireDropTarget(step);
      const sepBaseline = !isHtml5Draggable ? _captureSeparatorDragBaseline(el, dx, dy) : null;
      const snapBaseline = isHtml5Draggable ? _captureSnapDragBaseline(el) : null;

      const dragRes = isHtml5Draggable
        ? await _smoothHtml5DragElement(el, {
            dx,
            dy,
            dropEl: dropTarget,
            position: step.position || "",
            label: bubbleLabel,
            danger: !!step.danger,
            session,
            reacquireSource,
            reacquireDrop,
            hasDropSpec,
          })
        : await _smoothDragElement(el, dx, dy, {
            label: bubbleLabel,
            danger: !!step.danger,
            session,
            reacquireSource,
            dropEl: dropTarget,
            reacquireDrop,
          });
      if (session.interrupted || dragRes.interrupted) {
        return { ok: false, action: act, interrupted: true };
      }
      if (dragRes.failed) {
        const failRes = { ok: false, action: act, error: dragRes.error || "target_detached", label: name };
        _recordLogEntry({
          act,
          targetName: name,
          bubbleText: bubbleLabel,
          context: ctxNow,
          changeInfo: _formatChangeSummary(act, beforeState, el, step, failRes),
          locator,
          waitMs: 220,
          danger: true,
        });
        return failRes;
      }
      if (dragRes.cancelled) {
        const failRes = { ok: false, action: act, error: "drag_cancelled", label: name };
        _recordLogEntry({
          act,
          targetName: name,
          bubbleText: bubbleLabel,
          context: ctxNow,
          changeInfo: _formatChangeSummary(act, beforeState, el, step, failRes),
          locator,
          waitMs: 220,
          danger: true,
        });
        return failRes;
      }
      if (sepBaseline) {
        const sepEffective = await _verifySeparatorDragEffect(sepBaseline, session);
        if (session.interrupted) return { ok: false, action: act, interrupted: true };
        if (!sepEffective) {
          const failRes = { ok: false, action: act, error: "drag_no_effect", label: name, dx: dragRes.dx, dy: dragRes.dy };
          _recordLogEntry({
            act,
            targetName: name,
            bubbleText: bubbleLabel,
            context: ctxNow,
            changeInfo: _formatChangeSummary(act, beforeState, el, step, failRes),
            locator,
            waitMs: 220,
            danger: true,
          });
          return failRes;
        }
      }
      if (snapBaseline) {
        const snapEffective = await _verifySnapDragEffect(snapBaseline, session);
        if (session.interrupted) return { ok: false, action: act, interrupted: true };
        if (!snapEffective) {
          const failRes = { ok: false, action: act, error: "drag_no_effect", label: name, dx: dragRes.dx, dy: dragRes.dy };
          _recordLogEntry({
            act,
            targetName: name,
            bubbleText: bubbleLabel,
            context: ctxNow,
            changeInfo: _formatChangeSummary(act, beforeState, el, step, failRes),
            locator,
            waitMs: 220,
            danger: true,
          });
          return failRes;
        }
      }
      const res = { ok: true, action: act, label: name, dx: dragRes.dx, dy: dragRes.dy };
      if (isHtml5Draggable) res.dropped = !!dragRes.dropped;
      const waitDur = step.wait_ms != null ? step.wait_ms : 220;
      const recEntry = _recordLogEntry({
        act,
        targetName: name,
        bubbleText: bubbleLabel,
        context: ctxNow,
        changeInfo: _formatChangeSummary(act, beforeState, el, step, res),
        locator,
        waitMs: waitDur,
        danger: !!step.danger,
      });
      if (_activeStepProgress && recEntry) _activeStepProgress.entryId = recEntry.id;
      await _waitWithPlayback(waitDur, session);
      if (session.interrupted) return { ok: false, action: act, interrupted: true };
      return res;
    }

    return { ok: false, action: act, error: "unsupported_action" };
  }

  function _formatStepErrorMessage(stepRes, idx) {
    const code = String((stepRes && stepRes.error) || "step_failed");
    const stepNo = Number(idx) + 1;
    if (code === "blocked_by_modal") {
      return `第 ${stepNo} 步被模态弹窗 (${stepRes.modal_id || "dialog"}) 拦截，请先处理当前弹窗`;
    }
    if (code === "target_forbidden") {
      return `第 ${stepNo} 步目标位于 AI 协同浮层内部，已拒绝操作`;
    }
    if (code === "target_hidden") {
      return `第 ${stepNo} 步目标当前不可见，已中止后续步骤`;
    }
    if (code === "target_disabled") {
      return `第 ${stepNo} 步目标当前处于禁用状态，已中止后续步骤`;
    }
    if (code === "drop_target_not_found") {
      return `第 ${stepNo} 步找不到拖拽落点目标，请先刷新界面快照后重试`;
    }
    if (code === "drop_target_hidden") {
      return `第 ${stepNo} 步拖拽落点目标当前不可见（可能位于已折叠的文件夹内），请先展开后再重试`;
    }
    if (code === "drag_cancelled") {
      return `第 ${stepNo} 步拖拽被目标控件拒绝（可能正忙或不可拖动）`;
    }
    if (code === "drag_no_effect") {
      return `第 ${stepNo} 步拖拽未产生实际变化（尺寸或排列顺序未改变，或保存已回滚）`;
    }
    if (code === "target_detached") {
      return `第 ${stepNo} 步目标控件在拖拽期间脱离界面，已中止操作`;
    }
    if (code === "not_inputtable") {
      return `第 ${stepNo} 步目标不是可输入表单控件`;
    }
    if (code === "target_readonly") {
      return `第 ${stepNo} 步目标当前为只读状态`;
    }
    if (code === "target_not_found") {
      return `第 ${stepNo} 步未找到目标控件，已中止后续步骤`;
    }
    if (code === "invalid_drag_offset") {
      return `第 ${stepNo} 步未指定有效的非零拖拽偏移量 (--dx / --dy)`;
    }
    if (code === "step_timeout") {
      return `第 ${stepNo} 步执行超时，已中止后续步骤`;
    }
    return `第 ${stepNo} 步执行失败 (${code})`;
  }

  async function _presentWindowIfUnfocused() {
    if (typeof state === "undefined" || !state || !state.api) {
      return;
    }
    if (typeof document !== "undefined" && typeof document.hasFocus === "function" && document.hasFocus()) {
      return;
    }
    const fn =
      typeof state.api.present_window_for_ai === "function"
        ? state.api.present_window_for_ai
        : typeof state.api.flash_window_taskbar === "function"
          ? state.api.flash_window_taskbar
          : null;
    if (!fn) return;
    try {
      await Promise.race([
        Promise.resolve(fn(3)).catch(() => {}),
        new Promise((resolve) => setTimeout(resolve, 250)),
      ]);
    } catch (_) {}
  }

  function _wakeSessionWaiters(session) {
    if (!session) return;
    const stepSess = session.currentStepSession;
    if (stepSess) {
      for (const fn of Array.from(stepSess.waiters)) {
        try {
          fn();
        } catch (_) {}
      }
      stepSess.waiters.clear();
    }
    for (const fn of Array.from(session.waiters)) {
      try {
        fn();
      } catch (_) {}
    }
    session.waiters.clear();
    for (const fn of Array.from(_pauseWaiters)) {
      try {
        fn();
      } catch (_) {}
    }
    _pauseWaiters.clear();
  }

  async function _runLocalTailSteps() {
    if (_localTailRunning || _activeRun) return;
    const stepList = Array.isArray(_localTailSteps) ? _localTailSteps.slice() : [];
    _localTailSteps = null;
    if (!stepList.length) {
      _syncPlayerUi();
      return;
    }
    _localTailRunning = true;
    const session = {
      interrupted: false,
      interruptedBy: "",
      pausedHandback: false,
      isLocalTail: true,
      waiters: new Set(),
      currentStepSession: null,
      syncHandbackTimer: () => {},
    };
    _activeRun = session;
    const unbind = _bindRunInterrupts(session);
    _syncPlayerUi();

    try {
      for (let i = 0; i < stepList.length; i += 1) {
        await _waitWhilePaused(session);
        if (session.interrupted) break;
        const step = stepList[i] || {};
        const stepSession = {
          interrupted: false,
          pausedHandback: false,
          interruptedBy: "",
          waiters: new Set(),
        };
        session.currentStepSession = stepSession;
        const res = await _runSingleStep(step, stepSession, { stepNo: i + 1, totalSteps: stepList.length });
        session.currentStepSession = null;
        if (session.interrupted || (res && res.interrupted)) break;
        if (!res || res.ok === false) break;
      }
    } finally {
      session.currentStepSession = null;
      _activeStepProgress = null;
      _updateStepProgressBar(0);
      unbind();
      if (_activeRun === session) _activeRun = null;
      _localTailRunning = false;
      _syncHoverPause();
    }

    if (session.interrupted) {
      hideCursor();
      if (session.interruptedBy !== "user_disconnect" && _barMode !== "disconnected") {
        _hideStopBar();
      }
      return;
    }
    _pausedHandbackNotice = false;
    _lastActFinishedAt = Date.now();
    _closeActiveGroup("done", "");
    _setStopBarState("done", _t("aiControlDoneHint"));
    _startCursorFadeTimers();
  }

  async function executeSteps(
    steps,
    { returnSnapshot = true, maxElements = 160, requestTimeoutMs = 60000, pauseGraceMs } = {}
  ) {
    const stepList = Array.isArray(steps) ? steps : [];
    const reqBudget = Number(requestTimeoutMs) > 0 ? Number(requestTimeoutMs) : 60000;
    const graceMs =
      pauseGraceMs != null && Number(pauseGraceMs) >= 0
        ? Math.max(10, Number(pauseGraceMs))
        : Math.min(45000, Math.max(8000, reqBudget - 6000));

    // 用户主动暂停或正在回看期间，严禁外部 AI 通过下发新一批命令强行跳过暂停：
    // - 若此前已明确暂停交还控制权（_pausedHandbackNotice）→ 立即拒绝返回 GUI_PAUSED_BY_USER；
    // - 若仅在演示间隙点开了历史步骤回看（_reviewIndex >= 0 且未交还）→ 温柔挂起等待用户点「继续」，
    //   避免不小心点到历史条目直接把 AI 踢停；超时未继续或用户点停止才返回 GUI_PAUSED_BY_USER / interrupted。
    if (_isManualFrozen()) {
      if (_pausedHandbackNotice || _reviewIndex < 0) {
        _pausedHandbackNotice = true;
        _syncPlayerUi();
        return {
          ok: false,
          paused_by_user: true,
          interrupted: false,
          code: "GUI_PAUSED_BY_USER",
          total_steps: stepList.length,
          completed_steps: 0,
          results: [],
          snapshot: returnSnapshot ? collectSnapshot({ maxElements }) : null,
        };
      }
      _resolvePendingIncomingWaiter("superseded");
      const waitOutcome = await new Promise((resolve) => {
        const waiter = { resolve, timer: 0 };
        _pendingIncomingWaiter = waiter;
        _syncPlayerUi();
        waiter.timer = setTimeout(() => {
          if (_pendingIncomingWaiter === waiter) {
            _pendingIncomingWaiter = null;
            resolve("timeout");
          }
        }, graceMs);
      });
      if (waitOutcome === "interrupted") {
        return {
          ok: false,
          paused_by_user: false,
          interrupted: true,
          code: "GUI_INTERRUPTED",
          total_steps: stepList.length,
          completed_steps: 0,
          results: [],
          snapshot: returnSnapshot ? collectSnapshot({ maxElements }) : null,
        };
      }
      if (waitOutcome !== "resumed" || _isManualFrozen()) {
        _pausedHandbackNotice = true;
        _syncPlayerUi();
        return {
          ok: false,
          paused_by_user: true,
          interrupted: false,
          code: "GUI_PAUSED_BY_USER",
          total_steps: stepList.length,
          completed_steps: 0,
          results: [],
          snapshot: returnSnapshot ? collectSnapshot({ maxElements }) : null,
        };
      }
    }
    if (_activeRun) {
      _interruptActiveRun("superseded");
    }
    _cancelReplayLoop();
    _localTailSteps = null;
    _localTailRunning = false;
    _paused = false;
    _reviewIndex = -1;
    _pausedHandbackNotice = false;
    _setReplayNotice(null);

    let handbackTimer = 0;
    const clearHandbackTimer = () => {
      if (handbackTimer) {
        clearTimeout(handbackTimer);
        handbackTimer = 0;
      }
    };

    const session = {
      interrupted: false,
      interruptedBy: "",
      pausedHandback: false,
      isLocalTail: false,
      waiters: new Set(),
      currentStepSession: null,
      syncHandbackTimer: () => {
        if (session.interrupted || session.pausedHandback || session.isLocalTail) {
          clearHandbackTimer();
          return;
        }
        // 仅用户主动暂停/回看时启用交还控制权计时器；单纯鼠标悬停阅读交由看门狗暂停与后端 gui_keepalive 续期
        if (_isManualFrozen()) {
          if (!handbackTimer) {
            handbackTimer = setTimeout(() => {
              handbackTimer = 0;
              if (session.interrupted || session.pausedHandback || !_isManualFrozen()) return;
              session.pausedHandback = true;
              if (session.currentStepSession) session.currentStepSession.pausedHandback = true;
              _wakeSessionWaiters(session);
            }, graceMs);
          }
        } else {
          clearHandbackTimer();
        }
      },
    };

    _activeRun = session;
    if (stepList.length > 0) {
      const roundGroup = _ensureActiveGroup();
      if (!roundGroup.presented) {
        roundGroup.presented = true;
        await _presentWindowIfUnfocused();
      }
      if (session.interrupted) {
        if (_activeRun === session) _activeRun = null;
        return {
          interrupted: true,
          interrupted_by: session.interruptedBy || "user",
          total_steps: stepList.length,
          completed_steps: 0,
          results: [],
          snapshot: returnSnapshot ? collectSnapshot({ maxElements }) : null,
        };
      }
    }
    const unbind = _bindRunInterrupts(session);
    const results = [];
    let completed = 0;
    let nextIdx = 0;

    try {
      for (let i = 0; i < stepList.length; i += 1) {
        nextIdx = i;
        await _waitWhilePaused(session);
        if (session.interrupted || session.pausedHandback) break;
        const step = stepList[i] || {};
        const stepSession = {
          interrupted: false,
          pausedHandback: false,
          interruptedBy: "",
          waiters: new Set(),
        };
        session.currentStepSession = stepSession;
        const customBudget = step.step_timeout_ms != null ? Number(step.step_timeout_ms) : NaN;
        const stepBudgetMs =
          Number.isFinite(customBudget) && customBudget > 0
            ? Math.max(50, Math.min(60000, Math.trunc(customBudget)))
            : Math.max(12000, Math.min(45000, _effectiveWaitMs(Number(step.wait_ms) || 3500) + 10000));
        let stepTimedOut = false;
        let stepWatchdog = null;
        const stepRunPromise = _runSingleStep(step, stepSession, { stepNo: i + 1, totalSteps: stepList.length });
        const watchdogPromise = new Promise((resolve) => {
          stepWatchdog = _createPausableTimer(stepBudgetMs, session, () => {
            if (session.interrupted || session.pausedHandback) {
              resolve(null);
              return;
            }
            stepTimedOut = true;
            stepSession.interrupted = true;
            stepSession.interruptedBy = "step_timeout";
            for (const fn of Array.from(stepSession.waiters)) {
              try {
                fn();
              } catch (_) {}
            }
            stepSession.waiters.clear();
            stepRunPromise.catch(() => {});
            const failRes = { ok: false, action: String(step.action || ""), error: "step_timeout" };
            _recordLogEntry({
              act: String(step.action || "point").toLowerCase(),
              targetName: String(step.id || step.path || step.ref || ""),
              bubbleText: step.label || String(step.action || ""),
              context: _describeElementContext(null, _detectActiveModal()),
              changeInfo: _formatChangeSummary(String(step.action || "point"), null, null, step, failRes),
              locator: { id: step.id || "", path: step.path || "", selector: step.selector || "" },
              waitMs: 180,
              danger: true,
            });
            resolve(failRes);
          });
        });
        let res;
        try {
          const raceRes = await Promise.race([stepRunPromise, watchdogPromise]);
          res = stepTimedOut ? { ok: false, action: String(step.action || ""), error: "step_timeout" } : raceRes;
        } finally {
          if (stepWatchdog) stepWatchdog.destroy();
          if (session.currentStepSession === stepSession) session.currentStepSession = null;
        }
        if (res && res.paused_by_user) break;
        results.push(res);
        if (session.interrupted || (!stepTimedOut && res && res.interrupted)) break;
        if (!res || res.ok === false) break;
        completed += 1;
        nextIdx = i + 1;
        if (session.pausedHandback || (res && res.requires_user_confirm)) break;
      }
    } finally {
      clearHandbackTimer();
      session.currentStepSession = null;
      _activeStepProgress = null;
      _updateStepProgressBar(0);
      unbind();
      if (_activeRun === session) _activeRun = null;
      _syncHoverPause();
    }

    if (session.interrupted) {
      _paused = false;
      _reviewIndex = -1;
      _localTailSteps = null;
      _closeActiveGroup("stopped", "");
      hideCursor();
      if (session.interruptedBy !== "user_disconnect" && _barMode !== "disconnected") {
        _hideStopBar();
      }
      return {
        interrupted: true,
        interrupted_by: session.interruptedBy || "user",
        total_steps: stepList.length,
        completed_steps: completed,
        results,
        snapshot: returnSnapshot ? collectSnapshot({ maxElements }) : null,
      };
    }

    if (session.pausedHandback) {
      const tail = stepList.slice(nextIdx);
      const isReadOnlyTail =
        tail.length > 0 &&
        tail.every((st) => {
          const a = String((st && st.action) || "").toLowerCase();
          return a === "point" || a === "scroll";
        });
      _localTailSteps = isReadOnlyTail ? tail : null;
      _paused = true;
      _pausedHandbackNotice = true;
      const g = _activeGroup();
      if (g) g.status = "paused";
      _renderLogPanel();
      _syncPlayerUi();
      return {
        ok: false,
        paused_by_user: true,
        interrupted: false,
        total_steps: stepList.length,
        completed_steps: completed,
        results,
        snapshot: returnSnapshot ? collectSnapshot({ maxElements }) : null,
      };
    }

    _lastActFinishedAt = Date.now();
    _scheduleCursorIdle();
    const failedIndex = results.findIndex((r) => !r || r.ok === false);
    const allOk = failedIndex < 0;
    const out = {
      ok: allOk,
      interrupted: false,
      total_steps: stepList.length,
      completed_steps: completed,
      results,
      snapshot: returnSnapshot ? collectSnapshot({ maxElements }) : null,
    };
    if (!allOk) {
      out.code = "GUI_STEP_FAILED";
      out.failed_step_index = failedIndex;
      out.error = _formatStepErrorMessage(results[failedIndex], failedIndex);
    }
    return out;
  }

  function _requestUserResumeDecision() {
    _resolvePendingResume(false);
    _clearIdleTimers();
    _setStopBarState("requesting");
    _presentWindowIfUnfocused();
    return new Promise((resolve) => {
      let timer = 0;
      const done = (allowed) => {
        if (timer) clearTimeout(timer);
        if (_pendingResumeConfirm && _pendingResumeConfirm.resolve === done) {
          _pendingResumeConfirm = null;
        }
        resolve(!!allowed);
      };
      _pendingResumeConfirm = { resolve: done };
      timer = setTimeout(() => {
        done(false);
        if (_barMode === "requesting") _setStopBarState("disconnected");
      }, 18000);
    });
  }

  async function _handleGuiRequest(payload) {
    if (!payload || !payload.req_id) return;
    const reqId = String(payload.req_id);
    const op = String(payload.op || "");
    let result;
    let keepaliveTimer = 0;
    try {
      if ((op === "snapshot" || op === "act") && typeof state !== "undefined" && state && state._activeCompareSyncPromise) {
        try {
          await Promise.race([
            state._activeCompareSyncPromise,
            new Promise((resolve) => setTimeout(resolve, 5000)),
          ]);
        } catch (_) {}
      }
      if (op === "snapshot") {
        result = collectSnapshot({ maxElements: payload.max_elements || 160 });
      } else if (op === "act") {
        if (typeof state !== "undefined" && state && state.api && typeof state.api.gui_keepalive === "function") {
          keepaliveTimer = setInterval(() => {
            if (_isPlaybackFrozen() || _activeRun) {
              try {
                Promise.resolve(
                  state.api.gui_keepalive(reqId, {
                    paused: _isPlaybackFrozen(),
                    extend_s: 60,
                  })
                ).catch(() => {});
              } catch (_) {}
            }
          }, 15000);
        }
        result = await executeSteps(payload.steps || [], {
          returnSnapshot: payload.return_snapshot !== false,
          maxElements: payload.max_elements || 160,
          requestTimeoutMs: payload.timeout_ms,
        });
      } else if (op === "resume_confirm") {
        const allowed = await _requestUserResumeDecision();
        result = { allowed: !!allowed };
      } else {
        result = { error: `Unknown GUI op: ${op}` };
      }
    } catch (err) {
      result = { error: err && err.message ? err.message : String(err) };
    } finally {
      if (keepaliveTimer) {
        clearInterval(keepaliveTimer);
        keepaliveTimer = 0;
      }
    }
    if (typeof state !== "undefined" && state.api && typeof state.api.gui_reply === "function") {
      try {
        await state.api.gui_reply(reqId, result);
      } catch (_) {}
    }
  }

  if (typeof window !== "undefined" && window.wsmcEvents && typeof window.wsmcEvents.on === "function") {
    window.wsmcEvents.on((event, payload) => {
      if (event === "gui-request") {
        _handleGuiRequest(payload);
      } else if (event === "gui-done") {
        const summary = payload && payload.summary ? String(payload.summary) : "";
        _clearIdleTimers();
        _cancelReplayLoop();
        _localTailSteps = null;
        _localTailRunning = false;
        _paused = false;
        _reviewIndex = -1;
        _activeStepProgress = null;
        _pausedHandbackNotice = false;
        _updateStepProgressBar(0);
        _closeActiveGroup("done", summary);
        hideCursor();
        _setStopBarState("done", summary);
      } else if (event === "gui-stop") {
        const reason = (payload && payload.reason) || "cli_stop";
        _resolvePendingResume(false);
        _localTailSteps = null;
        _localTailRunning = false;
        _paused = false;
        _reviewIndex = -1;
        _activeStepProgress = null;
        _pausedHandbackNotice = false;
        _updateStepProgressBar(0);
        _interruptActiveRun(reason);
        _closeActiveGroup("stopped", "");
        hideCursor();
        if (reason !== "user_disconnect" && _barMode !== "disconnected") {
          _hideStopBar();
        }
      }
    });
  }

  if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
    document.addEventListener(
      "pointermove",
      (e) => {
        if (!e || e.isTrusted !== true) return;
        _lastPointerPos = { x: Number(e.clientX), y: Number(e.clientY) };
        _setBarHovered(_isPointOverStopBar(_lastPointerPos.x, _lastPointerPos.y));
        if (_cursorVisible) {
          _setCursorHovered(_isPointOverAiCursor(_lastPointerPos.x, _lastPointerPos.y));
        } else {
          _setCursorHovered(false);
        }
      },
      { passive: true }
    );
    document.addEventListener("keydown", (e) => {
      if (e && e.key === "Escape") {
        if (_speedMenuOpen) {
          _closeSpeedMenu();
          return;
        }
        if (!_activeRun && _logPanelOpen) {
          _closeLogPanel();
        }
      }
    });
    document.addEventListener(
      "pointerdown",
      (e) => {
        if (!_speedMenuOpen) return;
        const tgt = e && e.target;
        const menu = _byId("aiSpeedMenu");
        const speedBtn = _byId("aiSpeedBtn");
        if (tgt && ((menu && _isInsideContainer(tgt, menu)) || (speedBtn && _isInsideContainer(tgt, speedBtn)))) {
          return;
        }
        _closeSpeedMenu();
      },
      true
    );
    if (document.documentElement && typeof document.documentElement.addEventListener === "function") {
      document.documentElement.addEventListener("mouseleave", () => {
        _lastPointerPos = null;
        _setBarHovered(false);
        _setCursorHovered(false);
      });
    }
  }
  if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
    window.addEventListener("blur", () => {
      _lastPointerPos = null;
      _setBarHovered(false);
      _setCursorHovered(false);
    });
    window.addEventListener("resize", () => {
      _clampStopBarBounds(_byId("aiStopBar"));
      if (_logPanelOpen) _positionLogPanel();
      if (_speedMenuOpen) _positionSpeedMenu();
    });
  }

  if (typeof window !== "undefined") {
    window.wsmcAiUi = {
      collectSnapshot,
      executeSteps,
      hideCursor,
      hideStopBar: _hideStopBar,
      disconnect: _disconnectGuiControl,
      resume: _resumeGuiControl,
      interrupt: (reason) => _interruptActiveRun(reason || "manual"),
      isActing: () => Boolean(_activeRun),
      isProtectedConfirm: _isProtectedControl,
      defaultPointWaitMs: _defaultPointWaitMs,
      getHistory: () => ({
        groups: _logGroups.map((g) => ({ ...g, entries: g.entries.slice() })),
        entries: _flatEntries.slice(),
      }),
      clearHistory: _clearLogHistory,
      getPlaybackState: () => ({
        paused: _paused,
        replaying: Boolean(_replaySession),
        hoverPaused: _hoverPaused,
        speedKey: _currentSpeed().key,
        reviewIndex: _reviewIndex,
        hasLocalTail: Boolean(_localTailSteps && _localTailSteps.length),
        logPanelOpen: _logPanelOpen,
        changesOnly: _changesOnlyFilter,
        recallDismissed: _recallDismissed,
      }),
      prevStep,
      togglePlayPause,
      continueLivePlayback,
      nextOrSkip,
      setSpeed,
      cycleSpeed,
      toggleLogPanel: _toggleLogPanel,
      previewEntry: previewLogEntryById,
      refreshLanguage: () => {
        _renderLogPanel();
        _syncPlayerUi();
      },
      timing: {
        idleDimMs: _IDLE_DIM_MS,
        idleHideMs: _IDLE_CURSOR_HIDE_MS,
      },
    };
  }
})();
