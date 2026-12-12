/* 设置中心「界面」页签：外观精细化定制、实时前后对比预览窗（纯 DOM 防 XSS）与自定义 UI 预设 */
"use strict";

(function initV2AppearancePanel(global) {
  let _wired = false;

  const HEX6_RE = /^#[0-9a-fA-F]{6}$/;
  const UI_PRESET_MAX = 20;

  function getState() {
    if (global.state) return global.state;
    try {
      if (typeof state !== "undefined" && state) return state;
    } catch (_) {}
    return null;
  }

  function isZh() {
    const lang = typeof global.LANG === "string"
      ? global.LANG
      : (typeof LANG === "string" ? LANG : "zh");
    return lang !== "en";
  }

  function styleLabel(code) {
    const zh = isZh();
    const map = zh
      ? { segmented: "分段汇总", card: "容器卡片", breadcrumb: "面包屑下钻", spotlight: "吸顶聚光灯", columns: "左右分栏", legacy: "传统经典" }
      : { segmented: "Segmented", card: "Card", breadcrumb: "Drilldown", spotlight: "Spotlight", columns: "Split Pane", legacy: "Classic" };
    return map[code] || String(code || "");
  }

  function animLabel(code) {
    const zh = isZh();
    const map = zh
      ? { accordion: "手风琴", stagger: "瀑布级联", none: "零动效" }
      : { accordion: "Accordion", stagger: "Stagger", none: "None" };
    return map[code] || String(code || "");
  }

  function safeHex(val, fallback) {
    const s = String(val || "").trim();
    if (HEX6_RE.test(s)) return s.toLowerCase();
    if (/^#[0-9a-fA-F]{3}$/.test(s)) {
      return `#${s[1]}${s[1]}${s[2]}${s[2]}${s[3]}${s[3]}`.toLowerCase();
    }
    return fallback;
  }

  function getEngine() {
    return global.WsmcThemeEngine || null;
  }

  function markTouched() {
    if (typeof global.markSettingsTouched === "function") {
      global.markSettingsTouched();
    }
  }

  function extractAppearanceConfig(src) {
    const s = src || {};
    const eng = getEngine();
    const rawColors = s.ui_colors && typeof s.ui_colors === "object" ? s.ui_colors : {};
    const cleanColors = {};
    for (const k of ["accent", "grow", "shrink", "surface", "app_bg"]) {
      const hex = safeHex(rawColors[k], "");
      if (hex) cleanColors[k] = hex;
    }
    if (rawColors.radius === "compact" || rawColors.radius === "round") {
      cleanColors.radius = rawColors.radius;
    }
    return {
      theme: s.theme || "light",
      ui_version: eng ? eng.normalizeUiVersion(s.ui_version) : (s.ui_version || "v2"),
      ui_custom_titlebar: s.ui_custom_titlebar !== false,
      ui_tree_style: eng ? eng.normalizeTreeStyle(s.ui_tree_style) : "segmented",
      ui_tree_anim: eng ? eng.normalizeTreeAnim(s.ui_tree_anim) : (s.ui_tree_anim || "accordion"),
      ui_reduce_motion: !!s.ui_reduce_motion,
      ui_anim_speed: eng ? eng.normalizeAnimSpeed(s.ui_anim_speed) : (Number(s.ui_anim_speed) || 1.0),
      ui_parent_row_bg: !!s.ui_parent_row_bg,
      ui_parent_row_dim: !!s.ui_parent_row_dim,
      ui_parent_sep: !!s.ui_parent_sep,
      ui_tree_guide: s.ui_tree_guide !== false,
      ui_hover_group_outline: !!s.ui_hover_group_outline,
      ui_hover_group_min: Number.isFinite(Number(s.ui_hover_group_min)) ? Number(s.ui_hover_group_min) : 10,
      ui_colors: cleanColors,
    };
  }

  function resolveEffectivePalette(cfg) {
    const eng = getEngine();
    const themeMode = typeof global.resolveThemeValue === "function"
      ? global.resolveThemeValue(cfg.theme)
      : (cfg.theme === "dark" ? "dark" : "light");
    const defs = eng
      ? eng.getThemeDefaults(themeMode)
      : { accent: "#2563eb", grow: "#dc2626", shrink: "#15803d", surface: "#ffffff", app_bg: "#eef2f6" };
    const isV2 = cfg.ui_version === "v2";
    const c = (isV2 && cfg.ui_colors) || {};
    const accent = safeHex(c.accent, defs.accent);
    const onAccent = eng && typeof eng.computeOnColor === "function" ? eng.computeOnColor(accent) : "#ffffff";
    const bgReadable = (hex) =>
      !!(eng && typeof eng.isBackgroundReadableForTheme === "function"
        ? eng.isBackgroundReadableForTheme(hex, themeMode)
        : HEX6_RE.test(String(hex || "").trim()));
    const safeSurf = bgReadable(c.surface) ? c.surface : "";
    const safeAppBg = bgReadable(c.app_bg) ? c.app_bg : "";
    return {
      themeMode,
      accent,
      onAccent,
      grow: safeHex(c.grow, defs.grow),
      shrink: safeHex(c.shrink, defs.shrink),
      surface: safeHex(safeSurf, themeMode === "dark" ? (isV2 ? defs.surface : "#14161a") : "#ffffff"),
      app_bg: safeHex(safeAppBg, themeMode === "dark" ? (isV2 ? defs.app_bg : "#181b20") : (isV2 ? defs.app_bg : "#f5f6f8")),
      text: themeMode === "dark" ? "#f1f5f9" : "#0f172a",
      textDim: themeMode === "dark" ? "#b8c2d2" : "#334155",
      border: themeMode === "dark" ? "rgba(255,255,255,0.1)" : "rgba(15,23,42,0.1)",
      radius: isV2 ? (c.radius === "compact" ? 5 : (c.radius === "round" ? 11 : 8)) : 4,
    };
  }

  function applyPaneVars(paneEl, cfg) {
    const pal = resolveEffectivePalette(cfg);
    paneEl.style.setProperty("--pv-app-bg", pal.app_bg);
    paneEl.style.setProperty("--pv-surface", pal.surface);
    paneEl.style.setProperty("--pv-text", pal.text);
    paneEl.style.setProperty("--pv-text-dim", pal.textDim);
    paneEl.style.setProperty("--pv-border", pal.border);
    paneEl.style.setProperty("--pv-accent", pal.accent);
    paneEl.style.setProperty("--pv-grow", pal.grow);
    paneEl.style.setProperty("--pv-shrink", pal.shrink);
    paneEl.style.setProperty("--pv-r-md", `${pal.radius}px`);
    paneEl.style.setProperty("--pv-r-sm", `${Math.max(3, pal.radius - 2)}px`);
    paneEl.style.setProperty("--pv-speed", cfg.ui_reduce_motion ? "0" : String(cfg.ui_anim_speed || 1));
    return pal;
  }

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = String(text);
    return node;
  }

  function svgEl(tag, attrs) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        node.setAttribute(k, String(v));
      }
    }
    return node;
  }

  function makeCaretSvg() {
    const svg = svgEl("svg", { viewBox: "0 0 16 16", width: "11", height: "11", "aria-hidden": "true" });
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "1.9");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.appendChild(svgEl("path", { d: "M6 3.75L10.25 8 6 12.25" }));
    return svg;
  }

  function makeFolderSvg(color, muted) {
    const svg = svgEl("svg", {
      viewBox: "0 0 16 16",
      width: "13",
      height: "13",
      class: "ui-pv-folder-ico",
      "aria-hidden": "true",
    });
    if (muted) {
      svg.setAttribute("fill", "none");
      svg.setAttribute("stroke", color || "currentColor");
      svg.setAttribute("stroke-width", "1.35");
      svg.appendChild(
        svgEl("path", {
          d: "M2 4.3A1.3 1.3 0 0 1 3.3 3h2.8l1.2 1.3h5.4A1.3 1.3 0 0 1 14 5.6v5.9a1.3 1.3 0 0 1-1.3 1.3H3.3A1.3 1.3 0 0 1 2 11.5V4.3Z",
        })
      );
    } else {
      svg.setAttribute("fill", color || "currentColor");
      svg.appendChild(
        svgEl("path", {
          d: "M1.75 3A1.75 1.75 0 0 0 0 4.75v7.5C0 13.216.784 14 1.75 14h12.5A1.75 1.75 0 0 0 16 12.25v-6.5A1.75 1.75 0 0 0 14.25 4H7.536a.75.75 0 0 1-.53-.22L5.72 2.495A1.75 1.75 0 0 0 4.482 2H1.75Z",
        })
      );
    }
    return svg;
  }

  function makeKidIconSvg(kind, color) {
    if (kind === "file") {
      const svg = svgEl("svg", {
        viewBox: "0 0 16 16",
        width: "12",
        height: "12",
        class: "ui-pv-folder-ico",
        "aria-hidden": "true",
      });
      svg.setAttribute("fill", "none");
      svg.setAttribute("stroke", color || "currentColor");
      svg.setAttribute("stroke-width", "1.4");
      svg.setAttribute("stroke-linecap", "round");
      svg.setAttribute("stroke-linejoin", "round");
      svg.appendChild(svgEl("path", { d: "M4 2.5h5l3 3v8a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1v-10a1 1 0 0 1 1-1Z" }));
      svg.appendChild(svgEl("path", { d: "M9 2.5v3h3" }));
      return svg;
    }
    return makeFolderSvg(color, false);
  }

  let _pvSelectedKid = "Temp";
  let _pvMillerKey = "AppData";

  /* 全 DOM API 构建一体化目录与动效实时预览（零字符方块、覆盖风格/动效/配色/圆角/交互） */
  function renderMotionPreview(stageEl, cfg, replayAnim) {
    if (!stageEl || !cfg) return;
    const pal = applyPaneVars(stageEl, cfg);
    const zh = isZh();
    const isV2 = cfg.ui_version === "v2";
    const style = isV2 ? cfg.ui_tree_style : "legacy";
    const anim = (!isV2 || cfg.ui_reduce_motion) ? "none" : cfg.ui_tree_anim;

    const summaryEl = document.getElementById("uiPreviewSummary");
    if (summaryEl) {
      summaryEl.textContent = !isV2
        ? (zh ? "经典旧版" : "Classic")
        : `${styleLabel(style)} · ${cfg.ui_reduce_motion ? (zh ? "零动效" : "No Motion") : `${animLabel(anim)} ${cfg.ui_anim_speed}×`}`;
    }

    const segMode = style === "segmented";
    const cardMode = style === "card";
    const drillMode = style === "breadcrumb";
    const spotMode = style === "spotlight";
    const millerMode = style === "columns";
    const legacyMode = style === "legacy";

    stageEl.textContent = "";

    const win = el("div", `ui-pv-win${legacyMode ? " is-legacy" : ""}`);
    // 微缩标题栏：实时反映外层底色、主色、圆角与自绘标题栏开关
    const tb = el("div", `ui-pv-tb${isV2 && cfg.ui_custom_titlebar ? " is-custom-tb" : ""}`);
    const tbLeft = el("span", "ui-pv-tb-brand");
    const tbDot = el("span", "ui-pv-tb-logo");
    tbLeft.append(tbDot, el("span", "", "WhoShitsOnMyC"));
    const tbRight = el("span", "ui-pv-tb-dots", isV2 && cfg.ui_custom_titlebar ? "─  □  ✕" : (zh ? "系统标题栏" : "Native"));
    tb.append(tbLeft, tbRight);
    win.append(tb);

    const sampleKids = [
      { key: "Temp", kind: "dir", iconCol: pal.accent, name: "Temp", pct: "68%", col: pal.grow, val: "+6.8 GB" },
      { key: "Docker", kind: "dir", iconCol: pal.accent, name: "Docker", pct: "38%", col: pal.grow, val: "+3.7 GB" },
      { key: "Downloads", kind: "dir", iconCol: pal.shrink, name: "Downloads", pct: "24%", col: pal.shrink, val: "-2.1 GB" },
    ];
    const altKids = [
      { key: "Logs", kind: "dir", iconCol: pal.accent, name: "Logs", pct: "54%", col: pal.grow, val: "+320 MB" },
      { key: "Prefetch", kind: "dir", iconCol: pal.shrink, name: "Prefetch", pct: "18%", col: pal.shrink, val: "-48 MB" },
    ];

    const buildKidRow = (it, idx, showDrillCue) => {
      const r = el("div", `ui-pv-row ui-pv-kid-row${_pvSelectedKid === it.key ? " is-selected" : ""}`);
      r.style.setProperty("--pv-i", String(idx));
      const ic = makeKidIconSvg(it.kind, it.iconCol);
      const nm = el("span", "ui-pv-row-name", it.name);
      const br = el("span", "ui-pv-bar");
      const fi = el("i");
      fi.style.width = it.pct;
      fi.style.background = it.col;
      br.append(fi);
      const vl = el("span", "ui-pv-val", it.val);
      vl.style.color = it.col;
      r.append(ic, nm, br, vl);
      if (showDrillCue) {
        r.append(el("span", "ui-pv-drill-cue", "›"));
      }
      r.addEventListener("click", (ev) => {
        ev.stopPropagation();
        _pvSelectedKid = it.key;
        stageEl.querySelectorAll(".ui-pv-kid-row").forEach((node) => node.classList.remove("is-selected"));
        r.classList.add("is-selected");
      });
      return r;
    };

    if (millerMode) {
      const miller = el("div", "ui-pv-miller");
      const mLeft = el("div", "ui-pv-miller-left");
      const mRight = el("div", "ui-pv-miller-right");
      const masters = [
        { key: "AppData", name: "AppData\\Local", val: "+12.6 GB", col: pal.grow, items: sampleKids },
        { key: "Windows", name: "Windows", val: "+272 MB", col: pal.grow, items: altKids },
      ];
      const renderMillerRight = (items, play) => {
        mRight.textContent = "";
        const mHead = el("div", "ui-pv-miller-head");
        const cur = masters.find((m) => m.key === _pvMillerKey) || masters[0];
        mHead.append(
          el("span", "ui-pv-row-name", cur.name),
          el("span", "ui-pv-val", cur.val)
        );
        mHead.lastChild.style.color = cur.col;
        const mBody = el("div", `ui-pv-kids ui-pv-miller-body${play && anim !== "none" ? ` anim-${anim}` : ""}`);
        items.forEach((it, idx) => mBody.append(buildKidRow(it, idx, true)));
        mRight.append(mHead, mBody);
      };
      masters.forEach((m) => {
        const btn = el("button", `ui-pv-miller-item${_pvMillerKey === m.key ? " is-selected" : ""}`);
        btn.type = "button";
        const valEl = el("span", "ui-pv-val", m.val);
        valEl.style.color = m.col;
        btn.append(makeFolderSvg(pal.accent, false), el("span", "ui-pv-row-name", m.name), valEl);
        btn.addEventListener("click", () => {
          _pvMillerKey = m.key;
          mLeft.querySelectorAll(".ui-pv-miller-item").forEach((n) => n.classList.remove("is-selected"));
          btn.classList.add("is-selected");
          renderMillerRight(m.items, true);
        });
        mLeft.append(btn);
      });
      const activeMaster = masters.find((m) => m.key === _pvMillerKey) || masters[0];
      renderMillerRight(activeMaster.items, replayAnim);
      miller.append(mLeft, mRight);
      win.append(miller);
      stageEl.append(win);
      return;
    }

    const tree = el("div", "ui-pv-tree");

    if (drillMode) {
      const crumbs = el("div", "ui-pv-drill-bar");
      crumbs.append(
        el("span", "ui-pv-crumb", "C:\\"),
        el("span", "ui-pv-crumb-sep", "›"),
        el("span", "ui-pv-crumb is-cur", "AppData\\Local")
      );
      tree.append(crumbs);
      const kids = el("div", `ui-pv-kids is-flat${replayAnim && anim !== "none" ? ` anim-${anim}` : ""}`);
      sampleKids.forEach((it, idx) => kids.append(buildKidRow(it, idx, true)));
      tree.append(kids);
      win.append(tree);
      stageEl.append(win);
      return;
    }

    if (spotMode) {
      const sticky = el("div", "ui-pv-sticky");
      sticky.append(
        makeFolderSvg(pal.accent, false),
        el("span", "ui-pv-row-name", "C:\\Users\\666\\AppData\\Local"),
        el("span", "ui-pv-val", "+12.6 GB")
      );
      sticky.lastChild.style.color = pal.grow;
      tree.append(sticky);
    }

    const grp = el("div", `ui-pv-group${cardMode ? " is-card-open" : ""}`);
    const parentRow = el("div", "ui-pv-row ui-pv-parent-row");
    const caret = el("span", "ui-pv-caret is-open");
    caret.append(makeCaretSvg());
    const fIcon = makeFolderSvg(pal.accent, false);
    const pName = el("span", "ui-pv-row-name", "AppData\\Local");
    pName.style.fontWeight = "600";

    const pBar = el("span", "ui-pv-bar");
    pBar.style.width = "64px";
    if (segMode) {
      const segFill = el("span", "ui-pv-segfill");
      const s1 = el("i");
      s1.style.flex = "83";
      s1.style.background = `color-mix(in srgb, ${pal.grow} 48%, ${pal.surface})`;
      const s2 = el("i");
      s2.style.flex = "17";
      s2.style.background = `color-mix(in srgb, ${pal.shrink} 48%, ${pal.surface})`;
      segFill.append(s1, s2);
      pBar.append(segFill);
    } else {
      pBar.style.opacity = cardMode ? "0.28" : "0.75";
      const fill = el("i");
      fill.style.width = "78%";
      fill.style.background = pal.grow;
      pBar.append(fill);
    }
    const pVal = el("span", "ui-pv-val", "+12.6 GB");
    pVal.style.color = (cardMode || segMode) ? pal.textDim : pal.grow;
    parentRow.append(caret, fIcon, pName, pBar, pVal);

    const kids = el("div", `ui-pv-kids${replayAnim && anim !== "none" ? ` anim-${anim}` : ""}`);
    sampleKids.forEach((it, idx) => kids.append(buildKidRow(it, idx, false)));

    parentRow.addEventListener("click", () => {
      const opening = kids.classList.contains("hidden");
      kids.classList.toggle("hidden", !opening);
      caret.classList.toggle("is-open", opening);
      if (cardMode) grp.classList.toggle("is-card-open", opening);
      kids.classList.remove("anim-accordion", "anim-stagger");
      if (opening && anim !== "none") {
        void kids.offsetWidth;
        kids.classList.add(`anim-${anim}`);
      }
    });

    grp.append(parentRow, kids);
    tree.append(grp);

    if (spotMode) {
      const dimmedRow = el("div", "ui-pv-row ui-pv-spot-dimmed");
      const c2 = el("span", "ui-pv-caret");
      c2.append(makeCaretSvg());
      const v2 = el("span", "ui-pv-val", "+272 MB");
      v2.style.color = pal.grow;
      dimmedRow.append(c2, makeFolderSvg(pal.accent, false), el("span", "ui-pv-row-name", "Windows"), v2);
      tree.append(dimmedRow);
    }

    win.append(tree);
    stageEl.append(win);
  }

  function renderComparePreview(draft, replayAnim) {
    const stageEl = document.getElementById("uiPreviewAfter");
    if (!stageEl || !draft) return;
    renderMotionPreview(stageEl, extractAppearanceConfig(draft), !!replayAnim);
  }

  function syncMotionBanner(reduced) {
    const speedInput = document.getElementById("uiAnimSpeedRange");
    const speedVal = document.getElementById("uiAnimSpeedVal");
    if (speedInput) speedInput.disabled = !!reduced;
    if (speedVal) speedVal.style.opacity = reduced ? "0.45" : "";
  }

  function syncV2ControlAvailability(uiVersion) {
    const isV2 = uiVersion !== "v1";
    document.querySelectorAll("[data-v2-only='1']").forEach((node) => {
      node.style.opacity = isV2 ? "" : "0.48";
      node.style.pointerEvents = isV2 ? "" : "none";
      try {
        node.inert = !isV2;
      } catch (_) {}
    });
  }

  function fillColorInputs(draft) {
    const cfg = extractAppearanceConfig(draft);
    const pal = resolveEffectivePalette(cfg);
    const map = {
      uiColorAccent: pal.accent,
      uiColorGrow: pal.grow,
      uiColorShrink: pal.shrink,
      uiColorSurface: pal.surface,
      uiColorAppBg: pal.app_bg,
    };
    for (const [id, hex] of Object.entries(map)) {
      const inp = document.getElementById(id);
      if (inp && HEX6_RE.test(hex)) {
        inp.value = hex.toLowerCase();
      }
    }
    const radSel = document.getElementById("uiRadiusSel");
    if (radSel) {
      radSel.value = (cfg.ui_colors && cfg.ui_colors.radius) || "default";
    }
  }

  function renderPresetList(presets, onApplyPreset, onDeletePreset) {
    const host = document.getElementById("uiPresetList");
    if (!host) return;
    const zh = isZh();
    const list = Array.isArray(presets) ? presets : [];
    host.textContent = "";
    if (!list.length) {
      host.append(
        el(
          "div",
          "ui-preset-empty",
          zh
            ? "暂无已保存预设，可随时将当前界面风格与颜色存为预设以便一键切换。"
            : "No saved presets yet. Save your current style and colors as a preset anytime."
        )
      );
      return;
    }
    list.forEach((p) => {
      const cfg = p.config || {};
      const row = el("div", "ui-preset-item");
      const meta = el("div", "ui-preset-meta");
      meta.append(el("span", "ui-preset-name", p.name));
      const verTxt = cfg.ui_version === "v1" ? (zh ? "旧版" : "Classic") : (zh ? "新版" : "v2");
      const stTxt = styleLabel(cfg.ui_tree_style || "segmented");
      const anTxt = cfg.ui_reduce_motion
        ? (zh ? "无动画" : "No Motion")
        : `${animLabel(cfg.ui_tree_anim || "accordion")} ${cfg.ui_anim_speed || 1}×`;
      meta.append(el("span", "ui-preset-desc", `${verTxt} / ${stTxt} / ${anTxt}`));

      const acts = el("div", "ui-preset-acts");
      const applyBtn = el("button", "btn-plain compact", zh ? "应用" : "Apply");
      applyBtn.type = "button";
      applyBtn.addEventListener("click", () => onApplyPreset(p));
      const delBtn = el("button", "btn-plain compact", zh ? "删除" : "Delete");
      delBtn.type = "button";
      delBtn.addEventListener("click", () => onDeletePreset(p));
      acts.append(applyBtn, delBtn);

      row.append(meta, acts);
      host.append(row);
    });
  }

  /* 单次应用草稿到界面：同为新版时实时预览主界面；切到旧版预览时主界面回退到已保存外观并清除临时自定义配色 */
  function applyDraftLive(draft, replayPreview) {
    if (draft.ui_version !== "v1") {
      if (typeof global.applyThemeValue === "function" && draft.theme) {
        global.applyThemeValue(draft.theme, { skipCache: true });
      }
      if (typeof global.applyThemeButton === "function") {
        global.applyThemeButton(false);
      }
      if (typeof global.applyUiSettingFlags === "function") {
        global.applyUiSettingFlags(draft, { skipCache: true, skipTitlebarDom: true });
      } else {
        const eng = getEngine();
        if (eng) eng.applyUiAppearance(draft, { skipCache: true, skipTitlebarDom: true });
      }
    } else {
      const st = getState();
      const saved = st && st._settings ? st._settings : null;
      const fallback = saved
        ? Object.assign({}, saved, { ui_version: "v2" })
        : Object.assign({}, draft, { ui_version: "v2", ui_colors: {} });
      if (typeof global.applyThemeValue === "function" && fallback.theme) {
        global.applyThemeValue(fallback.theme, { skipCache: true });
      }
      if (typeof global.applyThemeButton === "function") {
        global.applyThemeButton(false);
      }
      if (typeof global.applyUiSettingFlags === "function") {
        global.applyUiSettingFlags(fallback, { skipCache: true, skipTitlebarDom: true });
      } else {
        const eng = getEngine();
        if (eng) eng.applyUiAppearance(fallback, { skipCache: true, skipTitlebarDom: true });
      }
    }
    renderComparePreview(draft, !!replayPreview);
  }

  function syncFormFromDraft(draft) {
    if (!draft) return;
    const st = getState();
    const cfg = extractAppearanceConfig(draft);
    const verSel = document.getElementById("uiVersionSel");
    const ctbChk = document.getElementById("uiCustomTitlebarChk");
    const styleSel = document.getElementById("uiTreeStyleSel");
    const animSel = document.getElementById("uiTreeAnimSel");
    const speedRange = document.getElementById("uiAnimSpeedRange");
    const speedVal = document.getElementById("uiAnimSpeedVal");

    const effectiveAnim = cfg.ui_reduce_motion ? "none" : cfg.ui_tree_anim;
    const isReduced = effectiveAnim === "none";

    if (verSel) verSel.value = cfg.ui_version;
    if (ctbChk) ctbChk.checked = cfg.ui_custom_titlebar;
    if (styleSel) styleSel.value = cfg.ui_tree_style;
    if (animSel) {
      animSel.value = effectiveAnim;
    }
    if (speedRange) speedRange.value = String(cfg.ui_anim_speed);
    if (speedVal) speedVal.textContent = `${cfg.ui_anim_speed.toFixed(2).replace(/\.00$/, ".0")}×`;

    syncMotionBanner(isReduced);
    syncV2ControlAvailability(cfg.ui_version);
    fillColorInputs(draft);
    renderComparePreview(draft, false);

    const presets = Array.isArray(draft.ui_presets)
      ? draft.ui_presets
      : (st && st._settings && Array.isArray(st._settings.ui_presets)
        ? st._settings.ui_presets
        : []);
    renderPresetList(
      presets,
      (preset) => applyPresetToDraft(preset),
      (preset) => deletePreset(preset)
    );
  }

  function getActiveDraft() {
    return typeof global.getSettingsDraft === "function" ? global.getSettingsDraft() : null;
  }

  function applyPresetToDraft(preset) {
    const d = getActiveDraft();
    if (!d || !preset || !preset.config) return;
    markTouched();
    Object.assign(d, preset.config);
    d.ui_colors = Object.assign({}, preset.config.ui_colors || {});
    if (typeof global.fillSettingsFormFromDraft === "function") {
      global.fillSettingsFormFromDraft();
    } else {
      syncFormFromDraft(d);
    }
    applyDraftLive(d, true);
    if (typeof global.toast === "function") {
      global.toast(
        isZh()
          ? `已加载预设「${preset.name}」，点击「完成」即可永久保存`
          : `Preset "${preset.name}" loaded. Click Done to save.`
      );
    }
  }

  function deletePreset(preset) {
    const d = getActiveDraft();
    if (!d || !preset || !preset.id) return;
    const prev = Array.isArray(d.ui_presets) ? d.ui_presets : [];
    const next = prev.filter((p) => p && String(p.id || "") !== String(preset.id));
    if (next.length === prev.length) return;
    markTouched();
    d.ui_presets = next;
    renderPresetList(d.ui_presets, applyPresetToDraft, deletePreset);
    if (typeof global.toast === "function") {
      global.toast(
        isZh()
          ? `已移除预设「${preset.name}」，点击「完成」保存`
          : `Removed preset "${preset.name}". Click Done to save.`
      );
    }
  }

  /** 清洗预设名称（对齐后端换行与控制字符替换规则及 40 字符上限）。 */
  function sanitizePresetName(raw) {
    return String(raw || "")
      .replace(/[\r\n\u2028\u2029\x85\x00-\x1f\x7f]/g, " ")
      .trim()
      .slice(0, 40);
  }

  /** 生成唯一预设 ID（优先 crypto.randomUUID 截短，降级使用 crypto.getRandomValues）。 */
  function generatePresetId(existingIds) {
    const c = global.crypto;
    for (let attempt = 0; attempt < 16; attempt++) {
      let suffix = "";
      if (c && typeof c.randomUUID === "function") {
        suffix = c.randomUUID().replace(/-/g, "").slice(0, 12);
      } else if (c && typeof c.getRandomValues === "function") {
        const bytes = new Uint8Array(6);
        c.getRandomValues(bytes);
        suffix = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
      } else {
        suffix = Date.now().toString(36) + Math.random().toString(16).slice(2, 8);
      }
      const pid = `p_${suffix}`.slice(0, 48);
      if (!existingIds || !existingIds.has(pid)) return pid;
    }
    return `p_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 8)}`.slice(0, 48);
  }

  function saveCurrentAsPreset() {
    const input = document.getElementById("uiPresetNameInput");
    const name = sanitizePresetName(input ? input.value : "");
    if (!name) {
      if (typeof global.toastWarn === "function") {
        global.toastWarn(isZh() ? "请先输入预设名称" : "Please enter a preset name");
      }
      if (input) input.focus();
      return;
    }
    const d = getActiveDraft();
    if (!d) return;
    const cfg = extractAppearanceConfig(d);
    const items = Array.isArray(d.ui_presets)
      ? d.ui_presets
          .filter((p) => p && typeof p === "object")
          .map((p) => ({
            id: String(p.id || "").trim().slice(0, 48),
            name: sanitizePresetName(p.name),
            updated_at: Number(p.updated_at) || 0,
            config: Object.assign({}, p.config || {}, {
              ui_colors: Object.assign({}, (p.config && p.config.ui_colors) || {}),
            }),
          }))
          .filter((p) => p.id && p.name)
          .slice(0, UI_PRESET_MAX)
      : [];
    const nowSec = Math.floor(Date.now() / 1000);
    let updated = false;
    for (const item of items) {
      if (item.name === name) {
        item.updated_at = nowSec;
        item.config = cfg;
        updated = true;
        break;
      }
    }
    if (!updated) {
      if (items.length >= UI_PRESET_MAX) {
        if (typeof global.toastWarn === "function") {
          global.toastWarn(
            isZh()
              ? `自定义预设最多保存 ${UI_PRESET_MAX} 条，请先删除旧预设后再保存`
              : `At most ${UI_PRESET_MAX} custom presets are allowed. Delete an old preset first.`
          );
        }
        return;
      }
      const existingIds = new Set(items.map((x) => x.id));
      const pid = generatePresetId(existingIds);
      items.unshift({
        id: pid,
        name,
        updated_at: nowSec,
        config: cfg,
      });
    }
    markTouched();
    d.ui_presets = items.slice(0, UI_PRESET_MAX);
    if (input) input.value = "";
    renderPresetList(d.ui_presets, applyPresetToDraft, deletePreset);
    if (typeof global.toast === "function") {
      global.toast(
        isZh()
          ? `已${updated ? "更新" : "添加"}预设「${name}」，点击「完成」保存`
          : `${updated ? "Updated" : "Added"} preset "${name}". Click Done to save.`
      );
    }
  }

  function restoreBeforeIfDiscarded() {
    const st = getState();
    if (!st || !st._settings) return;
    if (typeof global.applyThemeValue === "function") {
      global.applyThemeValue(st._settings.theme || "light");
    }
    if (typeof global.applyThemeButton === "function") {
      global.applyThemeButton(false);
    }
    if (typeof global.applyUiSettingFlags === "function") {
      global.applyUiSettingFlags(st._settings);
    } else {
      const eng = getEngine();
      if (eng) eng.applyUiAppearance(st._settings);
    }
  }

  function syncI18n() {
    const st = getState();
    const d = getActiveDraft() || (st && st._settings);
    if (d) {
      syncMotionBanner(!!d.ui_reduce_motion);
      renderComparePreview(d, false);
      renderPresetList(d.ui_presets || [], applyPresetToDraft, deletePreset);
    }
  }

  function wireAppearancePanel() {
    if (_wired) return;
    _wired = true;

    const bind = (id, ev, handler) => {
      const node = document.getElementById(id);
      if (node) node.addEventListener(ev, handler);
    };

    bind("uiVersionSel", "change", (e) => {
      const d = getActiveDraft();
      if (!d) return;
      markTouched();
      d.ui_version = e.target.value === "v1" ? "v1" : "v2";
      syncV2ControlAvailability(d.ui_version);
      fillColorInputs(d);
      applyDraftLive(d, true);
    });

    bind("uiCustomTitlebarChk", "change", (e) => {
      const d = getActiveDraft();
      if (!d) return;
      markTouched();
      d.ui_custom_titlebar = !!e.target.checked;
      applyDraftLive(d, false);
    });

    bind("uiTreeStyleSel", "change", (e) => {
      const d = getActiveDraft();
      if (!d) return;
      markTouched();
      d.ui_tree_style = e.target.value;
      applyDraftLive(d, true);
    });

    bind("uiTreeAnimSel", "change", (e) => {
      const d = getActiveDraft();
      if (!d) return;
      markTouched();
      const val = e.target.value;
      d.ui_tree_anim = val;
      d.ui_reduce_motion = val === "none";
      syncMotionBanner(d.ui_reduce_motion);
      applyDraftLive(d, true);
    });

    bind("uiAnimSpeedRange", "input", (e) => {
      const d = getActiveDraft();
      if (!d) return;
      markTouched();
      const v = Number(e.target.value) || 1.0;
      d.ui_anim_speed = v;
      const lbl = document.getElementById("uiAnimSpeedVal");
      if (lbl) lbl.textContent = `${v.toFixed(2).replace(/\.00$/, ".0")}×`;
      applyDraftLive(d, true);
    });

    const colorBindings = [
      ["uiColorAccent", "accent"],
      ["uiColorGrow", "grow"],
      ["uiColorShrink", "shrink"],
      ["uiColorSurface", "surface"],
      ["uiColorAppBg", "app_bg"],
    ];
    colorBindings.forEach(([id, key]) => {
      bind(id, "input", (e) => {
        const d = getActiveDraft();
        if (!d) return;
        markTouched();
        d.ui_colors = Object.assign({}, d.ui_colors || {}, { [key]: e.target.value });
        applyDraftLive(d, false);
      });
    });

    document.querySelectorAll("[data-reset-color]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const d = getActiveDraft();
        if (!d) return;
        markTouched();
        const key = btn.dataset.resetColor;
        const next = Object.assign({}, d.ui_colors || {});
        delete next[key];
        d.ui_colors = next;
        fillColorInputs(d);
        applyDraftLive(d, false);
      });
    });

    bind("uiColorsResetAllBtn", "click", () => {
      const d = getActiveDraft();
      if (!d) return;
      markTouched();
      d.ui_colors = {};
      fillColorInputs(d);
      applyDraftLive(d, false);
      if (typeof global.toast === "function") {
        global.toast(isZh() ? "已还原为当前主题默认配色" : "Restored theme default colors");
      }
    });

    bind("uiRadiusSel", "change", (e) => {
      const d = getActiveDraft();
      if (!d) return;
      markTouched();
      const next = Object.assign({}, d.ui_colors || {});
      if (e.target.value === "default") delete next.radius;
      else next.radius = e.target.value;
      d.ui_colors = next;
      applyDraftLive(d, false);
    });

    bind("uiPreviewReplayBtn", "click", () => {
      const d = getActiveDraft();
      if (d) renderComparePreview(d, true);
    });

    bind("uiPresetSaveBtn", "click", saveCurrentAsPreset);
    bind("uiPresetNameInput", "keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        saveCurrentAsPreset();
      }
    });
  }

  if (typeof global.wsmcRegisterShellInit === "function") {
    global.wsmcRegisterShellInit(wireAppearancePanel);
  }
  if (global.wsmcEvents && typeof global.wsmcEvents.on === "function") {
    global.wsmcEvents.on((ev, payload) => {
      if (ev === "i18n-changed") {
        syncI18n();
      } else if (ev === "theme-applied") {
        if (payload && payload.settingsOpen && payload.draft) {
          syncFormFromDraft(payload.draft);
        }
      }
    });
  }

  global.WsmcAppearancePanel = {
    syncFormFromDraft,
    syncMotionBanner,
    renderComparePreview,
    restoreBeforeIfDiscarded,
    syncI18n,
    wireAppearancePanel,
    extractAppearanceConfig,
  };
})(window);
