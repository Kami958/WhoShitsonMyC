/* 后台目录监控与写入进程追踪独立原生弹窗与事件联动 */
"use strict";

const _DW_UNKNOWN_PROC = "__unknown__";
const _DW_PAGE_SIZE = 100;

let _dwStatus = {
  running: false,
  is_admin: false,
  mode: "basic",
  etw_active: false,
  total_count: 0,
  enabled_count: 0,
  active_count: 0,
  unread_count: 0,
  rules: [],
};
let _dwEvents = [];
let _dwTotalEventCount = 0;
let _dwProcessOptions = [];
let _dwHasUnknownProcess = false;
let _dwActiveTab = "rules";
let _dwEditingId = null;
let _dwEventsFilterRuleId = "";
let _dwEventsFilterProcess = "";
let _dwEventsTimePreset = "all";
let _dwEventsDateFrom = "";
let _dwEventsDateTo = "";
let _dwEventsTimeQuery = "";
let _dwEventsRenderLimit = _DW_PAGE_SIZE;
let _dwEventsReqSeq = 0;
let _dwClearPreviewSeq = 0;
let _dwClearPreviewTimer = null;
let _dwTimeQueryTimer = null;
let _dwHighlightRuleId = "";
let _dwOpenSeq = 0;
let _dwNoticeTimer = null;
let _dwWired = false;
let _dwSseBound = false;

function getDirWatchEnabledCount() {
  if (Array.isArray(_dwStatus.rules) && _dwStatus.rules.length > 0) {
    return _dwStatus.rules.filter((r) => r && r.enabled).length;
  }
  return Number(_dwStatus.enabled_count || 0);
}

function _hasActiveDirWatchEventFilter() {
  return Boolean(
    _dwEventsFilterRuleId ||
      _dwEventsFilterProcess ||
      _dwEventsTimePreset !== "all" ||
      _dwEventsDateFrom ||
      _dwEventsDateTo ||
      _dwEventsTimeQuery
  );
}

function _parseLocalDateStartSec(ymd) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(ymd || "").trim());
  if (!m) return null;
  const d = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]), 0, 0, 0, 0);
  const t = d.getTime();
  return Number.isFinite(t) ? t / 1000 : null;
}

function _parseLocalDateEndSec(ymd) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(ymd || "").trim());
  if (!m) return null;
  const d = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]), 23, 59, 59, 999);
  const t = d.getTime();
  return Number.isFinite(t) ? t / 1000 : null;
}

function _computeDirWatchTimeBounds() {
  const now = new Date();
  const todayStart = new Date(now.getFullYear(), now.getMonth(), now.getDate(), 0, 0, 0, 0).getTime() / 1000;
  if (_dwEventsTimePreset === "today") {
    return { since_ts: todayStart, until_ts: null };
  }
  if (_dwEventsTimePreset === "7d") {
    return { since_ts: todayStart - 6 * 86400, until_ts: null };
  }
  if (_dwEventsTimePreset === "30d") {
    return { since_ts: todayStart - 29 * 86400, until_ts: null };
  }
  if (_dwEventsTimePreset === "custom") {
    let sinceTs = _parseLocalDateStartSec(_dwEventsDateFrom);
    let untilTs = _parseLocalDateEndSec(_dwEventsDateTo);
    if (sinceTs != null && untilTs != null && sinceTs > untilTs) {
      const swapFrom = _parseLocalDateStartSec(_dwEventsDateTo);
      const swapTo = _parseLocalDateEndSec(_dwEventsDateFrom);
      sinceTs = swapFrom;
      untilTs = swapTo;
    }
    return { since_ts: sinceTs, until_ts: untilTs };
  }
  return { since_ts: null, until_ts: null };
}

function _formatFullLocalTime(ts) {
  const d = new Date(Number(ts || 0) * 1000);
  if (Number.isNaN(d.getTime())) return "";
  const p = (x) => String(x).padStart(2, "0");
  return (
    `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ` +
    `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`
  );
}

function _eventMatchesCurrentFilters(ev) {
  if (!ev || typeof ev !== "object") return false;
  if (_dwEventsFilterRuleId && ev.rule_id !== _dwEventsFilterRuleId) return false;
  const ts = Number(ev.timestamp || 0);
  const bounds = _computeDirWatchTimeBounds();
  if (bounds.since_ts != null && ts < bounds.since_ts) return false;
  if (bounds.until_ts != null && ts > bounds.until_ts) return false;
  if (_dwEventsTimeQuery) {
    const tStr = _formatFullLocalTime(ts).toLowerCase();
    if (!tStr.includes(_dwEventsTimeQuery.toLowerCase())) return false;
  }
  if (_dwEventsFilterProcess) {
    const procs = Array.isArray(ev.processes) ? ev.processes : [];
    if (_dwEventsFilterProcess === _DW_UNKNOWN_PROC) {
      if (procs.length > 0) return false;
    } else {
      const want = _dwEventsFilterProcess.toLowerCase();
      if (!procs.some((p) => p && String(p.name || "").trim().toLowerCase() === want)) {
        return false;
      }
    }
  }
  return true;
}

function _mergeProcessOptionsFromEvent(ev) {
  if (!ev || typeof ev !== "object") return;
  const procs = Array.isArray(ev.processes) ? ev.processes : [];
  if (procs.length === 0) {
    _dwHasUnknownProcess = true;
    return;
  }
  const seen = new Set(_dwProcessOptions.map((s) => String(s || "").toLowerCase()));
  let changed = false;
  for (const p of procs) {
    const name = p && String(p.name || "").trim();
    if (!name) continue;
    const low = name.toLowerCase();
    if (!seen.has(low)) {
      seen.add(low);
      _dwProcessOptions.push(name);
      changed = true;
    }
  }
  if (changed) {
    _dwProcessOptions.sort((a, b) => a.toLowerCase().localeCompare(b.toLowerCase()));
  }
}

function _showDirWatchNotice(msg, isError) {
  const box = $("#dirWatchNotice");
  const txt = $("#dirWatchNoticeText");
  const text = String(msg || "").trim();
  if (!box || !txt) {
    if (text) toast(text, !!isError);
    return;
  }
  if (_dwNoticeTimer) {
    clearTimeout(_dwNoticeTimer);
    _dwNoticeTimer = null;
  }
  if (!text) {
    box.classList.add("hidden");
    box.classList.remove("is-error");
    txt.textContent = "";
    return;
  }
  txt.textContent = text;
  box.classList.toggle("is-error", !!isError);
  box.setAttribute("role", isError ? "alert" : "status");
  box.classList.remove("hidden");
  if (!isError) {
    _dwNoticeTimer = setTimeout(() => {
      _showDirWatchNotice("", false);
    }, 3200);
  }
}

function _dwDialogEl() {
  return $("#dirWatchDialog");
}

function _isDirWatchOpen() {
  const dlg = _dwDialogEl();
  return !!(dlg && dlg.open);
}

function _dwSplitFolderPath(absPath) {
  const clean = String(absPath || "").replace(/[\\/]+$/, "");
  if (!clean) return { name: "", parent: "" };
  const idx = Math.max(clean.lastIndexOf("\\"), clean.lastIndexOf("/"));
  if (idx < 0) return { name: clean, parent: "" };
  const name = clean.slice(idx + 1);
  const parent = clean.slice(0, idx);
  return { name: name || clean, parent: parent ? parent + "\\" : "" };
}

function _dwFolderShortName(absPath) {
  return _dwSplitFolderPath(absPath).name;
}

