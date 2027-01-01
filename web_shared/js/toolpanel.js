/* 右侧工具侧栏壳子（宽度记忆、拖拽改宽、开合动画与窗口伸缩、页签切换） */
"use strict";

/**
 * @type {{ open: boolean, tab: string }}
 */
const _toolPanel = {
  open: false,
  tab: "link",
};

function isToolOpen() {
  return !!_toolPanel.open;
}

/** 侧栏面板目标宽度（与 CSS .tool-panel 一致），用于扩展主窗口 */
const _TOOL_PANEL_W_MIN = 240;
const _TOOL_PANEL_W_MAX = 640;
const _TOOL_PANEL_W_DEFAULT = 340;
// 旧版 localStorage 键，仅用于一次性迁移到 settings.yaml，之后不再读写
const _TOOL_PANEL_W_LEGACY_KEY = "wsmc.toolPanelWidth";
const _TOOL_OPEN_LEGACY_KEY = "wsmc.toolOpen";
const _TOOL_TAB_KEY = "wsmc.toolTab";
const _TOOL_ANIM_MS_CLASSIC = 250;
const _TOOL_ANIM_MS_V2 = 380;

function _currentToolAnimMs() {
  if (typeof isMotionReduced === "function" && isMotionReduced()) return 0;
  const rawScale = getComputedStyle(document.documentElement).getPropertyValue("--mp-scale").trim();
  if (!rawScale) return _TOOL_ANIM_MS_CLASSIC;
  const scale = parseFloat(rawScale);
  return Math.round(_TOOL_ANIM_MS_V2 * (Number.isFinite(scale) ? scale : 1));
}

// 侧栏开合编排（关键约束：原生窗口 resize 是异步的、多次调用会合并，
// 永远不要试图让它逐帧跟随 CSS 动画）：
//   展开 = 钉死主区当前宽度 → 一次性加宽窗口 → 侧栏在新增的右侧区域里
//          用 CSS 过渡滑入 → 结束后解除钉宽。
//   收起 = 钉死主区宽度 → 侧栏 CSS 过渡收回 → 一次性收窄窗口 →
//          等 viewport 跟上后解除钉宽。
// 主区宽度全程不变，窗口右边缘与侧栏各动各的。
let _toolAnimGen = 0; // 动画代际：反向打断时作废旧收尾回调
let _toolPanelW = _TOOL_PANEL_W_DEFAULT; // 侧栏「应有」宽度（拖拽/设置同步时更新）
let _toolWinSeq = Promise.resolve(); // 串行化窗口伸缩调用，防止快速开合乱序

function toolPanelWidthPx() {
  const panel = $("#toolPanel");
  if (panel) {
    const applied = parseInt(
      getComputedStyle(document.documentElement).getPropertyValue(
        "--tool-panel-w"
      ),
      10
    );
    if (Number.isFinite(applied) && applied > 0) return applied;
    // 隐藏时 offsetWidth 为 0，用计算样式
    const cs = window.getComputedStyle(panel);
    const w = parseFloat(cs.width);
    if (Number.isFinite(w) && w > 0) return Math.round(w);
  }
  return _TOOL_PANEL_W_DEFAULT;
}

function applyToolPanelWidth(px) {
  const panel = $("#toolPanel");
  let w = Math.round(Number(px));
  if (!Number.isFinite(w)) w = _TOOL_PANEL_W_DEFAULT;
  w = Math.max(_TOOL_PANEL_W_MIN, Math.min(_TOOL_PANEL_W_MAX, w));
  _toolPanelW = w;
  document.documentElement.style.setProperty("--tool-panel-w", w + "px");
  if (panel) panel.style.width = w + "px";
  return w;
}

/** 动画专用：允许把侧栏宽度设到 0（收起终点），不走最小宽度夹取。 */
function _setToolPanelRawWidth(px) {
  const panel = $("#toolPanel");
  let w = Math.round(Number(px));
  if (!Number.isFinite(w)) w = 0;
  w = Math.max(0, Math.min(_TOOL_PANEL_W_MAX, w));
  document.documentElement.style.setProperty("--tool-panel-w", w + "px");
  if (panel) panel.style.width = w + "px";
  return w;
}

