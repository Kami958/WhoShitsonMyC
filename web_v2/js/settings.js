/* 设置 / 日志 / 卸载 / 迁移 */
"use strict";

// ---- 设置（设置页 / 扫描线程 / 压缩 / MFT / YAML 持久化）----

async function openSnapshotDir() {
  const res = await state.api.open_snapshot_dir();
  if (res.error) toast(res.error, true);
}

async function openDataFolder() {
  const path = (_settingsDraft && _settingsDraft.app_data_dir) || "";
  if (!path || !state.api) return;
  let res = null;
  try {
    res = await state.api.open_folder(path);
  } catch (e) {
    res = null;
  }
  if (!res || res.error) toast(t("dataFolderOpenFailed"), true);
}

/** 设置页更改数据文件夹：把当前数据移到新位置并继续使用。 */
async function chooseDataFolder() {
  let res;
  try {
    const cur = (_settingsDraft && _settingsDraft.app_data_dir) || "";
    res = await state.api.choose_data_folder(cur ? { initialPath: cur } : {});
  } catch (e) {
    toast(t("folderPickFailed"), true);
    return;
  }
  if (!res || res.cancelled) return;
  if (res.error) {
    toast(res.error, true);
    return;
  }
  const failed = Number(res.failed) || 0;
  const skipped = Number(res.skipped) || 0;
  const moved = Number(res.moved) || 0;
  const previous = res.previous_root || "";
  const parts = [moved ? t("dataFolderChangedMoved") : t("dataFolderChanged")];
  if (failed) parts.push(t("storageRecoveryMoveFailed", failed, previous));
  if (skipped) parts.push(t("storageRecoveryMoveSkipped", skipped, previous));
  if (res.snapshot_dir_reset) parts.push(t("storageRecoverySnapshotReset"));
  if (res.pointer_saved === false) parts.push(t("storageRecoveryPointerFailed"));
  toast(parts.join(" "), res.pointer_saved === false ? "error" : failed ? "warn" : "info");
  await refreshAfterStorageChange();
}

/**
 * 设置页草稿：打开时从后端拷贝，控件只改草稿；
 * 点「完成」才 apply_settings 一次写入。关闭/取消丢弃草稿。
 */
let _settingsDraft = null;

/** 打开设置页时的表单快照，用来判断关掉时是否还有改动没保存。 */
let _settingsFormSnapshot = "";

/** 用户本次打开设置页后是否真的动过控件；程序写值不算改动。 */
let _settingsTouched = false;

/** 读取设置并填充设置页控件（仅草稿，不写后端；支持复用启动阶段已取回的设置对象）。 */
async function loadSettings(prefetched) {
  let s = prefetched && typeof prefetched === "object" && !prefetched.error ? prefetched : null;
  if (!s) {
    try {
      s = await state.api.get_settings();
    } catch (e) {
      return;
    }
  }
  if (!s || s.error) {
    _settingsDraft = null;
    return;
  }
  state._settings = s;
  state.searchMemoryIndex = s.search_memory_index !== false;
  syncSnapshotSortFromSettings(s);
  applyToastTiming(s);
  _settingsDraft = {
    scan_workers: Number(s.scan_workers) || 1,
    mft_procs: Number(s.mft_procs) || 0,
    // 各盘上一次的实测结果，打开设置页时用来还原曲线
    perf_tests: s.perf_tests && typeof s.perf_tests === "object" ? s.perf_tests : {},
    compress_snapshots: !!s.compress_snapshots,
    use_mft: !!s.use_mft,
    search_memory_index: s.search_memory_index !== false,
    temp_cleanup: s.temp_cleanup !== false,
    auto_check_updates: s.auto_check_updates !== false,
    remember_window_size: s.remember_window_size !== false,
    close_action: _normalizeCloseAction(s.close_action),
    tray_keep_alive: s.tray_keep_alive === true,
    path_picker_mode: _normalizePathPickerMode(s.path_picker_mode),
    cli_auto_approve_danger: s.cli_auto_approve_danger === true,
    ai_gui_allow_danger: s.ai_gui_allow_danger === true,
    safety_risk_prompt: s.safety_risk_prompt !== false,
    cli_confirm_timeout: _normalizeCliConfirmTimeout(s.cli_confirm_timeout),
    log_sanitize: s.log_sanitize !== false,
    log_level: _normalizeLogLevel(s.log_level),
    dev_tools: !!s.dev_tools,
    // 空串 = 内置目录；非空 = 自定义绝对路径
    snapshot_dir: s.snapshot_dir_is_custom ? (s.snapshot_dir_configured || s.snapshot_dir || "") : "",
    snapshot_dir_display: s.snapshot_dir || "",
    snapshot_dir_builtin: s.snapshot_dir_builtin || "",
    snapshot_dir_is_custom: !!s.snapshot_dir_is_custom,
    app_data_dir: s.app_data_dir || "",
    account: s.account || "",
    data_dir_pointer_invalid: !!s.data_dir_pointer_invalid,
    settings_path: s.settings_path || "",
    mft_platform_ok: s.mft_platform_ok !== false,
    is_admin: !!s.is_admin,
    cpu_count: s.cpu_count,
    delete_blacklist: _normalizeBlacklistDraft(s.delete_blacklist),
    default_delete_blacklist: _normalizeBlacklistDraft(s.default_delete_blacklist),
    theme: _normalizeUiTheme(s.theme),
    size_source: _normalizeSizeSource(s.size_source),
    ui_version: s.ui_version === "v1" ? "v1" : "v2",
    ui_custom_titlebar: s.ui_custom_titlebar !== false,
    ui_tree_style: _normalizeUiTreeStyle(s.ui_tree_style),
    ui_tree_anim: String(s.ui_tree_anim || "accordion"),
    ui_reduce_motion: !!s.ui_reduce_motion,
    ui_anim_speed: Number.isFinite(Number(s.ui_anim_speed)) ? Number(s.ui_anim_speed) : 1.0,
    ui_colors: s.ui_colors && typeof s.ui_colors === "object" ? Object.assign({}, s.ui_colors) : {},
    ui_presets: _cloneUiPresets(s.ui_presets),
    ui_parent_row_bg: s.ui_parent_row_bg === true,
    ui_parent_row_dim: s.ui_parent_row_dim === true,
    ui_hover_group_outline: s.ui_hover_group_outline === true,
    ui_hover_group_min: _normalizeHoverGroupMin(s.ui_hover_group_min),
    ui_tree_guide: s.ui_tree_guide !== false,
    ui_parent_sep: s.ui_parent_sep === true,
    ui_toast_info_base: _normalizeToastSeconds(s.ui_toast_info_base, 2, 20),
    ui_toast_info_max: _normalizeToastSeconds(s.ui_toast_info_max, 20, 60),
    ui_toast_warn_base: _normalizeToastSeconds(s.ui_toast_warn_base, 5, 30),
    ui_toast_warn_max: _normalizeToastSeconds(s.ui_toast_warn_max, 30, 120),
  };
  fillAppVersionLabel(s.version || "");
  fillSettingsFormFromDraft();
  updateSettingsWarnings(s);
}

/** 设置文件恢复与快照目录不可用的提示行；只显示后端给出的可读文案。 */
function updateSettingsWarnings(s) {
  const fileEl = $("#settingsFileWarnLine");
  if (fileEl && s) {
    const text = s.settings_warning ? String(s.settings_warning) : "";
    fileEl.textContent = text;
    fileEl.classList.toggle("hidden", !text);
  }
  const snapEl = $("#snapDirWarnLine");
  if (snapEl) {
    const text = s && s.snapshot_dir_warning ? String(s.snapshot_dir_warning) : "";
    snapEl.textContent = text;
    snapEl.classList.toggle("hidden", !text);
  }
}

function _normalizeLogLevel(raw) {
  const s = String(raw || "").trim().toUpperCase();
  if (s === "WARNING") return "WARN";
  if (s === "DEBUG" || s === "INFO" || s === "WARN" || s === "ERROR") return s;
  return "INFO";
}

/** 主题偏好：light|dark|auto；非法值回落 light（与后端 store_values._normalize_theme 一致）。 */
function _normalizeUiTheme(raw) {
  const v = String(raw || "").trim().toLowerCase();
  return v === "dark" || v === "auto" ? v : "light";
}

/** 文件大小来源：actual（实际占用，默认）| logical（逻辑占用）。 */
function _normalizeSizeSource(raw) {
  return String(raw || "").trim().toLowerCase() === "logical" ? "logical" : "actual";
}

/** 悬停分组框最少行数：0-50 收拢，非法回落 10（与后端默认值一致）。 */
function _normalizeHoverGroupMin(raw) {
  const n = Math.round(Number(raw));
  if (!Number.isFinite(n)) return 10;
  return Math.max(0, Math.min(50, n));
}

/** 提示停留秒数：按字段上限 [1, maxSec] 收拢，非法回落默认值。 */
function _normalizeToastSeconds(raw, fallback, maxSec = 120) {
  const n = Math.round(Number(raw));
  if (!Number.isFinite(n)) return fallback;
  const hi = Number.isFinite(Number(maxSec)) && Number(maxSec) >= 1 ? Number(maxSec) : 120;
  return Math.max(1, Math.min(hi, n));
}

const _VALID_SNAPSHOT_SORTS = new Set([
  "time-desc",
  "time-asc",
  "name-asc",
  "name-desc",
  "manual",
]);

/** 规范化并同步快照排序模式（供初始化与设置刷新复用）。 */
function syncSnapshotSortFromSettings(s) {
  if (!s || typeof s !== "object") return;
  if (typeof s.snapshot_sort !== "string") return;
  const v = s.snapshot_sort.trim().toLowerCase();
  const next = _VALID_SNAPSHOT_SORTS.has(v) ? v : "time-desc";
  if (state.snapSort !== next) {
    state.snapSort = next;
    if (typeof syncSummaryToolButtons === "function") {
      syncSummaryToolButtons();
    }
  }
}

/** 把 UI 设置开关落到 <html>：关闭项加 class 供 CSS 反向覆盖，同时同步新版外观引擎。 */
function applyUiSettingFlags(s, opts) {
  const root = document.documentElement;
  root.classList.toggle("ui-pbg-off", !!(s && s.ui_parent_row_bg === false));
  root.classList.toggle("ui-pdim-off", !!(s && s.ui_parent_row_dim === false));
  root.classList.toggle("ui-guide-on", !!(s && s.ui_tree_guide === true));
  root.classList.toggle("ui-psep-on", !!(s && s.ui_parent_sep === true));
  syncSnapshotSortFromSettings(s);
  if (window.WsmcThemeEngine && typeof window.WsmcThemeEngine.applyUiAppearance === "function") {
    window.WsmcThemeEngine.applyUiAppearance(s || {}, opts);
  }
}

window.getSettingsDraft = () => _settingsDraft;
window.markSettingsTouched = () => { _settingsTouched = true; };

/** 文件大小来源切换：只记到草稿，等点完成保存后才生效。
 *
 *  不能在这里顺手改当前设置：保存收尾要靠「保存前」与「保存后」两个值
 *  判断要不要重画，提前改掉就永远相等，重画永远不会发生。
 */
function onSizeSourceChange() {
  const el = document.querySelector('input[name="sizeSource"]:checked');
  const val = _normalizeSizeSource(el && el.value);
  if (_settingsDraft) _settingsDraft.size_source = val;
}

/** 设置页「界面」页签：主题选择先实时预览草稿，点「完成」时统一保存（取消可无痕回滚）。 */
async function onUiThemeChange() {
  const sel = $("#uiThemeSel");
  if (!sel) return;
  const pref = _normalizeUiTheme(sel.value);
  _settingsTouched = true;
  if (_settingsDraft) _settingsDraft.theme = pref;
  applyThemeValue(pref, { skipCache: true });
  applyThemeButton(false);
  if (_settingsDraft && _settingsDraft.ui_version !== "v1" && window.WsmcThemeEngine && typeof window.WsmcThemeEngine.reapplyThemeColors === "function") {
    window.WsmcThemeEngine.reapplyThemeColors(_settingsDraft.ui_colors || null, { syncWindow: false });
  }
  if (window.WsmcAppearancePanel && _settingsDraft) {
    window.WsmcAppearancePanel.syncFormFromDraft(_settingsDraft);
  }
}

function _normalizeCliConfirmTimeout(v) {
  if (v === null || v === undefined || String(v).trim() === "") return 180;
  const n = Number(v);
  if (!Number.isFinite(n)) return 180;
  return Math.max(15, Math.min(600, Math.round(n)));
}

function _normalizeUiTreeStyle(v) {
  if (window.WsmcThemeEngine && typeof window.WsmcThemeEngine.normalizeTreeStyle === "function") {
    return window.WsmcThemeEngine.normalizeTreeStyle(v);
  }
  const s = String(v || "").trim().toLowerCase();
  return ["segmented", "card", "breadcrumb", "spotlight", "columns", "legacy"].includes(s) ? s : "segmented";
}

function _normalizeBlacklistDraft(raw) {
  if (!Array.isArray(raw)) return [];
  const out = [];
  const seen = new Set();
  for (const item of raw) {
    let path = "";
    let mode = "prefix";
    if (typeof item === "string") {
      path = item.trim();
    } else if (item && typeof item === "object") {
      path = String(item.path || "").trim();
      mode = String(item.mode || "prefix").trim().toLowerCase();
    }
    if (!path) continue;
    if (mode !== "exact" && mode !== "prefix" && mode !== "regex") mode = "prefix";
    const key = `${mode}\0${path}`;
    if (seen.has(key)) continue;
    seen.add(key);
    out.push({ path, mode });
  }
  return out;
}

function _blacklistModeLabel(mode) {
  if (mode === "exact") return t("blacklistModeExact");
  if (mode === "regex") return t("blacklistModeRegex");
  return t("blacklistModePrefix");
}

function fillBlacklistSelect() {
  const sel = $("#blacklistSelect");
  const list =
    (_settingsDraft && Array.isArray(_settingsDraft.delete_blacklist)
      ? _settingsDraft.delete_blacklist
      : []) || [];
  if (sel) {
    const prev = sel.value;
    sel.innerHTML = list
      .map((e, i) => {
        const label = `${e.path} · ${_blacklistModeLabel(e.mode)}`;
        return `<option value="${i}">${escapeHtml(label)}</option>`;
      })
      .join("");
    if (prev !== "" && sel.querySelector(`option[value="${prev}"]`)) {
      sel.value = prev;
    }
  }
  const tags = $("#blacklistTags");
  if (tags) {
    tags.textContent = "";
    if (!list.length) {
      const empty = document.createElement("div");
      empty.className = "rd-wl-empty";
      empty.textContent = t("deleteBlacklistEmpty");
      tags.appendChild(empty);
    } else {
      list.forEach((e, i) => {
        const row = document.createElement("div");
        row.className = "rd-wl-row";
        const pathEl = document.createElement("span");
        pathEl.className = "rd-wl-path mono";
        pathEl.textContent = e.path;
        pathEl.title = e.path;
        const right = document.createElement("span");
        right.className = "rd-wl-right";
        const badge = document.createElement("span");
        const modeKey = e.mode === "exact" ? "exact" : (e.mode === "regex" ? "regex" : "prefix");
        badge.className = `rd-wl-mode is-${modeKey}`;
        badge.textContent = _blacklistModeLabel(e.mode);
        const rmBtn = document.createElement("button");
        rmBtn.type = "button";
        rmBtn.className = "btn-ghost compact rd-wl-rm";
        rmBtn.textContent = t("blacklistRemove");
        rmBtn.addEventListener("click", () => {
          if (!_settingsDraft) return;
          const next = Array.isArray(_settingsDraft.delete_blacklist)
            ? _settingsDraft.delete_blacklist.slice()
            : [];
          next.splice(i, 1);
          _settingsDraft.delete_blacklist = next;
          _settingsTouched = true;
          fillBlacklistSelect();
        });
        right.append(badge, rmBtn);
        row.append(pathEl, right);
        tags.appendChild(row);
      });
    }
  }
}

function addBlacklistFromForm() {
  if (!_settingsDraft) return;
  const input = $("#blacklistPath");
  const modeSel = $("#blacklistMode");
  const path = input ? String(input.value || "").trim() : "";
  const mode = modeSel ? String(modeSel.value || "prefix").toLowerCase() : "prefix";
  if (!path) {
    toastWarn(t("blacklistEmpty"));
    return;
  }
  if (mode === "regex") {
    try {
      // eslint-disable-next-line no-new
      new RegExp(path);
    } catch (e) {
      toastWarn(t("blacklistBadRegex"));
      return;
    }
  }
  const list = Array.isArray(_settingsDraft.delete_blacklist)
    ? _settingsDraft.delete_blacklist
    : [];
  if (list.some((e) => e.path === path && e.mode === mode)) {
    toast(t("blacklistExists"));
    return;
  }
  list.push({ path, mode });
  _settingsDraft.delete_blacklist = list;
  _settingsTouched = true;
  if (input) input.value = "";
  fillBlacklistSelect();
}

function removeBlacklistSelected() {
  if (!_settingsDraft) return;
  const sel = $("#blacklistSelect");
  if (!sel || sel.selectedIndex < 0) return;
  const idx = Number(sel.value);
  const list = Array.isArray(_settingsDraft.delete_blacklist)
    ? _settingsDraft.delete_blacklist.slice()
    : [];
  if (!Number.isFinite(idx) || idx < 0 || idx >= list.length) return;
  list.splice(idx, 1);
  _settingsDraft.delete_blacklist = list;
  _settingsTouched = true;
  fillBlacklistSelect();
}

async function pickBlacklistFolder() {
  if (!state.api || !state.api.choose_folder) return;
  try {
    const input = $("#blacklistPath");
    const cur = input ? String(input.value || "").trim() : "";
    const res = await state.api.choose_folder(cur ? { initialPath: cur } : {});
    if (res && res.error) {
      toast(res.error, true);
      return;
    }
    const path = (res && res.path) || "";
    if (!path) return;
    if (input) input.value = path;
    const modeSel = $("#blacklistMode");
    if (modeSel) modeSel.value = modeSel.value || "prefix";
  } catch (e) {
    toast(String(e), true);
  }
}

function resetBlacklistDraft() {
  if (!_settingsDraft) return;
  const defaults = _normalizeBlacklistDraft(
    (_settingsDraft.default_delete_blacklist && _settingsDraft.default_delete_blacklist.length
      ? _settingsDraft.default_delete_blacklist
      : state._settings && state._settings.default_delete_blacklist) || []
  );
  _settingsDraft.delete_blacklist = defaults;
  _settingsTouched = true;
  fillBlacklistSelect();
  toast(t("blacklistRestoredDefault"));
}

/* ---- 性能参数：按盘保存的读取线程、处理进程数与本机测试 --------------- */

// 当前选中的盘，空串表示还没从后端拿到盘列表
let _perfDrive = "";
// 后端返回的固定磁盘，每项带该盘已保存的三项参数，0 表示跟随默认
let _perfDrives = [];
// 当前曲线看的是哪条路径：procs 是读 MFT 那条，threads 是目录遍历那条
let _perfMode = "procs";
// 每个盘的测试结果，键是盘符，值是 {kind, read_s, single_parse_s, points, timedOut, tested, suggest}
let _perfData = {};
// 每个盘输入框里正在编辑的值，切盘时用来保存与恢复
let _perfInputs = {};
// 打开设置页时每个盘呈现的三项值，用来判断哪一项真正改过
let _perfBaseline = {};
// 盘列表是否已经拉回来并建好基线，没就绪时不提交按盘参数
let _perfReady = false;
// 本轮测试是否已被前端判成放弃，迟到的事件不再回写界面
let _perfAbandoned = false;
// 测试的兜底定时器句柄，收到终态事件才清，见 _perfClearGuard
let _perfGuard = null;
// 打开设置页时测试结果的初始快照，用来判断本次有没有新测出东西
let _perfTestsBase = "{}";
// 被点了「恢复默认」的盘：提交时这三项发 0，表示回到跟随默认
let _perfResetFlags = {};
let _perfBusy = false;
// 本轮测试是否还没收到终态事件，用来挡住「事件比接口返回先到」的时序
let _perfPending = false;
let _perfEventsBound = false;
// 内存一律用测试实测到的每进程占用，没测到就不显示内存，
// 不拿常量乘进程数去估
function _perfPerProc(data) {
  const v = Number(data && data.per_proc_mb) || 0;
  return v > 0 ? v : 0;
}
// 上限优先取后端提供的最大解析进程数 / 真实逻辑核数，避免浏览器的
// navigator.hardwareConcurrency 与后端上限漂移。
function _perfProcsMax(data) {
  const fromData = Number(data && data.max_procs);
  if (Number.isFinite(fromData) && fromData >= 2) return Math.round(fromData);
  const fromSettings = Number(state && state._settings && state._settings.cpu_count);
  if (Number.isFinite(fromSettings) && fromSettings >= 2) return Math.round(fromSettings);
  const navCores = typeof navigator !== "undefined" ? Number(navigator.hardwareConcurrency) : 0;
  if (Number.isFinite(navCores) && navCores >= 2) return Math.round(navCores);
  return 8;
}
// 目录遍历线程的滑杆上限，超过这个数收益已经很小，再高只是难调
const PERF_DIR_MAX = 8;
// 目录遍历线程的定位上限。要跟着后端的合法范围走（那里允许到 128），
// 不能比全局默认值小，否则高核数机器上打开设置页保存一次就会被夹到更小的值。
const PERF_DIR_CAP = 128;

function _perfDemoOf(letter) {
  const group = _perfData[letter];
  const d = group && group[_perfMode];
  return d && d.tested ? d : null;
}

function _perfProcsOf(letter) {
  const item = _perfDrives.find((x) => x.letter === letter);
  return item || null;
}

// 某个盘当前生效的三项值：没单独设过的项用后端给的生效值，
// 不在这里写死默认数，否则界面显示的默认跟实际扫描用的不是一回事。
function _perfValueOf(letter) {
  const item = _perfProcsOf(letter);
  const eff = (item && item.effective) || {};
  // 编辑缓存优先：点过恢复默认之后又改过某一项时，改动存在缓存里，
  // 若让恢复标记排在前面，切走再切回会用默认值把刚改的覆盖掉
  const saved = _perfInputs[letter];
  if (saved) return saved;
  // 点过恢复默认且没再动过：输入框显示恢复之后会用的值，那是全局默认
  if (_perfResetFlags[letter]) return _perfGlobalDefaults();
  const def = _perfGlobalDefaults();
  const mft = (item && item.mft_read) || eff.mft || def.mft;
  const dir = (item && item.dir_threads) || eff.dir || def.dir;
  // 生效值里的进程数为 0 表示交给解析侧按核数推导，用自动值显示
  const procs = (item && item.mft_procs) || eff.procs || def.procs;
  return { mft, dir, procs };
}

// 自动档实际会用的进程数：全局设过就用全局值，否则按后端自动值或核数减一
function _perfAutoProcs() {
  const s = state._settings || {};
  const maxP = _perfProcsMax();
  const global = Number(s.mft_procs) || 0;
  if (global > 0) return Math.max(1, Math.min(maxP, global));
  const auto = Number(s.mft_procs_auto) || 0;
  if (auto > 0) return Math.max(1, Math.min(maxP, auto));
  return Math.max(1, maxP - 1);
}

// 全局默认：恢复默认后一块盘会回到的数值
function _perfGlobalDefaults() {
  const s = state._settings || {};
  return {
    mft: 1,
    dir: Math.max(1, Math.min(PERF_DIR_CAP, Number(s.scan_workers) || 4)),
    procs: _perfAutoProcs(),
  };
}

// 把当前输入框的值收进缓存，切盘或保存前调用。
// 越界值夹回来之后同时写回输入框，否则界面还写着 20、实际提交的是 16。
function _perfStashInputs() {
  if (!_perfDrive) return;
  const mft = $("#perfMft");
  const dir = $("#perfDir");
  const procs = $("#perfProcs");
  const take = (el, lo, hi, fallback) => {
    if (!el) return fallback;
    // 取整：输入框键入 1.5 时后端会把整条盘记录当成非法跳过，界面上却提示已应用
    const raw = Math.round(Number(el.value)) || fallback;
    const n = Math.max(lo, Math.min(hi, raw));
    if (String(n) !== String(el.value)) el.value = String(n);
    return n;
  };
  _perfInputs[_perfDrive] = {
    mft: take(mft, 1, 8, 1),
    dir: take(dir, 1, PERF_DIR_CAP, 4),
    procs: take(procs, 1, _perfProcsMax(_perfDemoOf(_perfDrive)), 1),
  };
}

// 拼成 ``C|1|4|11;D|0|0|8``，后端按同样格式解析后合并进已有参数。
// 只提交真的动过的盘：后端是合并语义，没提交的盘保持已存值，
// 这样解锁前的加密卷、临时离线的盘不会因为这次没出现在列表里就被抹掉。
// 未就绪时返回 null，表示这次不下发按盘参数。
function _perfDrivesPayload() {
  _perfStashInputs();
  if (!_perfReady || !_perfDrives.length) return null;
  const parts = [];
  _perfDrives
    .map((item) => item && item.letter)
    .filter(Boolean)
    .sort()
    .forEach((letter) => {
      const saved = _perfProcsOf(letter) || {};
      const v = _perfInputs[letter];
      if (_perfResetFlags[letter]) {
        // 被点了恢复默认的盘：仍等于默认值的项继续跟随默认（发 0），
        // 之后又动过的那几项发具体值，不必把三项一起钉死。
        const def = _perfGlobalDefaults();
        const keep = (key) => {
          const cur = v && Number(v[key]);
          return cur && cur !== def[key] ? cur : 0;
        };
        parts.push([letter, keep("mft"), keep("dir"), keep("procs")].join("|"));
        return;
      }
      const base = _perfBaseline[letter];
      if (!v || !base) return;
      // 这一块盘一项都没改就不用提交，交给后端保留原值
      if (base.mft === v.mft && base.dir === v.dir && base.procs === v.procs) {
        return;
      }
      const pick = (key, stored) => {
        const old = Number(stored) || 0;
        return base[key] === v[key] ? old : v[key];
      };
      parts.push(
        [
          letter,
          pick("mft", saved.mft_read),
          pick("dir", saved.dir_threads),
          pick("procs", saved.mft_procs),
        ].join("|")
      );
    });
  return parts.join(";");
}

// 打开设置页时记下每个盘看到的呈现值，提交时用来判断某一项是否被改过
function _perfSnapshotBaseline() {
  _perfBaseline = {};
  _perfDrives.forEach((item) => {
    if (item && item.letter) {
      _perfBaseline[item.letter] = { ..._perfValueOf(item.letter) };
    }
  });
}

function _perfColors() {
  const cs = getComputedStyle(document.documentElement);
  return {
    accent: cs.getPropertyValue("--accent").trim() || "#1f6feb",
    muted: cs.getPropertyValue("--text-muted").trim() || "#737d89",
    border: cs.getPropertyValue("--border").trim() || "#d4d9df",
    text: cs.getPropertyValue("--text-dim").trim() || "#444c56",
    warn: cs.getPropertyValue("--warn").trim() || "#9a6700",
    // 推荐标记用绿色；主题里没有专门的绿色语义变量，用缩小方向的绿
    good: cs.getPropertyValue("--shrink").trim() || "#1a7f37",
  };
}

// 横轴刻度：数大时抽稀，最多六个
function _perfTicks(max) {
  const out = [1];
  if (max <= 1) return out;
  const step = Math.max(1, Math.ceil((max - 1) / 5));
  for (let v = 1 + step; v < max; v += step) out.push(v);
  if (out[out.length - 1] !== max) out.push(max);
  return out;
}

function _perfAxisMax() {
  return _perfMode === "procs" ? _perfProcsMax(_perfDemoOf(_perfDrive)) : PERF_DIR_MAX;
}

// 目录遍历是实测点，中间按分段直线插值，超出末点就取末点
function _perfDirCost(points, n) {
  if (!points || !points.length) return null;
  if (n <= points[0][0]) return points[0][1];
  for (let i = 1; i < points.length; i += 1) {
    const [x1, y1] = points[i];
    if (n <= x1) {
      const [x0, y0] = points[i - 1];
      if (x1 === x0) return y1;
      return y0 + ((y1 - y0) * (n - x0)) / (x1 - x0);
    }
  }
  return points[points.length - 1][1];
}