function _updateDirWatchSideIndicator() {
  const dot = $("#dirWatchBtnDot");
  const unread = Number(_dwStatus.unread_count || 0);
  const active = Number(_dwStatus.active_count || 0);
  if (dot) {
    if (unread > 0) {
      dot.classList.remove("hidden", "is-active");
      dot.classList.add("is-unread");
    } else if (active > 0) {
      dot.classList.remove("hidden", "is-unread");
      dot.classList.add("is-active");
    } else {
      dot.classList.add("hidden");
      dot.classList.remove("is-active", "is-unread");
    }
  }
  const tabDot = $("#dirWatchEventsDot");
  if (tabDot) {
    tabDot.classList.toggle("hidden", unread <= 0);
  }
}

function refreshDirWatchExitBanner() {
  const banner = $("#dirWatchExitWarnBanner");
  if (!banner) return;
  const raw =
    state && state._settings && state._settings.close_action
      ? String(state._settings.close_action).trim().toLowerCase()
      : "ask";
  const exitOnClose = raw === "exit";
  banner.classList.toggle("hidden", !exitOnClose);
}

function _syncDirWatchFilterControls() {
  const dateRange = $("#dwEventDateRange");
  if (dateRange) {
    dateRange.classList.toggle("hidden", _dwEventsTimePreset !== "custom");
  }
  const resetBtn = $("#dwEventsResetFilterBtn");
  if (resetBtn) {
    resetBtn.classList.toggle("hidden", !_hasActiveDirWatchEventFilter());
  }
}

function _renderDirWatchFootSummary() {
  const isEvents = _dwActiveTab === "events";
  const sep = $("#dirWatchFootSep");
  if (sep) sep.classList.toggle("hidden", isEvents);
  const pill = $("#dirWatchModePill");
  if (pill) pill.classList.toggle("hidden", isEvents);

  const el = $("#dirWatchFootSummary");
  if (!el) return;
  if (isEvents) {
    el.textContent = t("dirWatchEventsSummary");
  } else {
    const rules = Array.isArray(_dwStatus.rules) ? _dwStatus.rules : [];
    const active = rules.filter((r) => r && r.enabled && !r.error).length;
    el.textContent = t("dirWatchRulesSummary", active, rules.length);
  }
}

function _renderDirWatchHeader() {
  // 以真实后端运行模式为准，管理员 ETW 启动失败降级时绝不误显精准模式
  const isEtw = _dwStatus.mode === "etw";
  const pill = $("#dirWatchModePill");
  const pillText = $("#dirWatchModePillText");
  const modeLabel = t(isEtw ? "dirWatchModeEtw" : "dirWatchModeBasic");
  const modeHint = t(isEtw ? "dirWatchModeHintEtw" : "dirWatchModeHintBasic");
  if (pill) {
    pill.classList.toggle("is-ok", isEtw);
    pill.classList.toggle("is-warn", !isEtw);
    pill.title = modeHint;
  }
  if (pillText) {
    pillText.textContent = modeLabel;
    if (!pill) pillText.title = modeHint;
  }
  const basicHint = $("#dirWatchBasicHint");
  if (basicHint) {
    basicHint.classList.toggle("hidden", isEtw);
  }

  const rulesCnt = $("#dirWatchRulesCount");
  if (rulesCnt) {
    const n = Array.isArray(_dwStatus.rules) ? _dwStatus.rules.length : 0;
    rulesCnt.textContent = n > 0 ? String(n) : "";
  }
  const evCnt = $("#dirWatchEventsCount");
  if (evCnt) {
    const m = Math.max(
      Number(_dwTotalEventCount || 0),
      Array.isArray(_dwEvents) ? _dwEvents.length : 0
    );
    evCnt.textContent = m > 0 ? String(m) : "";
  }
  refreshDirWatchExitBanner();
  _syncDirWatchFilterControls();
  _renderDirWatchFootSummary();
  _updateDirWatchSideIndicator();
}

function switchDirWatchTab(tab, opts) {
  const next = tab === "events" ? "events" : "rules";
  _dwActiveTab = next;
  const tabRules = $("#dirWatchTabRules");
  const tabEvents = $("#dirWatchTabEvents");
  const paneRules = $("#dirWatchPaneRules");
  const paneEvents = $("#dirWatchPaneEvents");
  if (tabRules) {
    tabRules.classList.toggle("active", next === "rules");
    tabRules.setAttribute("aria-selected", next === "rules" ? "true" : "false");
    tabRules.tabIndex = next === "rules" ? 0 : -1;
  }
  if (tabEvents) {
    tabEvents.classList.toggle("active", next === "events");
    tabEvents.setAttribute("aria-selected", next === "events" ? "true" : "false");
    tabEvents.tabIndex = next === "events" ? 0 : -1;
  }
  if (paneRules) paneRules.classList.toggle("hidden", next !== "rules");
  if (paneEvents) paneEvents.classList.toggle("hidden", next !== "events");
  const tabsBar = document.querySelector("#dirWatchDialog .dw-tabs");
  const activeBtn = next === "events" ? tabEvents : tabRules;
  const activePane = next === "events" ? paneEvents : paneRules;
  if (tabsBar && activeBtn && typeof syncTabInk === "function") {
    syncTabInk(tabsBar, activeBtn, activePane);
  }
  const addBtn = $("#dwAddBtn");
  if (addBtn) addBtn.classList.toggle("hidden", next !== "rules");
  _renderDirWatchFootSummary();

  if (next === "events") {
    closeDirWatchForm();
    if (!opts || opts.markRead !== false) {
      _markDirWatchRead();
    }
    if (!opts || opts.reload !== false) {
      loadDirWatchEvents();
    }
  } else {
    closeDirWatchClearPanel();
  }
}

async function _markDirWatchRead(force) {
  if (!force && Number(_dwStatus.unread_count || 0) <= 0) return;
  _dwStatus.unread_count = 0;
  _updateDirWatchSideIndicator();
  if (state.api && typeof state.api.mark_dir_watch_read === "function") {
    try {
      await state.api.mark_dir_watch_read();
    } catch (_) {}
  }
}

function showDirWatchFormError(msg) {
  const el = $("#dwFormErr");
  if (!el) return;
  const text = String(msg || "").trim();
  el.textContent = text;
  el.classList.toggle("hidden", !text);
}

function openDirWatchForm(rule, prefillPath) {
  const form = $("#dirWatchForm");
  if (!form) return;
  _dwEditingId = rule && rule.id ? String(rule.id) : null;
  const formTitle = $("#dwFormTitle");
  if (formTitle) {
    formTitle.textContent = t(_dwEditingId ? "dirWatchFormTitleEdit" : "dirWatchFormTitleAdd");
  }
  const pathInput = $("#dwPathInput");
  const thresholdInput = $("#dwThresholdInput");
  const noteInput = $("#dwNoteInput");
  const notifyChk = $("#dwNotifyChk");
  if (pathInput) {
    pathInput.value = rule && rule.path ? String(rule.path) : String(prefillPath || "");
  }
  if (thresholdInput) {
    thresholdInput.value = String((rule && rule.threshold_mb) || 50);
  }
  if (noteInput) {
    noteInput.value = rule && rule.note ? String(rule.note) : "";
  }
  if (notifyChk) {
    notifyChk.checked = rule ? rule.notify !== false : true;
  }
  showDirWatchFormError("");
  const empty = $("#dirWatchRulesEmpty");
  if (empty) empty.classList.add("hidden");
  form.classList.remove("hidden");
  try {
    form.scrollIntoView({ block: "nearest" });
  } catch (_) {}
  if (pathInput) pathInput.focus();
}

function closeDirWatchForm() {
  _dwEditingId = null;
  const form = $("#dirWatchForm");
  if (form) form.classList.add("hidden");
  showDirWatchFormError("");
  const empty = $("#dirWatchRulesEmpty");
  const rules = Array.isArray(_dwStatus.rules) ? _dwStatus.rules : [];
  if (empty) empty.classList.toggle("hidden", rules.length > 0);
}

