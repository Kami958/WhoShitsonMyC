/* 全站现代一体式数字步进控件增强器：
 * 隐藏原生 input[type="number"] 粗陋上下三角，用原生输入框作唯一数据源原地包裹为 [ - | 值 | + ]；
 * 自动同步 min/max/disabled 边界态、支持长按连增连减，并保持原 id/value/event/_formFingerprint 100% 兼容。
 */
"use strict";

(function initWsmcNumberEnhancer(global) {
  if (global.WsmcNumberEnhancer) return;

  const _map = new WeakMap(); // HTMLInputElement -> { wrap, decBtn, incBtn, lastStyle, holdTimer, repeatTimer }
  const _pendingSync = new Set();
  let _syncScheduled = false;
  let _protoPatched = false;
  let _observer = null;
  let _activeHoldRec = null;
  let _globalBlurBound = false;

  const _LAYOUT_CLASSES = new Set(["hidden"]);
  const _INLINE_STYLE_ALLOWLIST = [
    "margin",
    "margin-top",
    "margin-right",
    "margin-bottom",
    "margin-left",
    "flex",
    "flex-shrink",
    "align-self",
    "order",
  ];

  const _MINUS_SVG =
    '<svg class="rd-num-ico" viewBox="0 0 12 12" fill="none" stroke="currentColor" ' +
    'stroke-width="1.6" stroke-linecap="round" aria-hidden="true" focusable="false">' +
    '<path d="M2.5 6h7"/></svg>';

  const _PLUS_SVG =
    '<svg class="rd-num-ico" viewBox="0 0 12 12" fill="none" stroke="currentColor" ' +
    'stroke-width="1.6" stroke-linecap="round" aria-hidden="true" focusable="false">' +
    '<path d="M6 2.5v7M2.5 6h7"/></svg>';

  function _shouldEnhance(el) {
    if (!el || el.tagName !== "INPUT") return false;
    if (String(el.type || "").toLowerCase() !== "number") return false;
    if (el.hasAttribute("data-native-number")) return false;
    if (el.classList && el.classList.contains("filter-num")) return false;
    if (String(el.getAttribute("step") || "").trim().toLowerCase() === "any") return false;
    if (el.closest && el.closest(".rd-num-wrap")) return false;
    return true;
  }

  function _numAttr(el, name) {
    const raw = el.getAttribute(name);
    if (raw === null || String(raw).trim() === "") return null;
    const n = Number(raw);
    return Number.isFinite(n) ? n : null;
  }

  function _decimalsOf(n) {
    const s = String(n);
    const dot = s.indexOf(".");
    return dot >= 0 ? s.length - dot - 1 : 0;
  }

  function _stepValue(input, dir) {
    if (!input || input.disabled || input.readOnly) return false;
    const min = _numAttr(input, "min");
    const max = _numAttr(input, "max");
    const rawStep = _numAttr(input, "step");
    const step = rawStep !== null && rawStep > 0 ? rawStep : 1;
    const parsed = Number(input.value);
    const base = Number.isFinite(parsed) && String(input.value).trim() !== ""
      ? parsed
      : (min !== null ? min : 0);

    let next = base + dir * step;
    const dec = Math.max(_decimalsOf(base), _decimalsOf(step));
    if (dec > 0) {
      next = Number(next.toFixed(Math.min(8, dec)));
    } else {
      next = Math.round(next);
    }
    if (min !== null && next < min) next = min;
    if (max !== null && next > max) next = max;

    const prevStr = String(input.value);
    const nextStr = String(next);
    if (prevStr === nextStr && Number(prevStr) === next) {
      _syncWrap(input);
      return false;
    }
    input.value = nextStr;
    _syncWrap(input);
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
    return true;
  }

  function _clearHold(rec) {
    if (!rec) return;
    if (_activeHoldRec === rec) _activeHoldRec = null;
    if (rec.holdTimer) {
      clearTimeout(rec.holdTimer);
      rec.holdTimer = 0;
    }
    if (rec.repeatTimer) {
      clearInterval(rec.repeatTimer);
      rec.repeatTimer = 0;
    }
  }

  function _bindStepButton(btn, input, rec, dir) {
    btn.addEventListener("pointerdown", (e) => {
      if (e.button !== 0 || btn.disabled) return;
      e.preventDefault();
      _clearHold(rec);
      _activeHoldRec = rec;
      _stepValue(input, dir);
      rec.holdTimer = setTimeout(() => {
        rec.holdTimer = 0;
        rec.repeatTimer = setInterval(() => {
          if (!btn.isConnected || btn.disabled || !_stepValue(input, dir)) {
            _clearHold(rec);
          }
        }, 65);
      }, 360);
    });
    const stop = () => _clearHold(rec);
    btn.addEventListener("pointerup", stop);
    btn.addEventListener("pointercancel", stop);
    btn.addEventListener("pointerleave", stop);
    btn.addEventListener("blur", stop);
    btn.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        _stepValue(input, dir);
      }
    });
  }

  function _syncWrap(input) {
    const rec = _map.get(input);
    if (!rec) return;
    const { wrap, decBtn, incBtn } = rec;

    const min = _numAttr(input, "min");
    const max = _numAttr(input, "max");
    const curRaw = String(input.value || "").trim();
    const cur = curRaw !== "" ? Number(curRaw) : NaN;
    const disabled = !!(input.disabled || input.readOnly);

    const maxDigits = max !== null ? String(Math.abs(Math.round(max))).length : 0;
    const isWide = maxDigits >= 5;
    const isMedium = maxDigits === 3 || maxDigits === 4;

    wrap.classList.toggle("is-disabled", !!input.disabled);
    wrap.classList.toggle("is-wide", isWide);
    wrap.classList.toggle("is-medium", !isWide && isMedium);

    let hidden = !!(input.hidden || input.classList.contains("hidden"));
    if (input.style && input.style.display === "none") hidden = true;
    wrap.classList.toggle("hidden", hidden);
    for (const cls of _LAYOUT_CLASSES) {
      if (cls !== "hidden") wrap.classList.toggle(cls, input.classList.contains(cls));
    }

    const rawStyle = input.getAttribute("style") || "";
    if (rec.lastStyle !== rawStyle) {
      rec.lastStyle = rawStyle;
      for (const prop of _INLINE_STYLE_ALLOWLIST) {
        const val = input.style.getPropertyValue(prop);
        if (val) wrap.style.setProperty(prop, val, input.style.getPropertyPriority(prop));
        else if (wrap.style.getPropertyValue(prop)) wrap.style.removeProperty(prop);
      }
    }

    const atMin = min !== null && Number.isFinite(cur) && cur <= min;
    const atMax = max !== null && Number.isFinite(cur) && cur >= max;
    decBtn.disabled = disabled || atMin;
    incBtn.disabled = disabled || atMax;
    if (disabled || atMin || atMax) _clearHold(rec);
  }

  function _scheduleSync(input) {
    if (!input || !_map.has(input)) return;
    _pendingSync.add(input);
    if (_syncScheduled) return;
    _syncScheduled = true;
    queueMicrotask(() => {
      _syncScheduled = false;
      const list = Array.from(_pendingSync);
      _pendingSync.clear();
      for (const el of list) {
        if (!el.isConnected) continue;
        _syncWrap(el);
      }
    });
  }

  function _enhance(input) {
    if (!_shouldEnhance(input) || _map.has(input)) return;
    const parent = input.parentNode;
    if (!parent) return;

    const wrap = document.createElement("span");
    wrap.className = "rd-num-wrap";

    const decBtn = document.createElement("button");
    decBtn.type = "button";
    decBtn.className = "rd-num-btn is-dec";
    decBtn.tabIndex = -1;
    decBtn.setAttribute("aria-label", "Decrease");
    decBtn.innerHTML = _MINUS_SVG;

    const incBtn = document.createElement("button");
    incBtn.type = "button";
    incBtn.className = "rd-num-btn is-inc";
    incBtn.tabIndex = -1;
    incBtn.setAttribute("aria-label", "Increase");
    incBtn.innerHTML = _PLUS_SVG;

    parent.insertBefore(wrap, input);
    wrap.appendChild(decBtn);
    wrap.appendChild(input);
    wrap.appendChild(incBtn);

    const rec = {
      wrap,
      decBtn,
      incBtn,
      lastStyle: "",
      holdTimer: 0,
      repeatTimer: 0,
    };
    _map.set(input, rec);

    _bindStepButton(decBtn, input, rec, -1);
    _bindStepButton(incBtn, input, rec, 1);

    input.addEventListener("input", () => _syncWrap(input));
    input.addEventListener("change", () => _syncWrap(input));

    _syncWrap(input);
  }

  function enhanceAll(root) {
    const scope = root && root.querySelectorAll ? root : document;
    if (root && root.tagName === "INPUT") {
      _enhance(root);
      return;
    }
    scope.querySelectorAll('input[type="number"]').forEach((el) => _enhance(el));
  }

  function _patchPrototype() {
    if (_protoPatched || typeof HTMLInputElement === "undefined") return;
    _protoPatched = true;
    for (const prop of ["value", "disabled", "readOnly"]) {
      const desc = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, prop);
      if (!desc || !desc.set || !desc.get) continue;
      Object.defineProperty(HTMLInputElement.prototype, prop, {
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

  function _watchMutations() {
    if (_observer || typeof MutationObserver === "undefined" || !document.body) return;
    _observer = new MutationObserver((mutations) => {
      for (const m of mutations) {
        if (m.type === "attributes") {
          const t = m.target;
          if (t && t.tagName === "INPUT" && _map.has(t)) {
            _scheduleSync(t);
          }
        } else if (m.type === "childList") {
          for (const node of m.addedNodes) {
            if (!node || node.nodeType !== 1) continue;
            if (node.tagName === "INPUT") _enhance(node);
            else if (node.querySelectorAll) enhanceAll(node);
          }
        }
      }
    });
    _observer.observe(document.body, {
      subtree: true,
      childList: true,
      attributes: true,
      attributeFilter: ["disabled", "readonly", "min", "max", "step", "class", "hidden", "style", "type"],
    });
  }

  function init() {
    _patchPrototype();
    enhanceAll(document);
    _watchMutations();
    if (!_globalBlurBound) {
      _globalBlurBound = true;
      const stopActive = () => {
        if (_activeHoldRec) _clearHold(_activeHoldRec);
      };
      window.addEventListener("blur", stopActive);
      document.addEventListener("pointerup", stopActive, true);
      document.addEventListener("pointercancel", stopActive, true);
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init, { once: true });
  } else {
    init();
  }

  global.WsmcNumberEnhancer = {
    enhanceAll,
    sync: (input) => _scheduleSync(input),
  };
})(window);