function _perfMemModel(data) {
  if (!data || typeof data !== "object") return { base: 0, per: 0 };
  const baseRaw = Number(data.base_mem_mb) || 0;
  const perRaw = Number(data.per_proc_mb) || 0;
  if (baseRaw > 0) {
    return { base: baseRaw, per: Math.max(0, perRaw) };
  }
  return { base: 0, per: 0 };
}

function _perfMemAt(n, dataOrPerProc) {
  if (dataOrPerProc && typeof dataOrPerProc === "object") {
    const { base, per } = _perfMemModel(dataOrPerProc);
    if (!(base > 0) && !(per > 0)) return null;
    return Math.round(base + Math.max(1, Number(n) || 1) * per);
  }
  const perProc = Number(dataOrPerProc) || 0;
  if (!(perProc > 0)) return null;
  return Math.round(Math.max(1, Number(n) || 1) * perProc);
}

// 解析线程数推荐值：边际时间收益与内存成本平衡（仅在旧数据无后端 suggest 时兜底）
function _perfBestPoint(data) {
  if (!data) return 0;
  const maxP =
    typeof _perfProcsMax === "function"
      ? _perfProcsMax(data)
      : typeof MFT_PROCS_MAX === "number"
        ? MFT_PROCS_MAX
        : 8;
  const single = Number(data.single_parse_s) || 0;
  if (!(single > 0) || maxP < 2) return 0;
  const { per } = _perfMemModel(data);
  const threshold = Math.max(0.5, 0.05 * Math.max(0, per));
  let best = 1;
  while (best < maxP) {
    const gain = single / best - single / (best + 1);
    if (gain < threshold) break;
    best += 1;
  }
  return best;
}

// 目录遍历模式：取耗时把总降幅走完大半的最小档位。
// 直接取最低点会把线程数推到八，可图上的线早在第二档就压平了，
// 再加线程只多占内存，因此这里找的是「再往上几乎没有改善」的那个点。
function _perfThreadSuggest(points) {
  const list = (points || [])
    .filter((p) => Number(p[0]) > 0 && Number(p[1]) > 0)
    .slice()
    .sort((a, b) => Number(a[0]) - Number(b[0]));
  if (!list.length) return 0;
  const one = Number(list[0][1]);
  let low = one;
  list.forEach((p) => {
    if (Number(p[1]) < low) low = Number(p[1]);
  });
  const total = one - low;
  if (!(total > 0)) return Number(list[0][0]);
  for (let i = 0; i < list.length; i += 1) {
    if (one - Number(list[i][1]) >= total * 0.85) return Number(list[i][0]);
  }
  return Number(list[list.length - 1][0]);
}

// 目录遍历各档的内存实测点，取不到就是空
function _perfThreadMem(data) {
  const mem = data && data.mem;
  if (!mem || !mem.length) return null;
  return mem
    .filter((p) => Number(p[0]) > 0 && Number(p[1]) >= 0)
    .map((p) => [Number(p[0]), Number(p[1])]);
}

function _perfThreadMemAt(mem, n) {
  if (!mem || !mem.length) return null;
  if (n <= mem[0][0]) return mem[0][1];
  for (let i = 1; i < mem.length; i += 1) {
    const [x1, y1] = mem[i];
    if (n <= x1) {
      const [x0, y0] = mem[i - 1];
      if (x1 === x0) return y1;
      return y0 + ((y1 - y0) * (n - x0)) / (x1 - x0);
    }
  }
  return mem[mem.length - 1][1];
}

let _perfDrawAnimRaf = 0;

function _perfDraw(cur, revealRatio, _fromAnim) {
  if (!_fromAnim && _perfDrawAnimRaf) {
    cancelAnimationFrame(_perfDrawAnimRaf);
    _perfDrawAnimRaf = 0;
  }
  const cv = $("#perfChart");
  if (!cv) return;
  const reveal = revealRatio == null ? 1 : Math.max(0.05, Math.min(1, Number(revealRatio) || 1));
  const dpr = window.devicePixelRatio || 1;
  const w = cv.clientWidth || 520;
  const h = 172;
  cv.width = Math.round(w * dpr);
  cv.height = Math.round(h * dpr);
  const g = cv.getContext("2d");
  if (!g) return;
  g.setTransform(dpr, 0, 0, dpr, 0, 0);
  g.clearRect(0, 0, w, h);

  const c = _perfColors();
  const padL = 42;
  const padR = 68;
  const padT = 30;
  const padB = 22;
  const cw = w - padL - padR;
  const ch = h - padT - padB;
  g.font = "11px system-ui, sans-serif";
  g.textBaseline = "middle";

  const data = _perfDemoOf(_perfDrive);
  const max = _perfAxisMax();
  const xOf = (n) => padL + ((n - 1) / Math.max(1, max - 1)) * cw;
  const procsMode = _perfMode === "procs";
  const threadMem = procsMode ? null : _perfThreadMem(data);
  // 两种模式都按实测内存画线：进程模式使用「共享基数 + 线程增量」，线程模式按各档实测值
  const hasMem = procsMode ? _perfMemAt(1, data) !== null : !!(threadMem && threadMem.length);
  let memMax = 0;
  if (hasMem) {
    if (procsMode) {
      const topMem = _perfMemAt(_perfProcsMax(data), data) || 0;
      memMax = Math.max(50, Math.ceil((topMem * 1.15) / 50) * 50);
    } else {
      const top = Math.max(1, ...threadMem.map((p) => p[1]));
      memMax = Math.max(10, Math.ceil(top / 10) * 10);
    }
  }
  const memAt = (n) => (procsMode ? _perfMemAt(n, data) : _perfThreadMemAt(threadMem, n));
  const yM = (v) => padT + ch - (Math.min(v, memMax) / memMax) * ch;

  // 时间量程：进程模式看读取与单进程解析，线程模式看实测点的最大值
  let tMax = 20;
  if (data) {
    if (procsMode) {
      tMax = Math.max(Number(data.single_parse_s) || 0, Number(data.read_s) || 0) || 20;
    } else {
      const pts = data.points || [];
      tMax = Math.max(1, ...pts.map((p) => Number(p[1]) || 0)) * 1.15;
    }
  }
  const yT = (v) => padT + ch - (Math.min(v, tMax) / tMax) * ch;

  // 横向网格，左时间右内存
  g.strokeStyle = c.border;
  g.lineWidth = 1;
  for (let i = 0; i <= 2; i += 1) {
    const y = padT + ch * (i / 2);
    g.globalAlpha = i === 2 ? 0.8 : 0.3;
    g.beginPath();
    g.moveTo(padL, y + 0.5);
    g.lineTo(padL + cw, y + 0.5);
    g.stroke();
    g.globalAlpha = 1;
    g.fillStyle = c.text;
    g.textAlign = "right";
    g.fillText((tMax * (1 - i / 2)).toFixed(1) + "s", padL - 6, y);
    g.fillStyle = c.text;
    if (hasMem) {
      g.textAlign = "left";
      g.fillText(Math.round(memMax * (1 - i / 2)) + " MB", padL + cw + 6, y);
    } else {
      g.textAlign = "left";
      g.fillText("--", padL + cw + 6, y);
    }
  }

  // 轴名：右侧「内存」与右轴刻度左对齐，避免窄容器下被右边缘裁切
  g.fillStyle = c.text;
  g.textAlign = "left";
  g.fillText(t("perfAxisTime"), padL - 2, 12);
  g.fillText(t("perfAxisMem"), padL + cw + 6, 12);
  g.fillStyle = c.muted;
  g.textAlign = "center";
  g.fillText(t("perfLegendLine"), padL + cw / 2, 12);

  if (!data) return;

  // 内存线只在真测到内存时才画。
  // 进程模式下只实测了一个线程档位，其余档位由共享基数与每线程增量推算，画虚线；
  // 目录遍历各档均实测了内存，保持实线。
  if (hasMem) {
    g.strokeStyle = c.warn;
    g.globalAlpha = 0.85;
    g.lineWidth = 1.5;
    g.setLineDash(procsMode ? [5, 4] : []);
    g.beginPath();
    if (procsMode) {
      for (let n = 1; n <= max; n += 1) {
        const my = yM(memAt(n));
        if (n === 1) g.moveTo(xOf(n), my);
        else g.lineTo(xOf(n), my);
      }
    } else {
      threadMem.forEach(([n, mb], i) => {
        if (i === 0) g.moveTo(xOf(n), yM(mb));
        else g.lineTo(xOf(n), yM(mb));
      });
    }
    g.stroke();
    g.setLineDash([]);
    g.globalAlpha = 1;
    // 滑杆接近最右侧时由当前点直接标出内存值，避免右侧重复标两遍或被边界裁切
    if (cur < max - 1) {
      g.fillStyle = c.warn;
      g.textAlign = "right";
      const endMem = memAt(max);
      g.fillText(
        t("mftProcsCurveMem") + " " + Math.round(endMem) + " MB",
        xOf(max) - 4,
        Math.max(padT + 9, yM(endMem) - 10)
      );
    }
  }

  if (procsMode) {
    _perfDrawProcs(g, data, { padL, padR, padT, cw, ch, c, xOf, yT, yM, cur, max, reveal });
  } else {
    _perfDrawThreads(g, data, { padL, cw, padT, ch, c, xOf, yT, yM, cur, hasMem, memAt, reveal });
  }

  // 当前值竖线（accent 虚线 [4, 4]）
  const cx = xOf(cur);
  g.strokeStyle = c.accent;
  g.globalAlpha = 0.55;
  g.lineWidth = 1.2;
  g.setLineDash([4, 4]);
  g.beginPath();
  g.moveTo(cx + 0.5, padT);
  g.lineTo(cx + 0.5, padT + ch);
  g.stroke();
  g.setLineDash([]);
  g.globalAlpha = 1;
}

/** Motion Prompt #004：在性能曲线终点绘制三层领先发光点（柔光环 + accent 核心 + 白色高光核）。 */
function _perfDrawLeadingGlow(g, x, y, color) {
  g.save();
  g.beginPath();
  g.arc(x, y, 9, 0, Math.PI * 2);
  g.fillStyle = "rgba(37, 99, 235, 0.22)";
  g.fill();
  g.beginPath();
  g.arc(x, y, 4.5, 0, Math.PI * 2);
  g.fillStyle = color;
  g.fill();
  g.beginPath();
  g.arc(x, y, 2, 0, Math.PI * 2);
  g.fillStyle = "#ffffff";
  g.fill();
  g.restore();
}

/** 以 #004 逐点自绘动画展开当前性能折线图。 */
function _perfAnimateDraw(cur) {
  if (_perfDrawAnimRaf) {
    cancelAnimationFrame(_perfDrawAnimRaf);
    _perfDrawAnimRaf = 0;
  }
  if (typeof isMotionReduced === "function" && isMotionReduced()) {
    _perfDraw(cur, 1);
    return;
  }
  const scale = parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--mp-scale")) || 1;
  const dur = Math.max(180, Math.round(540 * scale));
  const t0 = performance.now();
  const step = (now) => {
    const p = Math.min(1, (now - t0) / dur);
    const eased = 1 - Math.pow(1 - p, 3);
    _perfDraw(cur, eased, true);
    if (p < 1) {
      _perfDrawAnimRaf = requestAnimationFrame(step);
    } else {
      _perfDrawAnimRaf = 0;
      _perfDraw(cur, 1, true);
    }
  };
  _perfDrawAnimRaf = requestAnimationFrame(step);
}

function _perfPointTag(g, x, y, text, color, rightEdge, topEdge, bottomEdge) {
  // 点在竖线上，标签放右侧；靠右边放不下时翻到左侧。
  // 标签靠上下边缘时向内夹，不能压到轴名、图例和横轴刻度上。
  g.font = "11px system-ui, sans-serif";
  const w = g.measureText(text).width;
  const toRight = x + 9 + w <= rightEdge;
  const ty = Math.max(topEdge, Math.min(bottomEdge, y));
  g.fillStyle = color;
  g.textAlign = toRight ? "left" : "right";
  g.fillText(text, toRight ? x + 9 : x - 9, ty);
}

function _perfDrawProcs(g, data, m) {
  const { padL, padT, cw, ch, c, xOf, yT, yM, cur, max } = m;
  const hasMem = _perfMemAt(1, data) !== null;
  const read = Number(data.read_s) || 0;
  const singleParse = Number(data.single_parse_s) || 0;
  if (!(read > 0)) return;
  const timedOut = !!data.timedOut;

  // 只画解析曲线。读取耗时是一条与进程数无关的水平线，
  // 画在图上会和曲线混在一起，改为只在摘要与结果里用文字说明。
  if (singleParse > 0) {
    const reveal = m.reveal == null ? 1 : m.reveal;
    const endN = Math.max(1, 1 + (max - 1) * reveal);
    g.strokeStyle = c.accent;
    g.lineWidth = 2;
    g.setLineDash(timedOut ? [5, 4] : []);
    g.beginPath();
    let leadX = xOf(1);
    let leadY = yT(singleParse);
    for (let n = 1; n <= max; n += 1) {
      if (n > endN) {
        leadX = xOf(endN);
        leadY = yT(singleParse / endN);
        g.lineTo(leadX, leadY);
        break;
      }
      const qx = xOf(n);
      const qy = yT(singleParse / n);
      if (n === 1) g.moveTo(qx, qy);
      else g.lineTo(qx, qy);
      leadX = qx;
      leadY = qy;
    }
    g.stroke();
    g.setLineDash([]);
    if (reveal < 0.995) {
      _perfDrawLeadingGlow(g, leadX, leadY, c.accent);
    }
    g.fillStyle = c.text;
    g.textAlign = "right";
    if (timedOut) {
      g.fillText(t("mftProcsCurveUnfinished"), padL + cw, padT + 4);
    } else if (cur < max - 1) {
      g.fillText(
        t("mftProcsCurveParse") + " " + (singleParse / max).toFixed(1) + "s",
        padL + cw - 2,
        yT(singleParse / max) - 10
      );
    }
  } else {
    g.fillStyle = c.text;
    g.textAlign = "right";
    g.fillText(t("mftProcsCurveUnfinished"), padL + cw, padT + 4);
  }

  // 最佳点：时间线与内存线高度相同的位置
  const best = _perfBestPoint(data);
  if (!(best > 0)) return;
  g.strokeStyle = c.good;
  g.globalAlpha = 0.5;
  g.lineWidth = 1;
  g.setLineDash([3, 3]);
  g.beginPath();
  g.moveTo(xOf(best) + 0.5, padT);
  g.lineTo(xOf(best) + 0.5, padT + ch);
  g.stroke();
  g.setLineDash([]);
  g.globalAlpha = 1;
  g.lineWidth = 2;
  // 圈画在解析曲线上，与上方的交点算法用同一条时间线
  const bestY = yT(singleParse / best);
  g.beginPath();
  g.arc(xOf(best), bestY, 4.5, 0, Math.PI * 2);
  g.stroke();
  g.fillStyle = c.good;
  g.textAlign = "center";
  g.fillText(t("mftProcsCurveBest"), xOf(best), bestY - 12);

  if (singleParse > 0) {
    const py = yT(singleParse / cur);
    g.fillStyle = c.accent;
    g.beginPath();
    g.arc(xOf(cur), py, 3.5, 0, Math.PI * 2);
    g.fill();
    // 圆点旁边的数值：拖动滑杆时直接看得到该档的解析耗时。
    // 推荐标记也写在同一高度，两者撞上时把数值挪到点下方。
    let tagY = py - 12;
    if (Math.abs(py - bestY) < 14 && Math.abs(xOf(cur) - xOf(best)) < 62) {
      tagY = py + 13;
    }
    _perfPointTag(
      g,
      xOf(cur),
      tagY,
      t("perfTagParse") + " " + (singleParse / cur).toFixed(1) + t("perfUnitSec"),
      c.accent,
      padL + cw,
      padT + 9,
      padT + ch - 9
    );
  }
  if (hasMem) {
    const curMem = _perfMemAt(cur, data);
    const my = yM(curMem);
    g.fillStyle = c.warn;
    g.beginPath();
    g.arc(xOf(cur), my, 3, 0, Math.PI * 2);
    g.fill();
    _perfPointTag(
      g,
      xOf(cur),
      my + 13,
      t("mftProcsCurveMem") + " " + _perfMemText(curMem),
      c.warn,
      padL + cw,
      padT + 9,
      padT + ch - 9
    );
  }
}

function _perfDrawThreads(g, data, m) {
  const { padL, padT, cw, ch, c, xOf, yT, yM, cur } = m;
  const points = data.points || [];
  if (!points.length) return;
  const reveal = m.reveal == null ? 1 : m.reveal;
  const totalSeg = Math.max(1, points.length - 1);
  const progressIdx = totalSeg * reveal;

  // 目录遍历耗时曲线：按实测点逐段自绘（#004）+ 领先三层发光点
  g.strokeStyle = c.accent;
  g.lineWidth = 2;
  g.setLineDash(data.timedOut ? [5, 4] : []);
  g.beginPath();
  let leadX = xOf(points[0][0]);
  let leadY = yT(points[0][1]);
  g.moveTo(leadX, leadY);
  for (let i = 1; i < points.length; i += 1) {
    const [n1, s1] = points[i];
    const px1 = xOf(n1);
    const py1 = yT(s1);
    if (i <= progressIdx) {
      g.lineTo(px1, py1);
      leadX = px1;
      leadY = py1;
    } else {
      const frac = Math.max(0, Math.min(1, progressIdx - (i - 1)));
      const [n0, s0] = points[i - 1];
      leadX = xOf(n0) + (px1 - xOf(n0)) * frac;
      leadY = yT(s0) + (py1 - yT(s0)) * frac;
      g.lineTo(leadX, leadY);
      break;
    }
  }
  g.stroke();
  g.setLineDash([]);
  g.fillStyle = c.accent;
  points.forEach(([n, sec], i) => {
    if (i > progressIdx + 0.01) return;
    g.beginPath();
    g.arc(xOf(n), yT(sec), 2.6, 0, Math.PI * 2);
    g.fill();
  });
  if (reveal < 0.995) {
    _perfDrawLeadingGlow(g, leadX, leadY, c.accent);
  }

  // 最低点：实测里耗时最短的线程数
  const low = _perfThreadSuggest(points);
  if (!(low > 0)) return;
  const lowCost = _perfDirCost(points, low);
  g.strokeStyle = c.good;
  g.globalAlpha = 0.5;
  g.lineWidth = 1;
  g.setLineDash([3, 3]);
  g.beginPath();
  g.moveTo(xOf(low) + 0.5, padT);
  g.lineTo(xOf(low) + 0.5, padT + ch);
  g.stroke();
  g.setLineDash([]);
  g.globalAlpha = 1;
  g.lineWidth = 2;
  g.beginPath();
  g.arc(xOf(low), yT(lowCost), 4.5, 0, Math.PI * 2);
  g.stroke();
  g.fillStyle = c.good;
  g.textAlign = "center";
  g.fillText(t("perfCurveLowest"), xOf(low), yT(lowCost) - 12);

  const curCost = _perfDirCost(points, cur);
  g.fillStyle = c.accent;
  g.beginPath();
  g.arc(xOf(cur), yT(curCost), 3.5, 0, Math.PI * 2);
  g.fill();
  g.font = "11px system-ui, sans-serif";
  // 与「推荐」文字撞位时，数值标签改画在点下方
  let walkTagY = yT(curCost) - 12;
  if (
    Math.abs(yT(curCost) - yT(lowCost)) < 14 &&
    Math.abs(xOf(cur) - xOf(low)) < 62
  ) {
    walkTagY = yT(curCost) + 13;
  }
  _perfPointTag(
    g,
    xOf(cur),
    walkTagY,
    t("perfTagWalk") + " " + curCost.toFixed(1) + t("perfUnitSec"),
    c.accent,
    padL + cw,
    padT + 9,
    padT + ch - 9
  );

  if (m.hasMem) {
    const my = yM(m.memAt(cur));
    g.fillStyle = c.warn;
    g.beginPath();
    g.arc(xOf(cur), my, 3, 0, Math.PI * 2);
    g.fill();
    _perfPointTag(
      g,
      xOf(cur),
      my + 13,
      t("mftProcsCurveMem") + " " + _perfMemText(m.memAt(cur)),
      c.warn,
      padL + cw,
      padT + 9,
      padT + ch - 9
    );
  }
}

function _perfSummary() {
  const el = $("#perfSummary");
  const range = $("#perfRange");
  if (!el || !range) return;
  const n = Number(range.value) || 1;
  const data = _perfDemoOf(_perfDrive);
  const mb = _perfMemAt(n, data);
  if (!data) {
    el.textContent = "";
    return;
  }
  if (_perfMode === "procs") {
    const read = Number(data.read_s) || 0;
    const single = Number(data.single_parse_s) || 0;
    if (data.timedOut && !(single > 0)) {
      el.textContent = t("mftProcsSummaryUnfinished", {
        read: read.toFixed(1),
        n,
        mb,
      });
      return;
    }
    const parse = single / n;
    el.textContent = t("mftProcsSummary", {
      read: read.toFixed(1),
      total: Math.max(read, parse).toFixed(1),
      mb,
    });
    return;
  }
  const tmem = _perfThreadMemAt(_perfThreadMem(data), n);
  el.textContent = t(tmem === null ? "perfSummaryThreadsNoMem" : "perfSummaryThreads", {
    n,
    mb: tmem === null ? "" : String(Math.round(tmem)),
  });
}

// 刻度按当前轴上限生成
function _perfPlaceScale() {
  const scale = $("#perfScale");
  const range = $("#perfRange");
  if (!scale || !range) return;
  const max = _perfAxisMax();
  range.max = String(max);
  const cur = Math.max(1, Math.min(max, Number(range.value) || 1));
  range.value = String(cur);
  scale.innerHTML = "";
  _perfTicks(max).forEach((v) => {
    const el = document.createElement("span");
    el.textContent = String(v);
    el.style.left = ((v - 1) / Math.max(1, max - 1)) * 100 + "%";
    scale.appendChild(el);
  });
}

function _perfSync() {
  const range = $("#perfRange");
  const procs = $("#perfProcs");
  if (!range) return;
  // 没有管理员权限时，读取 MFT 与处理进程数测不了；提示一次，测试仍可跑（只测目录遍历）
  const envWarn = $("#perfEnvWarn");
  if (envWarn) {
    const admin = !!(state._settings && state._settings.is_admin);
    envWarn.classList.toggle("hidden", admin);
  }
  _perfPlaceScale();
  const n = Number(range.value) || 1;
  if (procs && _perfMode === "procs") procs.value = String(n);
  _perfSummary();
  _perfDraw(n);
  _perfUpdateDriveFlags();
  _perfUpdateHint();
  const testBtn = $("#perfTest");
  if (testBtn) testBtn.disabled = !_perfDrive || _perfBusy;
  const resetBtn = $("#perfResetDefault");
  if (resetBtn) resetBtn.disabled = !_perfDrive || _perfBusy;
}

// 切语言时把这一区临时生成的文字重画一遍
function _perfRefreshLanguage() {
  if (!$("#perfChart")) return;
  _perfSync();
  _perfSetBusy(_perfBusy);
}

// 启动时判断要不要提醒去做性能测试。
// 只看有没有测过：任意一块盘的处理进程数或目录遍历任意一组有数据就算测过。
// 非管理员不影响判断，因为目录遍历线程数照样能测。
function _perfHasAnyTest(raw) {
  if (!raw || typeof raw !== "object") return false;
  return Object.keys(raw).some(function (letter) {
    const item = raw[letter];
    if (!item || typeof item !== "object") return false;
    const procs = item.procs;
    const threads = item.threads;
    if (procs && typeof procs === "object" && Number(procs.read_s) > 0) return true;
    if (threads && typeof threads === "object" && Array.isArray(threads.points) && threads.points.length) return true;
    return false;
  });
}

/**
 * 启动时检查数据安全风险确认状态：
 * - 若已在设置中关闭提醒，或本次后台运行期间已通过确认，直接放行。
 * - 否则弹出原生模态 dialog，拒绝则立即退出主窗口与后台服务。
 */
async function ensureSafetyRiskAccepted() {
  const s = state._settings || {};
  if (s.safety_risk_prompt === false || s.safety_risk_accepted === true) {
    return true;
  }
  const dialog = $("#safetyRiskDialog");
  if (!dialog || typeof dialog.showModal !== "function") {
    return true;
  }
  const chk = $("#safetyRiskDontRemindChk");
  const subtitle = $("#safetyRiskSubtitle");
  const rejectBtn = $("#safetyRiskRejectBtn");
  if (chk) chk.checked = false;
  if (subtitle) {
    subtitle.classList.remove("is-warn");
    subtitle.textContent = t("safetyRiskDialogSubtitle");
  }
  if (rejectBtn) rejectBtn.removeAttribute("aria-describedby");
  dialog.returnValue = "";

  return await new Promise((resolve) => {
    let settled = false;

    function cleanup() {
      dialog.removeEventListener("cancel", onCancel);
      dialog.removeEventListener("close", onClose);
      if (typeof offSettings === "function") offSettings();
    }

    function onCancel(e) {
      e.preventDefault();
      if (typeof triggerImpactShake === "function") triggerImpactShake(dialog);
      if (subtitle) {
        subtitle.textContent = t("safetyRiskStayOpenHint");
        subtitle.classList.add("is-warn");
      }
      if (rejectBtn) {
        rejectBtn.setAttribute("aria-describedby", "safetyRiskSubtitle");
        rejectBtn.focus();
      }
    }

    const offSettings =
      window.wsmcEvents && typeof window.wsmcEvents.on === "function"
        ? window.wsmcEvents.on((event, payload) => {
            if (settled) return;
            if (event === "settings-applied" && payload && payload.safety_risk_prompt === false) {
              settled = true;
              cleanup();
              state._settings = state._settings || {};
              state._settings.safety_risk_prompt = false;
              state._settings.safety_risk_accepted = true;
              if (_settingsDraft) _settingsDraft.safety_risk_prompt = false;
              const setChk = $("#safetyRiskPromptChk");
              if (setChk) setChk.checked = false;
              if (dialog.open) dialog.close("accept");
              dialog.returnValue = "";
              resolve(true);
            }
          })
        : null;

    async function onClose() {
      const choice = dialog.returnValue;
      dialog.returnValue = "";
      if (settled) return;
      settled = true;
      cleanup();

      if (choice === "accept") {
        const dontRemind = !!(chk && chk.checked);
        try {
          if (state.api && typeof state.api.ack_safety_risk === "function") {
            await state.api.ack_safety_risk(true, dontRemind);
          }
        } catch (e) {}
        state._settings = state._settings || {};
        state._settings.safety_risk_accepted = true;
        if (dontRemind) {
          state._settings.safety_risk_prompt = false;
          if (_settingsDraft) _settingsDraft.safety_risk_prompt = false;
          const setChk = $("#safetyRiskPromptChk");
          if (setChk) setChk.checked = false;
        }
        resolve(true);
        return;
      }

      try {
        if (state.api && typeof state.api.ack_safety_risk === "function") {
          await Promise.race([
            state.api.ack_safety_risk(false, false),
            new Promise((r) => setTimeout(r, 800)),
          ]);
        }
      } catch (e) {}
      try {
        if (state.api && typeof state.api.quit_app === "function") {
          await state.api.quit_app(true, true);
        }
      } catch (e) {}
      resolve(false);
    }

    dialog.addEventListener("cancel", onCancel);
    dialog.addEventListener("close", onClose);
    if (typeof window.wsmcOpenDialogModal === "function") {
      window.wsmcOpenDialogModal(dialog);
    } else {
      dialog.showModal();
    }
  });
}

function maybeShowPerfPrompt() {
  const overlay = $("#perfPromptOverlay");
  if (!overlay) return;
  const s = state._settings || {};
  if (s.perf_prompt === false) return;
  if (_perfHasAnyTest(s.perf_tests)) return;
  // 已经有别的弹窗开着时让位，避免两层模态叠在一起
  if (document.querySelectorAll(".overlay:not(.hidden), dialog[open]").length) return;
  overlay.classList.remove("hidden");
}