function _populateRuleSelect(sel, preferredVal) {
  if (!sel) return "";
  const prev = preferredVal != null ? preferredVal : sel.value || "";
  sel.textContent = "";
  const optAll = document.createElement("option");
  optAll.value = "";
  optAll.textContent = t("dirWatchFilterAll");
  sel.appendChild(optAll);

  const rules = Array.isArray(_dwStatus.rules) ? _dwStatus.rules : [];
  const validIds = new Set();
  for (const r of rules) {
    if (!r || !r.id) continue;
    validIds.add(r.id);
    const opt = document.createElement("option");
    opt.value = r.id;
    const label = r.note ? `${_dwFolderShortName(r.path)} (${r.note})` : r.path;
    opt.textContent = label;
    sel.appendChild(opt);
  }
  const resolved = validIds.has(prev) ? prev : "";
  sel.value = resolved;
  return resolved;
}

function _renderDirWatchFilterOptions() {
  _dwEventsFilterRuleId = _populateRuleSelect($("#dwEventFilterSel"), _dwEventsFilterRuleId);
  _populateRuleSelect($("#dwClearRuleSel"), null);
}

function _renderDirWatchProcessOptions() {
  const sel = $("#dwEventProcSel");
  if (!sel) return;
  const prev = _dwEventsFilterProcess;
  sel.textContent = "";
  const optAll = document.createElement("option");
  optAll.value = "";
  optAll.textContent = t("dirWatchProcFilterAll");
  sel.appendChild(optAll);

  const valid = new Set([""]);
  for (const name of _dwProcessOptions) {
    if (!name) continue;
    valid.add(name);
    const opt = document.createElement("option");
    opt.value = name;
    opt.textContent = name;
    sel.appendChild(opt);
  }
  if (_dwHasUnknownProcess || prev === _DW_UNKNOWN_PROC) {
    valid.add(_DW_UNKNOWN_PROC);
    const optUnk = document.createElement("option");
    optUnk.value = _DW_UNKNOWN_PROC;
    optUnk.textContent = t("dirWatchProcFilterUnknown");
    sel.appendChild(optUnk);
  }
  if (prev && !valid.has(prev)) {
    const optKeep = document.createElement("option");
    optKeep.value = prev;
    optKeep.textContent = prev;
    sel.appendChild(optKeep);
  }
  sel.value = prev || "";
}

function resetDirWatchEventFilters() {
  _dwEventsFilterRuleId = "";
  _dwEventsFilterProcess = "";
  _dwEventsTimePreset = "all";
  _dwEventsDateFrom = "";
  _dwEventsDateTo = "";
  _dwEventsTimeQuery = "";
  _dwEventsRenderLimit = _DW_PAGE_SIZE;
  if (_dwTimeQueryTimer) {
    clearTimeout(_dwTimeQueryTimer);
    _dwTimeQueryTimer = null;
  }
  const filterSel = $("#dwEventFilterSel");
  if (filterSel) filterSel.value = "";
  const procSel = $("#dwEventProcSel");
  if (procSel) procSel.value = "";
  const timeSel = $("#dwEventTimePresetSel");
  if (timeSel) timeSel.value = "all";
  const dFrom = $("#dwEventDateFrom");
  if (dFrom) dFrom.value = "";
  const dTo = $("#dwEventDateTo");
  if (dTo) dTo.value = "";
  const tQuery = $("#dwEventTimeQuery");
  if (tQuery) tQuery.value = "";
  _syncDirWatchFilterControls();
  loadDirWatchEvents();
}

function renderDirWatchRules() {
  const list = $("#dirWatchRulesList");
  const empty = $("#dirWatchRulesEmpty");
  const form = $("#dirWatchForm");
  if (!list) return;
  const rules = Array.isArray(_dwStatus.rules) ? _dwStatus.rules : [];
  const formOpen = !!(form && !form.classList.contains("hidden"));
  list.textContent = "";
  list.classList.toggle("hidden", rules.length === 0);
  if (empty) empty.classList.toggle("hidden", rules.length > 0 || formOpen);
  _renderDirWatchFilterOptions();
  _renderDirWatchFootSummary();

  for (const r of rules) {
    const item = document.createElement("div");
    item.className = "panel-row dirwatch-rule-item";
    if (!r.enabled) item.classList.add("is-off");
    else if (r.error) item.classList.add("is-err");
    if (_dwHighlightRuleId && r.id === _dwHighlightRuleId) {
      item.classList.add("is-highlight");
    }

    const toggleChk = document.createElement("input");
    toggleChk.type = "checkbox";
    toggleChk.className = "panel-row-chk sched-toggle-chk";
    toggleChk.checked = !!r.enabled;
    toggleChk.title = r.enabled ? t("dirWatchStateActive") : t("dirWatchStatePaused");
    toggleChk.setAttribute(
      "aria-label",
      `${r.enabled ? t("dirWatchStateActive") : t("dirWatchStatePaused")}: ${r.path || ""}`
    );
    toggleChk.onchange = async () => {
      await toggleDirWatchRule(r.id, toggleChk.checked);
    };
    item.appendChild(toggleChk);

    const main = document.createElement("div");
    main.className = "panel-row-main";

    const top = document.createElement("div");
    top.className = "panel-row-top";

    const pathEl = document.createElement("span");
    pathEl.className = "panel-row-title";
    pathEl.textContent = r.path || "";
    pathEl.title = r.path || "";
    top.appendChild(pathEl);

    const thrTag = document.createElement("span");
    thrTag.className = "panel-tag is-subtle dirwatch-threshold-tag";
    thrTag.textContent = t("dirWatchThresholdBadge", r.threshold_mb || 50);
    top.appendChild(thrTag);
    main.appendChild(top);

    // 次行：紧凑单行状态、备注、通知与本次统计
    const sub = document.createElement("div");
    sub.className = "panel-row-sub";

    const appendSep = () => {
      const sep = document.createElement("span");
      sep.className = "panel-meta-sep";
      sep.textContent = "·";
      sub.appendChild(sep);
    };

    const stateSpan = document.createElement("span");
    if (!r.enabled) {
      stateSpan.textContent = t("dirWatchStatePaused");
    } else if (r.error === "path_not_found") {
      stateSpan.className = "dirwatch-meta-err";
      stateSpan.textContent = t("dirWatchStateMissing");
    } else if (r.error) {
      stateSpan.className = "dirwatch-meta-err";
      stateSpan.textContent = t("dirWatchStateError");
    } else {
      stateSpan.className = "dirwatch-meta-ok";
      stateSpan.textContent = t("dirWatchStateActive");
    }
    sub.appendChild(stateSpan);

    if (r.note) {
      appendSep();
      const noteSpan = document.createElement("span");
      noteSpan.textContent = r.note;
      sub.appendChild(noteSpan);
    }

    appendSep();
    const notifySpan = document.createElement("span");
    notifySpan.textContent = r.notify ? t("dirWatchNotifyOn") : t("dirWatchNotifyOff");
    sub.appendChild(notifySpan);

    const totalNet = Number(r.session_net_bytes || 0) + Number(r.pending_net_bytes || 0);
    if (totalNet > 0) {
      appendSep();
      const netSpan = document.createElement("span");
      netSpan.textContent = t("dirWatchSessionNet", fmtDelta(totalNet));
      sub.appendChild(netSpan);
    }
    if (r.last_event && Array.isArray(r.last_event.processes) && r.last_event.processes.length > 0) {
      appendSep();
      const procSpan = document.createElement("span");
      procSpan.textContent = t("dirWatchLastProc", r.last_event.processes[0].name || "");
      sub.appendChild(procSpan);
    }
    main.appendChild(sub);
    item.appendChild(main);

    const acts = document.createElement("div");
    acts.className = "panel-row-acts";

    const openBtn = document.createElement("button");
    openBtn.type = "button";
    openBtn.className = "btn-ghost compact";
    openBtn.textContent = t("dirWatchOpen");
    openBtn.setAttribute("aria-label", `${t("dirWatchOpen")}: ${r.path || ""}`);
    openBtn.onclick = () => _revealDirWatchPath(r.path, "");
    acts.appendChild(openBtn);

    const editBtn = document.createElement("button");
    editBtn.type = "button";
    editBtn.className = "btn-ghost compact";
    editBtn.textContent = t("dirWatchEdit");
    editBtn.setAttribute("aria-label", `${t("dirWatchEdit")}: ${r.path || ""}`);
    editBtn.onclick = () => openDirWatchForm(r);
    acts.appendChild(editBtn);

    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "btn-ghost compact dw-del-btn";
    delBtn.textContent = t("dirWatchRemove");
    delBtn.setAttribute("aria-label", `${t("dirWatchRemove")}: ${r.path || ""}`);
    delBtn.onclick = () => deleteDirWatchRule(r.id);
    acts.appendChild(delBtn);

    item.appendChild(acts);
    list.appendChild(item);
  }
}

