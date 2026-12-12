/* 通用工具 */
"use strict";

// ---- 工具函数 ----

/** 路径比对用归一化键：统一反斜杠、去末尾多余斜杠（保留盘符根如 c:\）并转小写。 */
function normWinPathKey(p) {
  const s = String(p || "").trim().replace(/\//g, "\\");
  if (!s) return "";
  if (/^[a-zA-Z]:\\*$/.test(s)) return `${s.slice(0, 2).toLowerCase()}\\`;
  return s.replace(/\\+$/, "").toLowerCase();
}

/** 两个 Windows 路径是否等价（忽略分隔符与大小写差异）。 */
function sameWinPath(a, b) {
  const ka = normWinPathKey(a);
  const kb = normWinPathKey(b);
  return !!ka && ka === kb;
}

/** 把字节数格式化为易读字符串（不带符号）。 */
/**
 * 快照列表里显示的那个数字，要跟当前口径走。
 *
 * 口径选了实际占用、而这份快照确实采到时用实际占用，否则退回逻辑大小。
 * 不跟口径走的话，侧栏卡片和对比栏顶部会各说一个数。
 */
function snapshotDisplaySize(s) {
  if (!s) return 0;
  const src =
    (state && state._settings && state._settings.size_source) || "actual";
  if (src === "actual" && s.actual_size_recorded &&
      s.actual_size_total != null) {
    return Number(s.actual_size_total) || 0;
  }
  return Number(s.total_size) || 0;
}

function fmtBytes(n) {
  const units = ["B", "KB", "MB", "GB", "TB", "PB"];
  let v = Math.abs(n);
  let i = 0;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i++;
  }
  const s = i === 0 ? String(v) : v.toFixed(v < 10 ? 2 : 1);
  return `${s} ${units[i]}`;
}

/** 把变化量格式化为带 +/− 号的字符串。 */
function fmtDelta(n) {
  if (n === 0) return "±0";
  return (n > 0 ? "+" : "−") + fmtBytes(n);
}