// ---- 老用户升级 1.2.5 新版 UI 欢迎小弹窗 ----

let _v2WelcomeResolver = null;
let _v2WelcomeDismissSent = false;

function _dismissV2WelcomeRemote() {
  if (_v2WelcomeDismissSent) return;
  _v2WelcomeDismissSent = true;
  state._settings = state._settings || {};
  state._settings.should_show_v2_welcome = false;
  state._settings.ui_v2_welcome_seen = true;
  if (state.api && typeof state.api.dismiss_v2_welcome === "function") {
    try {
      Promise.resolve(state.api.dismiss_v2_welcome()).catch(() => {});
    } catch (_) {}
  }
}

function closeV2WelcomeDialog(opts) {
  const ov = $("#v2WelcomeOverlay");
  if (ov) ov.classList.add("hidden");
  _dismissV2WelcomeRemote();
  const resolve = _v2WelcomeResolver;
  _v2WelcomeResolver = null;
  if (resolve) {
    try {
      resolve(opts && opts.openUiSettings ? "settings" : "dismissed");
    } catch (_) {}
  }
  if (opts && opts.openUiSettings && typeof openSettings === "function") {
    openSettings("ui");
  }
}

function wireV2WelcomeUi() {
  const ov = $("#v2WelcomeOverlay");
  if (!ov || ov.dataset.bound === "1") return;
  ov.dataset.bound = "1";
  const settingsBtn = $("#v2WelcomeSettingsBtn");
  const okBtn = $("#v2WelcomeOkBtn");
  const closeBtn = $("#v2WelcomeCloseBtn");
  if (settingsBtn) {
    settingsBtn.addEventListener("click", () => {
      closeV2WelcomeDialog({ openUiSettings: true });
    });
  }
  if (okBtn) {
    okBtn.addEventListener("click", () => {
      closeV2WelcomeDialog({ openUiSettings: false });
    });
  }
  if (closeBtn) {
    closeBtn.addEventListener("click", () => {
      closeV2WelcomeDialog({ openUiSettings: false });
    });
  }
  ov.addEventListener("click", (e) => {
    if (e.target === ov) closeV2WelcomeDialog({ openUiSettings: false });
  });
}

function openV2WelcomeDialog() {
  const isV2 =
    typeof document !== "undefined" &&
    document.documentElement &&
    document.documentElement.dataset.ui === "v2";
  const ov = $("#v2WelcomeOverlay");
  if (!isV2 || !ov) return Promise.resolve("skipped");
  wireV2WelcomeUi();
  _v2WelcomeDismissSent = false;
  ov.classList.remove("hidden");
  setTimeout(() => {
    const focusEl = $("#v2WelcomeOkBtn") || $("#v2WelcomeSettingsBtn");
    if (focusEl && typeof focusEl.focus === "function") {
      try { focusEl.focus({ preventScroll: true }); } catch (_) {}
    }
  }, 20);
  return new Promise((resolve) => {
    _v2WelcomeResolver = resolve;
  });
}

if (typeof window !== "undefined") {
  window.openV2WelcomeDialog = openV2WelcomeDialog;
  window.closeV2WelcomeDialog = closeV2WelcomeDialog;
  if (typeof window.wsmcRegisterShellInit === "function") {
    window.wsmcRegisterShellInit(wireV2WelcomeUi);
  }
}

// 勾了以后不再提醒就把开关写进设置，取消与关闭只关窗
function wirePerfPromptUi() {
  const overlay = $("#perfPromptOverlay");
  if (!overlay || overlay.dataset.bound === "1") return;
  overlay.dataset.bound = "1";
  const chk = $("#perfPromptOffChk");

  function rememberOff() {
    if (!chk || !chk.checked) return;
    state._settings = state._settings || {};
    state._settings.perf_prompt = false;
    try {
      const p = state.api.apply_settings({ perf_prompt: false });
      if (p && typeof p.catch === "function") p.catch(function () {});
    } catch (e) {}
  }

  function closeOnly() {
    overlay.classList.add("hidden");
    rememberOff();
  }

  const cancelBtn = $("#perfPromptCancelBtn");
  if (cancelBtn) cancelBtn.addEventListener("click", closeOnly);
  const closeBtn = $("#perfPromptCloseBtn");
  if (closeBtn) closeBtn.addEventListener("click", closeOnly);
  const goBtn = $("#perfPromptGoBtn");
  if (goBtn) {
    goBtn.addEventListener("click", function () {
      rememberOff();
      overlay.classList.add("hidden");
      if (typeof openSettings === "function") openSettings("perf");
    });
  }
}

function _perfUpdateHint() {
  const el = $("#perfHint");
  if (!el) return;
  el.textContent = t(_perfMode === "procs" ? "perfHintProcs" : "perfHintThreads");
}

// 清掉测试的兜底定时器。收到终态事件、或接口直接报错时才清，
// 接口正常返回不意味着测试结束，它在后台线程里继续跑。
function _perfClearGuard() {
  if (_perfGuard) {
    clearTimeout(_perfGuard);
    _perfGuard = null;
  }
}

// 盘符按钮的两种标记按「参数是否已被单独设置」与「是否有实测数据」分别判定：
// 走默认的盘（没设过，或刚点过恢复默认）铺淡警示底色，
// 测过且自己设过参数的盘铺淡绿色底色，其余保持普通底色。
function _perfUpdateDriveFlags() {
  const def = _perfGlobalDefaults();
  // MFT 读取线程的默认值恒为 1，设成 1 与跟随默认用起来完全一样，
  // 所以这一项只要等于默认就不算「自己设过」，否则恢复默认后被存成 1，
  // 重开设置页就会误判成自己设过而标成绿色
  const sameMft = (n) => {
    const v = Number(n) || 0;
    return v === 0 || v === def.mft;
  };
  document.querySelectorAll(".perf-drive-btn").forEach((btn) => {
    const letter = btn.dataset.drive;
    const stored = _perfProcsOf(letter) || {};
    const edited = _perfInputs[letter] || null;
    const tested = !!(letter && _perfTested(letter));
    // 走默认的判定分三种情形：刚点过恢复默认、控件里有值（可能是切盘时暂存下来的）、
    // 只有存储值。控件里有值不等于用户改过，所以一律按「是否仍等于默认」判断。
    let followsDefault;
    if (edited) {
      followsDefault =
        sameMft(edited.mft) &&
        Number(edited.dir) === def.dir &&
        Number(edited.procs) === def.procs;
    } else if (_perfResetFlags[letter]) {
      followsDefault = true;
    } else {
      followsDefault =
        sameMft(stored.mft_read) &&
        !(Number(stored.dir_threads) || 0) &&
        !(Number(stored.mft_procs) || 0);
    }
    btn.classList.toggle("is-default", followsDefault);
    btn.classList.toggle("is-measured", tested && !followsDefault);
  });
}

// 这块盘是否至少有一组实测数据（与当前看的是哪种曲线无关）
function _perfTested(letter) {
  const groups = _perfData[letter];
  if (!groups) return false;
  return Object.keys(groups).some((kind) => groups[kind] && groups[kind].tested);
}

function _perfRenderDrives() {
  const box = $("#perfDrive");
  if (!box) return;
  box.innerHTML = "";
  _perfDrives.forEach((item) => {
    const letter = String(item.letter || "").trim();
    if (!letter) return;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "perf-drive-btn";
    btn.dataset.drive = letter;
    btn.textContent = letter;
    if (letter === _perfDrive) btn.classList.add("is-active");
    btn.addEventListener("click", () => _perfSetDrive(letter));
    box.appendChild(btn);
  });
  _perfUpdateDriveFlags();
  _perfSyncCopyVisible();
}

function _perfSetDrive(letter) {
  // 测试进行中不许换盘，否则结果会记到别的盘上
  if (_perfBusy || !letter || letter === _perfDrive) return;
  _perfStashInputs();
  _perfDrive = letter;
  // 快速应用面板的目标列表是按上一块盘生成的，切盘就收起来
  const copyPanel = $("#perfCopyPanel");
  if (copyPanel) copyPanel.classList.add("hidden");
  document.querySelectorAll(".perf-drive-btn").forEach((btn) => {
    btn.classList.toggle("is-active", btn.dataset.drive === letter);
  });
  _perfLoadInputs();
  _perfResetResult();
  _perfSync();
  // 切盘只是换一块盘的显示值，不算改动
  _settingsRefreshSnapshotIfUntouched();
}

function _perfLoadInputs() {
  const v = _perfValueOf(_perfDrive);
  const mft = $("#perfMft");
  const dir = $("#perfDir");
  const procs = $("#perfProcs");
  const range = $("#perfRange");
  if (mft) mft.value = String(v.mft);
  if (dir) dir.value = String(v.dir);
  if (procs) procs.value = String(v.procs);
  if (range) range.value = String(_perfMode === "procs" ? v.procs : v.dir);
}

// 换盘或换曲线时把上一轮的结果面板收起来，避免结果挂在别的盘下
function _perfResetResult() {
  const panel = $("#perfResult");
  if (panel) panel.classList.add("hidden");
}

function _perfSetBusy(on) {
  _perfBusy = on;
  const range = $("#perfRange");
  const btn = $("#perfTest");
  const mft = $("#perfMft");
  const dir = $("#perfDir");
  const procs = $("#perfProcs");
  [range, mft, dir, procs].forEach((el) => {
    if (el) el.disabled = on;
  });
  document.querySelectorAll(".perf-drive-btn").forEach((el) => {
    el.disabled = on;
  });
  document.querySelectorAll(".perf-switch-btn").forEach((el) => {
    el.disabled = on;
  });
  const resetBtn = $("#perfResetDefault");
  if (resetBtn) resetBtn.disabled = on || !_perfDrive;
  if (btn) {
    // 一块盘都没取到时也置灰，避免发出没有盘符的测试请求
    btn.disabled = on || !_perfDrive;
    btn.textContent = on
      ? t("mftProcsBusy")
      : (_perfDemoOf(_perfDrive) ? t("mftProcsRetest") : t("perfTestStart"));
  }
}

function _perfShowProgress() {
  const prog = $("#perfProgress");
  const result = $("#perfResult");
  const live = $("#perfLive");
  const fill = $("#perfFill");
  if (result) result.classList.add("hidden");
  if (prog) prog.classList.remove("hidden");
  if (live) live.textContent = t("mftProcsTestingLive", { cpu: "0", mem: "0 MB", sec: "0", pct: "0" });
  if (fill) fill.style.width = "0%";
}

function _perfHideProgress() {
  const prog = $("#perfProgress");
  if (prog) prog.classList.add("hidden");
}

function _perfMemText(mb) {
  if (!mb) return "0 MB";
  return mb >= 1024 ? (mb / 1024).toFixed(1) + " GB" : Math.round(mb) + " MB";
}

function _perfShowResult(title, body, canApply) {
  const panel = $("#perfResult");
  const titleEl = $("#perfResultTitle");
  const bodyEl = $("#perfResultBody");
  const ignore = $("#perfIgnore");
  const apply = $("#perfApply");
  if (panel) panel.classList.remove("hidden");
  if (titleEl) {
    titleEl.textContent = title || "";
    // 没有标题时整行收起来，不留一条空行
    titleEl.classList.toggle("hidden", !title);
  }
  if (bodyEl) bodyEl.textContent = body || "";
  if (ignore) ignore.textContent = t("mftProcsGotIt");
  if (apply) apply.classList.toggle("hidden", !canApply);
  _perfHideProgress();
}

// 把界面上现有的测试结果整理成与配置一致的形状，供提交时带给后端。
// 只有本次新测出来的结果才需要提交，没新测过就不带这个键，
// 免得干扰「设置有没有改动」的判断。
function _perfTestsPayload() {
  const out = {};
  Object.keys(_perfData || {}).forEach((letter) => {
    const groups = _perfData[letter] || {};
    const obj = {};
    ["procs", "threads"].forEach((kind) => {
      const g = groups[kind];
      if (!g || !g.tested) return;
      const copy = {};
      Object.keys(g).forEach((k) => {
        if (k === "kind" || k === "tested" || k === "timedOut" || k === "suggest") return;
        copy[k] = g[k];
      });
      copy.mode = kind;
      copy.timed_out = !!g.timedOut;
      obj[kind] = copy;
    });
    if (Object.keys(obj).length) out[letter] = obj;
  });
  return out;
}

function _perfSaveGroup(letter, kind, data) {
  const group = _perfData[letter] && typeof _perfData[letter] === "object" ? _perfData[letter] : {};
  // 只换本次测到的那一组，另一组保留，避免重测一项把另一项抹掉
  group[kind] = data;
  _perfData[letter] = group;
}

function _perfProcsDataOf(payload) {
  const read = Number(payload.read_s) || 0;
  const single = Number(payload.single_parse_s) || 0;
  const data = {
    kind: "procs",
    tested: true,
    timedOut: !!payload.timed_out,
    read_s: read,
    single_parse_s: single,
    // 内存只用测试里采到的实测值，采不到就是 0，界面据此不提内存
    base_mem_mb: Number(payload.base_mem_mb) || 0,
    per_proc_mb: Number(payload.per_proc_mb) || 0,
    peak_mem_mb: Number(payload.peak_mem_mb) || 0,
    workers: Number(payload.workers) || 0,
    max_procs: Number(payload.max_procs) || 0,
  };
  const maxP = _perfProcsMax(data);
  const backendSuggest = Math.round(Number(payload.suggest) || 0);
  data.suggest =
    backendSuggest > 0
      ? Math.max(1, Math.min(maxP, backendSuggest))
      : Math.max(1, Math.min(maxP, Math.ceil(_perfBestPoint(data)) || 1));
  return data;
}

function _perfThreadsDataOf(payload) {
  const points = (payload.points || []).map((p) => [Number(p[0]) || 1, Number(p[1]) || 0]);
  const mem = (payload.mem || []).map((p) => [Number(p[0]) || 1, Number(p[1]) || 0]);
  const data = {
    kind: "threads",
    tested: true,
    timedOut: !!payload.timed_out,
    points,
    mem,
    sample: Number(payload.sample) || 0,
  };
  data.suggest = _perfThreadSuggest(points);
  return data;
}

// 一次测试两组结果一起交回：先写进数据，再按当前曲线给出正文
function _perfShowAllResult(payload) {
  const letter = _perfDrive;
  const procsRaw = (payload && payload.procs) || {};
  const threadsRaw = (payload && payload.threads) || {};
  let procsData = null;
  let threadsData = null;
  if ((Number(procsRaw.read_s) || 0) > 0) {
    procsData = _perfProcsDataOf(procsRaw);
    _perfSaveGroup(letter, "procs", procsData);
  }
  if ((threadsRaw.points || []).length) {
    threadsData = _perfThreadsDataOf(threadsRaw);
    _perfSaveGroup(letter, "threads", threadsData);
  }

  // 两条路径各自给一句，一起摆在结果里，不用来回切曲线看
  const lines = [];
  if (procsData) {
    const n = procsData.suggest;
    lines.push(t("perfAllProcs", { n }));
  }
  if (threadsData) {
    lines.push(t("perfAllThreads", { n: threadsData.suggest }));
  }
  if (payload && payload.mft_skipped) {
    lines.push(String(payload.mft_skipped));
  }
  // 测试结果不再用「X 盘测试结果」开头，标题只留给超时提示
  const title = payload && payload.timed_out
    ? t("mftProcsTimeoutTitle", Math.round(Number(payload.elapsed_s) || 0) || 0)
    : "";
  _perfShowResult(title, lines.join(" "), !!(procsData || threadsData));
  _perfSetBusy(false);
  // 测完直接把当前盘调到两组建议值上，不用再点一次「填入」
  _perfAutoApply(letter, procsData, threadsData);
  _perfSync();
  const range = $("#perfRange");
  _perfAnimateDraw(range ? Number(range.value) || 1 : 1);
}

// 把测出来的建议值写进当前盘的参数。只是改本次设置，点保存才生效。
function _perfAutoApply(letter, procsData, threadsData) {
  if (!letter) return;
  const values = Object.assign({}, _perfValueOf(letter));
  let changed = false;
  if (procsData && procsData.suggest > 0) {
    values.procs = procsData.suggest;
    changed = true;
  }
  if (threadsData && threadsData.suggest > 0) {
    values.dir = Math.min(PERF_DIR_CAP, threadsData.suggest);
    changed = true;
  }
  if (!changed) return;
  _perfInputs[letter] = values;
  // 这是程序替你填的值，但它确实会被保存，所以算作本次的未保存改动，
  // 否则后面切一下盘重建快照，就把这份改动当成初始状态抹掉了。
  _settingsTouched = true;
  // 写成具体值了，就不是「跟随默认」了
  delete _perfResetFlags[letter];
  const procsEl = $("#perfProcs");
  const dirEl = $("#perfDir");
  const range = $("#perfRange");
  if (procsEl) procsEl.value = String(values.procs);
  if (dirEl) dirEl.value = String(values.dir);
  if (range) {
    range.value = String(
      _perfMode === "threads"
        ? Math.min(PERF_DIR_MAX, values.dir)
        : values.procs
    );
  }
  _perfUpdateDriveFlags();
}

function _perfShowTimeout(payload) {
  const letter = _perfDrive;
  const procsRaw = (payload && payload.procs) || {};
  const threadsRaw = (payload && payload.threads) || {};
  const gotProcs = (Number(procsRaw.read_s) || 0) > 0;
  const gotThreads = (threadsRaw.points || []).length > 0;
  if (gotProcs) {
    const d = _perfProcsDataOf(procsRaw);
    // 解析已经测完就不动那组数据：超时往往发生在后面的目录遍历段，
    // 此时处理进程数的结果已经写进配置，再清零就把有效结果抹掉了。
    if (!(Number(d.single_parse_s) > 0)) {
      d.single_parse_s = 0;
      d.suggest = 0;
      d.timedOut = true;
    }
    _perfSaveGroup(letter, "procs", d);
  }
  if (gotThreads) {
    _perfSaveGroup(letter, "threads", _perfThreadsDataOf(threadsRaw));
  }
  let body = t("mftProcsTimeoutBody");
  if (!gotProcs && !gotThreads) body = t("mftProcsTimeoutBodyNoRead");
  _perfShowResult(
    t("mftProcsTimeoutTitle", Math.round(Number(payload && payload.timeout_s) || 0) || 0),
    body,
    false
  );
  _perfSetBusy(false);
  _perfSync();
}

function _perfBind() {
  const range = $("#perfRange");
  const btn = $("#perfTest");
  const procs = $("#perfProcs");
  const dir = $("#perfDir");
  if (!range || !btn || range.dataset.bound === "1") return;
  range.dataset.bound = "1";

  // 恢复默认后再动控件，只需要更新输入值；
  // 这块盘的恢复标记保留，提交时按项比较就能表达「哪几项又改回去了」
  const edited = () => {
    _perfStashInputs();
  };

  // 滑杆与数字框双向联动：滑杆拖的是当前曲线对应的那一项
  range.addEventListener("input", () => {
    const n = Number(range.value) || 1;
    if (_perfMode === "procs" && procs) procs.value = String(n);
    if (_perfMode === "threads" && dir) dir.value = String(n);
    edited();
    _perfSummary();
    _perfDraw(n);
  });
  if (procs) {
    procs.addEventListener("input", () => {
      const n = Math.max(1, Math.min(_perfProcsMax(_perfDemoOf(_perfDrive)), Number(procs.value) || 1));
      if (_perfMode === "procs") range.value = String(n);
      edited();
      _perfSummary();
      _perfDraw(Number(range.value) || 1);
    });
  }
  if (dir) {
    dir.addEventListener("input", () => {
      const n = Math.max(1, Math.min(PERF_DIR_CAP, Number(dir.value) || 1));
      if (_perfMode === "threads") range.value = String(Math.min(PERF_DIR_MAX, n));
      edited();
      _perfSummary();
      _perfDraw(Number(range.value) || 1);
    });
  }
  const mft = $("#perfMft");
  if (mft) mft.addEventListener("input", edited);

  // 曲线切换：两条路径各自一份测试数据
  document.querySelectorAll(".perf-switch-btn").forEach((btnEl) => {
    btnEl.addEventListener("click", () => {
      if (_perfBusy) return;
      const target = btnEl.dataset.target;
      if (target === _perfMode) return;
      _perfMode = target;
      document.querySelectorAll(".perf-switch-btn").forEach((b) => {
        b.classList.toggle("is-active", b.dataset.target === target);
      });
      const v = _perfValueOf(_perfDrive);
      range.value = String(target === "procs" ? v.procs : Math.min(PERF_DIR_MAX, v.dir));
      _perfResetResult();
      _perfSync();
      // 切曲线只改界面显示，不算用户改动，否则什么都没改也会提示未保存
      _settingsRefreshSnapshotIfUntouched();
    });
  });

  // 等接口返回这段时间里忙碌标记还没置上，靠单独的开关拦住连点
  let starting = false;
  btn.addEventListener("click", async () => {
    if (_perfBusy || starting) return;
    const api = state.api || {};
    const fn = api.test_perf;
    if (typeof fn !== "function") return;
    if (!_perfDrive) return;
    starting = true;
    _perfPending = true;
    _perfAbandoned = false;
    _perfClearGuard();
    // 接口返回前就要拦住切盘与快速应用，否则结果会记到切过去的那块盘上
    _perfBusy = true;
    // 调用永远不返回时（窗口重载、内核卡住）按钮不能一直死着。
    // 后端的自超时是 150 秒，这里要比它长，免得后端还在正常测，界面先把它判成已取消。
    // 注意这个定时器要等到终态事件到了才清，不能在接口返回时就清：
    // 接口只负责启动后台线程、毫秒级就返回，真正跑的是后台线程。
    _perfGuard = setTimeout(() => {
      if (!_perfPending) return;
      starting = false;
      _perfPending = false;
      // 这一轮已经放弃，迟到的终态事件不再回写界面
      _perfAbandoned = true;
      _perfSetBusy(false);
      _perfHideProgress();
      _perfShowResult("", t("mftProcsCancelled"), false);
    }, 160000);
    const item = _perfProcsOf(_perfDrive);
    const root = (item && item.root) || _perfDrive + ":\\";
    let res = null;
    try {
      res = await fn.call(api, root);
    } catch (err) {
      res = { error: String(err && err.message ? err.message : err) };
    } finally {
      starting = false;
    }
    // 后端几乎立刻失败时，终态事件可能已经把界面收拾好了
    if (!_perfPending) return;
    if (res && res.error) {
      _perfClearGuard();
      _perfShowResult("", res.error, false);
      _perfPending = false;
      _perfSetBusy(false);
      return;
    }
    _perfSetBusy(true);
    _perfShowProgress();
  });

  const cancelBtn = $("#perfCancel");
  if (cancelBtn) {
    cancelBtn.addEventListener("click", () => {
      if (state.api && typeof state.api.cancel_mft_proc_test === "function") {
        state.api.cancel_mft_proc_test();
      }
    });
  }

  const ignore = $("#perfIgnore");
  if (ignore) {
    ignore.addEventListener("click", () => {
      _perfResetResult();
    });
  }

  const apply = $("#perfApply");
  if (apply) {
    apply.addEventListener("click", () => {
      const data = _perfDemoOf(_perfDrive);
      if (!data || !(data.suggest > 0)) return;
      if (_perfMode === "procs") {
        if (procs) procs.value = String(data.suggest);
        range.value = String(data.suggest);
      } else {
        if (dir) dir.value = String(data.suggest);
        range.value = String(Math.min(PERF_DIR_MAX, data.suggest));
      }
      _perfStashInputs();
      // 这是点「填入」产生的改动，要算进未保存判断里
      _settingsTouched = true;
      _perfShowResult(
        _perfMode === "procs"
          ? t("mftProcsApplied", data.suggest)
          : t("perfAppliedThreads", data.suggest),
        "",
        false
      );
      _perfSync();
    });
  }

  if (!_perfEventsBound) {
    _perfEventsBound = true;
    const onPerfEvent = function (event, payload) {
      if (event === "mft-proc-test-progress") {
        // 这一轮已经被前端判成放弃，迟到的进度不能再把面板拉回来
        if (_perfAbandoned) return;
        const prog = $("#perfProgress");
        const live = $("#perfLive");
        const fill = $("#perfFill");
        const pct = Math.max(0, Math.min(100, Number(payload && payload.pct) || 0));
        if (prog) prog.classList.remove("hidden");
        const lead = $("#perfLead");
        if (lead) {
          lead.textContent =
            payload && payload.phase === "threads"
              ? t("perfTestingThreadsLead")
              : t("mftProcsTestingLead");
        }
        if (live) {
          live.textContent = t("mftProcsTestingLive", {
            cpu: (Number(payload && payload.cpu_pct) || 0).toFixed(0),
            mem: _perfMemText(Number(payload && payload.mem_mb) || 0),
            sec: (Number(payload && payload.elapsed_s) || 0).toFixed(0),
            pct: String(pct),
          });
        }
        if (fill) fill.style.width = pct + "%";
        // 测试进行中同步在画布上以 #004 领先光点动态推进曲线绘制
        if (pct > 0 && pct < 100) {
          const range = $("#perfRange");
          _perfDraw(range ? Number(range.value) || 1 : 1, Math.max(0.08, pct / 100));
        }
      } else if (event === "mft-proc-test-done") {
        _perfClearGuard();
        // 这一轮已经被前端判成放弃，迟到的结果不再往界面上写
        if (_perfAbandoned) return;
        _perfPending = false;
        _perfHideProgress();
        if (payload && payload.timed_out) {
          _perfShowTimeout(payload || {});
        } else {
          // 一次测试交回两组结果，统一由这里写入并展示
          _perfShowAllResult(payload || {});
        }
      } else if (event === "mft-proc-test-error") {
        _perfClearGuard();
        if (_perfAbandoned) return;
        _perfPending = false;
        _perfHideProgress();
        _perfSetBusy(false);
        _perfShowResult("", (payload && payload.message) || "", false);
      } else if (event === "mft-proc-test-cancelled") {
        _perfClearGuard();
        if (_perfAbandoned) return;
        _perfPending = false;
        _perfHideProgress();
        _perfSetBusy(false);
        _perfShowResult("", t("mftProcsCancelled"), false);
      }
    };
    if (window.wsmcEvents) window.wsmcEvents.on(onPerfEvent);
  }

  // 恢复默认：把当前盘的三项参数清掉，回到跟随全局默认值。
  // 只改草稿，点「完成」保存后才真正生效。
  const resetBtn = $("#perfResetDefault");
  if (resetBtn) {
    resetBtn.addEventListener("click", () => {
      if (_perfBusy || !_perfDrive) return;
      const letter = _perfDrive;
      _perfResetFlags[letter] = true;
      delete _perfInputs[letter];
      // 恢复默认也是一次未保存的改动
      _settingsTouched = true;
      _perfLoadInputs();
      _perfResetResult();
      _perfSync();
      if (typeof toast === "function") toast(t("perfResetDone"), "info");
    });
  }

  _perfBindCopy();

  new MutationObserver(() => {
    const ov = $("#settingsOverlay");
    const pane = ov && ov.querySelector('.settings-pane[data-settings-pane="perf"]');
    if (!ov || ov.classList.contains("hidden") || !pane || pane.classList.contains("hidden")) return;
    _perfSync();
  }).observe(document.documentElement, {
    attributes: true,
    attributeFilter: ["data-theme"],
  });

  // 设置窗口可拖拽缩放，画布像素只在于显式重画时才按新宽度重建，
  // 不重画就会把旧图拉伸成模糊的。
  let resizePending = false;
  window.addEventListener("resize", () => {
    if (resizePending) return;
    resizePending = true;
    requestAnimationFrame(() => {
      resizePending = false;
      const overlay = $("#settingsOverlay");
      if (!overlay || overlay.classList.contains("hidden")) return;
      // 停在别的页签时画布宽为零，重画只会得到一张宽度不对的图，跳过
      const pane = document.querySelector('[data-settings-pane="perf"]');
      if (!pane || pane.classList.contains("hidden")) return;
      if (!$("#perfChart")) return;
      _perfPlaceScale();
      _perfDraw(Number($("#perfRange") && $("#perfRange").value) || 1);
    });
  });
}