function _confidenceText(conf) {
  if (conf === "exact") return t("dirWatchConfExact");
  if (conf === "active") return t("dirWatchConfActive");
  return t("dirWatchConfInferred");
}

function renderDirWatchEvents() {
  const list = $("#dirWatchEventsList");
  const empty = $("#dirWatchEventsEmpty");
  const emptyText = $("#dirWatchEventsEmptyText");
  const emptyResetBtn = $("#dwEmptyResetFilterBtn");
  const loadMoreWrap = $("#dwEventsLoadMoreWrap");
  const loadMoreBtn = $("#dwEventsLoadMoreBtn");
  if (!list) return;

  const events = Array.isArray(_dwEvents) ? _dwEvents : [];
  const filtered = _hasActiveDirWatchEventFilter();
  list.textContent = "";
  list.classList.toggle("hidden", events.length === 0);
  if (empty) empty.classList.toggle("hidden", events.length > 0);
  if (emptyText) {
    emptyText.textContent = t(
      filtered && _dwTotalEventCount > 0 ? "dirWatchEventsEmptyFiltered" : "dirWatchEventsEmpty"
    );
  }
  if (emptyResetBtn) {
    emptyResetBtn.classList.toggle("hidden", !(events.length === 0 && filtered));
  }
  _syncDirWatchFilterControls();
  _renderDirWatchFootSummary();

  const visibleCount = Math.min(events.length, _dwEventsRenderLimit);
  const remaining = Math.max(0, events.length - visibleCount);
  if (loadMoreWrap && loadMoreBtn) {
    loadMoreWrap.classList.toggle("hidden", remaining <= 0);
    if (remaining > 0) {
      loadMoreBtn.textContent = t("dirWatchLoadMore", remaining);
    }
  }

  for (let i = 0; i < visibleCount; i++) {
    const ev = events[i];
    const procs = Array.isArray(ev.processes) ? ev.processes : [];
    const leadConf = procs.length > 0 ? String(procs[0].confidence || "inferred") : "";
    const netBytes = Number(ev.net_bytes || 0);
    const writtenBytes = Number(ev.written_bytes || 0);
    const fileCount = Number(ev.file_count || 0);
    const topFiles = Array.isArray(ev.top_files) ? ev.top_files.slice(0, 3) : [];

    const item = document.createElement("article");
    item.className = "dw-ev-item" + (leadConf ? ` is-${leadConf}` : "");

    // 1) 摘要头：目录名 + 父路径（不另起一行重复）+ 净增量 | 右侧时间
    const head = document.createElement("div");
    head.className = "dw-ev-head";

    const headLeft = document.createElement("div");
    headLeft.className = "dw-ev-head-left";
    const split = _dwSplitFolderPath(ev.watch_path);

    const folderEl = document.createElement("span");
    folderEl.className = "dw-ev-folder";
    folderEl.textContent = split.name || ev.watch_path || "";
    folderEl.title = ev.watch_path || "";
    headLeft.appendChild(folderEl);

    if (split.parent) {
      const parentEl = document.createElement("span");
      parentEl.className = "dw-ev-parent";
      parentEl.textContent = split.parent;
      parentEl.title = ev.watch_path || "";
      headLeft.appendChild(parentEl);
    }

    const deltaEl = document.createElement("span");
    deltaEl.className = "dw-ev-delta";
    deltaEl.textContent = fmtDelta(netBytes);
    headLeft.appendChild(deltaEl);

    if (writtenBytes > netBytes) {
      const wSpan = document.createElement("span");
      wSpan.className = "dw-ev-extra";
      wSpan.textContent = t("dirWatchWrittenMeta", fmtBytes(writtenBytes));
      headLeft.appendChild(wSpan);
    }
    if (ev.overflowed) {
      const ovTag = document.createElement("span");
      ovTag.className = "panel-tag is-warn";
      ovTag.textContent = t("dirWatchOverflowBadge");
      headLeft.appendChild(ovTag);
    }
    head.appendChild(headLeft);

    const timeEl = document.createElement("span");
    timeEl.className = "dw-ev-time";
    timeEl.textContent = ev.timestamp ? fmtTime(ev.timestamp) : "";
    if (ev.timestamp) timeEl.title = fmtAgo(ev.timestamp);
    head.appendChild(timeEl);
    item.appendChild(head);

    // 2) 写入进程（精简对齐，避免单进程与净增量重复显示同一数字）
    const procWrap = document.createElement("div");
    procWrap.className = "dw-ev-section";
    if (procs.length === 0) {
      const row = document.createElement("div");
      row.className = "dw-ev-kv";
      const k = document.createElement("span");
      k.className = "dw-ev-k";
      k.textContent = t("dirWatchWriterLabel");
      const v = document.createElement("span");
      v.className = "dw-ev-muted";
      v.textContent = t("dirWatchUnknownProc");
      row.appendChild(k);
      row.appendChild(v);
      procWrap.appendChild(row);
    } else {
      procs.forEach((p, idx) => {
        const row = document.createElement("div");
        row.className = "dw-ev-kv";

        const k = document.createElement("span");
        k.className = "dw-ev-k";
        k.textContent = idx === 0 ? t("dirWatchWriterLabel") : "";
        row.appendChild(k);

        const body = document.createElement("div");
        body.className = "dw-ev-proc-line";

        const pname = document.createElement("span");
        pname.className = "dw-ev-proc-name";
        pname.textContent = p.name || `pid ${p.pid || 0}`;
        body.appendChild(pname);

        const conf = document.createElement("span");
        const confKind = p.confidence === "exact" ? "is-ok" : p.confidence === "active" ? "is-accent" : "is-warn";
        conf.className = `panel-tag dw-conf-tag ${confKind}`;
        conf.textContent = _confidenceText(p.confidence);
        body.appendChild(conf);

        if (Number(p.pid || 0) > 0) {
          const pidEl = document.createElement("span");
          pidEl.className = "dw-ev-pid";
          pidEl.textContent = `PID ${p.pid}`;
          body.appendChild(pidEl);
        }

        if (p.exe) {
          const exeEl = document.createElement("span");
          exeEl.className = "dw-ev-exe";
          exeEl.textContent = p.exe;
          exeEl.title = p.exe;
          body.appendChild(exeEl);
        }

        const pBytes = Number(p.bytes || 0);
        const showProcBytes = pBytes > 0 && (procs.length > 1 || Math.abs(pBytes - netBytes) > 1024);
        if (showProcBytes) {
          const bEl = document.createElement("span");
          bEl.className = "dw-ev-num";
          bEl.textContent = fmtBytes(pBytes);
          body.appendChild(bEl);
        }

        row.appendChild(body);
        procWrap.appendChild(row);
      });
    }
    item.appendChild(procWrap);

    // 3) 变动文件（单文件全额占比不重复显示一次增量）
    if (topFiles.length > 0) {
      const filesWrap = document.createElement("div");
      filesWrap.className = "dw-ev-section";
      const multiOrPartial =
        topFiles.length > 1 ||
        fileCount > 1 ||
        Math.abs(Number(topFiles[0].delta || 0) - netBytes) > 1024;
      topFiles.forEach((f, idx) => {
        const row = document.createElement("div");
        row.className = "dw-ev-kv";
        const k = document.createElement("span");
        k.className = "dw-ev-k";
        k.textContent = idx === 0 ? t("dirWatchFilesLabel") : "";
        row.appendChild(k);

        const body = document.createElement("div");
        body.className = "dw-ev-file-line";
        const relEl = document.createElement("span");
        relEl.className = "dw-ev-file-rel";
        relEl.textContent = f.rel || "";
        relEl.title = f.rel || "";
        body.appendChild(relEl);

        if (multiOrPartial) {
          const szEl = document.createElement("span");
          szEl.className = "dw-ev-num";
          szEl.textContent = fmtDelta(Number(f.delta || 0));
          body.appendChild(szEl);
        }
        row.appendChild(body);
        filesWrap.appendChild(row);
      });
      item.appendChild(filesWrap);
    }

    // 4) 底部状态信息 + 规整细边框操作按钮
    const foot = document.createElement("div");
    foot.className = "dw-ev-foot";

    const footMeta = document.createElement("span");
    footMeta.className = "dw-ev-foot-meta";
    footMeta.textContent = fileCount > 0 ? t("dirWatchFileCount", fileCount) : "";
    foot.appendChild(footMeta);

    const acts = document.createElement("div");
    acts.className = "dw-ev-acts";

    const firstRel = topFiles.length > 0 ? String(topFiles[0].rel || "") : "";
    const openBtn = document.createElement("button");
    openBtn.type = "button";
    openBtn.className = "btn-ghost compact";
    openBtn.textContent = t("dirWatchOpenDir");
    openBtn.onclick = () => _revealDirWatchPath(ev.watch_path, firstRel);
    acts.appendChild(openBtn);

    const scanBtn = document.createElement("button");
    scanBtn.type = "button";
    scanBtn.className = "btn-ghost compact";
    scanBtn.textContent = t("dirWatchScanDir");
    scanBtn.onclick = () => {
      closeDirWatchDialog();
      if (typeof startScanForPath === "function") {
        startScanForPath(ev.watch_path);
      }
    };
    acts.appendChild(scanBtn);

    const migBtn = document.createElement("button");
    migBtn.type = "button";
    migBtn.className = "btn-ghost compact";
    migBtn.textContent = t("dirWatchMigrateDir");
    migBtn.onclick = () => {
      closeDirWatchDialog();
      if (typeof openMigrateTab === "function") {
        openMigrateTab(ev.watch_path);
      }
    };
    acts.appendChild(migBtn);

    foot.appendChild(acts);
    item.appendChild(foot);
    list.appendChild(item);
  }
}