/** 启动时把「默认页签」从 localStorage 恢复；展开状态由 settings.yaml 决定。 */
function restoreToolPanelState() {
  // 首次打开使用当前界面排在第一位的页签。
  // 业务跳转（如加入待删除后自动切到该页）不受影响，见 openToolPanel("pending") 调用点。
  let tab = document.querySelector(".tool-tab")?.getAttribute("data-tool-tab") || "link";
  try {
    const savedTab = localStorage.getItem(_TOOL_TAB_KEY);
    if (savedTab && (savedTab === "pending" || savedTab === "link")) {
      tab = savedTab;
    }
  } catch (e) {}
  const panel = $("#toolPanel");
  if (!panel) return;
  // 收起态：直接把 panel 折成 0 宽，避免过渡期间闪烁；
  // 若 YAML 记住的是展开态，boot 后段 syncToolPanelFromSettings 再展开
  panel.classList.add("collapsed");
  panel.classList.add("hidden");
  _toolPanel.open = false;
  _toolPanel.tab = tab;
}

/**
 * 一次性把旧版 localStorage 里的侧栏状态搬进 settings.yaml。
 * 后端 migrate 只在 YAML 没写过该键时执行，重复调用无害。
 */
async function migrateToolPanelStateLegacy() {
  let open = false;
  let width = _TOOL_PANEL_W_DEFAULT;
  let hasLegacy = false;
  try {
    const rawOpen = localStorage.getItem(_TOOL_OPEN_LEGACY_KEY);
    const rawW = localStorage.getItem(_TOOL_PANEL_W_LEGACY_KEY);
    if (rawOpen != null || rawW != null) {
      hasLegacy = true;
      open = rawOpen === "1";
      const w = parseInt(rawW, 10);
      if (Number.isFinite(w)) width = w;
    }
  } catch (e) {}
  if (!hasLegacy) return false;
  try {
    await state.api.sync_tool_panel_state(open, width);
  } catch (e) {}
  try {
    localStorage.removeItem(_TOOL_OPEN_LEGACY_KEY);
    localStorage.removeItem(_TOOL_PANEL_W_LEGACY_KEY);
  } catch (e) {}
  return true;
}

/**
 * 按 settings.yaml 渲染侧栏宽度与展开状态（boot 后段调用）。
 * 展开不回调 set_tool_panel_open：启动宽度已由 Python 侧算好。
 */
function syncToolPanelFromSettings() {
  const s = state._settings;
  if (!s) return;
  if (s.ui_tool_panel_width) applyToolPanelWidth(s.ui_tool_panel_width);
  if (s.ui_tool_panel_open === true) {
    openToolPanel(_toolPanel.tab || "pending", { silent: true });
  }
}

function persistToolTab() {
  try {
    localStorage.setItem(_TOOL_TAB_KEY, String(_toolPanel.tab || "pending"));
  } catch (e) {}
}

function syncToolPanelResizerVisibility() {
  const handle = $("#toolPanelResizer");
  const panel = $("#toolPanel");
  if (!handle) return;
  // 侧栏仍在布局中（收起动画未走完、还没 hidden）就保持显示，
  // 让分界拖条跟着侧栏左缘一起收回，动画结束后才消失
  const visible =
    _toolPanel.open || (panel && !panel.classList.contains("hidden"));
  handle.classList.toggle("hidden", !visible);
}

/** 右侧工具栏左缘拖拽：变宽挤压中间对比区，不改窗口尺寸 */
function wireToolPanelResizer() {
  const handle = $("#toolPanelResizer");
  const panel = $("#toolPanel");
  if (!handle || !panel) return;

  syncToolPanelResizerVisibility();

  let dragging = false;
  let startX = 0;
  let startW = 0;
  let raf = 0;
  let pendingW = 0;

  const flush = () => {
    raf = 0;
    if (!dragging) return;
    applyToolPanelWidth(pendingW);
  };

  const onMove = (e) => {
    if (!dragging) return;
    // 手柄在面板左侧：向左拖 = 变宽
    pendingW = startW + (startX - e.clientX);
    if (!raf) raf = requestAnimationFrame(flush);
  };

  const onUp = () => {
    if (!dragging) return;
    dragging = false;
    document.body.classList.remove("is-tool-panel-resizing");
    window.removeEventListener("pointermove", onMove);
    window.removeEventListener("pointerup", onUp);
    window.removeEventListener("pointercancel", onUp);
    if (raf) {
      cancelAnimationFrame(raf);
      raf = 0;
    }
    const w = applyToolPanelWidth(pendingW || startW);
    // 宽度只记进 YAML，不改窗口尺寸（拖拽挤压的是主区）
    try {
      state.api.set_tool_panel_width(w);
    } catch (e) {}
  };

  handle.addEventListener("pointerdown", (e) => {
    if (!_toolPanel.open) return;
    if (e.button != null && e.button !== 0) return;
    e.preventDefault();
    dragging = true;
    startX = e.clientX;
    startW = toolPanelWidthPx();
    pendingW = startW;
    document.body.classList.add("is-tool-panel-resizing");
    try {
      handle.setPointerCapture(e.pointerId);
    } catch (err) {}
    window.addEventListener("pointermove", onMove, { passive: true });
    window.addEventListener("pointerup", onUp);
    window.addEventListener("pointercancel", onUp);
  });
}