// 快速应用按钮只在存在别的固定盘时才显示
function _perfSyncCopyVisible() {
  const btn = $("#perfCopyTo");
  const panel = $("#perfCopyPanel");
  if (!btn) return;
  const others = _perfDrives
    .map((item) => item.letter)
    .filter((letter) => letter && letter !== _perfDrive);
  const none = others.length === 0;
  btn.classList.toggle("hidden", none);
  if (none && panel) panel.classList.add("hidden");
}

// 快速应用：把当前盘这三个参数写到勾选的盘，测试结果不跟着走
function _perfBindCopy() {
  const btn = $("#perfCopyTo");
  const panel = $("#perfCopyPanel");
  const list = $("#perfCopyList");
  const applyBtn = $("#perfCopyApply");
  const cancelBtn = $("#perfCopyCancel");
  if (!btn || !panel || !list || btn.dataset.bound === "1") return;
  btn.dataset.bound = "1";

  const targets = () =>
    _perfDrives.map((item) => item.letter).filter((letter) => letter && letter !== _perfDrive);

  // 只有一个可写的盘时这一项没有意义，直接不显示
  const syncVisible = () => _perfSyncCopyVisible();

  btn.addEventListener("click", () => {
    if (_perfBusy) return;
    const letters = targets();
    if (!letters.length) return;
    list.innerHTML = "";
    letters.forEach((letter) => {
      const label = document.createElement("label");
      label.className = "perf-copy-item";
      const box = document.createElement("input");
      box.type = "checkbox";
      box.value = letter;
      // 默认全选：后面还要再点一次应用，误点的机会不大
      box.checked = true;
      const text = document.createElement("span");
      text.textContent = letter;
      label.appendChild(box);
      label.appendChild(text);
      list.appendChild(label);
    });
    panel.classList.remove("hidden");
    syncVisible();
  });

  if (cancelBtn) {
    cancelBtn.addEventListener("click", () => panel.classList.add("hidden"));
  }

  if (applyBtn) {
    applyBtn.addEventListener("click", () => {
      _perfStashInputs();
      const from = _perfDrive;
      const value = _perfInputs[from] || _perfValueOf(from);
      if (!value) return;
      // 源盘本身就是「跟随默认」时，目标盘也应该跟随默认，
      // 否则把全局默认值当成具体值写进目标盘，以后改全局默认时它不会跟着变
      const fromDefault = !!_perfResetFlags[from];
      const picked = [];
      list.querySelectorAll("input[type=checkbox]").forEach((box) => {
        if (box.checked) picked.push(box.value);
      });
      if (!picked.length) return;
      // 套用到其他盘也是未保存的改动
      _settingsTouched = true;
      picked.forEach((letter) => {
        if (fromDefault) {
          delete _perfInputs[letter];
          _perfResetFlags[letter] = true;
          return;
        }
        _perfInputs[letter] = { mft: value.mft, dir: value.dir, procs: value.procs };
        // 目标盘本来点过恢复默认的话，这次写入的就是具体值，标记要撤掉
        delete _perfResetFlags[letter];
      });
      panel.classList.add("hidden");
      _perfUpdateDriveFlags();
      _perfSummary();
      if (typeof toast === "function") {
        toast(t("perfCopyDone", { from, n: picked.length }), "info");
      }
    });
  }

  syncVisible();
}

// 从后端取盘列表，没有返回值时至少保证当前盘可用
// 把后端返回的盘列表归一：只接受能推出单字母盘符的项，字段缺了给默认值。
// 归一这一步不能省：盘符是空串时按钮既没有文字，又会全被当成当前盘染成选中色。
function _perfNormalizeDrives(raw) {
  const out = [];
  (Array.isArray(raw) ? raw : []).forEach((item) => {
    if (!item) return;
    if (typeof item === "string") {
      const l = item.replace(/:.*$/, "").trim().slice(0, 1).toUpperCase();
      if (/[A-Z]/.test(l)) {
        out.push({ letter: l, root: l + ":\\", mft_read: 0, dir_threads: 0, mft_procs: 0 });
      }
      return;
    }
    const root = String(item.root || "");
    const rawLetter = String(item.letter || root.replace(/:.*$/, "") || "");
    const letter = rawLetter.trim().slice(0, 1).toUpperCase();
    if (!/[A-Z]/.test(letter)) return;
    out.push({
      letter,
      root: item.root || letter + ":\\",
      mft_read: Number(item.mft_read) || 0,
      dir_threads: Number(item.dir_threads) || 0,
      mft_procs: Number(item.mft_procs) || 0,
      // 该盘真正生效的数值，未单独设过的项等于全局默认
      effective:
        item.effective && typeof item.effective === "object"
          ? {
              mft: Number(item.effective.mft_read) || 0,
              dir: Number(item.effective.dir_threads) || 0,
              procs: Number(item.effective.mft_procs) || 0,
            }
          : null,
    });
  });
  return out;
}

async function _perfLoadDrives() {
  // 重新拉盘列表意味着要回到后端刚返回的值，先把上一轮编辑与基线清掉，
  // 否则刚换数据目录或恢复默认后，界面还在显示旧值、基线也记着旧值。
  _perfInputs = {};
  _perfBaseline = {};
  _perfResetFlags = {};
  _perfReady = false;
  let items = [];
  let failed = false;
  try {
    if (state.api && typeof state.api.list_perf_drives === "function") {
      const res = await state.api.list_perf_drives();
      items = _perfNormalizeDrives(res && res.drives);
    } else {
      failed = true;
    }
  } catch (e) {
    failed = true;
  }
  if (!items.length) {
    // 拿不到盘符时不要编造一块 C 盘去显示参数，否则用户会以为那就是真实配置；
    // 保留空表并禁用测试按钮，同时告知实际发生了什么。
    _perfDrives = [];
    _perfDrive = "";
    _perfRenderDrives();
    if (typeof toast === "function" && failed) toast(t("perfDrivesFailed"), "warn");
    _perfSync();
    _settingsRefreshSnapshotIfUntouched();
    return;
  }
  _perfDrives = items;
  if (!_perfDrive || !items.some((x) => x.letter === _perfDrive)) {
    _perfDrive = items[0].letter;
  }
  _perfReady = true;
  _perfRenderDrives();
  _perfLoadInputs();
  _perfSnapshotBaseline();
  _perfSync();
  // 盘符、输入框到这里才是最终值，把它当成“打开时的初始状态”
  _settingsRefreshSnapshotIfUntouched();
}

// 把配置里存着的测试结果还原成界面用的结构，按盘逐项还原。
// 存下来的是接口原样载荷（mode / timed_out / points ...），
// 界面这边认的是 kind / tested / timedOut，两种结构在这里对齐。
function _perfRestoreTests(raw) {
  const out = {};
  if (!raw || typeof raw !== "object") return out;
  Object.keys(raw).forEach((letter) => {
    const item = raw[letter];
    if (!item || typeof item !== "object") return;
    const group = {};
    const procs = item.procs || {};
    if ((Number(procs.read_s) || 0) > 0) {
      group.procs = _perfProcsDataOf(procs);
    }
    const threads = item.threads || {};
    if ((threads.points || []).length) {
      group.threads = _perfThreadsDataOf(threads);
    }
    if (Object.keys(group).length) out[letter] = group;
  });
  return out;
}

function _perfFill() {
  if (!_settingsDraft) return;
  _perfBind();
  _perfData = _perfRestoreTests(_settingsDraft.perf_tests);
  _perfTestsBase = JSON.stringify(_perfTestsPayload());
  _perfLoadDrives();
}

function fillSettingsFormFromDraft() {
  const d = _settingsDraft;
  if (!d) return;
  _perfFill();
  const compressChk = $("#compressChk");
  if (compressChk) compressChk.checked = !!d.compress_snapshots;
  const mftChk = $("#mftChk");
  if (mftChk) {
    mftChk.checked = !!d.use_mft;
    mftChk.disabled = d.mft_platform_ok === false;
  }
  const searchMemIdxChk = $("#searchMemIdxChk");
  if (searchMemIdxChk) {
    searchMemIdxChk.checked = d.search_memory_index !== false;
  }
  const rememberWinSizeChk = $("#rememberWinSizeChk");
  if (rememberWinSizeChk) {
    rememberWinSizeChk.checked = d.remember_window_size !== false;
  }
  const closeAct = _normalizeCloseAction(d.close_action);
  for (const el of document.querySelectorAll('input[name="closeActionSetting"]')) {
    el.checked = el.value === closeAct;
  }
  _syncCloseActionSettingWarn();
  const trayKeepAliveChk = $("#trayKeepAliveChk");
  if (trayKeepAliveChk) {
    trayKeepAliveChk.checked = d.tray_keep_alive === true;
  }
  const pickerMode = _normalizePathPickerMode(d.path_picker_mode);
  for (const el of document.querySelectorAll('input[name="pathPickerModeSetting"]')) {
    el.checked = el.value === pickerMode;
  }
  const cliAutoApproveDangerChk = $("#cliAutoApproveDangerChk");
  if (cliAutoApproveDangerChk) {
    cliAutoApproveDangerChk.checked = d.cli_auto_approve_danger === true;
  }
  const aiGuiAllowDangerChk = $("#aiGuiAllowDangerChk");
  if (aiGuiAllowDangerChk) {
    aiGuiAllowDangerChk.checked = d.ai_gui_allow_danger === true;
  }
  const safetyRiskPromptChk = $("#safetyRiskPromptChk");
  if (safetyRiskPromptChk) {
    safetyRiskPromptChk.checked = d.safety_risk_prompt !== false;
  }
  const cliConfirmTimeoutInput = $("#cliConfirmTimeoutInput");
  if (cliConfirmTimeoutInput) {
    cliConfirmTimeoutInput.value = String(_normalizeCliConfirmTimeout(d.cli_confirm_timeout));
  }
  const tempCleanupChk = $("#tempCleanupChk");
  if (tempCleanupChk) {
    tempCleanupChk.checked = d.temp_cleanup !== false;
  }
  const autoCheckUpdateChk = $("#autoCheckUpdateChk");
  if (autoCheckUpdateChk) {
    autoCheckUpdateChk.checked = d.auto_check_updates !== false;
  }
  const logSanitizeChk = $("#logSanitizeChk");
  if (logSanitizeChk) {
    logSanitizeChk.checked = d.log_sanitize !== false;
  }
  const logLevelSel = $("#logLevelSel");
  if (logLevelSel) {
    logLevelSel.value = _normalizeLogLevel(d.log_level);
  }
  const devToolsChk = $("#devToolsChk");
  if (devToolsChk) {
    devToolsChk.checked = !!d.dev_tools;
  }
  const uiThemeSel = $("#uiThemeSel");
  if (uiThemeSel) uiThemeSel.value = _normalizeUiTheme(d.theme);
  const sizeSrc = _normalizeSizeSource(d.size_source);
  for (const el of document.querySelectorAll('input[name="sizeSource"]')) {
    el.checked = el.value === sizeSrc;
  }
  const uiParentBgChk = $("#uiParentBgChk");
  if (uiParentBgChk) uiParentBgChk.checked = d.ui_parent_row_bg === true;
  const uiParentDimChk = $("#uiParentDimChk");
  if (uiParentDimChk) uiParentDimChk.checked = d.ui_parent_row_dim === true;
  const uiHoverOutlineChk = $("#uiHoverOutlineChk");
  if (uiHoverOutlineChk) uiHoverOutlineChk.checked = d.ui_hover_group_outline === true;
  const uiHoverGroupMin = $("#uiHoverGroupMin");
  if (uiHoverGroupMin) uiHoverGroupMin.value = String(_normalizeHoverGroupMin(d.ui_hover_group_min));
  const uiTreeGuideChk = $("#uiTreeGuideChk");
  if (uiTreeGuideChk) uiTreeGuideChk.checked = d.ui_tree_guide !== false;
  const uiParentSepChk = $("#uiParentSepChk");
  if (uiParentSepChk) uiParentSepChk.checked = d.ui_parent_sep === true;
  const uiMultiselectExitChk = $("#uiMultiselectExitChk");
  if (uiMultiselectExitChk) uiMultiselectExitChk.checked = d.ui_multiselect_exit_after_add !== false;
  const uiMultiselectDoubleEscChk = $("#uiMultiselectDoubleEscChk");
  if (uiMultiselectDoubleEscChk) uiMultiselectDoubleEscChk.checked = d.ui_multiselect_double_esc !== false;
  const uiToastInfoBase = $("#uiToastInfoBase");
  if (uiToastInfoBase) uiToastInfoBase.value = String(_normalizeToastSeconds(d.ui_toast_info_base, 2, 20));
  const uiToastInfoMax = $("#uiToastInfoMax");
  if (uiToastInfoMax) uiToastInfoMax.value = String(_normalizeToastSeconds(d.ui_toast_info_max, 20, 60));
  const uiToastWarnBase = $("#uiToastWarnBase");
  if (uiToastWarnBase) uiToastWarnBase.value = String(_normalizeToastSeconds(d.ui_toast_warn_base, 5, 30));
  const uiToastWarnMax = $("#uiToastWarnMax");
  if (uiToastWarnMax) uiToastWarnMax.value = String(_normalizeToastSeconds(d.ui_toast_warn_max, 30, 120));
  if (window.WsmcAppearancePanel && typeof window.WsmcAppearancePanel.syncFormFromDraft === "function") {
    window.WsmcAppearancePanel.syncFormFromDraft(d);
  }
  fillBlacklistSelect();
  updateDataFolderLine(d);
  updateSnapDirLine({
    snapshot_dir: d.snapshot_dir_display || d.snapshot_dir_builtin || "",
    snapshot_dir_is_custom: !!d.snapshot_dir_is_custom,
  });
  if (typeof syncAllAutoSegThumbs === "function") {
    syncAllAutoSegThumbs($("#settingsOverlay"));
  }
  // 这一整段都是程序在填值（含换数据文件夹后的重填），
  // 把填完的那一刻当作初始状态，否则关页会误报未保存
  _settingsRefreshSnapshotIfUntouched();
}

/** 数据文件夹行：当前位置、当前运行账户与指针记录状态。 */
function updateDataFolderLine(s) {
  const pathEl = $("#dataFolderPathLine");
  if (pathEl) {
    const path = (s && s.app_data_dir) || "";
    pathEl.textContent = path ? t("dataFolderPath", path) : "";
    pathEl.title = path;
  }
  const accountEl = $("#runAccountLine");
  if (accountEl) {
    const account = (s && s.account) || "";
    accountEl.textContent = account ? t("runAccountLine", account) : "";
    accountEl.classList.toggle("hidden", !account);
  }
  const warnEl = $("#dataFolderWarnLine");
  if (warnEl) {
    const invalid = !!(s && s.data_dir_pointer_invalid);
    warnEl.textContent = invalid ? t("dataFolderPointerInvalid") : "";
    warnEl.classList.toggle("hidden", !invalid);
  }
}

function updateSnapDirLine(s) {
  const el = $("#snapDirPathLine");
  if (!el) return;
  const path = (s && s.snapshot_dir) || "";
  const custom = !!(s && s.snapshot_dir_is_custom);
  if (!path) {
    el.textContent = "";
    return;
  }
  el.textContent = custom ? t("snapDirCustom", path) : t("snapDirBuiltin", path);
  el.title = path;
}

/** 启动时检查数据目录；正常时再检查其他账户下的旧数据。 */
async function checkStorageAtStartup() {
  if (!state.api || !state.api.get_storage_status) return true;
  let res = null;
  try {
    res = await state.api.get_storage_status();
  } catch (e) {
    return true;
  }
  if (!res) return true;
  if (!res.ok || res.snapshot_dir_unavailable) {
    showStorageRecovery(res);
    return false;
  }
  await checkLegacyDataAtStartup();
  return true;
}

let _legacyDataState = null;

async function checkLegacyDataAtStartup() {
  if (!state.api || !state.api.get_legacy_data) return;
  let res = null;
  try {
    res = await state.api.get_legacy_data();
  } catch (e) {
    return;
  }
  const list = res && Array.isArray(res.candidates) ? res.candidates : [];
  if (list.length) showLegacyData(list);
}

function showLegacyData(list) {
  _legacyDataState = list;
  const ov = $("#legacyDataOverlay");
  if (!ov) return;
  const item = list[0] || {};
  const account = item.account || "";
  const count = Number(item.snapshots) || 0;
  const body = $("#legacyDataBody");
  if (body) {
    body.textContent = item.readable
      ? t("legacyDataBody", account, count)
      : t("legacyDataUnreadable", account);
  }
  const pathEl = $("#legacyDataPath");
  if (pathEl) {
    pathEl.textContent = t("legacyDataPath", item.path || "");
    pathEl.title = item.path || "";
  }
  const importBtn = $("#legacyDataImportBtn");
  if (importBtn) {
    importBtn.disabled = !item.readable || !(item.has_settings || count);
  }
  const openBtn = $("#legacyDataOpenBtn");
  if (openBtn) openBtn.disabled = !item.path;
  ov.classList.remove("hidden");
}

function hideLegacyData() {
  const ov = $("#legacyDataOverlay");
  if (ov) ov.classList.add("hidden");
  _legacyDataState = null;
}

let _legacyConflictState = null;

async function importLegacyData() {
  const item = (_legacyDataState || [])[0];
  if (!item || !item.path) return;
  if (!state.api || !state.api.scan_legacy_conflicts) {
    await runLegacyImport({}, item.path);
    return;
  }
  let res = null;
  try {
    res = await state.api.scan_legacy_conflicts(item.path);
  } catch (e) {
    toast(t("legacyConflictScanFailed"), true);
    return;
  }
  if (!res || res.error) {
    toast((res && res.error) || t("legacyConflictScanFailed"), true);
    return;
  }
  const settings = Array.isArray(res.settings) ? res.settings : [];
  const snapshots = Array.isArray(res.snapshots) ? res.snapshots : [];
  if (!settings.length && !snapshots.length) {
    await runLegacyImport({}, item.path);
    return;
  }
  showLegacyConflicts(item.path, settings, snapshots);
}

function _legacyConflictRow(item) {
  const row = document.createElement("div");
  row.className = "legacy-conflict-row";
  row.setAttribute("data-relative", item.relative || "");
  const name = document.createElement("div");
  name.className = "legacy-conflict-name";
  name.textContent = item.name || "";
  row.appendChild(name);
  const group = `legacy-conflict-${item.relative || item.name || ""}`;
  row.appendChild(
    _legacyChoice(group, "current", t("legacyConflictCurrent"), item.current || {}, true)
  );
  row.appendChild(
    _legacyChoice(group, "legacy", t("legacyConflictLegacy"), item.legacy || {}, false)
  );
  return row;
}

function _legacyChoice(group, value, label, info, checked) {
  const wrap = document.createElement("label");
  wrap.className = "legacy-conflict-choice";
  const input = document.createElement("input");
  input.type = "radio";
  input.name = group;
  input.value = value;
  input.checked = checked;
  wrap.appendChild(input);
  const text = document.createElement("span");
  text.textContent = t(
    "legacyConflictMeta",
    label,
    fmtBytes(Number(info.size) || 0),
    _legacyTime(info.mtime)
  );
  wrap.appendChild(text);
  return wrap;
}

function _legacyTime(seconds) {
  if (!seconds) return "";
  try {
    return new Date(Number(seconds) * 1000).toLocaleString();
  } catch (e) {
    return "";
  }
}

function showLegacyConflicts(path, settings, snapshots) {
  _legacyConflictState = { path, settings, snapshots };
  const settingsWrap = $("#legacyConflictSettings");
  const snapshotsWrap = $("#legacyConflictSnapshots");
  if (settingsWrap) {
    settingsWrap.innerHTML = "";
    settings.forEach((item) => settingsWrap.appendChild(_legacyConflictRow(item)));
    if (!settings.length) settingsWrap.appendChild(_legacyConflictEmpty());
  }
  if (snapshotsWrap) {
    snapshotsWrap.innerHTML = "";
    snapshots.forEach((item) => snapshotsWrap.appendChild(_legacyConflictRow(item)));
    if (!snapshots.length) snapshotsWrap.appendChild(_legacyConflictEmpty());
  }
  const ov = $("#legacyConflictOverlay");
  if (ov) ov.classList.remove("hidden");
}

function _legacyConflictEmpty() {
  const empty = document.createElement("p");
  empty.className = "legacy-conflict-empty";
  empty.textContent = t("legacyConflictEmpty");
  return empty;
}

function hideLegacyConflicts() {
  const ov = $("#legacyConflictOverlay");
  if (ov) ov.classList.add("hidden");
  _legacyConflictState = null;
}

function _setAllLegacyChoices(value) {
  document
    .querySelectorAll(
      "#legacyConflictSettings input[type=radio], #legacyConflictSnapshots input[type=radio]"
    )
    .forEach((input) => {
      if (input.value === value) input.checked = true;
    });
}

function _collectLegacyChoices() {
  const choices = {};
  document.querySelectorAll(".legacy-conflict-row").forEach((row) => {
    const relative = row.getAttribute("data-relative");
    const checked = row.querySelector("input[type=radio]:checked");
    if (relative && checked) choices[relative] = checked.value;
  });
  return choices;
}

async function startLegacyImport() {
  const data = _legacyConflictState;
  if (!data || !data.path) return;
  const choices = _collectLegacyChoices();
  hideLegacyConflicts();
  await runLegacyImport(choices, data.path);
}

async function runLegacyImport(choices, path) {
  const item = path ? { path } : (_legacyDataState || [])[0];
  if (!item || !item.path) return;
  let res = null;
  try {
    res = await state.api.import_legacy_data(item.path, choices || {});
  } catch (e) {
    toast(t("legacyDataImportFailed"), true);
    return;
  }
  if (!res || res.error) {
    toast((res && res.error) || t("legacyDataImportFailed"), true);
    return;
  }
  hideLegacyData();
  const copied = Number(res.copied) || 0;
  const overwritten = Number(res.overwritten) || 0;
  const skipped = Number(res.skipped) || 0;
  const failed = Number(res.failed) || 0;
  toast(
    t("legacyDataImported", copied, overwritten, skipped, failed),
    failed ? "warn" : "info"
  );
  await refreshAfterStorageChange();
}

async function openLegacyDataPath() {
  const item = (_legacyDataState || [])[0];
  if (!item || !item.path || !state.api || !state.api.open_folder) return;
  let res = null;
  try {
    res = await state.api.open_folder(item.path);
  } catch (e) {
    res = null;
  }
  if (!res || res.error) toast(t("legacyDataOpenFailed"), true);
}

let _storageRecoveryState = null;

function showStorageRecovery(res) {
  _storageRecoveryState = res || {};
  const ov = $("#storageRecoveryOverlay");
  const body = $("#storageRecoveryBody");
  if (!ov || !body) return;
  const snapIssue = !!(res && res.snapshot_dir_unavailable);
  const title = $("#storageRecoveryTitle");
  if (title) {
    const key = snapIssue ? "storageRecoverySnapTitle" : "storageRecoveryTitle";
    title.setAttribute("data-i18n", key);
    title.textContent = t(key);
  }
  body.textContent = String((res && res.message) || t("storageRecoveryBody"));
  const openBtn = $("#storageRecoveryOpenBtn");
  if (openBtn) openBtn.disabled = !(res && res.path);
  const snapBtn = $("#storageRecoverySnapBtn");
  if (snapBtn) snapBtn.classList.toggle("hidden", !snapIssue);
  const chooseBtn = $("#storageRecoveryChooseBtn");
  if (chooseBtn) chooseBtn.classList.toggle("hidden", snapIssue);
  ov.classList.remove("hidden");
}

function hideStorageRecovery() {
  const ov = $("#storageRecoveryOverlay");
  if (ov) ov.classList.add("hidden");
  _storageRecoveryState = null;
}

async function chooseStorageRecoveryFolder() {
  let res;
  try {
    const cur = (_storageRecoveryState && _storageRecoveryState.path) || "";
    res = await state.api.choose_data_folder(cur ? { initialPath: cur } : {});
  } catch (e) {
    toast(t("folderPickFailed"), true);
    return;
  }
  if (!res || res.cancelled) return;
  if (res.error) {
    toast(res.error, true);
    return;
  }
  hideStorageRecovery();
  const failed = Number(res.failed) || 0;
  const skipped = Number(res.skipped) || 0;
  const moved = Number(res.moved) || 0;
  const previous = res.previous_root || "";
  const parts = [];
  if (res.target_had_config) parts.push(t("storageRecoveryFound"));
  if (moved) parts.push(t("storageRecoveryMovedIn"));
  if (!res.target_had_config && !moved) parts.push(t("storageRecoveryUsingNew"));
  if (failed) parts.push(t("storageRecoveryMoveFailed", failed, previous));
  if (skipped) parts.push(t("storageRecoveryMoveSkipped", skipped, previous));
  if (res.snapshot_dir_reset) parts.push(t("storageRecoverySnapshotReset"));
  if (res.pointer_saved === false) parts.push(t("storageRecoveryPointerFailed"));
  toast(parts.join(" "), res.pointer_saved === false ? "error" : failed ? "warn" : "info");
  await refreshAfterStorageChange();
}

/** 内置快照目录不可用时，直接在恢复面板里换一个可写的快照目录。 */
async function chooseStorageRecoverySnapshotFolder() {
  let res;
  try {
    const cur =
      (_storageRecoveryState &&
        (_storageRecoveryState.problem_path || _storageRecoveryState.path)) ||
      "";
    res = await state.api.choose_snapshot_dir(cur ? { initialPath: cur } : {});
  } catch (e) {
    toast(t("folderPickFailed"), true);
    return;
  }
  if (!res || res.cancelled) return;
  if (res.error) {
    toast(res.error, true);
    return;
  }
  hideStorageRecovery();
  toast(t("storageRecoverySnapshotChosen"));
  await refreshAfterStorageChange();
}

async function openStorageRecoveryPath() {
  const stored = _storageRecoveryState || {};
  const path = stored.problem_path || stored.path || "";
  if (!path || !state.api || !state.api.open_folder) return;
  let res = null;
  try {
    res = await state.api.open_folder(path);
  } catch (e) {
    res = null;
  }
  if (!res || res.error) toast(t("storageRecoveryOpenFailed"), true);
}

async function quitFromStorageRecovery() {
  if (state.api && state.api.quit_app) {
    try {
      await state.api.quit_app();
    } catch (e) {}
  }
}

async function refreshAfterStorageChange() {
  if (typeof reconcileLang === "function") {
    try {
      await reconcileLang();
    } catch (e) {}
  }
  try {
    await loadSettings();
  } catch (e) {}
  if (typeof loadSnapshots === "function") loadSnapshots({ quiet: true });
  if (typeof refreshLinkList === "function") refreshLinkList();
  if (typeof refreshMigrationHistoryCount === "function") {
    refreshMigrationHistoryCount();
  }
}

/** 只改草稿：弹文件夹选择，点完成才生效。 */
async function chooseSnapDir() {
  let res;
  try {
    const cur =
      (_settingsDraft &&
        (_settingsDraft.snapshot_dir ||
          _settingsDraft.snapshot_dir_display ||
          _settingsDraft.snapshot_dir_builtin)) ||
      "";
    const opts = cur ? { initialPath: cur } : {};
    // 优先只选不写；旧后端回退到会写盘的 API
    if (state.api.pick_snapshot_dir) {
      res = await state.api.pick_snapshot_dir(opts);
    } else {
      res = await state.api.choose_snapshot_dir(opts);
    }
  } catch (e) {
    toast(t("folderPickFailed"), true);
    return;
  }
  if (!res || res.cancelled) return;
  if (res.error) {
    toast(res.error, true);
    return;
  }
  const path = res.path || res.snapshot_dir || "";
  if (!_settingsDraft || !path) return;
  _settingsDraft.snapshot_dir = path;
  _settingsDraft.snapshot_dir_display = path;
  _settingsDraft.snapshot_dir_is_custom = true;
  if (res.snapshot_dir_builtin) {
    _settingsDraft.snapshot_dir_builtin = res.snapshot_dir_builtin;
  }
  updateSnapDirLine({
    snapshot_dir: path,
    snapshot_dir_is_custom: true,
  });
  updateSettingsWarnings(null);
}