async function _revealDirWatchPath(rootPath, relPath) {
  if (!state.api || typeof state.api.reveal_path !== "function") return;
  const res = await state.api.reveal_path(rootPath || "", relPath || "");
  if (res && res.error) {
    if (_isDirWatchOpen()) _showDirWatchNotice(res.error, true);
    else toast(res.error, true);
  } else if (res && res.message) {
    if (_isDirWatchOpen()) _showDirWatchNotice(res.message, false);
    else toastWarn(res.message);
  }
}

async function loadDirWatchStatus() {
  if (!state.api || typeof state.api.get_dir_watch_status !== "function") return;
  try {
    const res = await state.api.get_dir_watch_status();
    if (res && !res.error) {
      _dwStatus = Object.assign({}, _dwStatus, res);
      _renderDirWatchHeader();
      if (_isDirWatchOpen()) {
        renderDirWatchRules();
      }
      if (typeof _syncCloseActionSettingWarn === "function") {
        _syncCloseActionSettingWarn();
      }
    }
  } catch (_) {}
}

async function loadDirWatchEvents(opts) {
  if (!state.api || typeof state.api.list_dir_watch_events !== "function") return;
  if (!opts || opts.resetPage !== false) {
    _dwEventsRenderLimit = _DW_PAGE_SIZE;
  }
  const reqSeq = ++_dwEventsReqSeq;
  const bounds = _computeDirWatchTimeBounds();
  const query = {
    rule_id: _dwEventsFilterRuleId || "",
    process: _dwEventsFilterProcess || "",
    time_query: _dwEventsTimeQuery || "",
  };
  if (bounds.since_ts != null) query.since_ts = bounds.since_ts;
  if (bounds.until_ts != null) query.until_ts = bounds.until_ts;
  try {
    const res = await state.api.list_dir_watch_events(query);
    if (reqSeq !== _dwEventsReqSeq) return;
    if (res && !res.error && Array.isArray(res.events)) {
      _dwEvents = res.events;
      if (typeof res.total_count === "number") {
        _dwTotalEventCount = res.total_count;
      } else if (!_hasActiveDirWatchEventFilter()) {
        _dwTotalEventCount = res.events.length;
      }
      if (Array.isArray(res.process_options)) {
        _dwProcessOptions = res.process_options.slice();
        _dwHasUnknownProcess = !!res.has_unknown_process;
        _renderDirWatchProcessOptions();
      }
      _renderDirWatchHeader();
      if (_isDirWatchOpen()) {
        renderDirWatchEvents();
      }
    }
  } catch (_) {}
}

async function _refreshLatestSettingsForDirWatch() {
  if (!state.api || typeof state.api.get_settings !== "function") return;
  try {
    const latest = await state.api.get_settings();
    if (latest && typeof latest === "object" && !latest.error) {
      state._settings = Object.assign(state._settings || {}, latest);
      refreshDirWatchExitBanner();
    }
  } catch (_) {}
}

async function openDirWatchDialog(initialTab) {
  const dlg = _dwDialogEl();
  if (!dlg) return;
  const seq = ++_dwOpenSeq;
  closeDirWatchForm();
  _showDirWatchNotice("", false);
  _dwHighlightRuleId = "";
  dlg.querySelectorAll(".settings-help-panel").forEach((p) => p.classList.add("hidden"));
  dlg.querySelectorAll(".settings-q.open").forEach((b) => b.classList.remove("open"));

  // 先用缓存预切到目标页并同步渲染，避免 showModal 后因异步请求闪跳
  const preTab =
    initialTab || (Number(_dwStatus.unread_count || 0) > 0 ? "events" : "rules");
  _renderDirWatchHeader();
  _renderDirWatchProcessOptions();
  renderDirWatchRules();
  renderDirWatchEvents();
  switchDirWatchTab(preTab, { reload: false, markRead: false });

  if (!dlg.open) {
    if (typeof window.wsmcOpenDialogModal === "function") {
      window.wsmcOpenDialogModal(dlg);
    } else if (typeof dlg.showModal === "function") {
      dlg.showModal();
    } else {
      dlg.setAttribute("open", "");
    }
  }

  await Promise.all([
    _refreshLatestSettingsForDirWatch(),
    loadDirWatchStatus(),
    loadDirWatchEvents(),
  ]);
  if (seq !== _dwOpenSeq || !_isDirWatchOpen()) return;
  const finalTab =
    initialTab || (Number(_dwStatus.unread_count || 0) > 0 ? "events" : preTab);
  switchDirWatchTab(finalTab, { reload: false, markRead: finalTab === "events" });
}