/** 钉死主区当前宽度：flex 不再重新分配，窗口伸缩产生的空区全部落在主区右侧。 */
function _pinMainWidth() {
  const main = document.querySelector("main.main");
  if (!main || main.dataset.pinned === "1") return;
  const w = Math.round(main.getBoundingClientRect().width);
  if (!(w > 0)) return;
  main.style.width = w + "px";
  main.style.flex = "none";
  main.style.marginRight = "auto"; // 空区留在主区与侧栏之间，侧栏贴右缘
  main.dataset.pinned = "1";
}

/** 解除钉宽：窗口尺寸已与内容一致，恢复 flex:1 不产生视觉变化。 */
function _unpinMainWidth() {
  const main = document.querySelector("main.main");
  if (!main || main.dataset.pinned !== "1") return;
  main.style.width = "";
  main.style.flex = "";
  main.style.marginRight = "";
  delete main.dataset.pinned;
}

/** 串行调用后端的一次性窗口伸缩；调用顺序即生效顺序。 */
function _resizeWindowForPanel(open, panelW) {
  const call = _toolWinSeq.then(() =>
    state.api.resize_window_for_panel(open, panelW)
  );
  _toolWinSeq = call.then(() => {}, () => {});
  return call;
}

/** 等 viewport 真正变到新尺寸（resize 事件）或超时兜底后再回调。 */
function _waitViewportSettle(cb) {
  let done = false;
  const fire = () => {
    if (done) return;
    done = true;
    window.removeEventListener("resize", fire);
    cb();
  };
  window.addEventListener("resize", fire);
  setTimeout(fire, 200);
}

/**
 * 打开侧栏：先钉死主区当前宽度、一次性加宽窗口，侧栏再用 CSS 过渡
 * 滑入新增的右侧区域，结束后解除钉宽。主区宽度全程不变。
 *
 * ``opts.silent`` 为真时（启动恢复）窗口宽度已按记住的值算好，
 * 只展开侧栏，不伸缩窗口、不动画。
 */
function openToolPanel(tab, opts) {
  const panel = $("#toolPanel");
  if (!panel) return;
  const silent = !!(opts && opts.silent);
  const wantTab =
    typeof tab === "string" && tab ? tab : _toolPanel.tab || "pending";
  if (_toolPanel.open && !panel.classList.contains("hidden")) {
    switchToolTab(wantTab);
    syncToolRailState();
    return;
  }
  _toolPanel.open = true;
  _toolPanel.tab = wantTab;
  persistToolTab();
  switchToolTab(wantTab);
  syncToolRailState();

  const targetW = _toolPanelW;

  if (silent) {
    panel.classList.remove("hidden");
    panel.classList.remove("collapsed");
    _setToolPanelRawWidth(targetW);
    syncToolPanelResizerVisibility();
    return;
  }

  const gen = ++_toolAnimGen;
  _pinMainWidth();
  if (panel.classList.contains("hidden")) {
    // 从收起态展开：先瞬时归零，再交给 CSS 过渡滑入
    panel.style.transition = "none";
    panel.classList.remove("hidden");
    panel.classList.add("collapsed");
    _setToolPanelRawWidth(0);
    panel.getBoundingClientRect(); // 强制回流，让 0 宽先落地
    panel.style.transition = "";
  } else {
    // 打断收起中的反向动画：从当前宽度直接过渡回目标宽
    panel.classList.remove("collapsed");
  }

  const reveal = () => {
    if (gen !== _toolAnimGen) return;
    syncToolPanelResizerVisibility(); // resizer 跟着侧栏左缘滑入
    panel.classList.remove("collapsed");
    _setToolPanelRawWidth(targetW); // CSS 过渡 0 → targetW
    setTimeout(() => {
      if (gen !== _toolAnimGen) return;
      _unpinMainWidth(); // 窗口已加宽到位，恢复 flex 布局无视觉变化
      try {
        state.api.set_tool_panel_open(true, targetW);
      } catch (e) {}
    }, _currentToolAnimMs() + 50);
  };

  // 先一次性加宽窗口；失败（最大化等）则退化为挤压主区的行为
  _resizeWindowForPanel(true, targetW)
    .then((r) => {
      if (gen !== _toolAnimGen) return;
      if (!r || !r.ok) _unpinMainWidth();
      reveal();
    })
    .catch(() => {
      if (gen !== _toolAnimGen) return;
      _unpinMainWidth();
      reveal();
    });
}