/** 草稿恢复内置目录；点完成才写后端。 */
function resetSnapDirDraft() {
  if (!_settingsDraft) return;
  const builtin =
    _settingsDraft.snapshot_dir_builtin ||
    (state._settings && state._settings.snapshot_dir_builtin) ||
    "";
  _settingsDraft.snapshot_dir = "";
  _settingsDraft.snapshot_dir_display = builtin;
  _settingsDraft.snapshot_dir_is_custom = false;
  updateSnapDirLine({
    snapshot_dir: builtin,
    snapshot_dir_is_custom: false,
  });
  updateSettingsWarnings(null);
}

/** 设置页签切换（通用 / 界面 / 性能 / 日志），接入 #057 滑动蓝墨水条与面板入场。 */
function switchSettingsTab(tabId) {
  const id = tabId || "general";
  let activeBtn = null;
  let activePane = null;
  document.querySelectorAll("#settingsOverlay .settings-tab[data-settings-tab]").forEach((btn) => {
    const on = btn.getAttribute("data-settings-tab") === id;
    if (on) activeBtn = btn;
    btn.classList.toggle("active", on);
    btn.setAttribute("aria-selected", on ? "true" : "false");
  });
  document.querySelectorAll("#settingsOverlay .settings-pane[data-settings-pane]").forEach((pane) => {
    const on = pane.getAttribute("data-settings-pane") === id;
    if (on) activePane = pane;
    pane.classList.toggle("hidden", !on);
    pane.classList.toggle("active", on);
  });
  const tabsBar = document.querySelector("#settingsOverlay .settings-tabs");
  if (tabsBar && activeBtn && typeof syncTabInk === "function") {
    syncTabInk(tabsBar, activeBtn, activePane);
  }
  if (id !== "perf" && _perfDrawAnimRaf) {
    cancelAnimationFrame(_perfDrawAnimRaf);
    _perfDrawAnimRaf = 0;
  }
  if (id === "log") refreshLogView();
  // 性能页隐藏时画布宽为 0，切过去必须按真实宽度重画并播放 #004 曲线生长动画
  if (id === "perf") {
    _perfSync();
    if (typeof syncAllAutoSegThumbs === "function") syncAllAutoSegThumbs(activePane || $("#settingsOverlay"));
    const range = $("#perfRange");
    requestAnimationFrame(() => _perfAnimateDraw(range ? Number(range.value) || 1 : 1));
  } else if (activePane && typeof syncAllAutoSegThumbs === "function") {
    syncAllAutoSegThumbs(activePane);
  }
  if (typeof syncSettingsSearchActivePane === "function") {
    syncSettingsSearchActivePane();
  }
}

function _fmtLogTime(ts) {
  const d = new Date((Number(ts) || 0) * 1000);
  if (Number.isNaN(d.getTime())) return "--:--:--";
  const pad = (n) => String(n).padStart(2, "0");
  return (
    pad(d.getHours()) +
    ":" +
    pad(d.getMinutes()) +
    ":" +
    pad(d.getSeconds())
  );
}

function renderLogEntries(entries) {
  const view = $("#logView");
  if (!view) return;
  const list = Array.isArray(entries) ? entries : [];
  if (!list.length) {
    view.textContent = t("logEmpty");
    return;
  }
  // 用 DOM 而不是 innerHTML 拼用户/异常文本，避免注入
  view.textContent = "";
  const frag = document.createDocumentFragment();
  for (const e of list) {
    const level = String((e && e.level) || "INFO").toUpperCase();
    const line = document.createElement("div");
    line.className =
      "log-line " +
      (level === "ERROR"
        ? "log-line-error"
        : level === "WARN"
          ? "log-line-warn"
          : level === "DEBUG"
            ? "log-line-debug"
            : "log-line-info");
    line.textContent =
      "[" +
      _fmtLogTime(e && e.ts) +
      "] " +
      level +
      ": " +
      ((e && e.message) || "");
    frag.appendChild(line);
    const tb = (e && e.traceback) || "";
    if (tb) {
      const pre = document.createElement("div");
      pre.className = "log-tb";
      pre.textContent = tb;
      frag.appendChild(pre);
    }
  }
  view.appendChild(frag);
  // 滚到底看最新
  view.scrollTop = view.scrollHeight;
}

async function refreshLogView() {
  const countEl = $("#logCountLabel");
  if (!state.api || !state.api.get_app_log) {
    if (countEl) countEl.textContent = t("logCount", 0);
    renderLogEntries([]);
    return;
  }
  let res;
  try {
    res = await state.api.get_app_log(5000);
  } catch (e) {
    toast(String(e), true);
    return;
  }
  if (res && res.error) {
    toast(res.error, true);
    return;
  }
  const entries = (res && res.entries) || [];
  const n = Number(res && res.count) || entries.length;
  if (countEl) countEl.textContent = t("logCount", n);
  renderLogEntries(entries);
}

async function clearAppLog() {
  if (!state.api || !state.api.clear_app_log) return;
  try {
    const res = await state.api.clear_app_log();
    if (res && res.error) {
      toast(res.error, true);
      return;
    }
    toast(t("logCleared"));
    await refreshLogView();
  } catch (e) {
    toast(String(e), true);
  }
}

async function exportAppLog() {
  if (!state.api || !state.api.export_app_log) return;
  const btn = $("#logExportBtn");
  if (btn) btn.disabled = true;
  try {
    const res = await state.api.export_app_log();
    if (res && res.cancelled) return;
    if (res && res.error) {
      toast(res.error || t("logExportFail"), true);
      return;
    }
    toast(t("logExported"));
    await refreshLogView();
  } catch (e) {
    toast(String(e), true);
  } finally {
    if (btn) btn.disabled = false;
  }
}

/** 打开卸载确认弹窗（勾选是否删数据后再执行，默认勾选）。 */
function openUninstallDialog() {
  const ov = $("#uninstallOverlay");
  if (!ov) return;
  const chk = $("#uninstallDeleteDataChk");
  if (chk) chk.checked = true;
  ov.classList.remove("hidden");
}

function closeUninstallDialog() {
  const ov = $("#uninstallOverlay");
  if (ov) ov.classList.add("hidden");
}

function openUninstallDoneDialog() {
  closeUninstallDialog();
  closeSettings();
  const ov = $("#uninstallDoneOverlay");
  if (ov) ov.classList.remove("hidden");
}

function closeUninstallDoneDialog() {
  const ov = $("#uninstallDoneOverlay");
  if (ov) ov.classList.add("hidden");
}

/**
 * 确认卸载：只清应用数据目录（WhoShitsOnMyC 整夹），不碰自定义快照路径。
 * 成功后弹完成框再退出；**不要**再 loadSnapshots / get_settings，否则会把目录建回来。
 */
async function confirmUninstallCleanup() {
  if (!state.api || !state.api.uninstall_app_data) return;
  const chk = $("#uninstallDeleteDataChk");
  const deleteData = chk ? !!chk.checked : true;
  const confirmBtn = $("#uninstallConfirmBtn");
  const openBtn = $("#uninstallBtn");
  if (confirmBtn) confirmBtn.disabled = true;
  if (openBtn) openBtn.disabled = true;
  try {
    const res = await state.api.uninstall_app_data(deleteData);
    if (res && res.error) {
      toast(res.error, true);
      return;
    }
    if (res && res.ok === false) {
      toast(t("uninstallPartial"), true);
    }
    // 侧栏清空即可；勿 list_snapshots（会 makedirs 重建 WhoShitsOnMyC）
    state.snapshots = [];
    try {
      renderSnapshotList();
    } catch (e) {}
    openUninstallDoneDialog();
  } catch (e) {
    toast(String(e), true);
  } finally {
    if (confirmBtn) confirmBtn.disabled = false;
    if (openBtn) openBtn.disabled = false;
  }
}

async function finishUninstallAndQuit() {
  const btn = $("#uninstallDoneOkBtn");
  if (btn) btn.disabled = true;
  try {
    if (state.api && state.api.quit_app) {
      await state.api.quit_app();
    }
  } catch (e) {
    toast(String(e), true);
    if (btn) btn.disabled = false;
  }
}

/** 最近一次检查更新结果（用于「打开发布页」）。 */
let _lastUpdateCheck = null;

function _setCheckUpdateStatus(text, kind) {
  const el = $("#checkUpdateStatus");
  if (!el) return;
  el.textContent = text || "";
  el.classList.remove("is-update", "is-error");
  if (kind === "update") el.classList.add("is-update");
  if (kind === "error") el.classList.add("is-error");
}

function _setOpenReleaseVisible(show) {
  const btn = $("#openReleaseBtn");
  if (!btn) return;
  if (show) btn.classList.remove("hidden");
  else btn.classList.add("hidden");
}

/** 在「检查更新」旁展示当前版本号（来自 get_settings）。 */
function fillAppVersionLabel(version) {
  const el = $("#appVersionLabel");
  if (!el) return;
  const v = (version || "").toString().trim();
  el.textContent = v ? t("checkUpdateVersion", v) : "";
}

/**
 * 查询 GitHub 最新 Release，更新状态行；有新版本时显示「打开发布页」。
 *
 * 比较结果三种：
 * - update：发布版更高 → 提示可升级
 * - latest：相同 → 已是最新
 * - ahead：本机更高（开发/未发版）→ 明确写「高于发布版」
 */
