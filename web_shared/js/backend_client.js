/* 唯一后端本地 HTTP 适配层、全局事件总线与 SSE 客户端 */
"use strict";

// ---- 1. 全局事件发布订阅总线（取代易互相覆盖的 window.__onPyEvent 链） ----

const wsmcEvents = (function createEventBus() {
  const listeners = new Set();
  return {
    on(fn) {
      if (typeof fn === "function") listeners.add(fn);
      return () => listeners.delete(fn);
    },
    off(fn) {
      listeners.delete(fn);
    },
    emit(event, payload) {
      for (const fn of Array.from(listeners)) {
        try {
          fn(event, payload);
        } catch (err) {
          if (typeof console !== "undefined" && console.error) {
            console.error("[wsmcEvents]", event, err);
          }
        }
      }
    },
  };
})();

window.wsmcEvents = wsmcEvents;

// 壳层初始化注册表：让新版等 UI 壳增强模块在 wireEvents() 阶段自主挂载，避免共用层硬编码引用壳模块
const _wsmcShellInits = [];
let _wsmcShellInitsRan = false;
window.wsmcRegisterShellInit = function (fn) {
  if (typeof fn !== "function") return;
  if (_wsmcShellInitsRan) {
    try {
      fn();
    } catch (err) {
      if (typeof console !== "undefined" && console.error) {
        console.error("[wsmcShellInit]", err);
      }
    }
    return;
  }
  _wsmcShellInits.push(fn);
};
window.wsmcRunShellInits = function () {
  _wsmcShellInitsRan = true;
  const fns = _wsmcShellInits.splice(0, _wsmcShellInits.length);
  for (const fn of fns) {
    try {
      fn();
    } catch (err) {
      if (typeof console !== "undefined" && console.error) {
        console.error("[wsmcShellInit]", err);
      }
    }
  }
};

// 兼容仍由窗口本地壳触发的事件（例如自动更新检查红点）
window.__onPyEvent = function (event, payload) {
  wsmcEvents.emit(event, payload);
};

// ---- 2. 全局 SSE 实时推送连接 ----

const _BACKEND_SSE_EVENTS = [
  "state-snapshot",
  "task-started",
  "task-finished",
  "task-failed",
  "task-cancelled",
  "task-idle",
  "scan-progress",
  "scan-done",
  "scan-cancelled",
  "scan-error",
  "schedule-countdown",
  "schedule-run-updated",
  "compare-changed",
  "compare-closed",
  "paths-deleted",
  "migrate-progress",
  "migrate-done",
  "migrate-dir-progress",
  "migrate-dir-ask",
  "migrate-dir-done",
  "migrate-dir-restore-progress",
  "migrate-dir-restore-done",
  "delete-progress",
  "delete-done",
  "delete-history-updated",
  "link-backup-progress",
  "link-backup-done",
  "delete-old-target-done",
  "link-find-done",
  "settings-applied",
  "search-preheat",
  "mft-proc-test-progress",
  "mft-proc-test-done",
  "mft-proc-test-error",
  "mft-proc-test-cancelled",
  "update-available",
  "backend-shutdown",
  "gui-request",
  "gui-stop",
  "gui-done",
  "dir-watch-event",
  "dir-watch-status",
  "open-dir-watch",
];

let _backendEventSource = null;
let _backendEventBaseUrl = "";
let _guiAuthToken = "";

async function initGuiToken(localBridge) {
  const bridge = localBridge || (window.pywebview && window.pywebview.api) || null;
  if (!bridge || typeof bridge.get_gui_token !== "function") return _guiAuthToken;
  try {
    const tok = await Promise.resolve(bridge.get_gui_token());
    if (typeof tok === "string" && tok.trim()) {
      _guiAuthToken = tok.trim();
    }
  } catch (_) {}
  return _guiAuthToken;
}

function disconnectBackendEvents() {
  if (_backendEventSource) {
    try {
      _backendEventSource.close();
    } catch (_) {}
    _backendEventSource = null;
  }
}