async function openDirWatchDialogForPath(absPath) {
  const target = String(absPath || "").trim();
  const seqBefore = _dwOpenSeq + 1;
  await openDirWatchDialog("rules");
  if (_dwOpenSeq !== seqBefore || !_isDirWatchOpen() || !target) return;
  const rules = Array.isArray(_dwStatus.rules) ? _dwStatus.rules : [];
  const existing = rules.find((r) => r && sameWinPath(r.path, target));
  if (existing) {
    _dwHighlightRuleId = existing.id;
    renderDirWatchRules();
    _showDirWatchNotice(t("dirWatchAlreadyMonitored"), false);
  } else {
    openDirWatchForm(null, target);
  }
}

function closeDirWatchDialog() {
  const dlg = _dwDialogEl();
  if (dlg && dlg.open) {
    if (typeof window.wsmcCloseDialogModal === "function") {
      window.wsmcCloseDialogModal(dlg, "");
    } else if (typeof dlg.close === "function") {
      dlg.close("");
    } else {
      dlg.removeAttribute("open");
    }
  }
}

async function browseDirWatchPath() {
  if (!state.api || typeof state.api.choose_folder !== "function") return;
  const input = $("#dwPathInput");
  const cur = input ? String(input.value || "").trim() : "";
  const res = await state.api.choose_folder(cur ? { initialPath: cur } : {});
  if (res && res.path) {
    if (input) input.value = res.path;
    showDirWatchFormError("");
  }
}

async function saveDirWatchForm() {
  if (!state.api) return;
  const pathVal = String(($("#dwPathInput") || {}).value || "").trim();
  const thrRaw = String(($("#dwThresholdInput") || {}).value || "").trim();
  const noteVal = String(($("#dwNoteInput") || {}).value || "").trim();
  const notifyVal = !!($("#dwNotifyChk") && $("#dwNotifyChk").checked);
  const thrParsed = thrRaw === "" ? 50 : Number(thrRaw);
  const payload = {
    path: pathVal,
    // 非法非有限输入原样透传给后端触发明确报错，不因 NaN 序列化成 null 被静默重置为 50
    threshold_mb: Number.isFinite(thrParsed) ? thrParsed : thrRaw,
    note: noteVal,
    notify: notifyVal,
  };
  const saveBtn = $("#dwFormSaveBtn");
  if (saveBtn) saveBtn.disabled = true;
  try {
    const res = _dwEditingId
      ? await state.api.update_dir_watch_rule(_dwEditingId, payload)
      : await state.api.add_dir_watch_rule(payload);
    if (!res || res.error) {
      showDirWatchFormError((res && res.error) || "Save failed");
      return;
    }
    _dwStatus = Object.assign({}, _dwStatus, res);
    closeDirWatchForm();
    _renderDirWatchHeader();
    renderDirWatchRules();
    if (typeof _syncCloseActionSettingWarn === "function") _syncCloseActionSettingWarn();
    _showDirWatchNotice(t("dirWatchSaved"), false);
  } finally {
    if (saveBtn) saveBtn.disabled = false;
  }
}

async function toggleDirWatchRule(id, enabled) {
  if (!state.api || typeof state.api.toggle_dir_watch_rule !== "function") return;
  const res = await state.api.toggle_dir_watch_rule(id, enabled);
  if (res && !res.error) {
    _dwStatus = Object.assign({}, _dwStatus, res);
    _renderDirWatchHeader();
    renderDirWatchRules();
    if (typeof _syncCloseActionSettingWarn === "function") _syncCloseActionSettingWarn();
  } else if (res && res.error) {
    _showDirWatchNotice(res.error, true);
    await loadDirWatchStatus();
  }
}

async function deleteDirWatchRule(id) {
  if (!state.api || typeof state.api.delete_dir_watch_rule !== "function") return;
  const res = await state.api.delete_dir_watch_rule(id);
  if (res && !res.error) {
    _dwStatus = Object.assign({}, _dwStatus, res);
    if (_dwEditingId === id) closeDirWatchForm();
    _renderDirWatchHeader();
    renderDirWatchRules();
    if (typeof _syncCloseActionSettingWarn === "function") _syncCloseActionSettingWarn();
    _showDirWatchNotice(t("dirWatchDeleted"), false);
  } else if (res && res.error) {
    _showDirWatchNotice(res.error, true);
  }
}

function _getDirWatchClearMode() {
  const checked = document.querySelector('input[name="dwClearMode"]:checked');
  return checked ? String(checked.value || "keep_latest") : "keep_latest";
}

function _syncDirWatchClearModeUi() {
  const mode = _getDirWatchClearMode();
  const keepRow = $("#dwClearKeepRow");
  const daysRow = $("#dwClearDaysRow");
  const rangeRow = $("#dwClearRangeRow");
  const allWarn = $("#dwClearAllWarn");
  if (keepRow) keepRow.classList.toggle("hidden", mode !== "keep_latest");
  if (daysRow) daysRow.classList.toggle("hidden", mode !== "older_than_days");
  if (rangeRow) rangeRow.classList.toggle("hidden", mode !== "date_range");
  if (allWarn) allWarn.classList.toggle("hidden", mode !== "all");
}

function _buildDirWatchClearPayload(dryRun) {
  const ruleSel = $("#dwClearRuleSel");
  const mode = _getDirWatchClearMode();
  const payload = {
    rule_id: ruleSel ? String(ruleSel.value || "") : "",
    mode,
    dry_run: !!dryRun,
  };
  if (mode === "keep_latest") {
    const raw = String(($("#dwClearKeepInput") || {}).value || "").trim();
    const num = Number(raw);
    payload.keep_count = raw === "" ? "" : Number.isFinite(num) ? num : raw;
  } else if (mode === "older_than_days") {
    const raw = String(($("#dwClearDaysInput") || {}).value || "").trim();
    const num = Number(raw);
    payload.days = raw === "" ? "" : Number.isFinite(num) ? num : raw;
  } else if (mode === "date_range") {
    const fromVal = String(($("#dwClearDateFrom") || {}).value || "").trim();
    const toVal = String(($("#dwClearDateTo") || {}).value || "").trim();
    const sinceTs = _parseLocalDateStartSec(fromVal);
    const untilTs = _parseLocalDateEndSec(toVal);
    if (sinceTs != null) payload.since_ts = sinceTs;
    if (untilTs != null) payload.until_ts = untilTs;
  }
  return payload;
}

function _isDirWatchClearPanelOpen() {
  const panel = $("#dwClearPanel");
  return !!(panel && !panel.classList.contains("hidden"));
}