async function checkForUpdates() {
  if (!state.api || !state.api.check_for_updates) {
    _setCheckUpdateStatus(t("checkUpdateFail"), "error");
    return;
  }
  const btn = $("#checkUpdateBtn");
  if (btn) btn.disabled = true;
  _setCheckUpdateStatus(t("checkUpdateChecking"), null);
  _setOpenReleaseVisible(false);
  _lastUpdateCheck = null;
  try {
    const res = await state.api.check_for_updates();
    _lastUpdateCheck = res || null;
    if (!res) {
      _setCheckUpdateStatus(t("checkUpdateFail"), "error");
      return;
    }
    // 网络/HTTP 失败
    if (res.ok === false || (res.error && !res.latest)) {
      _setCheckUpdateStatus(res.error || t("checkUpdateFail"), "error");
      // 仍可尝试打开发布列表页
      if (res.release_url || res.html_url) _setOpenReleaseVisible(true);
      return;
    }
    const cur = res.current || "";
    const lat = res.latest || "";
    if (cur) fillAppVersionLabel(cur);
    const status = res.status || (res.update_available ? "update" : lat ? "latest" : "");
    if (status === "update") {
      _setCheckUpdateStatus(t("checkUpdateAvailable", cur, lat), "update");
      _setOpenReleaseVisible(true);
    } else if (status === "ahead") {
      _setCheckUpdateStatus(t("checkUpdateAhead", cur, lat), null);
      _setOpenReleaseVisible(true);
    } else if (status === "latest" || lat) {
      _setCheckUpdateStatus(t("checkUpdateUpToDate", cur, lat || cur), null);
      _setOpenReleaseVisible(false);
    } else if (res.error) {
      // 如 404 无 release：有提示但仍可打开 releases 页
      _setCheckUpdateStatus(res.error, "error");
      _setOpenReleaseVisible(true);
    } else {
      _setCheckUpdateStatus(t("checkUpdateVersion", cur), null);
    }
  } catch (e) {
    _setCheckUpdateStatus(String(e) || t("checkUpdateFail"), "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function openReleasePage() {
  const url =
    (_lastUpdateCheck && (_lastUpdateCheck.html_url || _lastUpdateCheck.release_url)) ||
    "https://github.com/Kami958/WhoShitsonMyC/releases";
  if (!state.api || !state.api.open_url) return;
  try {
    const res = await state.api.open_url(url);
    if (res && res.error) toast(res.error, true);
  } catch (e) {
    toast(String(e), true);
  }
}

async function openSettings(tabId) {
  // 注意：settingsBtn.onclick = openSettings 时首参是 click event，不能当 tabId
  const tab =
    typeof tabId === "string" && tabId.trim() ? tabId.trim() : "general";
  await loadSettings();
  await refreshAutoStartUi();
  loadSchedules();
  if (typeof loadDirWatchStatus === "function") {
    loadDirWatchStatus().then(() => _syncCloseActionSettingWarn()).catch(() => {});
  }
  _syncCloseActionSettingWarn();
  // 打开设置时重置检查更新状态（保留上次结果会误导）
  _lastUpdateCheck = null;
  _setCheckUpdateStatus("", null);
  _setOpenReleaseVisible(false);
  if (typeof syncFeedbackUi === "function") syncFeedbackUi(state._settings);
  if (typeof clearSettingsSearch === "function") clearSettingsSearch({ restoreTab: false });
  switchSettingsTab(tab);
  $("#settingsOverlay").classList.remove("hidden");
  // “未保存”判断靠快照：控件值在加载完盘列表后会被程序再改一次，
  // 所以得能区分“程序改的”与“用户改的”，否则什么都不改也会提示未保存。
  _settingsTouched = false;
  _settingsBindTouchWatch();
  // 记下刚打开时的表单状态，关掉时靠它判断有没有改过没保存
  _settingsFormSnapshot = _formFingerprint();
}

/** 用户真的动过控件才置位：程序写 input.value 不会触发事件，所以不会被误置。 */
function _settingsBindTouchWatch() {
  const overlay = $("#settingsOverlay");
  if (!overlay || overlay.dataset.touchBound === "1") return;
  overlay.dataset.touchBound = "1";
  const mark = (e) => {
    const tgt = e && e.target;
    if (tgt && tgt.dataset && tgt.dataset.ignoreDirty === "1") return;
    _settingsTouched = true;
  };
  overlay.addEventListener("input", mark, true);
  overlay.addEventListener("change", mark, true);
}

/** 程序自己把表单填好以后重建快照；用户已经动过就不动，避免吞掉改动。 */
function _settingsRefreshSnapshotIfUntouched() {
  const overlay = $("#settingsOverlay");
  if (!overlay || overlay.classList.contains("hidden")) return;
  if (_settingsTouched) return;
  _settingsFormSnapshot = _formFingerprint();
}

/** 表单里所有控件的当前值拼成一串，只用于前后比对。 */
function _formFingerprint() {
  const parts = [];
  const root = $("#settingsOverlay");
  if (!root) return "";
  root.querySelectorAll("input, select, textarea").forEach((el) => {
    if (el.dataset && el.dataset.ignoreDirty === "1") return;
    const key = el.id || el.name || "";
    if (!key) return;
    let value;
    if (el.type === "radio") {
      // 单选框同一个 name 只记选中的那个，所以值里要带上选项自己的取值，
      // 否则在同一组里换选项时指纹不会变
      if (!el.checked) return;
      value = "r:" + String(el.value);
    } else if (el.type === "checkbox") {
      value = el.checked ? "1" : "0";
    } else {
      value = String(el.value);
    }
    parts.push(key + "=" + value);
  });
  parts.push("__ui_presets__=" + _uiPresetsSignature(_settingsDraft && _settingsDraft.ui_presets));
  parts.push("__delete_blacklist__=" + _deleteBlacklistSignature(_settingsDraft && _settingsDraft.delete_blacklist));
  return parts.join("\u0001");
}

/** 点叉或按 Esc 关闭：有改动没保存时先警告一句，再关。 */
function closeSettingsDiscarding() {
  const changed =
    !!_settingsFormSnapshot && _formFingerprint() !== _settingsFormSnapshot;
  closeSettings();
  if (window.WsmcAppearancePanel && typeof window.WsmcAppearancePanel.restoreBeforeIfDiscarded === "function") {
    window.WsmcAppearancePanel.restoreBeforeIfDiscarded();
  }
  if (changed) toastWarn(t("settingsUnsaved"));
}

function closeSettings() {
  if (typeof clearSettingsSearch === "function") clearSettingsSearch({ restoreTab: false });
  _settingsFormSnapshot = "";
  $("#settingsOverlay").classList.add("hidden");
  _settingsDraft = null;
  _autoStartDraftEnabled = _autoStartInitialEnabled;
  // 按盘编辑值与基线跟着草稿一起丢弃，否则关掉再打开会把已放弃的值写回配置
  _perfInputs = {};
  _perfBaseline = {};
  _perfResetFlags = {};
  // 盘列表要重新拉，拉到之前不允许提交按盘参数
  _perfReady = false;
  // 关页时测试可能还在后台跑：把后续事件当已放弃，
  // 否则它跑完会把结果自动填进下次打开的界面
  if (_perfBusy || _perfPending) {
    _perfAbandoned = true;
    _perfBusy = false;
    _perfPending = false;
  }
  _perfClearGuard();
  const copyPanel = $("#perfCopyPanel");
  if (copyPanel) copyPanel.classList.add("hidden");
  // 收起所有展开的说明
  document.querySelectorAll(".settings-help-panel").forEach((p) => {
    p.classList.add("hidden");
  });
  document.querySelectorAll(".settings-q.open").forEach((b) => {
    b.classList.remove("open");
  });
}

/** 设置项「?」：悬停靠 title；点击在该项下方以 #052 平滑高度展开/收起说明。 */
function toggleSettingsHelp(btn) {
  const key = btn && btn.getAttribute("data-help");
  if (!key) return;
  const panel = document.querySelector(`[data-help-panel="${key}"]`);
  if (!panel) return;
  const willOpen = panel.classList.contains("hidden") || panel.classList.contains("is-collapsed");
  // 只保留一个展开
  document.querySelectorAll(".settings-help-panel").forEach((p) => {
    if (p !== panel && !p.classList.contains("hidden")) {
      if (typeof toggleSmoothCollapse === "function") toggleSmoothCollapse(p, false);
      else p.classList.add("hidden");
    }
  });
  document.querySelectorAll(".settings-q.open").forEach((b) => {
    b.classList.remove("open");
    b.setAttribute("aria-expanded", "false");
  });
  if (willOpen) {
    if (typeof toggleSmoothCollapse === "function") toggleSmoothCollapse(panel, true);
    else panel.classList.remove("hidden");
    btn.classList.add("open");
    btn.setAttribute("aria-expanded", "true");
  } else {
    if (typeof toggleSmoothCollapse === "function") toggleSmoothCollapse(panel, false);
    else panel.classList.add("hidden");
  }
}

function showMigrateOverlay() {
  const ov = $("#migrateOverlay");
  if (!ov) return;
  const count = $("#migrateCount");
  const cur = $("#migrateCurrent");
  const fill = $("#migrateProgressFill");
  if (count) count.textContent = t("migrateProgress", 0, 0);
  if (fill) fill.style.width = "0%";
  if (cur) {
    cur.textContent = "";
    cur.title = "";
  }
  ov.classList.remove("hidden");
}

function hideMigrateOverlay() {
  const ov = $("#migrateOverlay");
  if (ov) ov.classList.add("hidden");
}

function updateMigrateProgress(payload) {
  const p = payload || {};
  const done = Number(p.done) || 0;
  const total = Number(p.total) || 0;
  const name = p.name || "";
  const count = $("#migrateCount");
  const cur = $("#migrateCurrent");
  const fill = $("#migrateProgressFill");
  if (count) {
    count.textContent = name
      ? t("migrateProgressName", done, total, name)
      : t("migrateProgress", done, total);
  }
  if (fill) {
    const pct = total > 0 ? Math.max(0, Math.min(100, Math.round((done / total) * 100))) : 0;
    fill.style.width = `${pct}%`;
  }
  if (cur) {
    cur.textContent = name;
    cur.title = name;
  }
}

function migrateDoneText(mig, showFiles) {
  const moved = Number(mig && mig.moved) || 0;
  const skipped = Number(mig && mig.skipped) || 0;
  const failed = Number(mig && mig.failed) || 0;
  if (!moved && !skipped && !failed) return t("snapDirMigrateNone");
  const parts = [];
  if (moved) parts.push(t("snapDirMigrated", moved));
  if (skipped) parts.push(t("snapDirMigrateSkipped", skipped));
  if (failed) {
    parts.push(t("snapDirMigrateFailed", failed));
    if (showFiles) {
      const errors = Array.isArray(mig && mig.errors) ? mig.errors : [];
      const names = errors
        .filter((e) => String(e).includes(":"))
        .slice(0, 5)
        .map((e) => String(e).split(":")[0].trim())
        .filter(Boolean);
      if (names.length) {
        let listed = t("snapDirMigrateNameJoin", names);
        if (failed > names.length) {
          listed += " " + t("snapDirMigrateMore", failed - names.length);
        }
        parts.push(t("snapDirMigrateFailedFiles", listed));
      }
    }
  }
  return t("snapDirMigrateSummary", parts, failed > 0);
}

function toastMigrateDone(mig, showFiles) {
  const failed = Number(mig && mig.failed) || 0;
  toast(migrateDoneText(mig, showFiles), failed > 0);
}

/** 把快照迁移结果写在设置页快照目录下方，供设置保存失败时查看。 */
function renderSnapDirMigrateNote(mig, dest) {
  const el = $("#snapDirMigrateLine");
  if (!el) return;
  const moved = Number(mig && mig.moved) || 0;
  const skipped = Number(mig && mig.skipped) || 0;
  const failed = Number(mig && mig.failed) || 0;
  if (!moved && !skipped && !failed) {
    el.textContent = "";
    el.classList.add("hidden");
    return;
  }
  const target = String(dest || "").trim() || t("snapDir");
  const parts = [];
  if (moved) parts.push(t("snapDirNoteMoved", moved, target));
  if (skipped) parts.push(t("snapDirNoteSkipped", skipped));
  if (failed) parts.push(t("snapDirNoteFailed", failed));
  el.textContent = failed
    ? t("snapDirNoteSummaryFailed", parts, target)
    : t("snapDirNoteSummaryDone", parts, target);
  el.classList.remove("hidden");
}

/**
 * 等待后端 ``settings-applied`` 事件（apply_settings 已改为后台线程）。
 * 返回 ``{ promise, cancel }``；cancel 可在未启动成功时拆掉监听。
 */
function waitSettingsApplied(timeoutMs) {
  const ms = timeoutMs == null ? 120000 : timeoutMs;
  let settled = false;
  let finish = null;
  const promise = new Promise((resolve) => {
    const timer = setTimeout(() => {
      finish({ ok: false, error: t("settingsApplyTimeout") });
    }, ms);
    const onEvent = function (event, payload) {
      if (event === "settings-applied") finish(payload);
    };
    finish = (payload) => {
      if (settled) return;
      settled = true;
      if (window.wsmcEvents) window.wsmcEvents.off(onEvent);
      clearTimeout(timer);
      resolve(payload || {});
    };
    if (window.wsmcEvents) window.wsmcEvents.on(onEvent);
  });
  return {
    promise,
    cancel: (payload) => {
      if (finish) finish(payload || { ok: false, cancelled: true });
    },
  };
}

/**
 * 点「完成」：把草稿一次性提交给后端，再关面板。
 * 关闭（✕ / Esc）不调用本函数 → 草稿丢弃。
 * 目录变更时先关设置、显示迁移进度；后端在后台线程推送进度与终态。
 */
/** 提交内容与当前生效设置是否完全一致。
 *
 * 用来区分「真的改了」与「点完成但一项没动」：后者不该说设置已应用。
 * 快照目录按界面显示的目录比较，因为提交值里的空串表示沿用默认目录，
 * 与当前生效的目录路径形态不同。AI 配置单独提交，不在这里比较。
 */
function _settingsPayloadUnchanged(payload) {
  const cur = state._settings || {};
  const normDir = (p) =>
    String(p || "").replace(/[\\/]+$/, "").toLowerCase();
  const prevDir = normDir(cur.snapshot_dir);
  const draft = _settingsDraft || {};
  const nextDir = normDir(
    draft.snapshot_dir_is_custom
      ? draft.snapshot_dir_display || draft.snapshot_dir
      : draft.snapshot_dir_builtin
  );
  if (prevDir !== nextDir) return false;
  for (const key of Object.keys(payload)) {
    if (key === "snapshot_dir") continue;
    // 按盘参数在提交侧是拼接串、在生效侧是对象，两边取字符串永远不相等；
    // 前端只提交真改过的盘，所以提交串非空本身就意味着有改动
    if (key === "drives") {
      if (String(payload[key] || "").trim() !== "") return false;
      continue;
    }
    const a = payload[key];
    const b = cur[key];
    if (key === "delete_blacklist") {
      if (!_sameDeleteBlacklist(a, b)) return false;
    } else if (key === "ui_colors") {
      const normObj = (o) => {
        if (!o || typeof o !== "object") return "";
        const keys = Object.keys(o).filter((k) => o[k]).sort();
        return keys.map((k) => `${k}:${String(o[k]).toLowerCase()}`).join("|");
      };
      if (normObj(a) !== normObj(b)) return false;
    } else if (key === "ui_presets") {
      if (_uiPresetsSignature(a) !== _uiPresetsSignature(b)) return false;
    } else if (typeof a === "boolean" || typeof b === "boolean") {
      if (!!a !== !!b) return false;
    } else if (typeof a === "number" || typeof b === "number") {
      if (Number(a) !== Number(b)) return false;
    } else if (String(a ?? "") !== String(b ?? "")) {
      return false;
    }
  }
  return true;
}

/** 深拷贝自定义外观预设列表，避免编辑草稿时污染已生效配置。 */
function _cloneUiPresets(list) {
  if (!Array.isArray(list)) return [];
  const out = [];
  for (const item of list) {
    if (!item || typeof item !== "object") continue;
    const cfg = item.config && typeof item.config === "object" ? item.config : {};
    const cols = cfg.ui_colors && typeof cfg.ui_colors === "object" ? Object.assign({}, cfg.ui_colors) : {};
    out.push({
      id: String(item.id || ""),
      name: String(item.name || ""),
      updated_at: Number(item.updated_at) || 0,
      config: Object.assign({}, cfg, { ui_colors: cols }),
    });
  }
  return out;
}

/** 稳定按键排序序列化（用于任意配置对象的确定性比较）。 */
function _stableSerialize(val) {
  if (val === null || val === undefined) return "null";
  if (typeof val !== "object") return JSON.stringify(val);
  if (Array.isArray(val)) {
    return "[" + val.map((item) => _stableSerialize(item)).join(",") + "]";
  }
  const keys = Object.keys(val)
    .filter((k) => val[k] !== undefined)
    .sort();
  return (
    "{" +
    keys
      .map((k) => JSON.stringify(k) + ":" + _stableSerialize(val[k]))
      .join(",") +
    "}"
  );
}

/** 生成外观预设列表规范化签名（忽略 updated_at，专注内容、名称与顺序变更）。 */
function _uiPresetsSignature(list) {
  const extractor =
    window.WsmcAppearancePanel &&
    typeof window.WsmcAppearancePanel.extractAppearanceConfig === "function"
      ? window.WsmcAppearancePanel.extractAppearanceConfig
      : null;
  return _cloneUiPresets(list)
    .map((p) => {
      const rawCfg = p.config && typeof p.config === "object" ? p.config : {};
      const extracted = extractor ? extractor(rawCfg) : {};
      const merged = Object.assign({}, rawCfg, extracted);
      const rawCols =
        merged.ui_colors && typeof merged.ui_colors === "object"
          ? merged.ui_colors
          : {};
      const normCols = {};
      for (const k of Object.keys(rawCols).sort()) {
        if (rawCols[k]) normCols[k] = String(rawCols[k]).toLowerCase();
      }
      merged.ui_colors = normCols;
      return _stableSerialize({
        id: p.id,
        name: p.name,
        config: merged,
      });
    })
    .join("\u0003");
}

/** 删除白名单按路径与模式规范化签名，忽略顺序和大小写。 */
function _deleteBlacklistSignature(items) {
  const out = [];
  for (const it of Array.isArray(items) ? items : []) {
    if (!it || typeof it !== "object") continue;
    out.push(
      String(it.path || "").trim().toLowerCase() +
        "\u0000" +
        String(it.mode || "prefix").trim().toLowerCase()
    );
  }
  return out.sort().join("\u0001");
}

/** 删除白名单按路径与模式规范化后比较，忽略顺序和大小写。 */
function _sameDeleteBlacklist(a, b) {
  return _deleteBlacklistSignature(a) === _deleteBlacklistSignature(b);
}

let _settingsApplying = false;

async function applySettingsAndClose() {
  if (_settingsApplying) return;
  _settingsApplying = true;
  try {
    await _applySettingsAndCloseInner();
  } finally {
    _settingsApplying = false;
  }
}

async function _applySettingsAndCloseInner() {
  if (!_settingsDraft) {
    closeSettings();
    return;
  }
  renderSnapDirMigrateNote(null);
  // 从表单再读一遍，防止漏绑 change
  const compressChk = $("#compressChk");
  const mftChk = $("#mftChk");
  const searchMemIdxChk = $("#searchMemIdxChk");
  const rememberWinSizeChk = $("#rememberWinSizeChk");
  const trayKeepAliveChk = $("#trayKeepAliveChk");
  const cliAutoApproveDangerChk = $("#cliAutoApproveDangerChk");
  const aiGuiAllowDangerChk = $("#aiGuiAllowDangerChk");
  const safetyRiskPromptChk = $("#safetyRiskPromptChk");
  const cliConfirmTimeoutInput = $("#cliConfirmTimeoutInput");
  const tempCleanupChk = $("#tempCleanupChk");
  const autoCheckUpdateChk = $("#autoCheckUpdateChk");
  const logSanitizeChk = $("#logSanitizeChk");
  const logLevelSel = $("#logLevelSel");
  const devToolsChk = $("#devToolsChk");
  const uiParentStyleChk = $("#uiParentStyleChk");
  const uiHoverOutlineChk = $("#uiHoverOutlineChk");
  const payload = {
    // 扫描线程数不再单独暴露，未设过目录遍历线程数的盘仍以它作默认值
    scan_workers: Number(_settingsDraft.scan_workers) || 1,
    mft_procs: Number(_settingsDraft.mft_procs) || 0,
    compress_snapshots: compressChk ? !!compressChk.checked : _settingsDraft.compress_snapshots,
    use_mft: mftChk ? !!mftChk.checked : _settingsDraft.use_mft,
    search_memory_index: searchMemIdxChk
      ? !!searchMemIdxChk.checked
      : (_settingsDraft.search_memory_index !== false),
    remember_window_size: rememberWinSizeChk
      ? !!rememberWinSizeChk.checked
      : (_settingsDraft.remember_window_size !== false),
    close_action: (() => {
      const el = document.querySelector('input[name="closeActionSetting"]:checked');
      return el ? _normalizeCloseAction(el.value) : _normalizeCloseAction(_settingsDraft.close_action);
    })(),
    tray_keep_alive: trayKeepAliveChk
      ? !!trayKeepAliveChk.checked
      : (_settingsDraft.tray_keep_alive === true),
    path_picker_mode: (() => {
      const el = document.querySelector('input[name="pathPickerModeSetting"]:checked');
      return el ? _normalizePathPickerMode(el.value) : _normalizePathPickerMode(_settingsDraft.path_picker_mode);
    })(),
    cli_auto_approve_danger: cliAutoApproveDangerChk
      ? !!cliAutoApproveDangerChk.checked
      : (_settingsDraft.cli_auto_approve_danger === true),
    ai_gui_allow_danger: aiGuiAllowDangerChk
      ? !!aiGuiAllowDangerChk.checked
      : (_settingsDraft.ai_gui_allow_danger === true),
    safety_risk_prompt: safetyRiskPromptChk
      ? !!safetyRiskPromptChk.checked
      : (_settingsDraft.safety_risk_prompt !== false),
    cli_confirm_timeout: cliConfirmTimeoutInput
      ? _normalizeCliConfirmTimeout(cliConfirmTimeoutInput.value)
      : _normalizeCliConfirmTimeout(_settingsDraft.cli_confirm_timeout),
    temp_cleanup: tempCleanupChk
      ? !!tempCleanupChk.checked
      : (_settingsDraft.temp_cleanup !== false),
    auto_check_updates: autoCheckUpdateChk
      ? !!autoCheckUpdateChk.checked
      : (_settingsDraft.auto_check_updates !== false),
    log_sanitize: logSanitizeChk
      ? !!logSanitizeChk.checked
      : (_settingsDraft.log_sanitize !== false),
    log_level: logLevelSel
      ? _normalizeLogLevel(logLevelSel.value)
      : _normalizeLogLevel(_settingsDraft.log_level),
    dev_tools: devToolsChk ? !!devToolsChk.checked : _settingsDraft.dev_tools === true,
    theme: $("#uiThemeSel")
      ? _normalizeUiTheme($("#uiThemeSel").value)
      : _normalizeUiTheme(_settingsDraft.theme),
    ui_version: $("#uiVersionSel")
      ? ($("#uiVersionSel").value === "v1" ? "v1" : "v2")
      : (_settingsDraft.ui_version || "v2"),
    ui_custom_titlebar: $("#uiCustomTitlebarChk")
      ? !!$("#uiCustomTitlebarChk").checked
      : (_settingsDraft.ui_custom_titlebar !== false),
    ui_tree_style: $("#uiTreeStyleSel")
      ? _normalizeUiTreeStyle($("#uiTreeStyleSel").value)
      : _normalizeUiTreeStyle(_settingsDraft.ui_tree_style),
    ui_tree_anim: String(_settingsDraft.ui_tree_anim || "accordion"),
    ui_reduce_motion: !!_settingsDraft.ui_reduce_motion,
    ui_anim_speed: $("#uiAnimSpeedRange")
      ? (Number($("#uiAnimSpeedRange").value) || 1.0)
      : (Number(_settingsDraft.ui_anim_speed) || 1.0),
    ui_colors: Object.assign({}, (_settingsDraft && _settingsDraft.ui_colors) || {}),
    ui_presets: _cloneUiPresets(_settingsDraft && _settingsDraft.ui_presets),
    ui_parent_row_bg: $("#uiParentBgChk")
      ? !!$("#uiParentBgChk").checked
      : (_settingsDraft.ui_parent_row_bg === true),
    size_source: (() => {
      const el = document.querySelector('input[name="sizeSource"]:checked');
      return el ? el.value : _normalizeSizeSource(_settingsDraft.size_source);
    })(),
    ui_parent_row_dim: $("#uiParentDimChk")
      ? !!$("#uiParentDimChk").checked
      : (_settingsDraft.ui_parent_row_dim === true),
    ui_hover_group_outline: uiHoverOutlineChk
      ? !!uiHoverOutlineChk.checked
      : (_settingsDraft.ui_hover_group_outline === true),
    ui_hover_group_min: $("#uiHoverGroupMin")
      ? _normalizeHoverGroupMin($("#uiHoverGroupMin").value)
      : _normalizeHoverGroupMin(_settingsDraft.ui_hover_group_min),
    ui_tree_guide: $("#uiTreeGuideChk")
      ? !!$("#uiTreeGuideChk").checked
      : _settingsDraft.ui_tree_guide !== false,
    ui_parent_sep: $("#uiParentSepChk")
      ? !!$("#uiParentSepChk").checked
      : _settingsDraft.ui_parent_sep === true,
    ui_multiselect_exit_after_add: $("#uiMultiselectExitChk")
      ? !!$("#uiMultiselectExitChk").checked
      : _settingsDraft.ui_multiselect_exit_after_add !== false,
    ui_multiselect_double_esc: $("#uiMultiselectDoubleEscChk")
      ? !!$("#uiMultiselectDoubleEscChk").checked
      : _settingsDraft.ui_multiselect_double_esc !== false,
    ui_toast_info_base: $("#uiToastInfoBase")
      ? _normalizeToastSeconds($("#uiToastInfoBase").value, 2, 20)
      : _normalizeToastSeconds(_settingsDraft.ui_toast_info_base, 2, 20),
    ui_toast_info_max: $("#uiToastInfoMax")
      ? _normalizeToastSeconds($("#uiToastInfoMax").value, 20, 60)
      : _normalizeToastSeconds(_settingsDraft.ui_toast_info_max, 20, 60),
    ui_toast_warn_base: $("#uiToastWarnBase")
      ? _normalizeToastSeconds($("#uiToastWarnBase").value, 5, 30)
      : _normalizeToastSeconds(_settingsDraft.ui_toast_warn_base, 5, 30),
    ui_toast_warn_max: $("#uiToastWarnMax")
      ? _normalizeToastSeconds($("#uiToastWarnMax").value, 30, 120)
      : _normalizeToastSeconds(_settingsDraft.ui_toast_warn_max, 30, 120),
    snapshot_dir: _settingsDraft.snapshot_dir_is_custom
      ? (_settingsDraft.snapshot_dir || "")
      : "",
    delete_blacklist: Array.isArray(_settingsDraft.delete_blacklist)
      ? _settingsDraft.delete_blacklist
      : [],
  };
  // 按盘参数只下发真改过的盘；没改过或还忙不过来时不下发这个键，
  // 后端就不会动已存的按盘参数
  const drivesPayload = _perfDrivesPayload();
  if (drivesPayload !== null) payload.drives = drivesPayload;
  // 本次新测出结果才捎上，没测过就不带，避免干扰「设置有没有改动」的判断
  const testsPayload = _perfTestsPayload();
  if (JSON.stringify(testsPayload) !== _perfTestsBase) {
    payload.perf_tests = testsPayload;
  }
  payload.ui_toast_info_max = Math.max(payload.ui_toast_info_max, payload.ui_toast_info_base);
  payload.ui_toast_warn_max = Math.max(payload.ui_toast_warn_max, payload.ui_toast_warn_base);

  // 是否可能触发迁移：草稿目录与当前生效目录不同
  const prevDir =
    (state._settings && state._settings.snapshot_dir) || "";
  const draftDir = _settingsDraft.snapshot_dir_is_custom
    ? (_settingsDraft.snapshot_dir_display || _settingsDraft.snapshot_dir || "")
    : (_settingsDraft.snapshot_dir_builtin || "");
  const maybeMigrate =
    draftDir &&
    prevDir &&
    draftDir.replace(/[\\/]+$/, "").toLowerCase() !==
      prevDir.replace(/[\\/]+$/, "").toLowerCase();

  const prevSizeSource = _normalizeSizeSource(
    (state._settings && state._settings.size_source) || "actual"
  );
  const runningUiVersion = "v2";
  const prevUiVersion = String((state._settings && state._settings.ui_version) || runningUiVersion).toLowerCase();
  const nextUiVersion = String(payload.ui_version || "v2").toLowerCase();
  const uiVersionChanged = nextUiVersion !== prevUiVersion || nextUiVersion !== runningUiVersion;

  // 提交前先比一遍：与当前生效设置没有差异时，提示语换成「没有改动」
  const unchanged = _settingsPayloadUnchanged(payload);

  // 开机自动启动与其他设置一致：在点「完成」时才统一提交注册或注销
  const autoStartChk = $("#autoStartChk");
  const desiredAutoStart = autoStartChk ? !!autoStartChk.checked : _autoStartDraftEnabled;
  const autoStartChanged = !!(
    autoStartChk &&
    !autoStartChk.disabled &&
    _autoStartLoaded &&
    desiredAutoStart !== _autoStartInitialEnabled
  );

  const doneBtn = $("#settingsDoneBtn");
  if (autoStartChanged) {
    if (desiredAutoStart) {
      if (!_lastAutoStartStatus) {
        await refreshAutoStartUi({ preserveChecked: true });
      }
      const registered = await openTaskConfirmDialog(false);
      if (!registered) return;
    } else {
      if (doneBtn) doneBtn.disabled = true;
      const removed = await removeAutoStartTask();
      if (!removed) {
        if (doneBtn) doneBtn.disabled = false;
        return;
      }
    }
    if (unchanged && !maybeMigrate && !uiVersionChanged) {
      if (doneBtn) doneBtn.disabled = false;
      closeSettings();
      return;
    }
  }

  if (doneBtn) doneBtn.disabled = true;

  // 先关设置页，避免阻塞感；需要迁移时立刻出进度遮罩
  closeSettings();
  if (maybeMigrate) showMigrateOverlay();

  // 先挂监听再 kick，避免极快完成时丢事件
  const waiter = waitSettingsApplied();
  let kick;
  try {
    kick = await state.api.apply_settings(payload);
  } catch (e) {
    waiter.cancel();
    hideMigrateOverlay();
    if (doneBtn) doneBtn.disabled = false;
    toast(String(e), true);
    return;
  }
  if (kick && kick.error) {
    waiter.cancel();
    hideMigrateOverlay();
    if (doneBtn) doneBtn.disabled = false;
    toast(kick.error, true);
    return;
  }
  if (!(kick && kick.started)) {
    // 旧同步实现兼容：kick 本身就是结果
    waiter.cancel();
    hideMigrateOverlay();
    if (doneBtn) doneBtn.disabled = false;
    state._settings = Object.assign(state._settings || {}, kick || {});
    if (Object.prototype.hasOwnProperty.call(payload, "search_memory_index")) {
      state.searchMemoryIndex = !!payload.search_memory_index;
    } else if (kick && Object.prototype.hasOwnProperty.call(kick, "search_memory_index")) {
      state.searchMemoryIndex = kick.search_memory_index !== false;
    }
    if (!uiVersionChanged) {
      applyUiSettingFlags(state._settings);
      if (state._settings && state._settings.theme) {
        applyThemeValue(state._settings.theme);
        applyThemeButton(false);
      }
    } else {
      try { localStorage.setItem("wsmc_ui_version", nextUiVersion); } catch (_) {}
    }
    applyToastTiming(state._settings);
    syncScheduleDaemonHint();
    if (typeof refreshDirWatchExitBanner === "function") refreshDirWatchExitBanner();
    toast(t(unchanged ? "settingsUnchanged" : "settingsApplied"));
    if (payload.use_mft && state._settings && !state._settings.is_admin) {
      toastWarn(t("mftNeedAdmin"));
    }
    if (kick && kick.snapshot_dir_changed) {
      toastMigrateDone(kick.migrate || {});
      loadSnapshots();
    }
    await _rerunAfterSettingsApplied(prevSizeSource);
    if (uiVersionChanged) {
      await _restartForUiVersionSwitch(nextUiVersion);
    }
    return;
  }

  const res = await waiter.promise;
  if (doneBtn) doneBtn.disabled = false;
  hideMigrateOverlay();

  if (!res || res.cancelled) return;
  if (res.ok === false || res.error) {
    const msg = res.error || t("settingsApplyFailed");
    const mig = res.migrate || {};
    const moved = Number(mig.moved) || 0;
    const skipped = Number(mig.skipped) || 0;
    const failed = Number(mig.failed) || 0;
    if (moved || skipped || failed) {
      renderSnapDirMigrateNote(mig, draftDir);
      await openSettings("general");
      if (_settingsDraft) {
        _settingsDraft.snapshot_dir = draftDir || payload.snapshot_dir || "";
        _settingsDraft.snapshot_dir_display = draftDir;
        _settingsDraft.snapshot_dir_is_custom = !!payload.snapshot_dir;
        updateSnapDirLine(_settingsDraft);
      }
    }
    toast(msg, true);
    return;
  }

  state._settings = Object.assign(state._settings || {}, res || {});
  if (Object.prototype.hasOwnProperty.call(payload, "search_memory_index")) {
    state.searchMemoryIndex = !!payload.search_memory_index;
  } else if (Object.prototype.hasOwnProperty.call(res || {}, "search_memory_index")) {
    state.searchMemoryIndex = res.search_memory_index !== false;
  }
  if (!uiVersionChanged) {
    applyUiSettingFlags(state._settings);
    if (state._settings && state._settings.theme) {
      applyThemeValue(state._settings.theme);
      applyThemeButton(false);
    }
    if (state.api && typeof state.api.sync_window_chrome === "function" && state._settings) {
      state.api.sync_window_chrome({
        theme: state._settings.theme,
        lang: state._settings.lang,
        custom_titlebar:
          (state._settings.ui_version || "v2") === "v2" &&
          state._settings.ui_custom_titlebar !== false,
      }).catch(() => {});
    }
  } else {
    try { localStorage.setItem("wsmc_ui_version", nextUiVersion); } catch (_) {}
  }
  applyToastTiming(state._settings);
  syncScheduleDaemonHint();
  if (typeof refreshDirWatchExitBanner === "function") refreshDirWatchExitBanner();
  const dirChanged = !!(res && res.snapshot_dir_changed);
  const mig = (res && res.migrate) || {};

  toast(t(unchanged && !dirChanged ? "settingsUnchanged" : "settingsApplied"));
  if (payload.use_mft && state._settings && !state._settings.is_admin) {
    toastWarn(t("mftNeedAdmin"));
  }
  if (dirChanged) {
    toastMigrateDone(mig, true);
    loadSnapshots();
  }
  await _rerunAfterSettingsApplied(prevSizeSource);
  if (uiVersionChanged) {
    await _restartForUiVersionSwitch(nextUiVersion);
  }
}

async function _restartForUiVersionSwitch(targetVer) {
  const isZh = typeof LANG === "string" ? LANG !== "en" : true;
  toast(
    isZh
      ? (targetVer === "v1" ? "已切换至经典旧版界面，正在重启应用…" : "已切换至新版界面，正在重启应用…")
      : (targetVer === "v1" ? "Switched to Classic UI. Restarting..." : "Switched to Modern UI. Restarting...")
  );
  setTimeout(async () => {
    try {
      if (state.api && typeof state.api.restart_app === "function") {
        const r = await state.api.restart_app();
        if (r && r.error) toast(r.error, true);
        return;
      }
    } catch (_) {}
    location.replace(targetVer === "v1" ? "/" : "/v2/index.html");
  }, 260);
}

/**
 * 设置保存后重新拉一次当前视图。
 *
 * 取数口径变了，后端下次取数会换一个会话，不重画的话会出现顶部还是
 * 旧口径、新展开的子节点已经是新口径的半屏混合状态。
 */
async function _rerunAfterSettingsApplied(prevSource) {
  const now = _normalizeSizeSource(
    (state._settings && state._settings.size_source) || "actual"
  );
  if (now === prevSource) return;
  // 侧栏卡片上的数字也跟口径走，它不依赖是否已打开对比，所以先无条件重画。
  // 纯 DOM 重绘，不读盘。
  if (typeof renderSnapshotList === "function") {
    try {
      renderSnapshotList();
    } catch (e) {}
  }
  if (!state.compared || !state.oldPath || !state.newPath) return;
  // 重画会重置筛选与搜索，但用户只是换了取数口径，不是换了快照对。
  // 筛选条件本身与口径无关（例如「只看变大」），先存下来、画完再放回。
  const savedFilter = {
    filter: state.filter,
    filterTime: state.filterTime,
    filterTimeDays: state.filterTimeDays,
    filterDeltaOp: state.filterDeltaOp,
    filterDeltaVal: state.filterDeltaVal,
    filterDeltaUnit: state.filterDeltaUnit,
  };
  // 搜索框内容也要留：重画会把它清空并收起，用户只是换了口径，
  // 不该丢掉刚输入的关键词。只填回内容，不自动重发查询。
  const searchInput = $("#treeSearchInput");
  const searchWrap = $("#treeSearchWrap");
  const savedQuery = searchInput ? searchInput.value : "";
  const searchWasOpen = !!(
    searchWrap && searchWrap.classList.contains("is-open")
  );
  try {
    if (state.oldPath === state.newPath) {
      await browseSnapshot(state.oldPath);
    } else {
      await doCompare();
    }
    Object.assign(state, savedFilter);
    if (state.filter !== "all" && typeof applyFilterToTree === "function") {
      applyFilterToTree();
    }
    if (savedQuery) {
      const input = $("#treeSearchInput");
      if (input) input.value = savedQuery;
      if (searchWasOpen && searchWrap) searchWrap.classList.add("is-open");
      if (typeof syncTreeSearchChrome === "function") syncTreeSearchChrome();
    }
  } catch (e) {
    // 重画失败不影响设置已保存这一事实，静默保留旧画面
  }
}

/**
 * 恢复默认设置：二次确认后删 settings.yaml，内存与 UI 回内置默认。
 * 不删除快照文件；语言回到系统冷启动判定。
 */
async function resetSettingsToDefaults() {
  const ok = await showConfirmDialog({
    title: t("resetSettings"),
    message: t("resetSettingsConfirm"),
    okText: t("resetSettingsBtn"),
    danger: true,
  });
  if (!ok) return;
  const prevSource = _normalizeSizeSource(
    (state._settings && state._settings.size_source) || "actual"
  );
  let res;
  try {
    res = await state.api.reset_settings();
  } catch (e) {
    toast(String(e), true);
    return;
  }
  if (!res || res.error) {
    toast((res && res.error) || t("resetSettingsFailed"), true);
    return;
  }
  state._settings = Object.assign(state._settings || {}, res || {});
  state.searchMemoryIndex = res.search_memory_index !== false;
  // 主题 / 语言与后端对齐
  applyThemeValue(res.theme);
  applyUiSettingFlags(res);
  applyToastTiming(res);
  if (typeof renderSnapshotList === "function") {
    try {
      renderSnapshotList();
    } catch (_) {}
  }
  const lang = res.lang === "zh" || res.lang === "en" ? res.lang : "en";
  // setLang 会 syncBackend；后端已是默认，值相同不写盘
  if (lang !== LANG) setLang(lang);
  else {
    applyStaticI18n();
    applyThemeButton(true);
  }
  // 刷新设置草稿（若面板仍开着）
  _settingsDraft = {
    scan_workers: Number(res.scan_workers) || 1,
    compress_snapshots: !!res.compress_snapshots,
    use_mft: !!res.use_mft,
    search_memory_index: res.search_memory_index !== false,
    temp_cleanup: res.temp_cleanup !== false,
    auto_check_updates: res.auto_check_updates !== false,
    remember_window_size: res.remember_window_size !== false,
    close_action: _normalizeCloseAction(res.close_action),
    tray_keep_alive: res.tray_keep_alive === true,
    path_picker_mode: _normalizePathPickerMode(res.path_picker_mode),
    cli_auto_approve_danger: res.cli_auto_approve_danger === true,
    ai_gui_allow_danger: res.ai_gui_allow_danger === true,
    safety_risk_prompt: res.safety_risk_prompt !== false,
    cli_confirm_timeout: _normalizeCliConfirmTimeout(res.cli_confirm_timeout),
    log_sanitize: res.log_sanitize !== false,
    log_level: _normalizeLogLevel(res.log_level),
    dev_tools: !!res.dev_tools,
    snapshot_dir: "",
    snapshot_dir_display: res.snapshot_dir || res.snapshot_dir_builtin || "",
    snapshot_dir_builtin: res.snapshot_dir_builtin || "",
    snapshot_dir_is_custom: false,
    settings_path: res.settings_path || "",
    mft_platform_ok: res.mft_platform_ok !== false,
    is_admin: !!res.is_admin,
    cpu_count: res.cpu_count,
    delete_blacklist: _normalizeBlacklistDraft(res.delete_blacklist),
    default_delete_blacklist: _normalizeBlacklistDraft(
      res.default_delete_blacklist || (state._settings && state._settings.default_delete_blacklist)
    ),
    theme: _normalizeUiTheme(res.theme),
    size_source: _normalizeSizeSource(res.size_source),
    ui_version: res.ui_version === "v1" ? "v1" : "v2",
    ui_custom_titlebar: res.ui_custom_titlebar !== false,
    ui_tree_style: _normalizeUiTreeStyle(res.ui_tree_style),
    ui_tree_anim: String(res.ui_tree_anim || "accordion"),
    ui_reduce_motion: !!res.ui_reduce_motion,
    ui_anim_speed: Number.isFinite(Number(res.ui_anim_speed)) ? Number(res.ui_anim_speed) : 1.0,
    ui_colors: res.ui_colors && typeof res.ui_colors === "object" ? Object.assign({}, res.ui_colors) : {},
    ui_presets: _cloneUiPresets(res.ui_presets),
    ui_parent_row_bg: res.ui_parent_row_bg === true,
    ui_parent_row_dim: res.ui_parent_row_dim === true,
    ui_hover_group_outline: res.ui_hover_group_outline === true,
    ui_hover_group_min: _normalizeHoverGroupMin(res.ui_hover_group_min),
    ui_tree_guide: res.ui_tree_guide !== false,
    ui_parent_sep: res.ui_parent_sep === true,
    ui_toast_info_base: _normalizeToastSeconds(res.ui_toast_info_base, 2, 20),
    ui_toast_info_max: _normalizeToastSeconds(res.ui_toast_info_max, 20, 60),
    ui_toast_warn_base: _normalizeToastSeconds(res.ui_toast_warn_base, 5, 30),
    ui_toast_warn_max: _normalizeToastSeconds(res.ui_toast_warn_max, 30, 120),
  };
  fillSettingsFormFromDraft();
  updateSettingsWarnings(res);
  _settingsTouched = false;
  _settingsFormSnapshot = _formFingerprint();
  toast(t("resetSettingsDone"));
  // 恢复默认也会把口径改回实际占用，与保存设置走同一套重画判断
  await _rerunAfterSettingsApplied(prevSource);
}

function _normalizeCloseAction(v) {
  const s = String(v || "").trim().toLowerCase();
  return s === "tray" || s === "exit" ? s : "ask";
}

function _normalizePathPickerMode(v) {
  return String(v || "").trim().toLowerCase() === "native" ? "native" : "builtin";
}

function _countEnabledSchedules() {
  return Array.isArray(_scheduleRules)
    ? _scheduleRules.filter((r) => r && r.enabled).length
    : 0;
}

function _countEnabledDirWatch() {
  if (typeof getDirWatchEnabledCount === "function") {
    return Number(getDirWatchEnabledCount() || 0);
  }
  return 0;
}

function _syncCloseActionSettingWarn() {
  const el = $("#closeActionSettingWarn");
  if (!el) return;
  const checked = document.querySelector('input[name="closeActionSetting"]:checked');
  const val = checked
    ? _normalizeCloseAction(checked.value)
    : _normalizeCloseAction(
        _settingsDraft
          ? _settingsDraft.close_action
          : state && state._settings
            ? state._settings.close_action
            : "ask"
      );
  if (val !== "exit") {
    el.classList.add("hidden");
    el.classList.remove("is-warn");
    el.textContent = "";
    return;
  }
  const schedCnt = _countEnabledSchedules();
  const dwCnt = _countEnabledDirWatch();
  if (schedCnt > 0 || dwCnt > 0) {
    el.textContent = t("closeActionExitWarnActive", schedCnt, dwCnt);
    el.classList.add("is-warn");
  } else {
    el.textContent = t("closeActionExitHint");
    el.classList.remove("is-warn");
  }
  el.classList.remove("hidden");
}

async function switchCloseActionToTray(btn) {
  if (!state.api || typeof state.api.apply_settings !== "function") return;
  if (btn) btn.disabled = true;
  const waiter = typeof waitSettingsApplied === "function" ? waitSettingsApplied(15000) : null;
  try {
    const kick = await state.api.apply_settings({ close_action: "tray" });
    if (kick && kick.error) {
      if (waiter) waiter.cancel();
      if (typeof _isDirWatchOpen === "function" && _isDirWatchOpen() && typeof _showDirWatchNotice === "function") {
        _showDirWatchNotice(kick.error, true);
      } else {
        toast(kick.error, true);
      }
      return;
    }
    let finalRes = kick;
    if (kick && kick.started && waiter) {
      finalRes = await waiter.promise;
    } else if (waiter) {
      waiter.cancel();
    }
    if (!finalRes || finalRes.cancelled || finalRes.ok === false || finalRes.error) {
      const errMsg = (finalRes && finalRes.error) || t("settingsApplyFailed");
      if (typeof _isDirWatchOpen === "function" && _isDirWatchOpen() && typeof _showDirWatchNotice === "function") {
        _showDirWatchNotice(errMsg, true);
      } else {
        toast(errMsg, true);
      }
      return;
    }
    state._settings = Object.assign(state._settings || {}, finalRes, { close_action: "tray" });
    if (_settingsDraft) _settingsDraft.close_action = "tray";
    for (const el of document.querySelectorAll('input[name="closeActionSetting"]')) {
      el.checked = el.value === "tray";
    }
    _syncCloseActionSettingWarn();
    syncScheduleDaemonHint();
    if (typeof refreshDirWatchExitBanner === "function") refreshDirWatchExitBanner();
    if (typeof _isDirWatchOpen === "function" && _isDirWatchOpen() && typeof _showDirWatchNotice === "function") {
      _showDirWatchNotice(t("switchedToTrayDone"), false);
    } else {
      toast(t("switchedToTrayDone"));
    }
  } catch (e) {
    if (waiter) waiter.cancel();
    toast(String(e), true);
  } finally {
    if (btn) btn.disabled = false;
  }
}

function _syncCloseChoiceScheduleWarn() {
  const item = $("#closeChoiceExitItem");
  const desc = $("#closeChoiceExitDesc");
  const schedCnt = _countEnabledSchedules();
  const dwCnt = _countEnabledDirWatch();
  const hasActive = schedCnt > 0 || dwCnt > 0;
  if (item) item.classList.toggle("is-warn", hasActive);
  if (desc) {
    desc.textContent = hasActive
      ? t("closeChoiceExitWarnDetail", schedCnt, dwCnt)
      : t("closeChoiceExitDesc");
  }
}

function openCloseChoiceDialog() {
  const ov = $("#closeChoiceOverlay");
  if (!ov) return;
  const radios = document.querySelectorAll('input[name="closeChoiceRadio"]');
  for (const el of radios) {
    el.checked = el.value === "tray";
  }
  const chk = $("#closeChoiceRememberChk");
  if (chk) chk.checked = false;
  _syncCloseChoiceScheduleWarn();
  ov.classList.remove("hidden");
  // 实时同步定时任务与目录监控启用状态，保证退出界面提醒绝对准确
  if (state.api && typeof state.api.list_schedules === "function") {
    state.api
      .list_schedules()
      .then((res) => {
        if (res && Array.isArray(res.rules)) {
          _scheduleRules = res.rules;
          _syncCloseChoiceScheduleWarn();
        }
      })
      .catch(() => {});
  }
  if (typeof loadDirWatchStatus === "function") {
    loadDirWatchStatus()
      .then(() => _syncCloseChoiceScheduleWarn())
      .catch(() => {});
  }
}

function closeCloseChoiceDialog() {
  const ov = $("#closeChoiceOverlay");
  if (ov) ov.classList.add("hidden");
}

async function submitCloseChoiceDialog() {
  const sel = document.querySelector('input[name="closeChoiceRadio"]:checked');
  const action = sel && sel.value === "exit" ? "exit" : "tray";
  const chk = $("#closeChoiceRememberChk");
  const remember = !!(chk && chk.checked);
  closeCloseChoiceDialog();
  if (remember && state.api && typeof state.api.apply_settings === "function") {
    try {
      await state.api.apply_settings({ close_action: action });
      if (state._settings) state._settings.close_action = action;
    } catch (_) {}
  }
  if (state.api && typeof state.api.confirm_close_action === "function") {
    const res = await state.api.confirm_close_action(action, remember);
    if (res && res.code === "BUSY") {
      toastWarn(t("closeExitBusyWarn"));
    } else if (res && res.error) {
      toast(res.error, true);
    }
  }
}

let _lastAutoStartStatus = null;
let _autoStartLoaded = false;
let _autoStartInitialEnabled = false;
let _autoStartDraftEnabled = false;
let _taskConfirmResolver = null;
let _taskConfirmBusy = false;

function _syncAutoStartDriftBanner(checked) {
  const banner = $("#autoStartDriftBanner");
  if (!banner) return;
  const st = _lastAutoStartStatus;
  const show = !!(st && st.installed && st.path_mismatch && checked);
  banner.classList.toggle("hidden", !show);
}

function _applyAutoStartStatus(st, opts) {
  const preserveChecked = !!(opts && opts.preserveChecked);
  _lastAutoStartStatus = st;
  _autoStartLoaded = true;
  const enabled = !!(st.installed && st.enabled);
  _autoStartInitialEnabled = enabled;
  const chk = $("#autoStartChk");
  if (chk) {
    chk.disabled = st.supported === false;
    if (!preserveChecked) {
      chk.checked = enabled;
      _autoStartDraftEnabled = enabled;
    } else {
      _autoStartDraftEnabled = !!chk.checked;
    }
  } else if (!preserveChecked) {
    _autoStartDraftEnabled = enabled;
  }
  _syncAutoStartDriftBanner(_autoStartDraftEnabled);
  if (typeof syncScheduleDaemonHint === "function") syncScheduleDaemonHint();
  if (!preserveChecked) _settingsRefreshSnapshotIfUntouched();
}

async function refreshAutoStartUi(opts) {
  if (!state.api || typeof state.api.get_auto_start_status !== "function") return null;
  let st = null;
  try {
    st = await state.api.get_auto_start_status();
  } catch (_) {
    return null;
  }
  if (!st || st.error) return null;
  _applyAutoStartStatus(st, opts);
  return st;
}

function _resolveTaskConfirm(val) {
  const fn = _taskConfirmResolver;
  _taskConfirmResolver = null;
  if (typeof fn === "function") fn(!!val);
}

function openTaskConfirmDialog(isUpdate) {
  const ov = $("#taskConfirmOverlay");
  if (!ov) return Promise.resolve(false);
  if (_taskConfirmResolver) _resolveTaskConfirm(false);
  const st = _lastAutoStartStatus || {};
  const titleEl = $("#taskConfirmTitle");
  if (titleEl) {
    titleEl.textContent = isUpdate ? t("taskConfirmUpdateTitle") : t("taskConfirmTitle");
  }
  const nameEl = $("#taskConfirmName");
  if (nameEl) nameEl.textContent = st.task_name || "WhoShitsOnMyC_AutoStart";
  const pathEl = $("#taskConfirmPath");
  if (pathEl) pathEl.textContent = st.expected_command || "";
  ov.classList.remove("hidden");
  return new Promise((resolve) => {
    _taskConfirmResolver = resolve;
  });
}

function closeTaskConfirmDialog() {
  if (_taskConfirmBusy) return;
  const ov = $("#taskConfirmOverlay");
  if (ov) ov.classList.add("hidden");
  _resolveTaskConfirm(false);
}

async function confirmRegisterAutoStart() {
  if (_taskConfirmBusy) return;
  _taskConfirmBusy = true;
  const okBtn = $("#taskConfirmOkBtn");
  if (okBtn) okBtn.disabled = true;
  let ok = false;
  try {
    const res = await state.api.register_auto_start();
    const ov = $("#taskConfirmOverlay");
    if (ov) ov.classList.add("hidden");
    if (res && res.ok) {
      ok = true;
      toast(t("autoStartRegistered"));
      if (res.status) {
        _applyAutoStartStatus(res.status);
      } else {
        await refreshAutoStartUi();
      }
    } else {
      toast((res && res.error) || "Register failed", true);
      await refreshAutoStartUi();
    }
  } catch (e) {
    const ov = $("#taskConfirmOverlay");
    if (ov) ov.classList.add("hidden");
    toast(String(e), true);
    await refreshAutoStartUi();
  } finally {
    _taskConfirmBusy = false;
    if (okBtn) okBtn.disabled = false;
    _resolveTaskConfirm(ok);
  }
}

/** 仅修改设置页草稿，点击「完成」后才统一登记或移除任务计划。 */
function handleAutoStartToggle(checked) {
  _autoStartDraftEnabled = !!checked;
  _syncAutoStartDriftBanner(_autoStartDraftEnabled);
  if (typeof syncScheduleDaemonHint === "function") syncScheduleDaemonHint();
}

/** 路径漂移横幅「移除自启」：改为在草稿中关闭开关，点「完成」后注销。 */
function markAutoStartRemovedInDraft() {
  const chk = $("#autoStartChk");
  if (chk) chk.checked = false;
  _autoStartDraftEnabled = false;
  _settingsTouched = true;
  _syncAutoStartDriftBanner(false);
  if (typeof syncScheduleDaemonHint === "function") syncScheduleDaemonHint();
}

/** 路径漂移横幅「更新路径」：弹出显式确认框，确认后更新已登记路径。 */
async function fixAutoStartPath() {
  if (!_lastAutoStartStatus) {
    await refreshAutoStartUi({ preserveChecked: true });
  }
  await openTaskConfirmDialog(true);
}

async function removeAutoStartTask() {
  if (!state.api || typeof state.api.unregister_auto_start !== "function") return false;
  try {
    const res = await state.api.unregister_auto_start();
    if (res && res.ok) {
      toast(t("autoStartRemoved"));
      if (res.status) {
        _applyAutoStartStatus(res.status);
      } else {
        await refreshAutoStartUi();
      }
      return true;
    }
    toast((res && res.error) || "Remove failed", true);
    await refreshAutoStartUi();
    return false;
  } catch (e) {
    toast(String(e), true);
    await refreshAutoStartUi();
    return false;
  }
}

// ---- 阶段二：自动扫描定时任务与触发历史面板管理 ----

let _scheduleRules = [];
let _scheduleRunningRuns = [];
let _scheduleHistory = [];
let _scheduleHistoryTotal = 0;
let _schedActiveTab = "tasks";
let _schedHighlightRunId = 0;
let _schedHistoryReqSeq = 0;
let _schedEditingId = "";
let _schedListRefreshTimer = null;
let _schedRunningTickTimer = null;
let _schedLastReloadAt = 0;
let _schedUiWired = false;
const _schedStoppingRunIds = new Set();

function _getRunningScheduleRuns() {
  if (Array.isArray(_scheduleRunningRuns) && _scheduleRunningRuns.length > 0) {
    return _scheduleRunningRuns;
  }
  if (state && Array.isArray(state._runningScheduleRuns) && state._runningScheduleRuns.length > 0) {
    return state._runningScheduleRuns;
  }
  return Array.isArray(_scheduleRunningRuns) ? _scheduleRunningRuns : [];
}

function _setRunningScheduleRuns(list) {
  const next = Array.isArray(list) ? list.filter((x) => x && typeof x === "object") : [];
  _scheduleRunningRuns = next;
  if (state && typeof state === "object") {
    state._runningScheduleRuns = next;
  }
  const btn = $("#scheduleBtn");
  if (btn) btn.classList.toggle("is-running", next.length > 0);
  return next;
}

function _findRunningRunForTask(taskId) {
  const tid = String(taskId || "").trim();
  if (!tid) return null;
  const runs = _getRunningScheduleRuns();
  return runs.find((r) => r && String(r.task_id || "").trim() === tid) || null;
}

function _schedTriggerTypeLabel(triggerType, triggerKind) {
  const tt = String(triggerType || "").trim().toLowerCase();
  if (tt === "threshold" || tt === "free_below") return t("schedTriggerTypeThreshold");
  if (tt === "interval") return t("schedTriggerTypeInterval");
  if (tt === "daily") return t("schedTriggerTypeDaily");
  if (tt === "weekly") return t("schedTriggerTypeWeekly");
  if (tt === "manual") return t("schedTriggerTypeManual");
  if (tt === "time") return t("schedTriggerTypeTime");
  const tk = String(triggerKind || "").trim().toLowerCase();
  if (tk === "free_below") return t("schedTriggerTypeThreshold");
  if (tk === "manual") return t("schedTriggerTypeManual");
  return t("schedTriggerTypeTime");
}

function _schedHistoryStatusMeta(status) {
  const st = String(status || "").trim().toLowerCase();
  if (st === "running") return { cls: "is-accent", label: t("schedRunStatusRunning") };
  if (st === "ok") return { cls: "is-ok", label: t("schedRunStatusOk") };
  if (st === "cancelled") return { cls: "is-warn", label: t("schedRunStatusCancelled") };
  return { cls: "is-err", label: t("schedRunStatusError") };
}

function _schedRunStopKey(runId, taskId) {
  const rid = Number(runId);
  if (Number.isInteger(rid) && rid > 0) return `run:${rid}`;
  const tid = String(taskId || "").trim();
  return tid ? `task:${tid}` : "all";
}

function _isRunStopping(runId, taskId, phase) {
  if (String(phase || "").toLowerCase() === "cancelling") return true;
  return _schedStoppingRunIds.has(_schedRunStopKey(runId, taskId));
}

function _schedWeekdayText(wd) {
  const keys = ["schedMon", "schedTue", "schedWed", "schedThu", "schedFri", "schedSat", "schedSun"];
  return t(keys[Math.max(0, Math.min(6, Number(wd) || 0))]);
}

function _schedFormatHM(h, m) {
  return `${String(Number(h) || 0).padStart(2, "0")}:${String(Number(m) || 0).padStart(2, "0")}`;
}

function _schedResolveIntervalMinutes(r) {
  const explicit = Number(r && r.interval_minutes);
  if (Number.isFinite(explicit) && explicit > 0) return Math.round(explicit);
  const unit = String((r && r.interval_unit) || "").trim().toLowerCase();
  const val = Number(r && r.interval_value);
  if (Number.isFinite(val) && val > 0) {
    if (unit === "minute") return Math.round(val);
    if (unit === "day") return Math.round(val) * 1440;
    if (unit === "hour") return Math.round(val) * 60;
  }
  const hours = Number((r && r.hours) || 6);
  return Math.max(1, Number.isFinite(hours) ? Math.round(hours) : 6) * 60;
}

/** 读取后端下发的下一次触发毫秒时间戳（单一权威口径，前端不再重复推算）；非定时或停用返回 0。 */
function _computeRuleNextTriggerMs(r) {
  if (!r || !r.enabled || r.kind !== "time") return 0;
  const backendTs = Number(r.next_trigger_at);
  return Number.isFinite(backendTs) && backendTs > 0 ? backendTs * 1000 : 0;
}

/** 格式化剩余触发时长：按最大单位平衡至最多两级，优先使用 Intl.DurationFormat。 */
function _formatScheduleDuration(diffMs) {
  const totalMins = Math.max(1, Math.ceil(diffMs / 60000));
  const days = Math.floor(totalMins / 1440);
  const hours = Math.floor((totalMins % 1440) / 60);
  const minutes = totalMins % 60;
  const parts = {};
  if (days > 0) {
    parts.days = days;
    if (hours > 0) parts.hours = hours;
  } else if (hours > 0) {
    parts.hours = hours;
    if (minutes > 0) parts.minutes = minutes;
  } else {
    parts.minutes = minutes;
  }
  if (typeof Intl !== "undefined" && typeof Intl.DurationFormat === "function") {
    try {
      const loc = LANG === "zh" ? "zh-CN" : "en";
      const style = LANG === "zh" ? "long" : "short";
      return new Intl.DurationFormat(loc, { style }).format(parts);
    } catch (_) {}
  }
  if (LANG === "zh") {
    let out = "";
    if (parts.days) out += `${parts.days}天`;
    if (parts.hours) out += `${parts.hours}小时`;
    if (parts.minutes) out += `${parts.minutes}分钟`;
    return out || "1分钟";
  }
  const segs = [];
  if (parts.days) segs.push(`${parts.days}d`);
  if (parts.hours) segs.push(`${parts.hours}h`);
  if (parts.minutes) segs.push(`${parts.minutes}m`);
  return segs.join(" ") || "1m";
}

function _formatScheduleNextText(nextMs, nowMs) {
  if (!(nextMs > 0)) return "";
  const diffMs = nextMs - (Number.isFinite(nowMs) ? nowMs : Date.now());
  if (diffMs <= 0) return t("schedNextSoon");
  if (diffMs < 60000) return t("schedNextUnderMin");
  return t("schedNextIn", _formatScheduleDuration(diffMs));
}

function _isSchedulePaneVisible() {
  const ov = $("#scheduleOverlay");
  return !!(ov && !ov.classList.contains("hidden"));
}

function _syncScheduleTabCounts() {
  const tasksCnt = $("#schedTasksCount");
  if (tasksCnt) {
    const n = Array.isArray(_scheduleRules) ? _scheduleRules.length : 0;
    tasksCnt.textContent = n > 0 ? String(n) : "";
  }
  const histCnt = $("#schedHistoryCount");
  if (histCnt) {
    const m = Math.max(
      Number(_scheduleHistoryTotal || 0),
      Array.isArray(_scheduleHistory) ? _scheduleHistory.length : 0
    );
    histCnt.textContent = m > 0 ? String(m) : "";
  }
}

function _syncScheduleFootSummary() {
  const summary = $("#schedSummary");
  if (!summary) return;
  if (_schedActiveTab === "history") {
    const total = Math.max(
      Number(_scheduleHistoryTotal || 0),
      Array.isArray(_scheduleHistory) ? _scheduleHistory.length : 0
    );
    summary.textContent = t("schedHistorySummary", total);
  } else {
    const rules = Array.isArray(_scheduleRules) ? _scheduleRules : [];
    const enabledCount = rules.filter((r) => r && r.enabled).length;
    summary.textContent = t("schedSummary", enabledCount, rules.length);
  }
}

function switchScheduleTab(tab, opts) {
  const next = tab === "history" ? "history" : "tasks";
  _schedActiveTab = next;
  const tabTasks = $("#schedTabTasks");
  const tabHist = $("#schedTabHistory");
  const paneTasks = $("#schedPaneTasks");
  const paneHist = $("#schedPaneHistory");
  if (tabTasks) {
    const on = next === "tasks";
    tabTasks.classList.toggle("active", on);
    tabTasks.setAttribute("aria-selected", on ? "true" : "false");
    tabTasks.tabIndex = on ? 0 : -1;
  }
  if (tabHist) {
    const on = next === "history";
    tabHist.classList.toggle("active", on);
    tabHist.setAttribute("aria-selected", on ? "true" : "false");
    tabHist.tabIndex = on ? 0 : -1;
  }
  if (paneTasks) paneTasks.classList.toggle("hidden", next !== "tasks");
  if (paneHist) paneHist.classList.toggle("hidden", next !== "history");

  const tabsBar = document.querySelector("#scheduleOverlay .sched-tabs");
  const activeBtn = next === "history" ? tabHist : tabTasks;
  const activePane = next === "history" ? paneHist : paneTasks;
  if (tabsBar && activeBtn && typeof syncTabInk === "function") {
    syncTabInk(tabsBar, activeBtn, activePane);
  }

  const addBtn = $("#schedAddBtn");
  if (addBtn) addBtn.classList.toggle("hidden", next !== "tasks");

  if (next === "history") {
    closeScheduleForm();
    if (!opts || opts.reload !== false) {
      loadScheduleHistory();
    } else {
      renderScheduleHistory({ scrollHighlight: false });
    }
  } else {
    _schedHighlightRunId = 0;
  }
  _syncScheduleFootSummary();
}

function wireSchedulePanelUi() {
  if (_schedUiWired) return;
  const ov = $("#scheduleOverlay");
  if (!ov) return;
  _schedUiWired = true;

  const tabTasks = $("#schedTabTasks");
  const tabHist = $("#schedTabHistory");
  const tabList = [tabTasks, tabHist].filter(Boolean);
  tabList.forEach((btn, idx) => {
    btn.addEventListener("click", () => {
      switchScheduleTab(btn.getAttribute("data-sched-tab") || "tasks");
    });
    btn.addEventListener("keydown", (e) => {
      let nextIdx = -1;
      if (e.key === "ArrowRight") nextIdx = (idx + 1) % tabList.length;
      else if (e.key === "ArrowLeft") nextIdx = (idx - 1 + tabList.length) % tabList.length;
      else if (e.key === "Home") nextIdx = 0;
      else if (e.key === "End") nextIdx = tabList.length - 1;
      if (nextIdx >= 0) {
        e.preventDefault();
        const target = tabList[nextIdx];
        if (target) {
          target.focus();
          switchScheduleTab(target.getAttribute("data-sched-tab") || "tasks");
        }
      }
    });
  });

  const histRefreshBtn = $("#schedHistoryRefreshBtn");
  if (histRefreshBtn) {
    histRefreshBtn.addEventListener("click", () => {
      loadScheduleHistory();
      loadSchedules();
    });
  }
  const histClearBtn = $("#schedHistoryClearBtn");
  if (histClearBtn) {
    histClearBtn.addEventListener("click", () => clearScheduleHistory());
  }
}

async function openScheduleDialog(opts) {
  const ov = $("#scheduleOverlay");
  if (!ov) return;
  wireSchedulePanelUi();
  closeScheduleForm();
  // 收起可能展开的帮助面板
  ov.querySelectorAll(".settings-help-panel").forEach((p) => p.classList.add("hidden"));
  ov.querySelectorAll(".settings-q.open").forEach((b) => b.classList.remove("open"));

  const targetTab = opts && opts.tab === "history" ? "history" : "tasks";
  const highlightRunId = opts && Number(opts.highlightRunId) > 0 ? Number(opts.highlightRunId) : 0;
  if (highlightRunId > 0) {
    _schedHighlightRunId = highlightRunId;
  } else if (targetTab !== "history") {
    _schedHighlightRunId = 0;
  }

  ov.classList.remove("hidden");
  switchScheduleTab(targetTab, { reload: false });

  if (state.api && typeof state.api.get_settings === "function") {
    try {
      const latest = await state.api.get_settings();
      if (latest && typeof latest === "object") {
        state._settings = Object.assign(state._settings || {}, latest);
      }
    } catch (_) { /* 读取失败时退回已有缓存 */ }
  }
  await refreshAutoStartUi();
  await Promise.all([
    loadSchedules(),
    loadScheduleHistory({
      silent: targetTab !== "history",
      highlightRunId: targetTab === "history" ? highlightRunId : 0,
    }),
  ]);
  syncScheduleDaemonHint();
  _refreshScheduleCountdowns();
  _syncScheduleCountdownTimer();
  _syncScheduleRunningTimer();
}

async function openScheduleHistory(highlightRunId) {
  const rid = Number(highlightRunId);
  const validId = Number.isInteger(rid) && rid > 0 ? rid : 0;
  await openScheduleDialog({ tab: "history", highlightRunId: validId });
}

function closeScheduleDialog() {
  const ov = $("#scheduleOverlay");
  if (ov) {
    ov.classList.add("hidden");
    ov.querySelectorAll(".settings-help-panel").forEach((p) => p.classList.add("hidden"));
    ov.querySelectorAll(".settings-q.open").forEach((b) => b.classList.remove("open"));
  }
  _schedHighlightRunId = 0;
  closeScheduleForm();
  _stopScheduleCountdownTimer();
  _stopScheduleRunningTimer();
}

function _stopScheduleCountdownTimer() {
  if (_schedListRefreshTimer) {
    clearInterval(_schedListRefreshTimer);
    _schedListRefreshTimer = null;
  }
}

function _stopScheduleRunningTimer() {
  if (_schedRunningTickTimer) {
    clearInterval(_schedRunningTickTimer);
    _schedRunningTickTimer = null;
  }
}

function _syncScheduleRunningTimer() {
  const hasRunning = _getRunningScheduleRuns().length > 0;
  if (_isSchedulePaneVisible() && hasRunning) {
    if (!_schedRunningTickTimer) {
      _schedRunningTickTimer = setInterval(() => {
        if (!_isSchedulePaneVisible()) {
          _stopScheduleRunningTimer();
          return;
        }
        if (_getRunningScheduleRuns().length === 0) {
          _stopScheduleRunningTimer();
          return;
        }
        renderSchedules();
        if (_schedActiveTab === "history") {
          renderScheduleHistory({ scrollHighlight: false });
        }
      }, 2000);
    }
  } else {
    _stopScheduleRunningTimer();
  }
}

function _refreshScheduleCountdowns() {
  const list = $("#schedList");
  if (!list) return;
  const nowMs = Date.now();
  let needReload = false;
  list.querySelectorAll(".sched-next[data-next-ms]").forEach((el) => {
    const nextMs = Number(el.getAttribute("data-next-ms"));
    if (!(nextMs > 0)) return;
    el.textContent = _formatScheduleNextText(nextMs, nowMs);
    if (nowMs >= nextMs) needReload = true;
  });
  if (needReload && nowMs - _schedLastReloadAt >= 10000) {
    _schedLastReloadAt = nowMs;
    loadSchedules();
  }
}

function _syncScheduleCountdownTimer() {
  const hasActiveTime =
    Array.isArray(_scheduleRules) &&
    _scheduleRules.some((r) => r && r.enabled && r.kind === "time");
  if (_isSchedulePaneVisible() && hasActiveTime) {
    if (!_schedListRefreshTimer) {
      _schedListRefreshTimer = setInterval(_refreshScheduleCountdowns, 15000);
    }
  } else {
    _stopScheduleCountdownTimer();
  }
}

function _schedRuleDesc(r) {
  if (r.kind === "free_below") {
    return t("schedDescFreeBelow", r.threshold_gb);
  }
  if (r.mode === "interval") {
    const unit = r.interval_unit || "hour";
    const val = r.interval_value || r.hours || 6;
    return t("schedDescInterval", val, unit);
  }
  const hm = _schedFormatHM(r.hour, r.minute);
  if (r.mode === "weekly") {
    return t("schedDescWeekly", _schedWeekdayText(r.weekday), hm);
  }
  return t("schedDescDaily", hm);
}

function syncScheduleIntervalRange() {
  const unitSel = $("#schedUnitSel");
  const valInput = $("#schedHoursInput");
  if (!unitSel || !valInput) return;
  const unit = unitSel.value || "hour";
  const bounds = unit === "minute" ? [5, 1440] : (unit === "day" ? [1, 365] : [1, 168]);
  valInput.min = String(bounds[0]);
  valInput.max = String(bounds[1]);
}

function syncScheduleFormUi() {
  const checked = document.querySelector('input[name="schedKindRadio"]:checked');
  const kind = checked ? checked.value : "time";
  const timeOpts = $("#schedTimeOpts");
  const belowOpts = $("#schedBelowOpts");
  if (timeOpts) timeOpts.classList.toggle("hidden", kind !== "time");
  if (belowOpts) belowOpts.classList.toggle("hidden", kind !== "free_below");
  const modeSel = $("#schedModeSel");
  const mode = modeSel ? modeSel.value : "daily";
  const ivBox = $("#schedIntervalBox");
  const wkBox = $("#schedWeeklyBox");
  const ckBox = $("#schedClockBox");
  if (ivBox) ivBox.classList.toggle("hidden", mode !== "interval");
  if (wkBox) wkBox.classList.toggle("hidden", mode !== "weekly");
  if (ckBox) ckBox.classList.toggle("hidden", mode === "interval");
  syncScheduleIntervalRange();
  if (typeof syncAllAutoSegThumbs === "function") {
    syncAllAutoSegThumbs($("#schedForm"));
  }
}

function showScheduleFormError(msg) {
  const el = $("#schedFormErr");
  if (!el) return;
  const text = String(msg || "").trim();
  el.textContent = text;
  el.classList.toggle("hidden", !text);
}

function openScheduleForm(rule) {
  if (_schedActiveTab !== "tasks") {
    switchScheduleTab("tasks", { reload: false });
  }
  const form = $("#schedForm");
  if (!form) return;
  _schedEditingId = rule && rule.id ? String(rule.id) : "";
  const formTitle = $("#schedFormTitle");
  if (formTitle) {
    formTitle.textContent = t(_schedEditingId ? "schedFormTitleEdit" : "schedFormTitleAdd");
  }
  const rootInput = $("#schedRootInput");
  if (rootInput) rootInput.value = (rule && rule.root) || "C:\\";
  const kind = (rule && rule.kind) || "time";
  for (const el of document.querySelectorAll('input[name="schedKindRadio"]')) {
    el.checked = el.value === kind;
  }
  const modeSel = $("#schedModeSel");
  if (modeSel) modeSel.value = (rule && rule.mode) || "daily";
  const unitSel = $("#schedUnitSel");
  if (unitSel) unitSel.value = (rule && rule.interval_unit) || "hour";
  const hrsInput = $("#schedHoursInput");
  if (hrsInput) hrsInput.value = String((rule && (rule.interval_value || rule.hours)) || 6);
  const wdSel = $("#schedWeekdaySel");
  if (wdSel) wdSel.value = String((rule && rule.weekday != null) ? rule.weekday : 0);
  const timeInput = $("#schedTimeInput");
  if (timeInput) {
    timeInput.value = _schedFormatHM(
      rule && rule.hour != null ? rule.hour : 3,
      rule && rule.minute != null ? rule.minute : 0
    );
  }
  const thInput = $("#schedThresholdInput");
  if (thInput) thInput.value = String((rule && rule.threshold_gb) || 10);
  showScheduleFormError("");
  syncScheduleFormUi();
  const empty = $("#schedEmpty");
  if (empty) empty.classList.add("hidden");
  form.classList.remove("hidden");
  if (typeof form.scrollIntoView === "function") {
    form.scrollIntoView({ block: "nearest" });
  }
}

function closeScheduleForm() {
  const form = $("#schedForm");
  if (form) form.classList.add("hidden");
  _schedEditingId = "";
  showScheduleFormError("");
  const empty = $("#schedEmpty");
  const rules = Array.isArray(_scheduleRules) ? _scheduleRules : [];
  if (empty) empty.classList.toggle("hidden", rules.length > 0);
}

function syncScheduleDaemonHint() {
  const rules = Array.isArray(_scheduleRules) ? _scheduleRules : [];
  const enabledCount = rules.filter((r) => r && r.enabled).length;
  const hasEnabled = enabledCount > 0;
  const autoOn = !!(
    _lastAutoStartStatus &&
    _lastAutoStartStatus.installed &&
    _lastAutoStartStatus.enabled
  );
  const closeAct = _normalizeCloseAction(
    state && state._settings ? state._settings.close_action : "ask"
  );
  const exitOnClose = closeAct === "exit";
  const missingAuto = hasEnabled && !autoOn;

  const pill = $("#schedStatusPill");
  const pillText = $("#schedStatusPillText");
  if (pill && pillText) {
    pill.classList.toggle("is-warn", exitOnClose);
    pill.classList.toggle("is-ok", !exitOnClose);
    pillText.textContent = t(exitOnClose ? "schedStatusWarn" : "schedStatusOk");
    pill.title = t(exitOnClose ? "schedDaemonWarnExit" : "schedDaemonHintOk");
  }

  const banner = $("#schedWarnBanner");
  const bannerText = $("#schedDaemonHint");
  const switchBtn = $("#schedSwitchTrayBtn");
  if (banner && bannerText) {
    let msg = "";
    if (exitOnClose && missingAuto) {
      msg = t("schedDaemonWarnExitNoAuto");
    } else if (exitOnClose) {
      msg = t("schedDaemonWarnExit");
    } else if (missingAuto) {
      msg = t("schedDaemonWarnNoAuto");
    }
    bannerText.textContent = msg;
    bannerText.classList.toggle("is-warn", !!msg);
    banner.classList.toggle("hidden", !msg);
    banner.classList.toggle("is-warn", !!msg);
    if (switchBtn) switchBtn.classList.toggle("hidden", !exitOnClose);
  }

  _syncScheduleFootSummary();
  _syncCloseActionSettingWarn();
}

async function stopScheduleRun(runId, taskId) {
  if (!state.api || typeof state.api.cancel_schedule_run !== "function") return;
  const rid = Number(runId);
  const validRunId = Number.isInteger(rid) && rid > 0 ? rid : null;
  const tid = String(taskId || "").trim() || null;
  const stopKey = _schedRunStopKey(validRunId, tid);
  if (_schedStoppingRunIds.has(stopKey)) return;
  _schedStoppingRunIds.add(stopKey);
  renderSchedules();
  if (_schedActiveTab === "history") renderScheduleHistory();
  try {
    const res = await state.api.cancel_schedule_run(validRunId, tid);
    if (res && res.error) {
      toast(t("schedStopFailed", res.error), true);
      return;
    }
    if (res && Array.isArray(res.running_runs)) {
      _setRunningScheduleRuns(res.running_runs);
    }
    if (res && (res.cancelled || res.matched)) {
      toast(t("schedStopSuccess"));
    } else {
      toastWarn(t("schedStopNoneRunning"));
    }
    await Promise.all([
      loadSchedules(),
      loadScheduleHistory({ silent: true }),
    ]);
  } catch (e) {
    toast(t("schedStopFailed", String(e)), true);
  } finally {
    _schedStoppingRunIds.delete(stopKey);
    if (_isSchedulePaneVisible()) {
      renderSchedules();
      if (_schedActiveTab === "history") renderScheduleHistory();
      _syncScheduleRunningTimer();
    }
  }
}

function _renderOrphanRunningRuns(matchedTaskIds) {
  const box = $("#schedOrphanRunningBox");
  if (!box) return;
  const runs = _getRunningScheduleRuns().filter(
    (r) => r && !matchedTaskIds.has(String(r.task_id || "").trim())
  );
  box.innerHTML = "";
  if (!runs.length) {
    box.classList.add("hidden");
    return;
  }
  box.classList.remove("hidden");
  for (const run of runs) {
    const row = document.createElement("div");
    row.className = "sched-running-bar";
    const info = document.createElement("div");
    info.className = "sched-running-bar-info";

    const badge = document.createElement("span");
    badge.className = "panel-tag is-accent";
    const runId = Number(run.run_id) || 0;
    badge.textContent = runId > 0
      ? `${t("schedRunningBadge")} · ${t("snapAutoRunTag", runId)}`
      : t("schedRunningBadge");
    info.appendChild(badge);

    if (run.path) {
      const pEl = document.createElement("span");
      pEl.className = "sched-running-path";
      pEl.textContent = run.path;
      pEl.title = run.path;
      info.appendChild(pEl);
    }
    const reason = String(run.reason || run.trigger_detail || "").trim();
    if (reason) {
      const rEl = document.createElement("span");
      rEl.className = "sched-running-reason";
      rEl.textContent = reason;
      info.appendChild(rEl);
    }
    row.appendChild(info);

    const stopBtn = document.createElement("button");
    stopBtn.type = "button";
    stopBtn.className = "btn-ghost compact sched-stop-btn";
    const stopping = _isRunStopping(run.run_id, run.task_id, run.phase);
    stopBtn.disabled = stopping;
    stopBtn.textContent = t(stopping ? "schedStoppingBtn" : "schedStopScanBtn");
    stopBtn.onclick = () => stopScheduleRun(run.run_id, run.task_id);
    row.appendChild(stopBtn);
    box.appendChild(row);
  }
}

function renderSchedules() {
  const list = $("#schedList");
  const empty = $("#schedEmpty");
  const form = $("#schedForm");
  if (!list) return;
  list.innerHTML = "";
  const rules = Array.isArray(_scheduleRules) ? _scheduleRules : [];
  const formOpen = !!(form && !form.classList.contains("hidden"));
  if (empty) empty.classList.toggle("hidden", rules.length > 0 || formOpen);
  list.classList.toggle("hidden", rules.length === 0);
  syncScheduleDaemonHint();
  _syncScheduleTabCounts();

  const nowMs = Date.now();
  const matchedTaskIds = new Set();

  for (const r of rules) {
    const run = _findRunningRunForTask(r.id);
    if (run) matchedTaskIds.add(String(r.id || "").trim());

    const item = document.createElement("div");
    item.className =
      "panel-row sched-item" +
      (r.enabled ? "" : " is-off") +
      (run ? " is-running" : "");

    const kindText = r.kind === "free_below" ? t("schedTagFreeBelow") : t("schedTagTime");
    const runId = run ? Number(run.run_id) || 0 : 0;
    const runningBadgeHtml = run
      ? `<span class="panel-tag is-accent">${escapeHtml(
          runId > 0
            ? `${t("schedRunningBadge")} · ${t("snapAutoRunTag", runId)}`
            : t("schedRunningBadge")
        )}</span>`
      : "";

    const metaParts = [`<span>${escapeHtml(_schedRuleDesc(r))}</span>`];
    if (run) {
      const reason = String(run.reason || run.trigger_detail || "").trim();
      if (reason && reason !== _schedRuleDesc(r)) {
        metaParts.push(`<span class="panel-meta-sep">·</span><span>${escapeHtml(reason)}</span>`);
      }
      if (run.started_at > 0) {
        const sec = Math.max(0, Date.now() / 1000 - Number(run.started_at));
        const elTxt = fmtElapsed(sec);
        if (elTxt) {
          metaParts.push(`<span class="panel-meta-sep">·</span><span>${escapeHtml(t("schedHistoryElapsedLabel"))} ${escapeHtml(elTxt)}</span>`);
        }
      }
    } else if (!r.enabled) {
      metaParts.push(`<span class="panel-meta-sep">·</span><span>${escapeHtml(t("schedMetaDisabled"))}</span>`);
    } else if (r.kind === "time") {
      const nextMs = _computeRuleNextTriggerMs(r);
      const nextText = _formatScheduleNextText(nextMs, nowMs);
      const nextTitle = nextMs > 0 ? t("schedNextExactTitle", fmtTime(nextMs / 1000)) : "";
      if (nextText) {
        metaParts.push(
          `<span class="panel-meta-sep">·</span><span class="sched-next" data-sched-id="${escapeHtml(r.id || "")}" data-next-ms="${Math.round(nextMs)}" title="${escapeHtml(nextTitle)}">${escapeHtml(nextText)}</span>`
        );
      }
      if (r.last_triggered_at > 0) {
        metaParts.push(`<span class="panel-meta-sep">·</span><span>${escapeHtml(t("schedMetaLast", fmtTime(r.last_triggered_at)))}</span>`);
      }
    } else {
      const metaText =
        r.last_triggered_at > 0
          ? t("schedMetaLast", fmtTime(r.last_triggered_at))
          : t("schedMetaWaiting");
      metaParts.push(`<span class="panel-meta-sep">·</span><span>${escapeHtml(metaText)}</span>`);
    }

    const stopping = run ? _isRunStopping(run.run_id, r.id, run.phase) : false;
    const stopBtnHtml = run
      ? `<button class="btn-ghost compact sched-stop-btn" type="button"${stopping ? " disabled" : ""}>${escapeHtml(t(stopping ? "schedStoppingBtn" : "schedStopScanBtn"))}</button>`
      : "";

    item.innerHTML = `
      <input type="checkbox" class="panel-row-chk sched-toggle-chk" ${r.enabled ? "checked" : ""} aria-label="enable" />
      <div class="panel-row-main">
        <div class="panel-row-top">
          <span class="panel-row-title" title="${escapeHtml(r.root || "")}">${escapeHtml(r.root || "")}</span>
          <span class="panel-tag is-subtle">${escapeHtml(kindText)}</span>
          ${runningBadgeHtml}
        </div>
        <div class="panel-row-sub">${metaParts.join("")}</div>
      </div>
      <div class="panel-row-acts">
        ${stopBtnHtml}
        <button class="btn-ghost compact sched-edit-btn" type="button">${escapeHtml(t("schedEditBtn"))}</button>
        <button class="btn-ghost compact sched-del-btn" type="button">${escapeHtml(t("schedDeleteBtn"))}</button>
      </div>`;
    const chk = item.querySelector(".sched-toggle-chk");
    if (chk) {
      chk.onchange = async () => {
        const res = await state.api.toggle_schedule(r.id, chk.checked);
        if (res && res.error) {
          toast(res.error, true);
          await loadSchedules();
        } else if (res && Array.isArray(res.rules)) {
          _scheduleRules = res.rules;
          if (Array.isArray(res.running_runs)) _setRunningScheduleRuns(res.running_runs);
          renderSchedules();
        }
      };
    }
    const stopBtn = item.querySelector(".sched-stop-btn");
    if (stopBtn && run) {
      stopBtn.onclick = () => stopScheduleRun(run.run_id, r.id);
    }
    const editBtn = item.querySelector(".sched-edit-btn");
    if (editBtn) editBtn.onclick = () => openScheduleForm(r);
    const delBtn = item.querySelector(".sched-del-btn");
    if (delBtn) {
      delBtn.onclick = async () => {
        const res = await state.api.delete_schedule(r.id);
        if (res && res.error) {
          toast(res.error, true);
          return;
        }
        if (res && Array.isArray(res.rules)) _scheduleRules = res.rules;
        else _scheduleRules = _scheduleRules.filter((x) => x.id !== r.id);
        if (res && Array.isArray(res.running_runs)) _setRunningScheduleRuns(res.running_runs);
        if (_schedEditingId === r.id) closeScheduleForm();
        renderSchedules();
        toast(t("schedDeleted"));
      };
    }
    list.appendChild(item);
  }
  _renderOrphanRunningRuns(matchedTaskIds);
  _syncScheduleCountdownTimer();
  _syncScheduleRunningTimer();
}

function _revealAndFlashSnapshotFromHistory(snap, fallbackPath) {
  const same = typeof sameWinPath === "function" ? sameWinPath : (a, b) => a === b;
  const targetPath = (snap && snap.path) || fallbackPath;
  if (!targetPath) return;
  const folder = String((snap && snap.folder) || "");
  if (
    state &&
    state.folderCollapsed &&
    typeof isFolderCollapsed === "function" &&
    isFolderCollapsed(folder)
  ) {
    state.folderCollapsed[folder] = false;
  }
  if (typeof flashSnapshot === "function") {
    flashSnapshot(targetPath, 2600);
  } else if (typeof renderSnapshotList === "function") {
    renderSnapshotList();
  }
  requestAnimationFrame(() => {
    const list = $("#snapshotList");
    if (!list) return;
    const targetEl = Array.from(list.querySelectorAll(".snap[data-path]")).find(
      (el) => el.dataset && same(el.dataset.path, targetPath)
    );
    if (!targetEl) return;
    const reduced = typeof isMotionReduced === "function" && isMotionReduced();
    try {
      targetEl.scrollIntoView({
        block: "center",
        behavior: reduced ? "auto" : "smooth",
      });
    } catch (_) {
      try { targetEl.scrollIntoView(false); } catch (_2) {}
    }
  });
}

function _locateSnapshotFromHistory(snapPath) {
  if (!snapPath) return;
  closeScheduleDialog();
  const same = typeof sameWinPath === "function" ? sameWinPath : (a, b) => a === b;
  const findSnap = () =>
    (Array.isArray(state.snapshots)
      ? state.snapshots.find((s) => s && s.path && same(s.path, snapPath))
      : null) || null;
  const existing = findSnap();
  if (existing) {
    _revealAndFlashSnapshotFromHistory(existing, snapPath);
    return;
  }
  if (typeof loadSnapshots === "function") {
    loadSnapshots({ quiet: true }).then(() => {
      const found = findSnap();
      if (found) {
        _revealAndFlashSnapshotFromHistory(found, snapPath);
      } else if (state.api && typeof state.api.open_folder === "function") {
        state.api.open_folder(snapPath).catch(() => {});
      }
    });
  }
}

function renderScheduleHistory(opts) {
  const list = $("#schedHistoryList");
  const empty = $("#schedHistoryEmpty");
  const summaryEl = $("#schedHistorySummary");
  const clearBtn = $("#schedHistoryClearBtn");
  if (!list) return;

  const items = Array.isArray(_scheduleHistory) ? _scheduleHistory : [];
  const total = Math.max(Number(_scheduleHistoryTotal || 0), items.length);
  if (summaryEl) summaryEl.textContent = t("schedHistorySummary", total);
  if (clearBtn) clearBtn.disabled = items.length === 0;
  _syncScheduleTabCounts();
  _syncScheduleFootSummary();

  list.innerHTML = "";
  list.classList.toggle("hidden", items.length === 0);
  if (empty) empty.classList.toggle("hidden", items.length > 0);

  const same = typeof sameWinPath === "function" ? sameWinPath : (a, b) => a === b;
  const runningById = new Map();
  for (const r of _getRunningScheduleRuns()) {
    const rid = Number(r && r.run_id);
    if (rid > 0) runningById.set(rid, r);
  }

  let highlightEl = null;
  for (const rec of items) {
    if (!rec || typeof rec !== "object") continue;
    const runId = Number(rec.run_id) || 0;
    const liveRun = runId > 0 ? runningById.get(runId) : null;
    const isRunning = String(rec.status || "").toLowerCase() === "running" || !!liveRun;
    const statusKey = isRunning ? "running" : String(rec.status || "error").toLowerCase();
    const stMeta = _schedHistoryStatusMeta(statusKey);

    const row = document.createElement("article");
    row.className = "sched-hist-item";
    if (runId > 0) row.dataset.runId = String(runId);
    if (_schedHighlightRunId > 0 && runId === _schedHighlightRunId) {
      row.classList.add("is-highlight");
      highlightEl = row;
    }

    // 1) 首行：定时 #N + 扫描路径 + 状态标签 | 右侧时间 (+ 运行中停止按钮)
    const head = document.createElement("div");
    head.className = "sched-hist-head";

    const headLeft = document.createElement("div");
    headLeft.className = "sched-hist-head-left";
    const idTag = document.createElement("span");
    idTag.className = "sched-hist-run-id";
    idTag.textContent = runId > 0 ? t("snapAutoRunTag", runId) : t("snapAutoLegacyTag");
    headLeft.appendChild(idTag);

    const pathEl = document.createElement("span");
    pathEl.className = "sched-hist-path";
    pathEl.textContent = rec.path || "";
    pathEl.title = rec.path || "";
    headLeft.appendChild(pathEl);

    const statusTag = document.createElement("span");
    statusTag.className = `panel-tag ${stMeta.cls}`;
    statusTag.textContent = stMeta.label;
    headLeft.appendChild(statusTag);
    head.appendChild(headLeft);

    const headRight = document.createElement("div");
    headRight.className = "sched-hist-head-right";
    if (rec.started_at > 0) {
      const timeEl = document.createElement("span");
      timeEl.className = "sched-hist-time";
      timeEl.textContent = fmtTime(rec.started_at);
      timeEl.title = fmtAgo(rec.started_at);
      headRight.appendChild(timeEl);
    }
    if (isRunning) {
      const stopBtn = document.createElement("button");
      stopBtn.type = "button";
      stopBtn.className = "btn-ghost compact sched-stop-btn";
      const stopping = _isRunStopping(runId, rec.task_id, liveRun && liveRun.phase);
      stopBtn.disabled = stopping;
      stopBtn.textContent = t(stopping ? "schedStoppingBtn" : "schedStopScanBtn");
      stopBtn.onclick = () => stopScheduleRun(runId, rec.task_id);
      headRight.appendChild(stopBtn);
    }
    head.appendChild(headRight);
    row.appendChild(head);

    // 2) 元信息行：触发类型 · 触发原因详情 · 耗时
    const meta = document.createElement("div");
    meta.className = "sched-hist-meta";
    const typeText = _schedTriggerTypeLabel(rec.trigger_type, rec.trigger_kind);
    const reasonText = String(rec.trigger_detail || rec.reason || "").trim();
    const parts = [typeText];
    if (reasonText && reasonText !== typeText) parts.push(reasonText);

    let elapsedSec = rec.elapsed_s != null ? Number(rec.elapsed_s) : NaN;
    if ((!Number.isFinite(elapsedSec) || elapsedSec < 0) && isRunning && rec.started_at > 0) {
      elapsedSec = Math.max(0, Date.now() / 1000 - Number(rec.started_at));
    }
    if (Number.isFinite(elapsedSec) && elapsedSec >= 0) {
      const elStr = fmtElapsed(elapsedSec);
      if (elStr) parts.push(`${t("schedHistoryElapsedLabel")} ${elStr}`);
    }
    parts.forEach((part, idx) => {
      if (idx > 0) {
        const sep = document.createElement("span");
        sep.className = "panel-meta-sep";
        sep.textContent = "·";
        meta.appendChild(sep);
      }
      const sp = document.createElement("span");
      sp.textContent = part;
      meta.appendChild(sp);
    });
    row.appendChild(meta);

    // 3) 关联快照行
    const snapPath = String(rec.snapshot_path || "").trim();
    if (snapPath) {
      const snapRow = document.createElement("div");
      snapRow.className = "sched-hist-snap-row";
      const inList =
        Array.isArray(state.snapshots) &&
        state.snapshots.some((s) => s && s.path && same(s.path, snapPath));
      const snapAlive = rec.snapshot_exists === true || (rec.snapshot_exists !== false && inList);
      const baseName = snapPath.split(/[\\/]/).pop() || snapPath;
      if (snapAlive) {
        const snapBtn = document.createElement("button");
        snapBtn.type = "button";
        snapBtn.className = "sched-hist-snap-btn";
        snapBtn.textContent = `${t("schedHistorySnapshotLabel")}: ${baseName}`;
        snapBtn.title = `${t("schedHistoryLocateSnapshot")} · ${snapPath}`;
        snapBtn.onclick = () => _locateSnapshotFromHistory(snapPath);
        snapRow.appendChild(snapBtn);
      } else {
        const gone = document.createElement("span");
        gone.className = "sched-hist-snap-deleted";
        gone.textContent = `${t("schedHistorySnapshotLabel")}: ${t("schedHistorySnapshotDeleted")}`;
        gone.title = snapPath;
        snapRow.appendChild(gone);
      }
      row.appendChild(snapRow);
    }

    // 4) 错误信息行
    const errText = String(rec.error || "").trim();
    if (errText) {
      const errEl = document.createElement("div");
      errEl.className = "sched-hist-error";
      errEl.textContent = errText;
      row.appendChild(errEl);
    }

    list.appendChild(row);
  }

  if (
    _schedHighlightRunId > 0 &&
    _schedActiveTab === "history" &&
    _isSchedulePaneVisible() &&
    highlightEl &&
    (!opts || opts.scrollHighlight !== false)
  ) {
    const reduced = typeof isMotionReduced === "function" && isMotionReduced();
    requestAnimationFrame(() => {
      try {
        highlightEl.scrollIntoView({
          block: "center",
          behavior: reduced ? "auto" : "smooth",
        });
      } catch (_) {
        try { highlightEl.scrollIntoView(false); } catch (__) {}
      }
    });
  }
}

async function loadScheduleHistory(opts) {
  const silent = !!(opts && opts.silent);
  const highlightRunId = Number(opts && opts.highlightRunId) || 0;
  if (!state.api || typeof state.api.list_schedule_history !== "function") {
    renderScheduleHistory({ scrollHighlight: highlightRunId > 0 });
    return;
  }
  const reqSeq = ++_schedHistoryReqSeq;
  try {
    const res = await state.api.list_schedule_history(200);
    if (reqSeq !== _schedHistoryReqSeq) return;
    if (res && res.error) {
      if (!silent) toast(String(res.error), true);
      return;
    }
    _scheduleHistory = (res && Array.isArray(res.items)) ? res.items : [];
    _scheduleHistoryTotal = Number.isFinite(Number(res && res.total))
      ? Number(res.total)
      : _scheduleHistory.length;
    if (res && Array.isArray(res.running_runs)) {
      _setRunningScheduleRuns(res.running_runs);
    }
    renderScheduleHistory({ scrollHighlight: highlightRunId > 0 });
    if (
      highlightRunId > 0 &&
      !silent &&
      _schedHighlightRunId === highlightRunId &&
      _schedActiveTab === "history" &&
      _isSchedulePaneVisible()
    ) {
      const hit = _scheduleHistory.some((x) => Number(x && x.run_id) === highlightRunId);
      if (!hit) {
        _schedHighlightRunId = 0;
        toastWarn(t("schedHistoryRunNotFound", highlightRunId));
      }
    }
    if (_isSchedulePaneVisible()) {
      renderSchedules();
      _syncScheduleRunningTimer();
    }
  } catch (e) {
    if (!silent) toast(String(e), true);
  }
}

async function clearScheduleHistory() {
  if (!state.api || typeof state.api.clear_schedule_history !== "function") return;
  const ok = await showConfirmDialog({
    title: t("schedHistoryClearTitle"),
    message: t("schedHistoryClearConfirm"),
    okText: t("schedHistoryClear"),
    danger: true,
  });
  if (!ok) return;
  try {
    const res = await state.api.clear_schedule_history();
    if (res && res.error) {
      toast(String(res.error), true);
      return;
    }
    const cleared = Number(res && res.cleared) || 0;
    _schedHighlightRunId = 0;
    toast(t("schedHistoryCleared", cleared));
    await loadScheduleHistory({ silent: true });
  } catch (e) {
    toast(String(e), true);
  }
}

function refreshSchedulePanelState(event, payload) {
  if (payload && Array.isArray(payload.running_runs)) {
    _setRunningScheduleRuns(payload.running_runs);
  } else if (payload && Array.isArray(payload.running_schedule_runs)) {
    _setRunningScheduleRuns(payload.running_schedule_runs);
  } else if (state && Array.isArray(state._runningScheduleRuns)) {
    _scheduleRunningRuns = state._runningScheduleRuns.slice();
  }
  if (!_isSchedulePaneVisible()) return;
  renderSchedules();
  if (_schedActiveTab === "history") {
    loadScheduleHistory({ silent: true });
  } else {
    loadSchedules();
    loadScheduleHistory({ silent: true });
  }
  _syncScheduleRunningTimer();
}

async function loadSchedules() {
  if (!state.api || typeof state.api.list_schedules !== "function") return;
  try {
    const res = await state.api.list_schedules();
    if (res && Array.isArray(res.running_runs)) {
      _setRunningScheduleRuns(res.running_runs);
    }
    if (res && Array.isArray(res.rules)) {
      _scheduleRules = res.rules;
      renderSchedules();
    }
  } catch (_) {}
}

async function browseScheduleRoot() {
  if (!state.api || typeof state.api.choose_folder !== "function") return;
  const input = $("#schedRootInput");
  const cur = input ? String(input.value || "").trim() : "";
  const res = await state.api.choose_folder(cur ? { initialPath: cur } : {});
  if (res && res.path) {
    if (input) input.value = res.path;
    showScheduleFormError("");
  }
}

async function saveScheduleForm() {
  const root = String(($("#schedRootInput") || {}).value || "").trim();
  const checked = document.querySelector('input[name="schedKindRadio"]:checked');
  const kind = checked ? checked.value : "time";
  const payload = { root, kind };
  if (kind === "time") {
    const mode = ($("#schedModeSel") || {}).value || "daily";
    payload.mode = mode;
    if (mode === "interval") {
      const unit = ($("#schedUnitSel") || {}).value || "hour";
      const rawVal = String(($("#schedHoursInput") || {}).value ?? "").trim();
      const numVal = rawVal === "" ? "" : Number(rawVal);
      payload.interval_unit = unit;
      payload.interval_value = numVal;
      if (unit === "hour") payload.hours = numVal;
    } else {
      const rawTime = String(($("#schedTimeInput") || {}).value || "").trim();
      const hm = rawTime.split(":");
      payload.hour = hm.length >= 2 && hm[0] !== "" ? parseInt(hm[0], 10) : -1;
      payload.minute = hm.length >= 2 && hm[1] !== "" ? parseInt(hm[1], 10) : -1;
      if (mode === "weekly") {
        const rawWd = String(($("#schedWeekdaySel") || {}).value ?? "").trim();
        payload.weekday = rawWd === "" ? -1 : Number(rawWd);
      }
    }
  } else {
    const rawGb = String(($("#schedThresholdInput") || {}).value ?? "").trim();
    payload.threshold_gb = rawGb === "" ? "" : Number(rawGb);
  }

  const res = _schedEditingId
    ? await state.api.update_schedule(_schedEditingId, payload)
    : await state.api.add_schedule(payload);
  if (res && res.error) {
    showScheduleFormError(res.error);
    return;
  }
  if (res && Array.isArray(res.rules)) {
    _scheduleRules = res.rules;
  }
  if (res && Array.isArray(res.running_runs)) {
    _setRunningScheduleRuns(res.running_runs);
  }
  closeScheduleForm();
  renderSchedules();
  toast(t("schedSaved"));
}

if (typeof window !== "undefined") {
  window.openScheduleHistory = openScheduleHistory;
  window.refreshSchedulePanelState = refreshSchedulePanelState;
  window.renderScheduleHistory = renderScheduleHistory;
  window.switchScheduleTab = switchScheduleTab;
  window.stopScheduleRun = stopScheduleRun;
  if (typeof window.wsmcRegisterShellInit === "function") {
    window.wsmcRegisterShellInit(wireSchedulePanelUi);
  }
}
