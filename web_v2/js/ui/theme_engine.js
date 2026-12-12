/* 新旧双版 UI 切换引擎、自定义色彩/动效变量注入与自绘标题栏控制 */
"use strict";

(function initV2ThemeEngine(global) {
  const COLOR_VAR_MAP = {
    accent: "--user-accent",
    grow: "--user-grow",
    shrink: "--user-shrink",
    surface: "--user-surface",
    app_bg: "--user-app-bg",
  };

  const DEFAULT_LIGHT = {
    accent: "#2563eb",
    grow: "#dc2626",
    shrink: "#15803d",
    surface: "#ffffff",
    app_bg: "#eef2f6",
  };

  const DEFAULT_DARK = {
    accent: "#4f8cff",
    grow: "#f87171",
    shrink: "#4ade80",
    surface: "#151921",
    app_bg: "#0c0e12",
  };

  let _lastMaximized = false;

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

  function isZh() {
    const lang = typeof global.LANG === "string"
      ? global.LANG
      : (typeof LANG === "string" ? LANG : "zh");
    return lang !== "en";
  }

  function getThemeDefaults(themeMode) {
    return themeMode === "dark" ? Object.assign({}, DEFAULT_DARK) : Object.assign({}, DEFAULT_LIGHT);
  }

  function normalizeUiVersion(v) {
    return String(v || "").trim().toLowerCase() === "v1" ? "v1" : "v2";
  }

  const TREE_STYLES = ["segmented", "card", "breadcrumb", "spotlight", "columns", "legacy"];

  function normalizeTreeStyle(v) {
    const s = String(v || "").trim().toLowerCase();
    return TREE_STYLES.includes(s) ? s : "segmented";
  }

  function normalizeTreeAnim(v) {
    const s = String(v || "").trim().toLowerCase();
    return ["accordion", "stagger", "none"].includes(s) ? s : "accordion";
  }

  function normalizeAnimSpeed(v) {
    const n = Number(v);
    if (!Number.isFinite(n)) return 1.0;
    return Math.round(Math.max(0.25, Math.min(2.5, n)) * 100) / 100;
  }

  function isValidHex(v) {
    return /^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$/.test(String(v || "").trim());
  }

  function relativeLuminance(hex) {
    if (!isValidHex(hex)) return null;
    let raw = String(hex).trim().slice(1);
    if (raw.length === 3) raw = raw.split("").map((c) => c + c).join("");
    const r = parseInt(raw.slice(0, 2), 16) / 255;
    const g = parseInt(raw.slice(2, 4), 16) / 255;
    const b = parseInt(raw.slice(4, 6), 16) / 255;
    const lin = (c) => (c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4));
    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
  }

  function contrastRatio(hexA, hexB) {
    const la = relativeLuminance(hexA);
    const lb = relativeLuminance(hexB);
    if (la === null || lb === null) return 0;
    const hi = Math.max(la, lb);
    const lo = Math.min(la, lb);
    return (hi + 0.05) / (lo + 0.05);
  }

  const THEME_TEXT_PALETTE = {
    light: { primary: "#0f172a", secondary: "#334155", muted: "#526075" },
    dark: { primary: "#f1f5f9", secondary: "#b8c2d2", muted: "#8592a6" },
  };
  const BG_CONTRAST_MIN_PRIMARY = 4.5;
  const BG_CONTRAST_MIN_SECONDARY = 4.5;
  const BG_CONTRAST_MIN_MUTED = 3.0;

  /** 判断自定义背景色在当前深浅主题主正文及次级文字下是否满足可读性门槛，防止切换主题或次级文字对比度不足。 */
  function isBackgroundReadableForTheme(bgHex, themeMode) {
    if (!isValidHex(bgHex)) return false;
    const pal = themeMode === "dark" ? THEME_TEXT_PALETTE.dark : THEME_TEXT_PALETTE.light;
    return (
      contrastRatio(bgHex, pal.primary) >= BG_CONTRAST_MIN_PRIMARY &&
      contrastRatio(bgHex, pal.secondary) >= BG_CONTRAST_MIN_SECONDARY &&
      contrastRatio(bgHex, pal.muted) >= BG_CONTRAST_MIN_MUTED
    );
  }

  /* WCAG 相对亮度计算，确保高亮度自定义强调色上文字清晰可读 */
  function computeOnColor(hex) {
    const lum = relativeLuminance(hex);
    if (lum === null) return "#ffffff";
    return lum > 0.45 ? "#14181f" : "#ffffff";
  }

  function syncWindowEdgeColor(colors) {
    const api = getApi();
    if (!api || typeof api.set_window_bg_color !== "function") return;
    const isDark = document.documentElement.dataset.theme === "dark";
    const themeMode = isDark ? "dark" : "light";
    const isV2 = document.documentElement.dataset.ui !== "v1";
    const c = isV2 && colors && isBackgroundReadableForTheme(colors.app_bg, themeMode)
      ? colors.app_bg
      : (isDark ? (isV2 ? DEFAULT_DARK.app_bg : "#14161a") : (isV2 ? DEFAULT_LIGHT.app_bg : "#ffffff"));
    try {
      Promise.resolve(api.set_window_bg_color(c)).catch(() => {});
    } catch (_) {}
  }

  function _setCssVarIfChanged(root, prop, val) {
    const cur = root.style.getPropertyValue(prop);
    if (val) {
      if (cur !== val) root.style.setProperty(prop, val);
    } else if (cur) {
      root.style.removeProperty(prop);
    }
  }

  function _setDatasetIfChanged(root, key, val) {
    if (val === undefined || val === null) {
      if (key in root.dataset) delete root.dataset[key];
    } else if (root.dataset[key] !== String(val)) {
      root.dataset[key] = String(val);
    }
  }

  function _applyColorVars(colors, uiVer, themeMode) {
    const root = document.documentElement;
    const c = colors && typeof colors === "object" ? colors : {};
    for (const [key, cssVar] of Object.entries(COLOR_VAR_MAP)) {
      const val = uiVer === "v2" ? String(c[key] || "").trim() : "";
      const isBgKey = key === "surface" || key === "app_bg";
      const ok = val && isValidHex(val) && (!isBgKey || isBackgroundReadableForTheme(val, themeMode));
      _setCssVarIfChanged(root, cssVar, ok ? val : "");
    }
    if (uiVer === "v2" && c.accent && isValidHex(c.accent)) {
      const onAccent = computeOnColor(c.accent);
      _setCssVarIfChanged(root, "--v2-on-accent", onAccent);
      _setDatasetIfChanged(root, "onAccent", onAccent === "#14181f" ? "dark" : null);
    } else {
      _setCssVarIfChanged(root, "--v2-on-accent", "");
      _setDatasetIfChanged(root, "onAccent", null);
    }
  }

  /** 深浅主题切换时即时重算自定义底色可读性与窗口边缘色，防止浅底白字残留。 */
  function reapplyThemeColors(colors, opts) {
    const root = document.documentElement;
    const uiVer = root.dataset.ui === "v1" ? "v1" : "v2";
    const themeMode = root.dataset.theme === "dark" ? "dark" : "light";
    _applyColorVars(colors, uiVer, themeMode);
    if (!opts || opts.syncWindow !== false) {
      syncWindowEdgeColor(colors);
    }
  }

  function updateMaximizeIcon(maximized) {
    _lastMaximized = !!maximized;
    const btn = document.getElementById("v2WinMaxBtn");
    if (!btn) return;
    btn.classList.toggle("is-maximized", _lastMaximized);
    const zh = isZh();
    btn.title = _lastMaximized ? (zh ? "向下还原" : "Restore") : (zh ? "最大化" : "Maximize");
    btn.setAttribute("aria-label", btn.title);
    const maxIcon = btn.querySelector("[data-icon='max']");
    const resIcon = btn.querySelector("[data-icon='restore']");
    if (maxIcon) maxIcon.style.display = _lastMaximized ? "none" : "";
    if (resIcon) resIcon.style.display = _lastMaximized ? "" : "none";
  }

  function syncI18n() {
    const zh = isZh();
    updateMaximizeIcon(_lastMaximized);
    const minBtn = document.getElementById("v2WinMinBtn");
    if (minBtn) {
      minBtn.title = zh ? "最小化" : "Minimize";
      minBtn.setAttribute("aria-label", minBtn.title);
    }
    const closeBtn = document.getElementById("v2WinCloseBtn");
    if (closeBtn) {
      closeBtn.title = zh ? "关闭" : "Close";
      closeBtn.setAttribute("aria-label", closeBtn.title);
    }
  }

  function applyUiAppearance(settings, opts) {
    const s = settings || {};
    const o = opts || {};
    const root = document.documentElement;

    const uiVer = normalizeUiVersion(s.ui_version);
    const customTb = uiVer === "v2" && s.ui_custom_titlebar !== false;
    const reduceMotion = uiVer === "v2" && !!s.ui_reduce_motion;
    const animSpeed = normalizeAnimSpeed(s.ui_anim_speed);
    const treeStyle = normalizeTreeStyle(s.ui_tree_style);
    const treeAnim = normalizeTreeAnim(s.ui_tree_anim);
    const colors = s.ui_colors && typeof s.ui_colors === "object" ? s.ui_colors : {};

    _setDatasetIfChanged(root, "ui", uiVer);
    // 设置页实时预览时不改真实窗口的标题栏显隐，防止预览阶段出现双标题栏或无标题栏裸窗
    if (!o.skipTitlebarDom) {
      _setDatasetIfChanged(root, "customTitlebar", customTb ? "true" : "false");
    }

    if (uiVer === "v2") {
      _setDatasetIfChanged(root, "reduceMotion", reduceMotion ? "true" : null);
      _setDatasetIfChanged(root, "treeStyle", treeStyle);
      _setDatasetIfChanged(root, "treeAnim", treeAnim);
      const sysReduced = !reduceMotion && !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
      _setCssVarIfChanged(root, "--mp-scale", (reduceMotion || sysReduced) ? "0" : String(animSpeed));
    } else {
      // 切回经典旧版 v1 时清除所有新版属性与变量，保证零污染
      _setDatasetIfChanged(root, "reduceMotion", null);
      _setDatasetIfChanged(root, "treeStyle", null);
      _setDatasetIfChanged(root, "treeAnim", null);
      _setCssVarIfChanged(root, "--mp-scale", "");
    }

    const rad = uiVer === "v2" ? String(colors.radius || "default").toLowerCase() : "default";
    _setDatasetIfChanged(root, "radius", (rad === "compact" || rad === "round") ? rad : null);

    const activeTheme = root.dataset.theme === "dark" ? "dark" : "light";
    _applyColorVars(colors, uiVer, activeTheme);

    if (!o.skipCache) {
      try {
        localStorage.setItem("wsmc_ui_version", uiVer);
        localStorage.setItem("wsmc_custom_tb", customTb ? "1" : "0");
        localStorage.setItem("wsmc_reduce_motion", reduceMotion ? "1" : "0");
        localStorage.setItem("wsmc_anim_speed", String(animSpeed));
        localStorage.setItem("wsmc_ui_colors", JSON.stringify(colors));
      } catch (_) {}
    }

    if (o.syncWindow !== false && !o.skipTitlebarDom) {
      syncWindowEdgeColor(colors);
    }

    if (global.WsmcTreeEnhancer && typeof global.WsmcTreeEnhancer.applyAppearance === "function") {
      global.WsmcTreeEnhancer.applyAppearance({
        uiVersion: uiVer,
        treeStyle,
        treeAnim,
        reduceMotion,
      });
    }
  }

  function wireCustomTitlebar() {
    const bar = document.getElementById("v2Titlebar");
    if (!bar || bar.dataset.wired === "1") return;
    bar.dataset.wired = "1";

    const dragZone = document.getElementById("v2TitlebarDrag");
    const minBtn = document.getElementById("v2WinMinBtn");
    const maxBtn = document.getElementById("v2WinMaxBtn");
    const closeBtn = document.getElementById("v2WinCloseBtn");

    // 3px 拖拽位移阈值：避免单击或双击最大化时误入系统拖拽模态循环
    if (dragZone) {
      let downPos = null;
      const cleanupDrag = () => {
        downPos = null;
        window.removeEventListener("mousemove", onMove, true);
        window.removeEventListener("mouseup", cleanupDrag, true);
      };
      const onMove = (ev) => {
        if (!downPos) return;
        if ((ev.buttons & 1) === 0) {
          cleanupDrag();
          return;
        }
        const dx = Math.abs(ev.screenX - downPos.x);
        const dy = Math.abs(ev.screenY - downPos.y);
        if (dx >= 2 || dy >= 2) {
          cleanupDrag();
          const api = getApi();
          if (api && typeof api.window_start_drag === "function") {
            api.window_start_drag();
          }
        }
      };
      dragZone.addEventListener("mousedown", (e) => {
        if (e.button !== 0 || e.detail >= 2) return;
        e.preventDefault();
        downPos = { x: e.screenX, y: e.screenY };
        window.addEventListener("mousemove", onMove, true);
        window.addEventListener("mouseup", cleanupDrag, true);
      });
      dragZone.addEventListener("dblclick", (e) => {
        cleanupDrag();
        e.preventDefault();
        const api = getApi();
        if (api && typeof api.window_toggle_maximize === "function") {
          api.window_toggle_maximize();
        }
      });
    }

    if (minBtn) {
      minBtn.addEventListener("click", () => {
        const api = getApi();
        if (api && typeof api.window_minimize === "function") api.window_minimize();
      });
    }
    if (maxBtn) {
      maxBtn.addEventListener("click", () => {
        const api = getApi();
        if (api && typeof api.window_toggle_maximize === "function") api.window_toggle_maximize();
      });
    }
    if (closeBtn) {
      closeBtn.addEventListener("click", () => {
        const api = getApi();
        if (api && typeof api.window_close === "function") api.window_close();
      });
    }

    if (global.wsmcEvents && typeof global.wsmcEvents.on === "function") {
      global.wsmcEvents.on((ev, payload) => {
        if (ev === "window-state" && payload) {
          updateMaximizeIcon(!!payload.maximized);
        } else if (ev === "window-title" && payload && payload.title) {
          const titleEl = document.getElementById("v2TitlebarTitle");
          if (titleEl) titleEl.textContent = String(payload.title);
        }
      });
    }

    syncI18n();

    const syncInitialWinState = () => {
      const api = getApi();
      if (!api || typeof api.window_is_maximized !== "function") return;
      Promise.resolve(api.window_is_maximized())
        .then((res) => {
          if (!res || res.error) return;
          updateMaximizeIcon(!!res.maximized);
          if (res.title) {
            const titleEl = document.getElementById("v2TitlebarTitle");
            if (titleEl) titleEl.textContent = String(res.title);
          }
        })
        .catch(() => {});
    };
    setTimeout(syncInitialWinState, 120);
  }

  if (typeof global.wsmcRegisterShellInit === "function") {
    global.wsmcRegisterShellInit(wireCustomTitlebar);
  }
  if (global.wsmcEvents && typeof global.wsmcEvents.on === "function") {
    global.wsmcEvents.on((ev, payload) => {
      if (ev === "i18n-changed") {
        syncI18n();
      } else if (ev === "theme-applied") {
        if (payload && payload.settingsOpen && payload.draft && payload.draft.ui_version !== "v1") {
          reapplyThemeColors(payload.draft.ui_colors || null, { syncWindow: false });
        }
      }
    });
  }

  global.WsmcThemeEngine = {
    COLOR_VAR_MAP,
    getThemeDefaults,
    normalizeUiVersion,
    normalizeTreeStyle,
    normalizeTreeAnim,
    normalizeAnimSpeed,
    isValidHex,
    relativeLuminance,
    contrastRatio,
    isBackgroundReadableForTheme,
    computeOnColor,
    applyUiAppearance,
    reapplyThemeColors,
    syncWindowEdgeColor,
    updateMaximizeIcon,
    syncI18n,
    wireCustomTitlebar,
  };
})(window);