async function refreshDirWatchClearPreview() {
  if (!_isDirWatchClearPanelOpen()) return;
  const preview = $("#dwClearPreview");
  const confirmBtn = $("#dwClearConfirmBtn");
  if (!state.api || typeof state.api.clear_dir_watch_events !== "function") return;
  const seq = ++_dwClearPreviewSeq;
  const payload = _buildDirWatchClearPayload(true);

  // 未填写日期或空数字框时本地给出中性灰色引导，不发非法请求造成刚切过去就闪红字报错
  if (payload.mode === "date_range" && payload.since_ts == null && payload.until_ts == null) {
    if (preview) {
      preview.textContent = t("dirWatchClearSelectDate");
      preview.classList.remove("is-warn");
    }
    if (confirmBtn) confirmBtn.disabled = true;
    return;
  }
  if (
    (payload.mode === "keep_latest" && payload.keep_count === "") ||
    (payload.mode === "older_than_days" && payload.days === "")
  ) {
    if (preview) {
      preview.textContent = t("dirWatchClearEnterNumber");
      preview.classList.remove("is-warn");
    }
    if (confirmBtn) confirmBtn.disabled = true;
    return;
  }

  try {
    const res = await state.api.clear_dir_watch_events(payload);
    if (seq !== _dwClearPreviewSeq || !_isDirWatchClearPanelOpen()) return;
    if (!res || res.error) {
      if (preview) {
        preview.textContent = (res && res.error) || "";
        preview.classList.add("is-warn");
      }
      if (confirmBtn) confirmBtn.disabled = true;
      return;
    }
    const removed = Number(res.removed || 0);
    const remaining = Number(res.remaining || 0);
    if (preview) {
      preview.textContent =
        removed > 0
          ? t("dirWatchClearPreview", removed, remaining)
          : t("dirWatchClearPreviewNone");
      preview.classList.toggle("is-warn", removed > 0);
    }
    if (confirmBtn) confirmBtn.disabled = removed <= 0;
  } catch (_) {
    if (seq === _dwClearPreviewSeq && confirmBtn) confirmBtn.disabled = true;
  }
}

function _scheduleDirWatchClearPreview() {
  if (_dwClearPreviewTimer) {
    clearTimeout(_dwClearPreviewTimer);
    _dwClearPreviewTimer = null;
  }
  _dwClearPreviewTimer = setTimeout(() => {
    _dwClearPreviewTimer = null;
    refreshDirWatchClearPreview();
  }, 120);
}

function openDirWatchClearPanel() {
  const panel = $("#dwClearPanel");
  if (!panel) return;
  _populateRuleSelect($("#dwClearRuleSel"), _dwEventsFilterRuleId || "");
  _syncDirWatchClearModeUi();
  panel.classList.remove("hidden");
  const btn = $("#dwEventsClearBtn");
  if (btn) btn.setAttribute("aria-expanded", "true");
  refreshDirWatchClearPreview();
}

function closeDirWatchClearPanel() {
  const panel = $("#dwClearPanel");
  if (panel) panel.classList.add("hidden");
  const btn = $("#dwEventsClearBtn");
  if (btn) btn.setAttribute("aria-expanded", "false");
  if (_dwClearPreviewTimer) {
    clearTimeout(_dwClearPreviewTimer);
    _dwClearPreviewTimer = null;
  }
}

function toggleDirWatchClearPanel() {
  if (_isDirWatchClearPanelOpen()) closeDirWatchClearPanel();
  else openDirWatchClearPanel();
}

async function submitDirWatchClearPanel() {
  if (!state.api || typeof state.api.clear_dir_watch_events !== "function") return;
  const confirmBtn = $("#dwClearConfirmBtn");
  const payload = _buildDirWatchClearPayload(false);
  if (confirmBtn) confirmBtn.disabled = true;
  try {
    const res = await state.api.clear_dir_watch_events(payload);
    if (!res || res.error) {
      _showDirWatchNotice((res && res.error) || "Cleanup failed", true);
      refreshDirWatchClearPreview();
      return;
    }
    const removed = Number(res.removed || 0);
    if (typeof res.total_count === "number") {
      _dwTotalEventCount = res.total_count;
    }
    if (Number(res.remaining || 0) <= 0) {
      _dwStatus.unread_count = 0;
    }
    if (Array.isArray(res.process_options)) {
      _dwProcessOptions = res.process_options.slice();
      _dwHasUnknownProcess = !!res.has_unknown_process;
      _renderDirWatchProcessOptions();
    }
    closeDirWatchClearPanel();
    await Promise.all([loadDirWatchEvents(), loadDirWatchStatus()]);
    _showDirWatchNotice(
      removed > 0 ? t("dirWatchClearDoneCount", removed) : t("dirWatchClearPreviewNone"),
      false
    );
  } finally {
    if (confirmBtn && _isDirWatchClearPanelOpen()) {
      refreshDirWatchClearPreview();
    }
  }
}

function refreshDirWatchI18n() {
  _renderDirWatchHeader();
  _renderDirWatchFilterOptions();
  _renderDirWatchProcessOptions();
  if (_isDirWatchOpen()) {
    renderDirWatchRules();
    renderDirWatchEvents();
    if (_isDirWatchClearPanelOpen()) refreshDirWatchClearPreview();
  }
}