function connectBackendEvents(baseUrl) {
  if (typeof EventSource !== "function") return null;
  disconnectBackendEvents();
  const prefix = String(baseUrl || "").replace(/\/+$/, "");
  _backendEventBaseUrl = prefix;
  const tokQuery = _guiAuthToken ? `&token=${encodeURIComponent(_guiAuthToken)}` : "";
  const es = new EventSource(`${prefix}/api/events?client=gui${tokQuery}`);
  _backendEventSource = es;

  for (const name of _BACKEND_SSE_EVENTS) {
    es.addEventListener(name, (ev) => {
      let data = {};
      if (ev && ev.data) {
        try {
          data = JSON.parse(ev.data);
        } catch (_) {
          data = {};
        }
      }
      wsmcEvents.emit(name, data);
    });
  }
  es.addEventListener("backend-shutdown", (ev) => {
    disconnectBackendEvents();
    let reason = "";
    if (ev && ev.data) {
      try {
        const parsed = JSON.parse(ev.data);
        reason = String((parsed && parsed.reason) || "");
      } catch (_) {}
    }
    // GUI 主动重启场景下由 restart_app 自行接管拉起新进程与关窗，避免 SSE 抢跑销毁当前窗口
    if (reason === "restart") return;
    try {
      if (
        window.pywebview &&
        window.pywebview.api &&
        typeof window.pywebview.api.quit_app === "function"
      ) {
        Promise.resolve(window.pywebview.api.quit_app(false)).catch(() => {});
      }
    } catch (_) {}
  });
  return es;
}

function ensureBackendEventsConnected() {
  if (typeof EventSource !== "function") return null;
  const closedState = typeof EventSource.CLOSED === "number" ? EventSource.CLOSED : 2;
  if (!_backendEventSource || _backendEventSource.readyState === closedState) {
    return connectBackendEvents(_backendEventBaseUrl);
  }
  return _backendEventSource;
}

window.initGuiToken = initGuiToken;
window.connectBackendEvents = connectBackendEvents;
window.disconnectBackendEvents = disconnectBackendEvents;
window.ensureBackendEventsConnected = ensureBackendEventsConnected;

// ---- 3. 前端薄适配层：业务调用走 HTTP JSON，纯窗口能力直通本地桥 ----