/** 把 Unix 时间戳格式化为本地「YYYY-MM-DD HH:mm」（完整、醒目）。 */
function fmtTime(ts) {
  const n = Number(ts);
  if (!Number.isFinite(n) || n <= 0) return "";
  const d = new Date(n * 1000);
  if (Number.isNaN(d.getTime())) return "";
  const p = (x) => String(x).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ` +
         `${p(d.getHours())}:${p(d.getMinutes())}`;
}

/** 侧栏卡片用的紧凑时间：当年省略年份「MM-DD HH:mm」，跨年带年份。 */
function fmtShortTime(ts) {
  const n = Number(ts);
  if (!Number.isFinite(n) || n <= 0) return "";
  const d = new Date(n * 1000);
  if (Number.isNaN(d.getTime())) return "";
  const p = (x) => String(x).padStart(2, "0");
  const nowYear = new Date().getFullYear();
  const datePart = d.getFullYear() === nowYear
    ? `${p(d.getMonth() + 1)}-${p(d.getDate())}`
    : `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
  return `${datePart} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

/** 相对时间提示：「3 天前」「2 小时前」。 */
function fmtAgo(ts) {
  const n = Number(ts);
  if (!Number.isFinite(n) || n <= 0) return "";
  const s = Math.max(0, Date.now() / 1000 - n);
  if (s < 60) return t("agoJustNow");
  if (s < 3600) return t("agoMin", Math.floor(s / 60));
  if (s < 86400) return t("agoHour", Math.floor(s / 3600));
  return t("agoDay", Math.floor(s / 86400));
}

/** 扫描用时：秒数 → 可读短文案（中英文随界面语言）。 */
function fmtElapsed(sec) {
  const s = Number(sec);
  if (!Number.isFinite(s) || s < 0) return "";
  const total = Math.max(0, s);
  if (LANG === "zh") {
    if (total < 60) {
      const v = total < 10 ? total.toFixed(1) : total.toFixed(total < 100 ? 1 : 0);
      return `${v.replace(/\.0$/, "")} 秒`;
    }
    const m = Math.floor(total / 60);
    const r = Math.round(total % 60);
    if (m < 60) return r > 0 ? `${m} 分 ${r} 秒` : `${m} 分`;
    const h = Math.floor(m / 60);
    const rm = m % 60;
    return rm > 0 ? `${h} 小时 ${rm} 分` : `${h} 小时`;
  }
  if (total < 60) {
    const v = total < 10 ? total.toFixed(1) : total.toFixed(total < 100 ? 1 : 0);
    return `${v.replace(/\.0$/, "")}s`;
  }
  const m = Math.floor(total / 60);
  const r = Math.round(total % 60);
  if (m < 60) return r > 0 ? `${m}m ${r}s` : `${m}m`;
  const h = Math.floor(m / 60);
  const rm = m % 60;
  return rm > 0 ? `${h}h ${rm}m` : `${h}h`;
}

/** 扫描阶段耗时：避免 <0.1s 被四舍五入成 0 秒，中文采用紧凑排版减少换行。 */
function fmtStageSec(sec) {
  const s = Number(sec);
  if (!Number.isFinite(s) || s <= 0) return LANG === "zh" ? "0秒" : "0s";
  if (s < 0.1) return LANG === "zh" ? "<0.1秒" : "<0.1s";
  const txt = fmtElapsed(s);
  return LANG === "zh" ? txt.replace(/\s+/g, "") : txt;
}

function $(sel) { return document.querySelector(sel); }

/** 由扫描根 + 相对路径拼出完整 Windows 路径。 */
function fullPath(root, rel) {
  if (!rel) return root;
  return root.replace(/[\\/]+$/, "") + "\\" + rel;
}

/** 复制文本到剪贴板（clipboard API 不可用时回落 execCommand）。 */
async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch (e) {
    const ta = document.createElement("textarea");
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try { ok = document.execCommand("copy"); } catch (e2) {}
    ta.remove();
    return ok;
  }
}

/** 弹出提示。默认按级别自动消失（错误提示默认 10~30 秒），支持传入 sticky/persist/duration=0 常驻。 */
// ---- Toast 提示 ----
// 普通提示：2 秒起，超过 15 字每多 2 字加 1 秒，最多 20 秒。
// 警告提示：5 秒起，超过 15 字每多 2 字加 1 秒，最多 30 秒。
// 错误提示：10 秒起，超过 15 字每多 2 字加 1 秒，最多 30 秒（传 sticky/persist/duration:0 可常驻）。
// 起始时长和上限可以在设置页「界面」页签调整，字数阈值和步长固定。
const TOAST_TIMING = {
  infoBase: 2000,
  infoMax: 20000,
  warnBase: 5000,
  warnMax: 30000,
  errorBase: 10000,
  errorMax: 30000,
  longText: 15,
  step: 2,
};

/** 把设置里的秒数写进提示计时配置，非法值回落到默认秒数。 */
function applyToastTiming(s) {
  if (!s) return;
  const sec = (value, fallback) => {
    const n = Number(value);
    return Number.isFinite(n) && n > 0 ? n : fallback;
  };
  TOAST_TIMING.infoBase = sec(s.ui_toast_info_base, 2) * 1000;
  TOAST_TIMING.infoMax = sec(s.ui_toast_info_max, 20) * 1000;
  TOAST_TIMING.warnBase = sec(s.ui_toast_warn_base, 5) * 1000;
  TOAST_TIMING.warnMax = sec(s.ui_toast_warn_max, 30) * 1000;
  if (TOAST_TIMING.infoMax < TOAST_TIMING.infoBase) {
    TOAST_TIMING.infoMax = TOAST_TIMING.infoBase;
  }
  if (TOAST_TIMING.warnMax < TOAST_TIMING.warnBase) {
    TOAST_TIMING.warnMax = TOAST_TIMING.warnBase;
  }
}

function _toastKind(type) {
  if (type === true || type === "error") return "error";
  if (type === "warn" || type === "warning") return "warn";
  return "info";
}

function _toastDuration(text, kind) {
  const base = kind === "error"
    ? TOAST_TIMING.errorBase
    : kind === "warn"
    ? TOAST_TIMING.warnBase
    : TOAST_TIMING.infoBase;
  const max = kind === "error"
    ? TOAST_TIMING.errorMax
    : kind === "warn"
    ? TOAST_TIMING.warnMax
    : TOAST_TIMING.infoMax;
  const extra = Math.max(0, String(text || "").length - TOAST_TIMING.longText);
  const add = Math.floor(extra / TOAST_TIMING.step) * 1000;
  return Math.min(max, base + add);
}

function _syncToastRing(el) {
  // v2 改用底部 3px 线性进度条 .rd-toast-life，保留空实现兼容旧调用点
  void el;
}

function _dismissToast(el) {
  if (!el || el._toastLeaving) return;
  el._toastLeaving = true;
  if (el._toastRaf) cancelAnimationFrame(el._toastRaf);
  if (el._toastRO) el._toastRO.disconnect();
  el.classList.add("toast-leaving");
  _syncToastClear();
  setTimeout(() => {
    const slot = el.parentElement;
    if (slot && slot.classList.contains("toast-slot")) slot.remove();
    else el.remove();
    _syncToastClear();
  }, 180);
}

function _startToastTimer(el) {
  const duration = el._toastDuration;
  if (!duration) return;
  const lifeBar = el.querySelector(".rd-toast-life");
  let remaining = duration;
  let last = performance.now();
  let paused = false;
  const tick = (now) => {
    if (!el.isConnected || el._toastLeaving) return;
    const delta = now - last;
    last = now;
    if (!paused && !el._toastExpanded) remaining = Math.max(0, remaining - delta);
    if (lifeBar) {
      const ratio = Math.max(0, Math.min(1, remaining / duration));
      lifeBar.style.transform = `scaleX(${ratio})`;
    }
    if (remaining <= 0) {
      _dismissToast(el);
      return;
    }
    el._toastRaf = requestAnimationFrame(tick);
  };
  el._toastRaf = requestAnimationFrame(tick);
  if (!el._toastNoHoverPause) {
    const pause = () => {
      paused = true;
      last = performance.now();
    };
    const resume = () => {
      paused = false;
      last = performance.now();
    };
    el.addEventListener("mouseenter", pause);
    el.addEventListener("mouseleave", resume);
    el.addEventListener("focusin", pause);
    el.addEventListener("focusout", resume);
  }
}

/** 清除当前所有提示。 */
function hideToast() {
  const stack = $("#toastStack");
  if (!stack) return;
  [...stack.querySelectorAll(".toast")].forEach(_dismissToast);
  _syncToastClear();
}

/** 同步“清除全部”按钮：活跃提示超过 1 条时显示。 */
function _syncToastClear() {
  const stack = $("#toastStack");
  const btn = $("#toastClearBtn");
  if (!stack || !btn) return;
  const alive = stack.querySelectorAll(".toast:not(.toast-leaving)").length;
  btn.classList.toggle("hidden", alive <= 1);
}

function _recordToastToAppLog(text, kind, opts) {
  if (!text || (opts && opts.noLog)) return;
  try {
    const api = typeof state !== "undefined" && state && state.api;
    if (!api || typeof api.append_app_log !== "function") return;
    const level = kind === "error" ? "ERROR" : kind === "warn" ? "WARN" : "INFO";
    Promise.resolve(api.append_app_log(level, text, "toast")).catch(() => {});
  } catch (_) {}
}

/**
 * 显示一条提示。
 * 第二个参数可以是布尔值（兼容旧调用），也可以是 "info"、"warn"、"error"。
 * 可选第三参 opts：{ durationMs, noHoverPause, noLog }。
 */
function toast(msg, type = "info", opts = null) {
  const text = String(msg == null ? "" : msg).trim();
  if (!text) return null;
  const kind = _toastKind(type);
  _recordToastToAppLog(text, kind, opts);
  const stack = $("#toastStack");
  if (!stack) return null;
  const el = document.createElement("div");
  el.className = `toast toast-${kind}`;
  el.setAttribute("role", kind === "error" ? "alert" : "status");

  const isZh = typeof LANG !== "undefined" ? LANG !== "en" : true;
  const badge = document.createElement("span");
  badge.className = `rd-toast-kind rd-badge ${
    kind === "error" ? "rd-badge-grow" : kind === "warn" ? "rd-badge-warn" : "rd-badge-new"
  }`;
  badge.textContent =
    kind === "error" ? (isZh ? "错误" : "Error")
      : kind === "warn" ? (isZh ? "注意" : "Warn")
      : (isZh ? "提示" : "Info");
  el.appendChild(badge);

  const bodyEl = document.createElement("div");
  bodyEl.className = "toast-body";
  const textEl = document.createElement("span");
  textEl.className = "toast-text";
  textEl.textContent = text;
  textEl.title = text;
  bodyEl.appendChild(textEl);

  const expandBtn = document.createElement("button");
  expandBtn.type = "button";
  expandBtn.className = "toast-expand-btn hidden";
  const lblMore = isZh ? "展开全文" : "Show more";
  const lblLess = isZh ? "收起" : "Show less";
  expandBtn.textContent = lblMore;
  expandBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    el._toastExpanded = !el._toastExpanded;
    el.classList.toggle("is-expanded", el._toastExpanded);
    expandBtn.textContent = el._toastExpanded ? lblLess : lblMore;
    expandBtn.setAttribute("aria-expanded", el._toastExpanded ? "true" : "false");
    ensureExpandedVisible();
  });
  bodyEl.appendChild(expandBtn);
  el.appendChild(bodyEl);
  const closeBtn = document.createElement("button");
  closeBtn.className = "toast-close";
  closeBtn.type = "button";
  closeBtn.setAttribute("aria-label", t("close"));
  closeBtn.title = t("close");
  closeBtn.innerHTML =
    '<svg viewBox="0 0 12 12" width="10" height="10" aria-hidden="true">' +
    '<path d="M2.5 2.5L9.5 9.5M9.5 2.5L2.5 9.5" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>';
  closeBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    _dismissToast(el);
  });
  el.appendChild(closeBtn);

  el._toastKind = kind;
  el._toastNoHoverPause = !!(opts && opts.noHoverPause);
  const isSticky = !!(
    opts &&
    (opts.sticky === true ||
      opts.persist === true ||
      opts.duration === 0 ||
      opts.durationMs === 0)
  );
  const rawCustomDur = opts && (opts.durationMs !== undefined ? opts.durationMs : opts.duration);
  const customDur =
    rawCustomDur !== undefined && rawCustomDur !== null && rawCustomDur !== ""
      ? Number(rawCustomDur)
      : NaN;
  el._toastDuration = isSticky
    ? 0
    : Number.isFinite(customDur) && customDur > 0
    ? customDur
    : _toastDuration(text, kind);
  if (el._toastDuration > 0) {
    const life = document.createElement("span");
    life.className = "rd-toast-life";
    life.setAttribute("aria-hidden", "true");
    el.appendChild(life);
  }
  const slot = document.createElement("div");
  slot.className = "toast-slot";
  slot.appendChild(el);
  const ensureExpandedVisible = () => {
    requestAnimationFrame(() => {
      if (!el.isConnected || !stack.isConnected) return;
      const sRect = stack.getBoundingClientRect();
      const eRect = el.getBoundingClientRect();
      if (eRect.bottom > sRect.bottom) {
        stack.scrollTop += Math.ceil(eRect.bottom - sRect.bottom) + 6;
      } else if (eRect.top < sRect.top) {
        stack.scrollTop -= Math.ceil(sRect.top - eRect.top) + 6;
      }
    });
  };
  el.addEventListener("mouseenter", ensureExpandedVisible);
  el.addEventListener("focusin", ensureExpandedVisible);
  stack.appendChild(slot);
  void el.offsetWidth;
  _syncToastRing(el);
  el.classList.add("toast-enter");
  requestAnimationFrame(() => {
    if (!el.isConnected || !textEl.isConnected) return;
    const clipped = textEl.scrollHeight > textEl.clientHeight + 2 || textEl.scrollWidth > textEl.clientWidth + 2;
    if (clipped) {
      el.classList.add("is-truncatable");
      expandBtn.classList.remove("hidden");
      expandBtn.setAttribute("aria-expanded", "false");
    }
  });
  if (el._toastDuration > 0) _startToastTimer(el);
  stack.scrollTop = stack.scrollHeight;
  _syncToastClear();
  return el;
}

/** 显示一条警告提示。 */
function toastWarn(msg) {
  toast(msg, "warn");
}

(function bindToastClearButton() {
  if (typeof document === "undefined") return;
  const btn = document.getElementById("toastClearBtn");
  if (btn) btn.addEventListener("click", hideToast);
})();

function escapeHtml(s) {
  return String(s).replace(/[&<>"]/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])
  );
}

// Windows 路径：「盘符:\段1\段2…」，允许反斜杠与正斜杠混用，末段可为文件名。
// 段名允许含空格（如 "Program Files"）和中文；路径以空白或全角标点收尾，
// 避免把紧随其后的中文正文（如「，然后删除链接…」）一并吞进同一个 chip。
const _WIN_PATH_RE =
  /[A-Za-z]:[\\/](?:[^\\/:|*?"<>]+(?: [^\\/:|*?"<>]+)*[\\/])*[^\\/:|*?"<>]+?(?=[\s，。；、：？！）】」』]|$)/g;

/** 把字符串里的 Windows 路径包成 <span class="path-chip">，先转义再切，避免 XSS。 */
function highlightPaths(s) {
  const escaped = escapeHtml(s);
  return escaped.replace(_WIN_PATH_RE, (m) =>
    `<span class="path-chip">${m}</span>`
  );
}

/** 应用内确认框（替代 window.confirm，避免弹出系统原生窗口）。 */
let _confirmResolver = null;
/** 本次确认框是否带勾选（决定 resolve 形态）。 */
let _confirmHasCheckbox = false;

function _resetConfirmCheckboxUi() {
  const row = $("#confirmCheckboxRow");
  const chk = $("#confirmCheckbox");
  const label = $("#confirmCheckboxLabel");
  const content = $("#confirmContent");
  const bodyEl = $("#confirmDialogBody");
  if (row) row.classList.add("hidden");
  if (chk) {
    chk.checked = false;
    chk.onchange = null;
  }
  if (label) label.textContent = "";
  if (bodyEl) bodyEl.textContent = "";
  if (content) content.classList.add("hidden");
  _confirmHasCheckbox = false;
}

function closeConfirmDialog(result) {
  const ov = $("#confirmOverlay");
  if (ov) ov.classList.add("hidden");
  const okBtn = $("#confirmOkBtn");
  if (okBtn) {
    okBtn.classList.remove("btn-danger");
    okBtn.classList.add("btn-primary");
  }
  const resolve = _confirmResolver;
  const hasCheckbox = _confirmHasCheckbox;
  const chk = $("#confirmCheckbox");
  const checked = !!(chk && chk.checked);
  _confirmResolver = null;
  _resetConfirmCheckboxUi();
  if (!resolve) return;
  if (!result) {
    resolve(false);
    return;
  }
  // 带勾选时返回对象，便于调用方读 checked；无勾选仍返回 true 保持兼容
  if (hasCheckbox) resolve({ checked });
  else resolve(true);
}

/**
 * @param {object} opts
 * @param {string} [opts.title]
 * @param {string} [opts.message] 有增量信息才传；空则不占正文区
 * @param {string} [opts.okText]
 * @param {boolean} [opts.danger]
 * @param {string} [opts.checkboxLabel] 有值时在底栏显示轻量勾选
 * @param {string} [opts.checkboxLabelChecked] 勾选后的标签文字，默认同 checkboxLabel
 * @param {string} [opts.messageChecked] 勾选后的正文，默认沿用 message
 * @param {boolean} [opts.checkboxDefault]
 * @param {string} [opts.okTextChecked] 勾选后确定按钮文案
 * @returns {Promise<boolean|{checked:boolean}>} 取消为 false；无勾选确定为 true；有勾选确定为 {checked}
 */
function showConfirmDialog(opts) {
  const options = opts || {};
  const ov = $("#confirmOverlay");
  const titleEl = $("#confirmDialogTitle");
  const contentEl = $("#confirmContent");
  const bodyEl = $("#confirmDialogBody");
  const okBtn = $("#confirmOkBtn");
  const row = $("#confirmCheckboxRow");
  const chk = $("#confirmCheckbox");
  const labelEl = $("#confirmCheckboxLabel");
  if (!ov || !titleEl || !okBtn) {
    return Promise.resolve(false);
  }
  if (_confirmResolver) closeConfirmDialog(false);

  titleEl.textContent = options.title || t("confirmTitle");

  const message = options.message == null ? "" : String(options.message);
  const hasMessage = !!message.trim();
  if (bodyEl) bodyEl.innerHTML = hasMessage ? highlightPaths(message) : "";
  if (contentEl) contentEl.classList.toggle("hidden", !hasMessage);
  // 勾选后正文可换一套说法（例：进回收站 / 彻底删除）
  const messageChecked = options.messageChecked == null ? "" : String(options.messageChecked);
  const hasMessageChecked = !!messageChecked.trim();

  const hasCheckbox = !!(options.checkboxLabel && row && chk && labelEl);
  _confirmHasCheckbox = hasCheckbox;
  const okText = options.okText || t("confirmOk");
  const okTextChecked = options.okTextChecked || okText;
  const checkboxLabelChecked = options.checkboxLabelChecked || options.checkboxLabel;

  function syncOkFromCheckbox() {
    const checked = !!(chk && chk.checked);
    okBtn.textContent = checked ? okTextChecked : okText;
    if (labelEl) labelEl.textContent = checked ? checkboxLabelChecked : options.checkboxLabel;
    if (hasMessageChecked && bodyEl) {
      const text = checked ? messageChecked : message;
      bodyEl.innerHTML = text.trim() ? highlightPaths(text) : "";
      if (contentEl) contentEl.classList.toggle("hidden", !text.trim());
    }
    const danger = !!options.danger || checked;
    okBtn.classList.toggle("btn-danger", danger);
    okBtn.classList.toggle("btn-primary", !danger);
  }

  if (hasCheckbox) {
    labelEl.textContent = options.checkboxLabel;
    chk.checked = !!options.checkboxDefault;
    chk.onchange = syncOkFromCheckbox;
    row.classList.remove("hidden");
    syncOkFromCheckbox();
  } else {
    if (row) row.classList.add("hidden");
    okBtn.textContent = okText;
    okBtn.classList.toggle("btn-danger", !!options.danger);
    okBtn.classList.toggle("btn-primary", !options.danger);
  }

  ov.classList.remove("hidden");

  return new Promise((resolve) => {
    _confirmResolver = resolve;
  });
}

/* ==================== Motion Prompt 通用交互与动效工具 ==================== */

/** 是否开启减少动画（用户手动总闸或系统 prefers-reduced-motion 偏好）。 */
function isMotionReduced() {
  const root = document.documentElement;
  if (root && root.dataset.reduceMotion === "true") return true;
  return !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
}

/** Motion Prompt #024：高危拦截或校验失败时的阻尼衰减微震。 */
function triggerImpactShake(el) {
  if (!el || isMotionReduced()) return;
  el.classList.remove("is-mp-shake");
  void el.offsetWidth;
  el.classList.add("is-mp-shake");
  clearTimeout(el._mpShakeTimer);
  el._mpShakeTimer = setTimeout(() => el.classList.remove("is-mp-shake"), 520);
}

/** Motion Prompt #071：徽章弹跳与扩散波纹。 */
function pulseBadge(el) {
  if (!el || isMotionReduced()) return;
  el.classList.remove("rd-badge-pop");
  void el.offsetWidth;
  el.classList.add("rd-badge-pop");
  clearTimeout(el._mpBadgeTimer);
  el._mpBadgeTimer = setTimeout(() => el.classList.remove("rd-badge-pop"), 560);
}

/** 缓存 --mp-scale，避免动画热点路径反复触发 getComputedStyle(documentElement)。 */
function getMpScale() {
  const inline = document.documentElement.style.getPropertyValue("--mp-scale");
  if (inline) {
    const n = parseFloat(inline);
    if (Number.isFinite(n) && n > 0) return n;
  }
  return 1;
}
if (typeof window !== "undefined") window.getMpScale = getMpScale;

/** Motion Prompt #057：同步页签底部滑动蓝墨水条，并触发面板轻柔入场（单 rAF 合并读写，零同步强制回流）。 */
function syncTabInk(tabsBar, activeBtn, activePanel) {
  if (tabsBar && activeBtn) {
    let ink = tabsBar.querySelector(":scope > .rd-tabs-ink");
    if (!ink) {
      ink = document.createElement("span");
      ink.className = "rd-tabs-ink";
      ink.setAttribute("aria-hidden", "true");
      tabsBar.appendChild(ink);
    }
    if (tabsBar._mpInkRaf) cancelAnimationFrame(tabsBar._mpInkRaf);
    tabsBar._mpInkRaf = requestAnimationFrame(() => {
      tabsBar._mpInkRaf = 0;
      if (!activeBtn.isConnected) return;
      const x = activeBtn.offsetLeft;
      const w = activeBtn.offsetWidth;
      if (w > 0) {
        tabsBar.style.setProperty("--ink-x", `${x}px`);
        tabsBar.style.setProperty("--ink-w", `${w}px`);
        ink.style.opacity = "1";
      }
    });
  }
  if (activePanel && !isMotionReduced()) {
    activePanel.classList.remove("rd-tab-enter");
    clearTimeout(activePanel._mpTabTimer);
    if (activePanel._mpTabRaf) cancelAnimationFrame(activePanel._mpTabRaf);
    activePanel._mpTabRaf = requestAnimationFrame(() => {
      activePanel._mpTabRaf = 0;
      if (!activePanel.isConnected) return;
      activePanel.classList.add("rd-tab-enter");
      const scale = getMpScale();
      activePanel._mpTabTimer = setTimeout(() => {
        activePanel.classList.remove("rd-tab-enter");
        activePanel._mpTabTimer = 0;
      }, Math.max(120, Math.ceil(260 * scale)));
    });
  }
}

/** Motion Prompt #060：为任意容器同步分段器平移滑块（原地更新，不毁 DOM）。 */
function syncSegThumb(container, activeIndex, totalCount) {
  if (!container) return;
  const count = Math.max(1, Number(totalCount) || 2);
  const idx = Math.max(0, Math.min(count - 1, Number(activeIndex) || 0));
  let thumb = container.querySelector(":scope > .rd-seg-thumb");
  if (!thumb) {
    thumb = document.createElement("div");
    thumb.className = "rd-seg-thumb";
    thumb.setAttribute("aria-hidden", "true");
    container.prepend(thumb);
  }
  container.style.setProperty("--seg-count", String(count));
  container.style.setProperty("--seg-index", String(idx));
}

/** Motion Prompt #137：为子视图切换添加方向性水平推入动效。 */
function playPushTransition(el, dir) {
  if (!el || isMotionReduced()) return;
  el.classList.remove("rd-push-in-right", "rd-push-in-left");
  void el.offsetWidth;
  const cls = dir === "left" ? "rd-push-in-left" : "rd-push-in-right";
  el.classList.add(cls);
  clearTimeout(el._mpPushTimer);
  el._mpPushTimer = setTimeout(() => el.classList.remove(cls), 360);
}

/** Motion Prompt #052：平滑展开或收起折叠盒（依赖 interpolate-size: allow-keywords，折叠完同步 hidden）。 */
function toggleSmoothCollapse(el, show) {
  if (!el) return;
  el.classList.add("rd-smooth-box");
  clearTimeout(el._mpCollapseTimer);
  if (show) {
    el.classList.remove("hidden");
    el.hidden = false;
    el.classList.add("is-collapsed");
    void el.offsetHeight;
    el.classList.remove("is-collapsed");
  } else {
    el.classList.add("is-collapsed");
    if (isMotionReduced()) {
      el.classList.add("hidden");
      return;
    }
    const transitions = typeof el.getAnimations === "function"
      ? el.getAnimations().filter((a) => typeof CSSTransition !== "undefined" && a instanceof CSSTransition)
      : [];
    if (transitions.length > 0) {
      Promise.allSettled(transitions.map((tr) => tr.finished)).then(() => {
        if (el.classList.contains("is-collapsed")) el.classList.add("hidden");
      });
    } else {
      el._mpCollapseTimer = setTimeout(() => {
        if (el.classList.contains("is-collapsed")) el.classList.add("hidden");
      }, 340);
    }
  }
}

/** Motion Prompt #049：探测浏览器对顶层离散退场（overlay + display allow-discrete）的真实支持。 */
let _supportsDisplayTransition;
function canTransitionDisplay() {
  if (_supportsDisplayTransition !== undefined) return _supportsDisplayTransition;
  if (!window.CSS?.supports?.("transition-behavior", "allow-discrete") || !document.body) {
    return false;
  }
  const probe = document.createElement("div");
  probe.style.cssText = "transition: display 1s allow-discrete !important; display: block;";
  document.body.appendChild(probe);
  getComputedStyle(probe).display;
  probe.style.display = "none";
  _supportsDisplayTransition = getComputedStyle(probe).display === "block";
  probe.remove();
  return _supportsDisplayTransition;
}

function supportsTopLayerExit() {
  return !!(window.CSS?.supports?.("overlay", "auto") && canTransitionDisplay());
}

/** Motion Prompt #049：带离场动画回退的安全关闭顶层 <dialog>。 */
async function closeTopLayer(dialogEl, returnValue) {
  if (!dialogEl || !dialogEl.open) return;
  if (!supportsTopLayerExit() && !isMotionReduced()) {
    dialogEl.setAttribute("data-closing", "");
    const anims = typeof dialogEl.getAnimations === "function"
      ? dialogEl.getAnimations({ subtree: true })
      : [];
    if (anims.length > 0) {
      await Promise.race([
        Promise.allSettled(anims.map((a) => a.finished)),
        new Promise((r) => setTimeout(r, 600)),
      ]);
    }
    if (!dialogEl.hasAttribute("data-closing")) return;
    dialogEl.removeAttribute("data-closing");
  }
  if (dialogEl.open) {
    if (returnValue !== undefined) dialogEl.close(returnValue);
    else dialogEl.close();
  }
}

// ---- 自绘标题栏模态 <dialog> 控制器：避免 Top-Layer 遮蔽 #v2Titlebar ----
const _v2DialogStack = [];
let _v2DialogGlobalWired = false;

function _useTitlebarSafeDialogModal() {
  return (
    typeof document !== "undefined" &&
    document.documentElement &&
    document.documentElement.getAttribute("data-custom-titlebar") === "true"
  );
}

function _focusFirstInDialog(dlg) {
  if (!dlg) return;
  const active = document.activeElement;
  if (active && dlg.contains(active)) return;
  const auto = dlg.querySelector("[autofocus]");
  const target =
    auto ||
    dlg.querySelector(
      'button:not([disabled]):not(.hidden), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
    );
  if (target && typeof target.focus === "function") {
    try { target.focus({ preventScroll: true }); } catch (_) { try { target.focus(); } catch (__) {} }
  } else if (typeof dlg.focus === "function") {
    if (!dlg.hasAttribute("tabindex")) dlg.setAttribute("tabindex", "-1");
    try { dlg.focus({ preventScroll: true }); } catch (_) {}
  }
}

function _ensureV2DialogGlobalListeners() {
  if (_v2DialogGlobalWired || typeof document === "undefined") return;
  _v2DialogGlobalWired = true;

  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || e.defaultPrevented || _v2DialogStack.length === 0) return;
    const top = _v2DialogStack[_v2DialogStack.length - 1];
    const dlg = top && top.dlg;
    if (!dlg || !dlg.open) return;
    e.preventDefault();
    const ce = new Event("cancel", { cancelable: true });
    dlg.dispatchEvent(ce);
    if (!ce.defaultPrevented && dlg.getAttribute("closedby") !== "none") {
      wsmcCloseDialogModal(dlg, dlg.id === "compareSyncDialog" ? "skip" : "");
    }
  });

  document.addEventListener("focusin", (e) => {
    if (_v2DialogStack.length === 0) return;
    const top = _v2DialogStack[_v2DialogStack.length - 1];
    const dlg = top && top.dlg;
    if (!dlg || !dlg.open) return;
    const target = e.target;
    if (!(target instanceof HTMLElement)) return;
    if (
      dlg.contains(target) ||
      target.closest("#v2Titlebar") ||
      target.closest(".ai-stop-bar, .ai-log-panel, .ai-speed-menu, .ai-log-recall, .rd-cselect-menu, [popover]:popover-open")
    ) {
      return;
    }
    _focusFirstInDialog(dlg);
  });
}

function _cleanupV2DialogEntry(dlg) {
  const idx = _v2DialogStack.findIndex((it) => it.dlg === dlg);
  if (idx < 0) return;
  const [entry] = _v2DialogStack.splice(idx, 1);
  if (entry.scrim && entry.scrim.parentNode) {
    entry.scrim.parentNode.removeChild(entry.scrim);
  }
  dlg.classList.remove("is-v2-nonmodal-layer");
  dlg.style.removeProperty("z-index");
  if (
    entry.prevFocus &&
    entry.prevFocus.isConnected &&
    _v2DialogStack.length === 0 &&
    typeof entry.prevFocus.focus === "function"
  ) {
    try { entry.prevFocus.focus({ preventScroll: true }); } catch (_) {}
  } else if (_v2DialogStack.length > 0) {
    const nextTop = _v2DialogStack[_v2DialogStack.length - 1];
    if (nextTop && nextTop.dlg && nextTop.dlg.open) {
      _focusFirstInDialog(nextTop.dlg);
    }
  }
}

/** 打开模态 <dialog>：自绘标题栏启用时使用非 Top-Layer 受控遮罩，绝不遮蔽 #v2Titlebar。 */
function wsmcOpenDialogModal(dlg) {
  if (!dlg) return;
  if (!_useTitlebarSafeDialogModal() || typeof dlg.show !== "function") {
    if (!dlg.open) {
      if (typeof dlg.showModal === "function") dlg.showModal();
      else dlg.open = true;
    }
    return;
  }
  _ensureV2DialogGlobalListeners();
  _cleanupV2DialogEntry(dlg);

  const prevFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  const scrim = document.createElement("div");
  scrim.className = "v2-dialog-scrim";
  scrim.setAttribute("aria-hidden", "true");
  const baseZ = 140 + _v2DialogStack.length * 4;
  scrim.style.zIndex = String(baseZ);
  dlg.style.zIndex = String(baseZ + 1);
  dlg.classList.add("is-v2-nonmodal-layer");

  if (dlg.parentNode) dlg.parentNode.insertBefore(scrim, dlg);
  else document.body.appendChild(scrim);

  let pressedScrim = false;
  scrim.addEventListener("pointerdown", (ev) => {
    pressedScrim = ev.target === scrim;
  });
  scrim.addEventListener("pointerup", (ev) => {
    if (pressedScrim && ev.target === scrim && dlg.open) {
      if (dlg.getAttribute("closedby") === "none") {
        const ce = new Event("cancel", { cancelable: true });
        dlg.dispatchEvent(ce);
      } else {
        const ce = new Event("cancel", { cancelable: true });
        dlg.dispatchEvent(ce);
        if (!ce.defaultPrevented) {
          wsmcCloseDialogModal(dlg, dlg.id === "compareSyncDialog" ? "skip" : "");
        }
      }
    }
    pressedScrim = false;
  });

  if (dlg.dataset.v2NonmodalCloseBound !== "1") {
    dlg.dataset.v2NonmodalCloseBound = "1";
    dlg.addEventListener("close", () => {
      _cleanupV2DialogEntry(dlg);
    });
  }

  _v2DialogStack.push({ dlg, scrim, prevFocus });
  if (!dlg.open) dlg.show();
  requestAnimationFrame(() => {
    if (scrim.isConnected) scrim.classList.add("is-open");
  });
  requestAnimationFrame(() => _focusFirstInDialog(dlg));
}

/** 安全关闭受控模态 <dialog>（兼容自绘标题栏非 Top-Layer 与原生 Top-Layer）。 */
function wsmcCloseDialogModal(dlg, returnValue) {
  if (!dlg) return;
  if (dlg.open) {
    if (typeof dlg.close === "function") {
      try {
        if (returnValue !== undefined) dlg.close(returnValue);
        else dlg.close();
      } catch (_) {
        dlg.open = false;
        _cleanupV2DialogEntry(dlg);
      }
    } else {
      dlg.open = false;
      _cleanupV2DialogEntry(dlg);
    }
  } else {
    _cleanupV2DialogEntry(dlg);
  }
}

window.wsmcOpenDialogModal = wsmcOpenDialogModal;
window.wsmcCloseDialogModal = wsmcCloseDialogModal;

/** Motion Prompt #060：全站胶囊分段单选器自动滑块委托（零入侵覆盖设置/面板/性能/反查）。 */
function syncAllAutoSegThumbs(root) {
  const scope = root && root.querySelectorAll ? root : document;
  // 1. 单选胶囊组 .migrate-radio-group.is-row
  scope.querySelectorAll(".migrate-radio-group.is-row").forEach((grp) => {
    const items = Array.from(grp.querySelectorAll(":scope > .migrate-radio"));
    if (items.length < 2) return;
    let idx = 0;
    items.forEach((lbl, i) => {
      const inp = lbl.querySelector('input[type="radio"]');
      if (inp && inp.checked) idx = i;
    });
    syncSegThumb(grp, idx, items.length);
  });
  // 2. 按钮型分段组（.perf-switch / .link-find-modes）
  scope.querySelectorAll(".perf-switch, .link-find-modes").forEach((grp) => {
    const btns = Array.from(grp.querySelectorAll(":scope > button"));
    if (btns.length < 2) return;
    let idx = 0;
    btns.forEach((b, i) => {
      if (
        b.classList.contains("active") ||
        b.classList.contains("is-active") ||
        b.getAttribute("aria-checked") === "true" ||
        b.getAttribute("aria-selected") === "true"
      ) {
        idx = i;
      }
    });
    syncSegThumb(grp, idx, btns.length);
  });
}

(function wireAutoSegThumbDelegation() {
  if (typeof document === "undefined") return;
  const refresh = () => syncAllAutoSegThumbs(document);
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", refresh, { once: true });
  } else {
    requestAnimationFrame(refresh);
  }
  document.addEventListener("change", (e) => {
    const grp = e.target && e.target.closest ? e.target.closest(".migrate-radio-group.is-row") : null;
    if (grp) syncAllAutoSegThumbs(grp.parentElement || document);
  });
  document.addEventListener("click", (e) => {
    const segBtn = e.target && e.target.closest ? e.target.closest(".perf-switch > button, .link-find-modes > button") : null;
    if (segBtn && segBtn.parentElement) {
      requestAnimationFrame(() => syncAllAutoSegThumbs(segBtn.parentElement.parentElement || document));
    }
  });
})();