function closeToolPanel() {
  const panel = $("#toolPanel");
  // 已关且面板已藏：无需再动
  if (!_toolPanel.open && (!panel || panel.classList.contains("hidden"))) {
    return;
  }
  _toolPanel.open = false;
  syncToolRailState();
  persistToolTab();

  const gen = ++_toolAnimGen;
  const keepW = _toolPanelW;
  _pinMainWidth(); // 主区钉在当前宽，侧栏收走的区域先露背景
  panel.classList.remove("hidden");
  panel.classList.add("collapsed"); // CSS 过渡 width → 0
  setTimeout(() => {
    if (gen !== _toolAnimGen) return; // 被再次展开打断
    panel.classList.add("hidden");
    syncToolPanelResizerVisibility(); // resizer 随侧栏收完后消失
    const finish = () => {
      if (gen !== _toolAnimGen) return;
      _unpinMainWidth();
      try {
        state.api.set_tool_panel_open(false, keepW);
      } catch (e) {}
    };
    // 先收窄窗口（原生异步），等 viewport 跟上再解钉，避免主区闪宽
    _resizeWindowForPanel(false, keepW)
      .then(() => _waitViewportSettle(finish))
      .catch(() => finish());
  }, _currentToolAnimMs() + 50);
}

function toggleToolPanel() {
  if (_toolPanel.open) closeToolPanel();
  else openToolPanel(_toolPanel.tab || "pending");
}

function syncToolRailState() {
  const dock = $("#toolDock");
  const rail = $("#toolRailToggle");
  if (dock) dock.classList.toggle("open", !!_toolPanel.open);
  if (rail) {
    // rail 已搬到 comparebar 内，与 #toolDock 不再是祖先关系，CSS 选择器失效；
    // 在按钮自身上同步 .open，让 CSS 可以直接匹配
    rail.classList.toggle("open", !!_toolPanel.open);
    rail.setAttribute("aria-expanded", _toolPanel.open ? "true" : "false");
    // 不设 title，避免展开三角悬停冒泡提示
    rail.removeAttribute("title");
    rail.removeAttribute("data-i18n-title");
  }
  syncToolPanelResizerVisibility();
  if (typeof updatePendingBadge === "function") updatePendingBadge();
}

/** 刷新工具栏页签与入口状态（目录迁移与待删除常驻）。 */
function refreshToolTabsVisibility() {
  if (_toolPanel.tab !== "pending" && _toolPanel.tab !== "link") {
    switchToolTab("link");
  }
  const tabs = document.querySelector(".tool-tabs");
  if (tabs) tabs.classList.remove("tool-tabs-single");
  syncToolRailState();
}

function switchToolTab(tabId) {
  let tab = (tabId || "pending").trim();
  if (tab !== "pending" && tab !== "link") {
    tab = "pending";
  }
  _toolPanel.tab = tab;
  const tabBtns = Array.from(document.querySelectorAll(".tool-tab"));
  let activeIdx = 0;
  tabBtns.forEach((btn, idx) => {
    const on = btn.getAttribute("data-tool-tab") === tab;
    if (on) activeIdx = idx;
    btn.classList.toggle("active", on);
    btn.setAttribute("aria-selected", on ? "true" : "false");
  });
  const tabsWrap = document.querySelector(".tool-tabs");
  if (tabsWrap && typeof syncSegThumb === "function") {
    syncSegThumb(tabsWrap, activeIdx, tabBtns.length || 2);
  }
  document.querySelectorAll(".tool-pane").forEach((pane) => {
    const on = pane.getAttribute("data-tool-pane") === tab;
    pane.classList.toggle("active", on);
    pane.classList.toggle("hidden", !on);
  });
  if (tab === "pending" && typeof renderPendingList === "function") {
    renderPendingList();
  }
  if (tab === "link" && typeof refreshLinkList === "function") {
    refreshLinkList(false);
  }
  if (_toolPanel.open) persistToolTab();
}

function wireToolPanelUi() {
  wireToolPanelResizer();
  restoreToolPanelState();
  const rail = $("#toolRailToggle");
  if (rail) {
    rail.onclick = () => toggleToolPanel();
  }
  const closeBtn = $("#toolCloseBtn");
  if (closeBtn) closeBtn.onclick = () => closeToolPanel();
  document.querySelectorAll(".tool-tab").forEach((btn) => {
    btn.onclick = () => {
      const tab = btn.getAttribute("data-tool-tab") || "pending";
      if (!_toolPanel.open) openToolPanel(tab);
      else switchToolTab(tab);
    };
  });
  refreshToolTabsVisibility();
}