function createBackendApiProxy(localBridge, options) {
  const bridge = localBridge || {};
  const baseUrl = String((options && options.baseUrl) || "").replace(/\/+$/, "");

  function currentLang() {
    if (typeof LANG === "string" && LANG) return LANG;
    return "zh";
  }

  async function requestJson(path, body) {
    try {
      const headers = {
        "Content-Type": "application/json",
        "X-Wsmc-Source": "gui",
        "X-Wsmc-Lang": currentLang(),
      };
      if (_guiAuthToken) headers["X-Wsmc-Token"] = _guiAuthToken;
      const resp = await fetch(`${baseUrl}${path}`, {
        method: "POST",
        headers,
        body: JSON.stringify(body == null ? {} : body),
      });
      let env = null;
      try {
        env = await resp.json();
      } catch (_) {
        return { error: `HTTP ${resp.status}`, code: "HTTP_ERROR" };
      }
      if (env && env.ok === true) {
        return env.data;
      }
      if (env && env.ok === false && env.error) {
        return {
          error: String(env.error.message || env.error.code || "Request failed"),
          code: String(env.error.code || "ERROR"),
          details: env.error.details || {},
        };
      }
      return env || { error: `HTTP ${resp.status}`, code: "HTTP_ERROR" };
    } catch (err) {
      return {
        error: String((err && err.message) || err || "Network error"),
        code: "NETWORK_ERROR",
      };
    }
  }

  async function requestGet(path) {
    try {
      const headers = {
        "X-Wsmc-Source": "gui",
        "X-Wsmc-Lang": currentLang(),
      };
      if (_guiAuthToken) headers["X-Wsmc-Token"] = _guiAuthToken;
      const resp = await fetch(`${baseUrl}${path}`, {
        method: "GET",
        headers,
      });
      let env = null;
      try {
        env = await resp.json();
      } catch (_) {
        return { error: `HTTP ${resp.status}`, code: "HTTP_ERROR" };
      }
      if (env && env.ok === true) {
        return env.data;
      }
      if (env && env.ok === false && env.error) {
        return {
          error: String(env.error.message || env.error.code || "Request failed"),
          code: String(env.error.code || "ERROR"),
          details: env.error.details || {},
        };
      }
      return env || { error: `HTTP ${resp.status}`, code: "HTTP_ERROR" };
    } catch (err) {
      return {
        error: String((err && err.message) || err || "Network error"),
        code: "NETWORK_ERROR",
      };
    }
  }

  function cmd(action, args) {
    return requestJson(`/api/cmd/${action}`, args || {});
  }

  function syncChrome(opts) {
    if (typeof bridge.sync_window_chrome === "function") {
      try {
        Promise.resolve(bridge.sync_window_chrome(opts || {})).catch(() => {});
      } catch (_) {}
    }
  }

  function callLocal(name, ...args) {
    if (typeof bridge[name] === "function") {
      return Promise.resolve(bridge[name](...args));
    }
    return Promise.resolve({ error: `Local bridge method unavailable: ${name}` });
  }

  const labelFor = (key, fallback) =>
    typeof t === "function" ? t(key) : fallback;

  const shouldUseNativePathPicker = (opts) => {
    if (opts && opts.forceBuiltin === true) return false;
    if (
      typeof window !== "undefined" &&
      window.wsmcAiUi &&
      typeof window.wsmcAiUi.isActing === "function" &&
      window.wsmcAiUi.isActing()
    ) {
      return false;
    }
    const rawMode =
      (typeof state !== "undefined" &&
        state &&
        state._settings &&
        state._settings.path_picker_mode) ||
      "builtin";
    return String(rawMode).trim().toLowerCase() === "native";
  };

  const chooseFolderViaPicker = (opts) => {
    const fallback = () => callLocal("choose_folder");
    if (shouldUseNativePathPicker(opts)) {
      return fallback();
    }
    if (typeof window !== "undefined" && typeof window.openPathPicker === "function") {
      return window.openPathPicker(Object.assign({ mode: "folder", nativeFallback: fallback }, opts || {}));
    }
    return fallback();
  };

  const chooseSnapshotFilesViaPicker = (opts) => {
    const fallback = () => callLocal("choose_snapshot_files");
    if (shouldUseNativePathPicker(opts)) {
      return fallback();
    }
    if (typeof window !== "undefined" && typeof window.openPathPicker === "function") {
      return window.openPathPicker(
        Object.assign(
          { mode: "files", extensions: [".db", ".dbz"], allowMultiple: true, nativeFallback: fallback },
          opts || {}
        )
      );
    }
    return fallback();
  };

  return {
    // ---- 纯窗口本地壳直通与自研路径选择器 ----
    fs_quick_places: () => cmd("fs.quick_places", {}),
    fs_list_dir: (opts) => cmd("fs.list_dir", opts || {}),
    choose_folder_native: () => callLocal("choose_folder"),
    choose_snapshot_files_native: () => callLocal("choose_snapshot_files"),
    choose_folder: (opts) => chooseFolderViaPicker(opts),
    choose_snapshot_files: (opts) => chooseSnapshotFilesViaPicker(opts),
    export_app_log: () => callLocal("export_app_log"),
    open_folder: (path) => callLocal("open_folder", path || ""),
    open_snapshot_dir: () => callLocal("open_snapshot_dir"),
    open_url: (url) => callLocal("open_url", url || ""),
    reveal_path: (root, relPath) => callLocal("reveal_path", root || "", relPath || ""),
    resize_window_for_panel: (open, panelWidth) =>
      callLocal("resize_window_for_panel", !!open, Number(panelWidth) || 0),
    quit_app: (stopBackend, force) =>
      callLocal("quit_app", stopBackend !== false, !!force),
    confirm_close_action: (action, remember) =>
      callLocal("confirm_close_action", action || "tray", !!remember),
    restart_app: () => callLocal("restart_app"),
    check_for_updates: () => callLocal("check_for_updates"),
    sync_window_chrome: (opts) => callLocal("sync_window_chrome", opts || {}),
    window_minimize: () => callLocal("window_minimize"),
    window_toggle_maximize: () => callLocal("window_toggle_maximize"),
    window_close: () => callLocal("window_close"),
    window_start_drag: () => callLocal("window_start_drag"),
    window_is_maximized: () => callLocal("window_is_maximized"),
    set_custom_titlebar: (enabled) => callLocal("set_custom_titlebar", !!enabled),
    set_window_bg_color: (color) => callLocal("set_window_bg_color", color || ""),
    flash_window_taskbar: (count) =>
      callLocal("flash_window_taskbar", count == null ? 3 : Number(count) || 3),
    present_window_for_ai: (count) =>
      callLocal("present_window_for_ai", count == null ? 3 : Number(count) || 3),

    // ---- 拆分复合弹窗：先开路径选择器，再调后端校验或落盘 ----
    async choose_data_folder(opts) {
      const picked = await chooseFolderViaPicker(
        Object.assign({ title: labelFor("pathPickerDataDirTitle", "Choose data folder") }, opts || {})
      );
      if (!picked || picked.error || !picked.path) {
        return picked && picked.error ? picked : { cancelled: true };
      }
      const res = await cmd("settings.switch_data_root", { path: picked.path });
      if (res && res.ok) {
        const s = await cmd("settings.get", {});
        if (s && !s.error) {
          syncChrome({
            theme: s.theme,
            lang: s.lang,
            custom_titlebar: (s.ui_version || "v2") === "v2" && s.ui_custom_titlebar !== false,
          });
        }
      }
      return res;
    },
    async choose_snapshot_dir(opts) {
      const picked = await chooseFolderViaPicker(
        Object.assign({ title: labelFor("pathPickerSnapDirTitle", "Choose snapshot folder") }, opts || {})
      );
      if (!picked || picked.error || !picked.path) {
        return picked && picked.error ? picked : { cancelled: true };
      }
      return cmd("settings.set_snapshot_dir", { path: picked.path });
    },
    async pick_snapshot_dir(opts) {
      const picked = await chooseFolderViaPicker(
        Object.assign({ title: labelFor("pathPickerSnapDirTitle", "Choose snapshot folder") }, opts || {})
      );
      if (!picked || picked.error || !picked.path) {
        return picked && picked.error ? picked : { cancelled: true };
      }
      return cmd("settings.probe_snapshot_dir", { path: picked.path });
    },

    // ---- 快照管理 ----
    list_snapshots: () => cmd("snapshots.list", {}),
    list_snapshot_folders: () => cmd("snapshots.list_folders", {}),
    read_snapshot_infos: (paths) => cmd("snapshots.read_infos", { paths: paths || [] }),
    create_snapshot_folder: (name) => cmd("snapshots.create_folder", { name: name || "" }),
    move_snapshot_to_folder: (path, folder) =>
      cmd("snapshots.move_to_folder", { path: path || "", folder: folder || "" }),
    rename_snapshot_folder: (oldName, newName) =>
      cmd("snapshots.rename_folder", { old_name: oldName || "", new_name: newName || "" }),
    delete_snapshot_folder: (name, force, permanent, moveOut) =>
      cmd("snapshots.delete_folder", {
        name: name || "",
        force: !!force,
        permanent: !!permanent,
        move_out: !!moveOut,
      }),
    delete_snapshot: (path, permanent) =>
      cmd("snapshots.delete", { path: path || "", permanent: !!permanent }),
    set_snapshot_note: (path, note) =>
      cmd("snapshots.set_note", { path: path || "", note: note == null ? "" : String(note) }),
    set_pinned_snapshots: (paths) => cmd("snapshots.set_pinned", { paths: paths || [] }),
    set_snapshot_order: (paths, sortMode) =>
      cmd("snapshots.set_order", { paths: paths || [], sort_mode: sortMode ?? null }),
    set_snapshot_sort: (mode) => cmd("snapshots.set_sort", { mode: mode || "time-desc" }),

    // ---- 扫描与控制 ----
    start_scan: (root, optsOrFollow, noParallel) => {
      const opts =
        optsOrFollow && typeof optsOrFollow === "object"
          ? optsOrFollow
          : { follow_symlinks: !!optsOrFollow, no_parallel: !!noParallel };
      return cmd("scan.start", Object.assign({ root: root || "" }, opts));
    },
    cancel_scan: () => requestJson("/api/control/cancel", {}),

    // ---- 对比、下钻、搜索与删除 ----
    get_backend_status: () => requestGet("/api/status"),
    compare_cache_status: (oldPath, newPath) =>
      cmd("compare.cache_status", { old_path: oldPath || "", new_path: newPath || "" }),
    compare: (oldPath, newPath, needMarks) =>
      cmd("compare.open", {
        old_path: oldPath || "",
        new_path: newPath || "",
        need_marks: !!needMarks,
      }),
    get_children: (oldPath, newPath, parent, needMarks) =>
      cmd("compare.children", {
        old_path: oldPath || "",
        new_path: newPath || "",
        parent: parent || "",
        need_marks: !!needMarks,
      }),
    search_diff: (oldPath, newPath, query, limit, offset, sort, caseSensitive, exact, includeUnchanged) =>
      cmd("compare.search", {
        old_path: oldPath || "",
        new_path: newPath || "",
        query: query || "",
        limit: limit == null ? 50 : limit,
        offset: offset == null ? 0 : offset,
        sort: sort || "delta-desc",
        case_sensitive: !!caseSensitive,
        exact: !!exact,
        include_unchanged: !!includeUnchanged,
      }),
    cancel_search: () => requestJson("/api/control/cancel", {}),
    close_diff_session: () => cmd("compare.close", {}),
    start_search_preheat: (oldPath, newPath) =>
      cmd("compare.start_preheat", { old_path: oldPath || "", new_path: newPath || "" }),
    search_preheat_status: (oldPath, newPath) =>
      cmd("compare.preheat_status", { old_path: oldPath || "", new_path: newPath || "" }),
    check_pending_paths: (items) => cmd("compare.check_pending_paths", { items: items || [] }),
    delete_path: (root, relPath, permanent) =>
      cmd("compare.delete_path", {
        root: root || "",
        rel_path: relPath || "",
        permanent: !!permanent,
      }),
    delete_batch: (root, items, permanent) =>
      cmd("delete.start_batch", {
        root: root || "",
        items: Array.isArray(items) ? items : [],
        permanent: !!permanent,
      }),
    list_delete_history: (opts) => cmd("delete.history", opts || {}),
    clear_delete_history: () => cmd("delete.clear_history", {}),

    // ---- 设置、数据目录与旧数据迁移 ----
    get_safety_status: () => cmd("safety.status", {}),
    ack_safety_risk: (accepted, dontRemind) =>
      cmd("safety.ack", { accepted: !!accepted, dont_remind: !!dontRemind }),
    async get_settings() {
      const res = await cmd("settings.get", {});
      if (res && !res.error) {
        const chrome = {};
        if (typeof res.is_admin === "boolean") chrome.is_admin = res.is_admin;
        if (typeof res.theme === "string" && res.theme) chrome.theme = res.theme;
        chrome.custom_titlebar = (res.ui_version || "v2") === "v2" && res.ui_custom_titlebar !== false;
        if (Object.keys(chrome).length) syncChrome(chrome);
      }
      return res;
    },
    get_storage_status: () => cmd("settings.storage_status", {}),
    get_legacy_data: () => cmd("settings.legacy_data", {}),
    scan_legacy_conflicts: (path) => cmd("settings.scan_legacy_conflicts", { path: path || "" }),
    import_legacy_data: (path, choices) =>
      cmd("settings.import_legacy_data", { path: path || "", choices: choices || {} }),
    set_snapshot_dir: (path) => cmd("settings.set_snapshot_dir", { path: path || "" }),
    reset_snapshot_dir: () => cmd("settings.set_snapshot_dir", { path: "" }),
    report_window_size: (width, height) =>
      cmd("settings.set_window_size", { width: Number(width) || 0, height: Number(height) || 0 }),
    async set_theme(theme) {
      const res = await cmd("settings.set_theme", { theme: theme || "light" });
      if (res && !res.error) syncChrome({ theme: res.theme || theme });
      return res;
    },
    async set_language(lang) {
      const res = await cmd("settings.set_language", { lang: lang || "zh" });
      if (res && !res.error) syncChrome({ lang: res.lang || lang });
      return res;
    },
    set_tool_panel_open: (open, width) =>
      cmd("settings.set_tool_panel", { open: !!open, width: Number(width) || 340 }),
    set_tool_panel_width: (width) =>
      cmd("settings.set_tool_panel_width", { width: Number(width) || 340 }),
    sync_tool_panel_state: (open, width) =>
      cmd("settings.sync_tool_panel_state", { open: !!open, width: Number(width) || 340 }),
    async apply_settings(payload) {
      const p = payload || {};
      const res = await cmd("settings.apply", p);
      if (res && !res.error && !res.migrating) {
        const chrome = {};
        if ("theme" in res) chrome.theme = res.theme;
        else if ("theme" in p) chrome.theme = p.theme;
        if ("lang" in res) chrome.lang = res.lang;
        else if ("lang" in p) chrome.lang = p.lang;
        if ("dev_tools" in p || "open_devtools" in p) {
          chrome.open_devtools = !!("dev_tools" in p ? p.dev_tools : p.open_devtools);
        }
        if ("ui_version" in res || "ui_custom_titlebar" in res) {
          const ver = res.ui_version || "v2";
          const ctb = "ui_custom_titlebar" in res ? !!res.ui_custom_titlebar : true;
          chrome.custom_titlebar = ver === "v2" && ctb;
        }
        if (Object.keys(chrome).length) syncChrome(chrome);
      }
      return res;
    },
    async reset_settings() {
      const res = await cmd("settings.reset", {});
      if (res && !res.error) {
        syncChrome({
          theme: res.theme,
          lang: res.lang,
          custom_titlebar: (res.ui_version || "v2") === "v2" && res.ui_custom_titlebar !== false,
        });
      }
      return res;
    },
    async dismiss_v2_welcome() {
      const res = await cmd("settings.dismiss_v2_welcome", {});
      if (res && !res.error && typeof state === "object" && state && state._settings) {
        state._settings.should_show_v2_welcome = false;
        state._settings.ui_v2_welcome_seen = true;
        if (typeof res.last_app_version === "string") {
          state._settings.last_app_version = res.last_app_version;
        }
      }
      return res;
    },
    async dismiss_ui_feedback() {
      const res = await cmd("settings.dismiss_ui_feedback", {});
      if (res && !res.error && typeof state === "object" && state && state._settings) {
        state._settings.ui_feedback_v1_done = true;
      }
      return res;
    },
    async submit_feedback(payload) {
      const res = await cmd("feedback.submit", payload || {});
      if (res && res.ok && res.ui_feedback_v1_done && typeof state === "object" && state && state._settings) {
        state._settings.ui_feedback_v1_done = true;
      }
      return res;
    },

    // ---- 目录迁移与链接管理 ----
    validate_directory_migration: (source, dest) =>
      cmd("migrate.validate", { source: source || "", dest: dest || "" }),
    validate_directory_remigration: (link, dest) =>
      cmd("migrate.validate_remigrate", { link: link || "", dest: dest || "" }),
    start_directory_migration: (source, dest, backupAction) =>
      cmd("migrate.start", {
        source: source || "",
        dest: dest || "",
        backup_action: backupAction || "keep",
      }),
    cancel_directory_migration: () => requestJson("/api/control/cancel", {}),
    start_directory_remigration: (link, dest, oldTargetAction) =>
      cmd("migrate.remigrate", {
        link: link || "",
        dest: dest || "",
        old_target_action: oldTargetAction || "keep",
      }),
    cancel_directory_remigration: () => requestJson("/api/control/cancel", {}),
    restore_directory_link: (link, permanent) =>
      cmd("migrate.restore", { link: link || "", permanent: !!permanent }),
    cancel_directory_restore: () => requestJson("/api/control/cancel", {}),
    answer_migrate_ask: (askId, action) =>
      requestJson("/api/control/ask-reply", { ask_id: Number(askId) || 0, action: action || "continue" }),
    list_directory_links: () => cmd("links.list", {}),
    list_migration_history: () => cmd("links.history", {}),
    clear_migration_history: () => cmd("migrate.clear_history", {}),
    delete_directory_link: (link) => cmd("migrate.delete_link", { link: link || "" }),
    remove_directory_link_record: (link) => cmd("migrate.remove_record", { link: link || "" }),
    delete_link_backup: (link, permanent) =>
      cmd("migrate.delete_link_backup", { link: link || "", permanent: !!permanent }),
    delete_old_target: (link, permanent) =>
      cmd("migrate.delete_old_target", { link: link || "", permanent: !!permanent }),
    import_link: (link, target) =>
      cmd("migrate.import_link", { link: link || "", target: target || "" }),
    import_directory_links: (links) => cmd("migrate.import_links", { links: links || [] }),
    list_incomplete_migrations: () => cmd("migrate.list_incomplete", {}),
    recover_incomplete_migration: (entryId, action) =>
      cmd("migrate.recover_incomplete", { entry_id: entryId || "", action: action || "restore" }),

    // ---- 链接反查 ----
    list_fixed_drives: () => cmd("linkfind.list_drives", {}),
    start_link_find: (target, mode, drives, snapshot) =>
      cmd("linkfind.start", {
        target: target || "",
        mode: mode || "scan",
        drives: drives || [],
        snapshot: snapshot || "",
      }),
    link_find_status: () => cmd("linkfind.status", {}),
    link_find_result: () => cmd("linkfind.result", {}),
    cancel_link_find: () => requestJson("/api/control/cancel", {}),

    // ---- 性能探测、日志与卸载 ----
    list_perf_drives: () => cmd("perf.list_drives", {}),
    test_perf: (root) => cmd("perf.start", { root: root || "", mode: "all", save: true }),
    test_mft_procs: (root) => cmd("perf.start", { root: root || "", mode: "mft", save: true }),
    test_dir_threads: (root) => cmd("perf.start", { root: root || "", mode: "threads", save: true }),
    cancel_mft_proc_test: () => requestJson("/api/control/cancel", {}),
    get_app_log: (limit) => cmd("log.get", { limit: Number(limit) || 400 }),
    append_app_log: (level, message, source = "toast") =>
      cmd("log.append", { level: String(level || "INFO"), message: String(message || ""), source: String(source || "toast") }),
    clear_app_log: () => cmd("log.clear", {}),
    async uninstall_app_data(deleteData) {
      const del = deleteData === undefined ? true : !!deleteData;
      const res = await cmd("uninstall.wipe", { delete_data: del });
      if (res && !res.error) {
        callLocal("mark_uninstalled").catch(() => {});
      }
      return res;
    },
    get_auto_start_status: () => cmd("system.task_status", {}),
    register_auto_start: () => cmd("system.register_task", {}),
    unregister_auto_start: () => cmd("system.unregister_task", {}),
    list_schedules: () => cmd("schedules.list", {}),
    add_schedule: (rule) => cmd("schedules.add", rule || {}),
    update_schedule: (id, rule) => cmd("schedules.update", Object.assign({ id: id || "" }, rule || {})),
    toggle_schedule: (id, enabled) => cmd("schedules.toggle", { id: id || "", enabled: !!enabled }),
    delete_schedule: (id) => cmd("schedules.delete", { id: id || "" }),
    list_schedule_history: (limit) => {
      const n = Number(limit);
      return cmd("schedules.history", Number.isFinite(n) && n > 0 ? { limit: n } : {});
    },
    clear_schedule_history: () => cmd("schedules.history_clear", {}),
    cancel_schedule_run: (runIdOrOpts, taskId) => {
      const body = {};
      if (runIdOrOpts && typeof runIdOrOpts === "object") {
        if (runIdOrOpts.run_id != null && runIdOrOpts.run_id !== "") {
          const n = Number(runIdOrOpts.run_id);
          if (Number.isFinite(n) && n > 0) body.run_id = n;
        }
        if (runIdOrOpts.task_id) body.task_id = String(runIdOrOpts.task_id);
      } else {
        if (runIdOrOpts != null && runIdOrOpts !== "") {
          const n = Number(runIdOrOpts);
          if (Number.isFinite(n) && n > 0) body.run_id = n;
        }
        if (taskId) body.task_id = String(taskId);
      }
      return cmd("schedules.cancel_run", body);
    },
    get_dir_watch_status: () => cmd("dirwatch.status", {}),
    list_dir_watch_rules: () => cmd("dirwatch.rules_list", {}),
    add_dir_watch_rule: (rule) => cmd("dirwatch.rules_add", rule || {}),
    update_dir_watch_rule: (id, rule) =>
      cmd("dirwatch.rules_update", Object.assign({ id: id || "" }, rule || {})),
    toggle_dir_watch_rule: (id, enabled) =>
      cmd("dirwatch.rules_toggle", { id: id || "", enabled: !!enabled }),
    delete_dir_watch_rule: (id) => cmd("dirwatch.rules_delete", { id: id || "" }),
    list_dir_watch_events: (ruleIdOrOpts, limitOrOpts) => {
      let body;
      if (ruleIdOrOpts && typeof ruleIdOrOpts === "object") {
        body = Object.assign({}, ruleIdOrOpts);
      } else if (limitOrOpts && typeof limitOrOpts === "object") {
        body = Object.assign({ rule_id: ruleIdOrOpts || "" }, limitOrOpts);
      } else {
        body = { rule_id: ruleIdOrOpts || "" };
        const lim = Number(limitOrOpts);
        if (Number.isFinite(lim) && lim > 0) body.limit = lim;
      }
      return cmd("dirwatch.events_list", body);
    },
    clear_dir_watch_events: (ruleIdOrOpts) => {
      const body =
        ruleIdOrOpts && typeof ruleIdOrOpts === "object"
          ? Object.assign({}, ruleIdOrOpts)
          : { rule_id: ruleIdOrOpts || "" };
      return cmd("dirwatch.events_clear", body);
    },
    mark_dir_watch_read: () => cmd("dirwatch.mark_read", {}),
    consume_dir_watch_open_panel: () => cmd("dirwatch.consume_open_panel", {}),
    gui_reply: (reqId, result) => cmd("gui.reply", { req_id: reqId || "", result }),
    gui_keepalive: (reqId, opts) => {
      const o = opts && typeof opts === "object" ? opts : {};
      return cmd("gui.keepalive", {
        req_id: reqId || "",
        paused: !!o.paused,
        extend_s: o.extend_s != null ? Number(o.extend_s) : 60,
      });
    },
    gui_disconnect: () => cmd("gui.disconnect", {}),
    gui_resume: () => cmd("gui.resume", {}),
  };
}

window.createBackendApiProxy = createBackendApiProxy;