function wireDirWatchUi() {
  if (_dwWired) return;
  _dwWired = true;

  const openBtn = $("#dirWatchBtn");
  if (openBtn) openBtn.onclick = () => openDirWatchDialog();

  const dlg = _dwDialogEl();
  if (dlg) {
    // 关闭时重置 returnValue 并收起内部临时状态（遵循 dialog 规范）
    dlg.addEventListener("close", () => {
      dlg.returnValue = "";
      _dwOpenSeq += 1;
      _dwHighlightRuleId = "";
      closeDirWatchForm();
      closeDirWatchClearPanel();
      _showDirWatchNotice("", false);
      dlg.querySelectorAll(".settings-help-panel").forEach((p) => p.classList.add("hidden"));
      dlg.querySelectorAll(".settings-q.open").forEach((b) => b.classList.remove("open"));
    });

    // 为不支持 native closedby 的内核提供外侧点击关闭兜底
    if (typeof HTMLDialogElement !== "undefined" && !("closedBy" in HTMLDialogElement.prototype)) {
      const outside = (e) => {
        const r = dlg.getBoundingClientRect();
        return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
      };
      let pressedOutside = false;
      dlg.addEventListener("pointerdown", (e) => {
        pressedOutside = outside(e);
      });
      dlg.addEventListener("pointerup", (e) => {
        if (pressedOutside && outside(e) && dlg.open) {
          dlg.close("");
        }
        pressedOutside = false;
      });
    }
  }

  const closeBtn = $("#dirWatchCloseBtn");
  if (closeBtn) closeBtn.onclick = closeDirWatchDialog;
  const doneBtn = $("#dirWatchDoneBtn");
  if (doneBtn) doneBtn.onclick = closeDirWatchDialog;
  const noticeCloseBtn = $("#dirWatchNoticeCloseBtn");
  if (noticeCloseBtn) noticeCloseBtn.onclick = () => _showDirWatchNotice("", false);

  const switchTrayBtn = $("#dwSwitchTrayBtn");
  if (switchTrayBtn) {
    switchTrayBtn.onclick = () => {
      if (typeof switchCloseActionToTray === "function") {
        switchCloseActionToTray(switchTrayBtn);
      }
    };
  }

  // 使用独立 addEventListener 绑定目录监控页签，彻底隔离设置页的 onclick 绑定
  const tabs = [$("#dirWatchTabRules"), $("#dirWatchTabEvents")].filter(Boolean);
  for (const tabBtn of tabs) {
    tabBtn.addEventListener("click", () => {
      switchDirWatchTab(tabBtn.getAttribute("data-dw-tab"));
    });
    tabBtn.addEventListener("keydown", (e) => {
      if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
        e.preventDefault();
        const cur = tabs.indexOf(tabBtn);
        const nextIdx = (cur + (e.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
        const target = tabs[nextIdx];
        if (target) {
          switchDirWatchTab(target.getAttribute("data-dw-tab"));
          target.focus();
        }
      }
    });
  }

  const addBtn = $("#dwAddBtn");
  if (addBtn) addBtn.onclick = () => openDirWatchForm(null);
  const emptyAddBtn = $("#dwEmptyAddBtn");
  if (emptyAddBtn) emptyAddBtn.onclick = () => openDirWatchForm(null);
  const browseBtn = $("#dwBrowseBtn");
  if (browseBtn) browseBtn.onclick = browseDirWatchPath;
  const cancelBtn = $("#dwFormCancelBtn");
  if (cancelBtn) cancelBtn.onclick = closeDirWatchForm;
  const saveBtn = $("#dwFormSaveBtn");
  if (saveBtn) saveBtn.onclick = saveDirWatchForm;
  const formEl = $("#dirWatchForm");
  if (formEl) {
    formEl.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && e.target && e.target.tagName === "INPUT" && e.target.type !== "checkbox") {
        e.preventDefault();
        saveDirWatchForm();
      }
    });
  }

  const filterSel = $("#dwEventFilterSel");
  if (filterSel) {
    filterSel.onchange = () => {
      _dwEventsFilterRuleId = String(filterSel.value || "");
      loadDirWatchEvents();
    };
  }
  const procSel = $("#dwEventProcSel");
  if (procSel) {
    procSel.onchange = () => {
      _dwEventsFilterProcess = String(procSel.value || "");
      loadDirWatchEvents();
    };
  }
  const timePresetSel = $("#dwEventTimePresetSel");
  if (timePresetSel) {
    timePresetSel.onchange = () => {
      _dwEventsTimePreset = String(timePresetSel.value || "all");
      _syncDirWatchFilterControls();
      loadDirWatchEvents();
    };
  }
  const dateFrom = $("#dwEventDateFrom");
  if (dateFrom) {
    dateFrom.onchange = () => {
      _dwEventsDateFrom = String(dateFrom.value || "").trim();
      loadDirWatchEvents();
    };
  }
  const dateTo = $("#dwEventDateTo");
  if (dateTo) {
    dateTo.onchange = () => {
      _dwEventsDateTo = String(dateTo.value || "").trim();
      loadDirWatchEvents();
    };
  }
  const timeQueryInput = $("#dwEventTimeQuery");
  if (timeQueryInput) {
    const triggerSearch = (immediate) => {
      _dwEventsTimeQuery = String(timeQueryInput.value || "").trim();
      _syncDirWatchFilterControls();
      if (_dwTimeQueryTimer) {
        clearTimeout(_dwTimeQueryTimer);
        _dwTimeQueryTimer = null;
      }
      if (immediate) {
        loadDirWatchEvents();
      } else {
        _dwTimeQueryTimer = setTimeout(() => {
          _dwTimeQueryTimer = null;
          loadDirWatchEvents();
        }, 180);
      }
    };
    timeQueryInput.addEventListener("input", () => triggerSearch(false));
    timeQueryInput.addEventListener("search", () => triggerSearch(true));
    timeQueryInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        triggerSearch(true);
      }
    });
  }
  const resetFilterBtn = $("#dwEventsResetFilterBtn");
  if (resetFilterBtn) resetFilterBtn.onclick = resetDirWatchEventFilters;
  const emptyResetBtn = $("#dwEmptyResetFilterBtn");
  if (emptyResetBtn) emptyResetBtn.onclick = resetDirWatchEventFilters;
  const loadMoreBtn = $("#dwEventsLoadMoreBtn");
  if (loadMoreBtn) {
    loadMoreBtn.onclick = () => {
      _dwEventsRenderLimit += _DW_PAGE_SIZE;
      renderDirWatchEvents();
    };
  }
  const refBtn = $("#dwEventsRefreshBtn");
  if (refBtn) refBtn.onclick = () => loadDirWatchEvents();
  const clrBtn = $("#dwEventsClearBtn");
  if (clrBtn) clrBtn.onclick = toggleDirWatchClearPanel;

  const clearRuleSel = $("#dwClearRuleSel");
  if (clearRuleSel) clearRuleSel.onchange = () => refreshDirWatchClearPreview();
  for (const el of document.querySelectorAll('input[name="dwClearMode"]')) {
    el.onchange = () => {
      _syncDirWatchClearModeUi();
      refreshDirWatchClearPreview();
    };
  }
  const clearKeepInput = $("#dwClearKeepInput");
  if (clearKeepInput) {
    clearKeepInput.addEventListener("input", _scheduleDirWatchClearPreview);
    clearKeepInput.addEventListener("change", () => refreshDirWatchClearPreview());
  }
  const clearDaysInput = $("#dwClearDaysInput");
  if (clearDaysInput) {
    clearDaysInput.addEventListener("input", _scheduleDirWatchClearPreview);
    clearDaysInput.addEventListener("change", () => refreshDirWatchClearPreview());
  }
  const clearDateFrom = $("#dwClearDateFrom");
  if (clearDateFrom) clearDateFrom.onchange = () => refreshDirWatchClearPreview();
  const clearDateTo = $("#dwClearDateTo");
  if (clearDateTo) clearDateTo.onchange = () => refreshDirWatchClearPreview();
  const clearCancelBtn = $("#dwClearCancelBtn");
  if (clearCancelBtn) clearCancelBtn.onclick = closeDirWatchClearPanel;
  const clearConfirmBtn = $("#dwClearConfirmBtn");
  if (clearConfirmBtn) clearConfirmBtn.onclick = submitDirWatchClearPanel;

  if (!_dwSseBound && window.wsmcEvents && typeof window.wsmcEvents.on === "function") {
    _dwSseBound = true;
    window.wsmcEvents.on((event, payload) => {
      if (event === "dir-watch-status" && payload && typeof payload === "object") {
        _dwStatus = Object.assign({}, _dwStatus, payload);
        if (_isDirWatchOpen() && _dwActiveTab === "events") {
          _dwStatus.unread_count = 0;
        }
        _renderDirWatchHeader();
        if (_isDirWatchOpen()) renderDirWatchRules();
      } else if (event === "dir-watch-event" && payload && typeof payload === "object") {
        _dwTotalEventCount = Math.min(500, Number(_dwTotalEventCount || 0) + 1);
        _mergeProcessOptionsFromEvent(payload);
        _renderDirWatchProcessOptions();
        if (_eventMatchesCurrentFilters(payload)) {
          _dwEvents = [payload, ..._dwEvents.filter((x) => x && x.id !== payload.id)].slice(0, 500);
        }
        if (_isDirWatchOpen() && _dwActiveTab === "events") {
          // 跳过本地 unread_count===0 短路，强制同步后端清零，防后续 status 推回红点
          _markDirWatchRead(true);
          renderDirWatchEvents();
          if (_isDirWatchClearPanelOpen()) refreshDirWatchClearPreview();
        } else {
          // 不弹 toast 污染主界面，仅将侧栏监控图标绿点切换为红点提示未读增长
          _dwStatus.unread_count = Number(_dwStatus.unread_count || 0) + 1;
        }
        _renderDirWatchHeader();
      } else if (event === "settings-applied" && payload && typeof payload === "object") {
        if (payload.close_action) {
          state._settings = Object.assign(state._settings || {}, {
            close_action: payload.close_action,
          });
          refreshDirWatchExitBanner();
        }
      } else if (event === "open-dir-watch") {
        const tab = payload && payload.tab === "events" ? "events" : "rules";
        if (state.api && typeof state.api.consume_dir_watch_open_panel === "function") {
          state.api.consume_dir_watch_open_panel().catch(() => {});
        }
        openDirWatchDialog(tab);
      }
    });
  }
}

async function initDirWatchAtStartup() {
  await loadDirWatchStatus();
  if (state.api && typeof state.api.consume_dir_watch_open_panel === "function") {
    try {
      const res = await state.api.consume_dir_watch_open_panel();
      if (res && res.tab) {
        await openDirWatchDialog(res.tab);
      }
    } catch (_) {}
  }
}
