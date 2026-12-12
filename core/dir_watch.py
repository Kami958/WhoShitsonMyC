"""后台目录监控与写入进程追踪引擎（支持管理员 ETW 精准模式与普通权限基础模式）。

架构：
- 公共监听层：复用 ``core.migrate_watch.ChangeWatcher``（256 KB 缓冲）盯住用户指定的目录，
  懒计算文件增量净变化，支持成对改名去重、先删后建抵消、子目录删除级联扣减与嵌套监控目录去重。
- 管理员精准模式：有启用监控目录时常驻 1 个精简 ``KernelFileEtwTracer``（打开+新建+改名+进程启动），
  无启用目录自动停止；结算前主动 flush 内核缓冲，结合跨窗口文件归因短记忆与写权限句柄核验，
  剔除只读杀软并覆盖启动前已打开文件与跨窗口持续大文件写入。
- 普通基础模式：存在启用监控目录时低频（每 5 秒）维护滚动全机进程 I/O 写入基线，防止突击写入
  时基线滞后丢失增量；增长触发时先查在途占用（``active``），并结合窗口内峰值快照与 ``CreateTime``
  校验比对写入增量输出候选进程（``inferred``）。
"""

from __future__ import annotations

import collections
import os
import stat
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any

from core import applog, dir_watch_store
from core.dir_watch_win import (
    DEFAULT_ETW_SESSION_NAME,
    KNOWN_READONLY_SCANNERS,
    KernelFileEtwTracer,
    ProcessInfoCache,
    find_holders_basic,
    find_write_holders_admin,
    snapshot_process_write_bytes,
)
from core.migrate_watch import (
    FILE_ACTION_ADDED,
    FILE_ACTION_MODIFIED,
    FILE_ACTION_REMOVED,
    FILE_ACTION_RENAMED_NEW_NAME,
    FILE_ACTION_RENAMED_OLD_NAME,
    ChangeWatcher,
)
from core.win_env import is_admin as _win_is_admin

_WATCH_BUFFER_BYTES = 256 * 1024
_MAX_KNOWN_SIZES = 50000
_MIN_INFERRED_RATIO = 0.20
_MIN_INFERRED_BYTES = 1024 * 1024
_RECENT_FILE_ACTOR_TTL_S = 300.0
_MAX_RECENT_FILE_ACTORS = 2000


def _default_watcher_factory(
    on_events: Callable[[list[tuple[int, str]]], None],
    on_overflow: Callable[[], None],
    on_exit: Callable[[], None] | None = None,
) -> ChangeWatcher:
    return ChangeWatcher(
        max_paths=2000,
        buffer_bytes=_WATCH_BUFFER_BYTES,
        on_events=on_events,
        on_overflow=on_overflow,
        on_exit=on_exit,
    )


def _normalize_io_snap(
    raw: dict[int, tuple[Any, ...]] | None,
) -> dict[int, tuple[str, int, int]]:
    """兼容 2 元组 ``(name, bytes)`` 与 3 元组 ``(name, bytes, ctime)`` 快照格式。"""
    if not raw:
        return {}
    out: dict[int, tuple[str, int, int]] = {}
    for pid, entry in raw.items():
        if not entry:
            continue
        p = int(pid)
        if p <= 0:
            continue
        name = str(entry[0] or "")
        wbytes = max(0, int(entry[1] or 0)) if len(entry) >= 2 else 0
        ctime = int(entry[2] or 0) if len(entry) >= 3 else 0
        out[p] = (name, wbytes, ctime)
    return out


class _WatchState:
    """单个监控目录的运行时状态与增量窗口账本。"""

    def __init__(self, rule: dict[str, Any]) -> None:
        self.rule: dict[str, Any] = dict(rule)
        self.watcher: Any = None
        self.active: bool = False
        self.error: str = ""
        self.child_prefixes: tuple[str, ...] = ()

        # 有界文件大小账本：norm_rel -> last_known_size
        self.known_sizes: collections.OrderedDict[str, int] = collections.OrderedDict()

        # 当前累计窗口（window_net 允许窗口内暂存负值以抵消先删后建，仅在展示/结算时截断 >= 0）
        self.window_net: int = 0
        self.window_written: int = 0
        self.window_pos_files: dict[str, int] = {}
        self.window_display_rel: dict[str, str] = {}
        self.window_overflowed: bool = False
        self.window_started_mono: float = 0.0
        self.window_last_mono: float = 0.0
        self.window_reached_mono: float = 0.0

        # 普通模式活跃窗口进程 I/O 快照与窗口内峰值（抓短命进程 + 防 PID 复用）
        # io_before: {pid: (name, write_bytes, ctime)}
        # io_peak: {(pid, ctime): (name, max_write_bytes)}
        self.window_io_before: dict[int, tuple[str, int, int]] | None = None
        self.window_io_peak: dict[tuple[int, int], tuple[str, int]] = {}
        self.window_io_last_mono: float = 0.0

        # 本次运行累计净增与最近记录
        self.session_net_bytes: int = 0
        self.last_event: dict[str, Any] | None = None
        self.last_notify_mono: float = 0.0

    @property
    def threshold_bytes(self) -> int:
        mb = max(1, int(self.rule.get("threshold_mb") or dir_watch_store.DEFAULT_THRESHOLD_MB))
        return mb * 1024 * 1024

    def reset_window(self) -> None:
        self.window_net = 0
        self.window_written = 0
        self.window_pos_files.clear()
        self.window_display_rel.clear()
        self.window_overflowed = False
        self.window_started_mono = 0.0
        self.window_last_mono = 0.0
        self.window_reached_mono = 0.0
        self.window_io_before = None
        self.window_io_peak.clear()
        self.window_io_last_mono = 0.0


def _compute_child_prefixes(
    all_active_paths: list[str],
    own_path: str,
) -> tuple[str, ...]:
    """计算比 ``own_path`` 更具体的活跃子监控目录相对前缀（小写带尾斜杠），防嵌套双算。"""
    own_norm = os.path.normcase(os.path.abspath(own_path).rstrip("\\/"))
    own_prefix = own_norm + os.sep
    prefixes: list[str] = []
    for other in all_active_paths:
        other_norm = os.path.normcase(os.path.abspath(other).rstrip("\\/"))
        if other_norm == own_norm:
            continue
        if other_norm.startswith(own_prefix):
            rel = other_norm[len(own_prefix) :].strip("\\/")
            if rel:
                prefixes.append(rel + os.sep)
    prefixes.sort()
    return tuple(prefixes)


def _is_under_child(rel_norm: str, child_prefixes: tuple[str, ...]) -> bool:
    if not child_prefixes:
        return False
    for pref in child_prefixes:
        if rel_norm.startswith(pref) or rel_norm == pref[:-1]:
            return True
    return False


class DirWatchEngine:
    """后台目录监控总调度引擎。"""

    def __init__(
        self,
        *,
        is_admin_fn: Callable[[], bool] | None = None,
        watcher_factory: Callable[..., Any] | None = None,
        etw_factory: Callable[[ProcessInfoCache], Any] | None = None,
        write_holders_fn: Callable[[list[str], ProcessInfoCache], list[dict[str, Any]]]
        | None = None,
        basic_holders_fn: Callable[[list[str], ProcessInfoCache], list[dict[str, Any]]]
        | None = None,
        proc_io_fn: Callable[[], dict[int, tuple[Any, ...]]] | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        on_status: Callable[[dict[str, Any]], None] | None = None,
        on_notify: Callable[[dict[str, Any]], None] | None = None,
        settle_quiet_s: float = 3.0,
        settle_max_hold_s: float = 8.0,
        idle_expire_s: float = 60.0,
        notify_cooldown_s: float = 300.0,
        io_sample_interval_s: float = 2.0,
        bg_io_interval_s: float = 5.0,
        tick_interval_s: float = 1.0,
        etw_session_name: str | None = None,
    ) -> None:
        self._is_admin_fn = is_admin_fn or (lambda: _win_is_admin(default_non_win=False))
        self._watcher_factory = watcher_factory or _default_watcher_factory
        self._etw_session_name = str(etw_session_name or "").strip() or DEFAULT_ETW_SESSION_NAME
        self._etw_factory = etw_factory or (
            lambda cache: KernelFileEtwTracer(cache, session_name=self._etw_session_name)
        )
        self._write_holders_fn = write_holders_fn or find_write_holders_admin
        self._basic_holders_fn = basic_holders_fn or find_holders_basic
        self._proc_io_fn = proc_io_fn or snapshot_process_write_bytes
        self._on_event = on_event
        self._on_status = on_status
        self._on_notify = on_notify

        self._settle_quiet_s = max(0.05, float(settle_quiet_s))
        self._settle_max_hold_s = max(0.1, float(settle_max_hold_s))
        self._idle_expire_s = max(0.5, float(idle_expire_s))
        self._notify_cooldown_s = max(0.0, float(notify_cooldown_s))
        self._io_sample_interval_s = max(0.2, float(io_sample_interval_s))
        self._bg_io_interval_s = max(0.5, float(bg_io_interval_s))
        self._tick_interval_s = max(0.05, float(tick_interval_s))

        self._lock = threading.RLock()
        self._proc_cache = ProcessInfoCache()
        self._entries: dict[str, _WatchState] = {}
        self._etw: Any = None
        self._is_admin: bool = False
        self._mode: str = "basic"  # "etw" | "basic"
        self._running: bool = False
        # 精确记录未读事件 {event_id: rule_id}，保证局部按条件清理后未读计数仍完全准确
        self._unread_events: dict[str, str] = {}
        self._unread_count: int = 0
        self._stop_evt = threading.Event()
        self._tick_thread: threading.Thread | None = None

        # 普通模式滚动背景 I/O 基线（避免突击写入发生后才采样把写入当基线）
        self._bg_io_snap: dict[int, tuple[str, int, int]] | None = None
        self._bg_io_mono: float = 0.0

        # 管理员模式跨窗口文件归因短记忆：norm_abs_path -> (mono_ts, pid, name, exe)
        self._recent_file_actors: collections.OrderedDict[
            str, tuple[float, int, str, str]
        ] = collections.OrderedDict()

    # ---- 生命周期 --------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._running

    @property
    def mode(self) -> str:
        return self._mode

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._is_admin = bool(self._is_admin_fn())
            self._mode = "basic"
            self._running = True
            self._stop_evt.clear()
        self.reload_rules()
        with self._lock:
            if self._running and (
                self._tick_thread is None or not self._tick_thread.is_alive()
            ):
                self._tick_thread = threading.Thread(
                    target=self._tick_loop,
                    daemon=True,
                    name="wsmc-dir-watch-tick",
                )
                self._tick_thread.start()

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._stop_evt.set()
            watchers = [st.watcher for st in self._entries.values() if st.watcher is not None]
            for st in self._entries.values():
                st.watcher = None
                st.active = False
            self._entries.clear()
            self._recent_file_actors.clear()
            self._bg_io_snap = None
            self._bg_io_mono = 0.0
            etw = self._etw
            self._etw = None
            th = self._tick_thread
            self._tick_thread = None

        for w in watchers:
            try:
                w.stop()
            except Exception:  # noqa: BLE001
                pass
        if etw is not None:
            try:
                etw.stop()
            except Exception:  # noqa: BLE001
                pass
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=3.0)

    def mark_events_read(self) -> None:
        with self._lock:
            self._unread_events.clear()
            self._unread_count = 0

    def clear_cached_events(
        self,
        *,
        rule_id: str | None = None,
        remaining_events: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """按清理后的剩余记录精确同步内存中的 ``last_event`` 与未读计数，并通知前端。"""
        rid = str(rule_id or "").strip()
        with self._lock:
            if remaining_events is not None:
                latest_by_rule: dict[str, dict[str, Any]] = {}
                rem_ids: set[str] = set()
                for ev in remaining_events:
                    eid = str((ev or {}).get("id") or "").strip()
                    if eid:
                        rem_ids.add(eid)
                    erid = str((ev or {}).get("rule_id") or "").strip()
                    if erid and erid not in latest_by_rule:
                        latest_by_rule[erid] = dict(ev)
                for cur_rid, st in self._entries.items():
                    if not rid or cur_rid == rid:
                        st.last_event = latest_by_rule.get(cur_rid)
                self._unread_events = {
                    eid: erid
                    for eid, erid in self._unread_events.items()
                    if eid in rem_ids
                }
                self._unread_count = len(self._unread_events)
            elif rid:
                st = self._entries.get(rid)
                if st is not None:
                    st.last_event = None
                self._unread_events = {
                    eid: erid
                    for eid, erid in self._unread_events.items()
                    if erid != rid
                }
                self._unread_count = len(self._unread_events)
            else:
                for st in self._entries.values():
                    st.last_event = None
                self._unread_events.clear()
                self._unread_count = 0
            status = self._build_status_unlocked()
        self._emit_status(status)
        return status

    def reload_rules(self) -> dict[str, Any]:
        """按持久化规则热同步全部目录监听器与管理员 ETW 会话。"""
        rules = dir_watch_store.list_rules()
        to_stop: list[Any] = []
        etw_to_stop: Any = None
        need_bg_io_init = False

        with self._lock:
            self._is_admin = bool(self._is_admin_fn())
            running = self._running
            new_by_id = {r["id"]: r for r in rules}

            # 1) 移除已删规则
            for rid in list(self._entries.keys()):
                if rid not in new_by_id:
                    st = self._entries.pop(rid)
                    if st.watcher is not None:
                        to_stop.append(st.watcher)
                        st.watcher = None

            # 2) 更新/新增规则并先实际启动或停止各目录监听，确保拿到真实 st.active
            for r in rules:
                rid = r["id"]
                st = self._entries.get(rid)
                if st is None:
                    st = _WatchState(r)
                    self._entries[rid] = st
                else:
                    path_changed = os.path.normcase(st.rule["path"]) != os.path.normcase(
                        r["path"]
                    )
                    st.rule = dict(r)
                    if path_changed:
                        if st.watcher is not None:
                            to_stop.append(st.watcher)
                            st.watcher = None
                        st.active = False
                        st.known_sizes.clear()
                        st.reset_window()

                want_active = running and bool(st.rule.get("enabled"))
                if not want_active:
                    if st.watcher is not None:
                        to_stop.append(st.watcher)
                        st.watcher = None
                    st.active = False
                    st.error = ""
                    st.reset_window()
                else:
                    if not os.path.isdir(st.rule["path"]):
                        if st.watcher is not None:
                            to_stop.append(st.watcher)
                            st.watcher = None
                        st.active = False
                        st.error = "path_not_found"
                    elif st.watcher is None or not st.active:
                        w = self._create_and_start_watcher(rid, st.rule["path"])
                        if w is not None:
                            st.watcher = w
                            st.active = True
                            st.error = ""
                        else:
                            st.active = False
                            st.error = "watch_start_failed"

            # 3) 按真正 active 的目录集合重算嵌套子目录前缀，避免子监听失败导致父目录漏监
            active_roots = [
                st.rule["path"] for st in self._entries.values() if st.active
            ]
            for st in self._entries.values():
                st.child_prefixes = _compute_child_prefixes(active_roots, st.rule["path"])

            # 4) 管理员下有活跃监控目录才开 ETW，无活跃目录则停止释放
            if running and self._is_admin and active_roots:
                if self._etw is None:
                    etw = self._etw_factory(self._proc_cache)
                    if etw is not None and etw.start(active_roots):
                        self._etw = etw
                        self._mode = "etw"
                    else:
                        self._mode = "basic"
                else:
                    self._etw.set_watch_roots(active_roots)
                    self._mode = "etw" if getattr(self._etw, "started", False) else "basic"
            else:
                if self._etw is not None:
                    etw_to_stop = self._etw
                    self._etw = None
                self._mode = "etw" if (self._is_admin and not active_roots) else "basic"

            if running and self._mode == "basic" and active_roots and self._bg_io_snap is None:
                need_bg_io_init = True
            elif not active_roots:
                self._bg_io_snap = None
                self._bg_io_mono = 0.0

            status = self._build_status_unlocked()

        for w in to_stop:
            try:
                w.stop()
            except Exception:  # noqa: BLE001
                pass
        if etw_to_stop is not None:
            try:
                etw_to_stop.stop()
            except Exception:  # noqa: BLE001
                pass

        if need_bg_io_init:
            self._refresh_bg_io_baseline()

        self._emit_status(status)
        return status

    def _create_and_start_watcher(self, rule_id: str, root_path: str) -> Any:
        def _on_ev(batch: list[tuple[int, str]]) -> None:
            self.handle_fs_events(rule_id, batch)

        def _on_ov() -> None:
            self.handle_overflow(rule_id)

        def _on_exit() -> None:
            self.handle_watcher_exit(rule_id)

        try:
            try:
                w = self._watcher_factory(_on_ev, _on_ov, _on_exit)
            except TypeError:
                # 兼容旧 2 参数测试桩
                w = self._watcher_factory(_on_ev, _on_ov)
            if w is not None and w.start(root_path):
                return w
            if w is not None:
                try:
                    w.stop()
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001
            applog.warn(f"dir_watch start watcher failed ({root_path}): {exc}")
        return None

    # ---- 事件摄入与增量账本 ----------------------------------------------

    def handle_watcher_exit(self, rule_id: str) -> None:
        """监听线程因目录被删、移走或句柄失效异常退出时，立即修正界面状态避免假绿灯。"""
        status = None
        with self._lock:
            st = self._entries.get(rule_id)
            if st is None or not self._running or not st.active:
                return
            st.active = False
            st.watcher = None
            st.error = "path_not_found" if not os.path.isdir(st.rule["path"]) else "watch_stopped"
            active_roots = [e.rule["path"] for e in self._entries.values() if e.active]
            for e in self._entries.values():
                e.child_prefixes = _compute_child_prefixes(active_roots, e.rule["path"])
            status = self._build_status_unlocked()
        if status is not None:
            self._emit_status(status)

    def handle_overflow(self, rule_id: str) -> None:
        with self._lock:
            st = self._entries.get(rule_id)
            if st is None or not st.active:
                return
            now = time.monotonic()
            st.window_overflowed = True
            if st.window_started_mono <= 0.0:
                st.window_started_mono = now
            st.window_last_mono = now

    @staticmethod
    def _cascade_remove_prefix(st: _WatchState, dir_key: str) -> int:
        """目录被整体删除/移出时，级联扣减 ``known_sizes`` 与窗口记录中其下子文件。"""
        prefix = dir_key + os.sep
        removed_keys = [k for k in st.known_sizes.keys() if k.startswith(prefix)]
        total_delta = 0
        for k in removed_keys:
            old = st.known_sizes.pop(k, 0)
            if old > 0:
                total_delta -= old
            st.window_pos_files.pop(k, None)
            st.window_display_rel.pop(k, None)
        return total_delta

    def handle_fs_events(
        self,
        rule_id: str,
        events: list[tuple[int, str]],
        *,
        now_mono: float | None = None,
    ) -> None:
        """处理一批来自 ``ChangeWatcher`` 的 ``(action, rel_path)`` 事件。"""
        if not events:
            return
        now = time.monotonic() if now_mono is None else float(now_mono)
        need_io_snap = False

        with self._lock:
            st = self._entries.get(rule_id)
            if st is None or not st.active:
                return
            root = st.rule["path"]
            child_prefixes = st.child_prefixes
            mode = self._mode

            i = 0
            n = len(events)
            while i < n:
                action, raw_rel = events[i]
                rel = str(raw_rel or "").replace("/", os.sep).strip(os.sep)
                if not rel:
                    i += 1
                    continue
                rel_key = os.path.normcase(rel)

                # 识别成对同目录改名 (RENAMED_OLD_NAME, RENAMED_NEW_NAME)
                if (
                    action == FILE_ACTION_RENAMED_OLD_NAME
                    and i + 1 < n
                    and events[i + 1][0] == FILE_ACTION_RENAMED_NEW_NAME
                ):
                    new_rel = str(events[i + 1][1] or "").replace("/", os.sep).strip(os.sep)
                    new_key = os.path.normcase(new_rel) if new_rel else ""
                    i += 2
                    old_under_child = _is_under_child(rel_key, child_prefixes)
                    new_under_child = _is_under_child(new_key, child_prefixes) if new_key else True
                    if old_under_child and new_under_child:
                        continue
                    old_known = (not old_under_child) and (rel_key in st.known_sizes)
                    old_size = st.known_sizes.pop(rel_key, None) if not old_under_child else None
                    old_win_pos = st.window_pos_files.pop(rel_key, 0) if not old_under_child else 0
                    st.window_display_rel.pop(rel_key, None)

                    if new_key and not new_under_child:
                        cur_size = self._stat_regular_file_size(os.path.join(root, new_rel))
                        if cur_size is not None:
                            st.known_sizes[new_key] = cur_size
                            st.known_sizes.move_to_end(new_key)
                            if len(st.known_sizes) > _MAX_KNOWN_SIZES:
                                st.known_sizes.popitem(last=False)
                            if old_known and old_size is not None:
                                delta = cur_size - old_size
                            elif old_under_child:
                                # 从被独立监控的子目录移出到父目录：计作父目录新增
                                delta = cur_size
                            else:
                                # 监控前已存在的旧文件在同目录内改名：仅建立基线不计增量，防止误报
                                delta = 0
                            if old_win_pos > 0:
                                st.window_pos_files[new_key] = (
                                    st.window_pos_files.get(new_key, 0) + old_win_pos
                                )
                                st.window_display_rel[new_key] = new_rel
                            self._apply_delta_locked(
                                st, new_key, new_rel, delta, now, mode, touch=True
                            )
                            if mode == "basic" and self._should_sample_io_locked(st, now):
                                need_io_snap = True
                    elif old_known and old_size is not None and old_size > 0:
                        # 文件从父目录移入被独立监控的子目录：从父目录扣除
                        self._apply_delta_locked(
                            st, rel_key, rel, -old_size, now, mode, touch=False
                        )
                    continue

                i += 1
                if _is_under_child(rel_key, child_prefixes):
                    continue

                abs_path = os.path.join(root, rel)
                delta = 0
                if action in (FILE_ACTION_REMOVED, FILE_ACTION_RENAMED_OLD_NAME):
                    old = st.known_sizes.pop(rel_key, None)
                    if old is not None and old > 0:
                        delta = -old
                    else:
                        # 可能是整棵子目录被删或移出，级联扣减其下子文件账本
                        delta = self._cascade_remove_prefix(st, rel_key)
                else:
                    cur_size = self._stat_regular_file_size(abs_path)
                    if cur_size is None:
                        old = st.known_sizes.pop(rel_key, None)
                        if old is not None and old > 0 and not os.path.isdir(abs_path):
                            delta = -old
                    else:
                        if rel_key in st.known_sizes:
                            old = st.known_sizes[rel_key]
                            delta = cur_size - old
                            st.known_sizes[rel_key] = cur_size
                            st.known_sizes.move_to_end(rel_key)
                        else:
                            if action in (FILE_ACTION_ADDED, FILE_ACTION_RENAMED_NEW_NAME):
                                delta = cur_size
                            else:
                                delta = 0
                            st.known_sizes[rel_key] = cur_size
                            if len(st.known_sizes) > _MAX_KNOWN_SIZES:
                                st.known_sizes.popitem(last=False)

                touch = delta != 0 or action in (
                    FILE_ACTION_ADDED,
                    FILE_ACTION_MODIFIED,
                    FILE_ACTION_RENAMED_NEW_NAME,
                )
                self._apply_delta_locked(st, rel_key, rel, delta, now, mode, touch=touch)
                if touch and mode == "basic" and self._should_sample_io_locked(st, now):
                    need_io_snap = True

        # 普通模式在锁外拍进程 I/O 快照并记录窗口峰值（4ms），避免阻塞监听回调
        if need_io_snap:
            snap = self._safe_proc_io()
            if snap:
                self._proc_cache.seed_fallback_names(snap)
                with self._lock:
                    st = self._entries.get(rule_id)
                    if st is not None and st.window_started_mono > 0.0:
                        if st.window_io_before is None:
                            st.window_io_before = snap
                        else:
                            self._merge_io_peak_locked(st, snap)
                        st.window_io_last_mono = now

    def _should_sample_io_locked(self, st: _WatchState, now: float) -> bool:
        if st.window_io_before is None:
            # 优先直接承接背景提前拍好的写入前基线，彻底解决突击写入滞后采样竞态
            if self._bg_io_snap is not None and (now - self._bg_io_mono) <= (
                self._bg_io_interval_s * 3.0
            ):
                st.window_io_before = dict(self._bg_io_snap)
                st.window_io_last_mono = now
                return False
            return True
        return (now - st.window_io_last_mono) >= self._io_sample_interval_s

    @staticmethod
    def _merge_io_peak_locked(
        st: _WatchState,
        snap: dict[int, tuple[str, int, int]],
    ) -> None:
        for pid, (name, wbytes, ctime) in snap.items():
            key = (pid, ctime)
            prev = st.window_io_peak.get(key)
            if prev is None or wbytes > prev[1]:
                st.window_io_peak[key] = (name, wbytes)

    def _apply_delta_locked(
        self,
        st: _WatchState,
        rel_key: str,
        rel_display: str,
        delta: int,
        now: float,
        mode: str,
        *,
        touch: bool,
    ) -> None:
        if touch:
            if st.window_started_mono <= 0.0:
                st.window_started_mono = now
            st.window_last_mono = now

        if delta > 0:
            st.window_written += delta
            st.window_net += delta
            st.window_pos_files[rel_key] = st.window_pos_files.get(rel_key, 0) + delta
            st.window_display_rel[rel_key] = rel_display
        elif delta < 0:
            # 允许窗口内暂存负值，先删后建同一体积文件可精确抵消为 0
            st.window_net += delta
            if rel_key in st.window_pos_files:
                remain = st.window_pos_files[rel_key] + delta
                if remain <= 0:
                    st.window_pos_files.pop(rel_key, None)
                    st.window_display_rel.pop(rel_key, None)
                else:
                    st.window_pos_files[rel_key] = remain

        if st.window_net >= st.threshold_bytes and st.window_reached_mono <= 0.0:
            st.window_reached_mono = now
        elif st.window_net < st.threshold_bytes:
            st.window_reached_mono = 0.0

    @staticmethod
    def _stat_regular_file_size(abs_path: str) -> int | None:
        try:
            st = os.lstat(abs_path)
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode):
            return None
        return max(0, int(st.st_size))

    def _safe_proc_io(self) -> dict[int, tuple[str, int, int]]:
        try:
            return _normalize_io_snap(self._proc_io_fn())
        except Exception:  # noqa: BLE001
            return {}

    def _refresh_bg_io_baseline(self) -> None:
        """普通模式后台低频滚动基线（每 5 秒约 4ms，仅在存在活跃监控且当前空闲时更新）。"""
        snap = self._safe_proc_io()
        if not snap:
            return
        self._proc_cache.seed_fallback_names(snap)
        now = time.monotonic()
        with self._lock:
            self._bg_io_snap = snap
            self._bg_io_mono = now

    # ---- 窗口结算与归因 --------------------------------------------------

    def _tick_loop(self) -> None:
        while not self._stop_evt.wait(self._tick_interval_s):
            try:
                now = time.monotonic()
                need_bg = False
                with self._lock:
                    if self._running and self._mode == "basic":
                        has_active = any(st.active for st in self._entries.values())
                        has_open_win = any(
                            st.active and st.window_started_mono > 0.0
                            for st in self._entries.values()
                        )
                        if (
                            has_active
                            and not has_open_win
                            and (now - self._bg_io_mono) >= self._bg_io_interval_s
                        ):
                            need_bg = True
                if need_bg:
                    self._refresh_bg_io_baseline()
                self.poll_settle_once()
            except Exception as exc:  # noqa: BLE001
                applog.warn(f"dir_watch settle tick failed: {exc}")

    def poll_settle_once(self, *, now_mono: float | None = None) -> list[dict[str, Any]]:
        """检查全部监控目录窗口，结算达标目录并清理超时未达标窗口。"""
        now = time.monotonic() if now_mono is None else float(now_mono)
        ready_jobs: list[dict[str, Any]] = []

        etw_snapshot: Any = None
        with self._lock:
            mode = self._mode
            etw_snapshot = self._etw
            for rid, st in self._entries.items():
                if not st.active or st.window_started_mono <= 0.0:
                    continue
                quiet_elapsed = now - st.window_last_mono
                if st.window_net >= st.threshold_bytes:
                    reached_elapsed = (
                        (now - st.window_reached_mono)
                        if st.window_reached_mono > 0.0
                        else 0.0
                    )
                    if (
                        quiet_elapsed >= self._settle_quiet_s
                        or reached_elapsed >= self._settle_max_hold_s
                    ):
                        pos_items = [
                            (st.window_display_rel.get(k, k), v)
                            for k, v in st.window_pos_files.items()
                            if v > 0
                        ]
                        pos_items.sort(key=lambda x: x[1], reverse=True)
                        net_pos = max(0, int(st.window_net))
                        job = {
                            "rule_id": rid,
                            "rule": dict(st.rule),
                            "mode": mode,
                            "net_bytes": net_pos,
                            "written_bytes": int(max(st.window_written, net_pos)),
                            "overflowed": bool(st.window_overflowed),
                            "pos_items": pos_items,
                            "started_mono": float(st.window_started_mono),
                            "io_before": dict(st.window_io_before)
                            if st.window_io_before
                            else None,
                            "io_peak": dict(st.window_io_peak),
                            "etw": etw_snapshot,
                        }
                        st.session_net_bytes += net_pos
                        st.reset_window()
                        ready_jobs.append(job)
                else:
                    if quiet_elapsed >= self._idle_expire_s:
                        st.reset_window()

        # 管理员 ETW 结算前主动刷出内核缓冲并靠 BufferCallback 等待交付完成，消除异步调度竞态
        # 使用持锁阶段捕获的局部 etw 引用，避免与并发 reload_rules()/stop() 置空 self._etw 发生竞态
        if ready_jobs and etw_snapshot is not None and any(j["mode"] == "etw" for j in ready_jobs):
            if hasattr(etw_snapshot, "flush"):
                try:
                    etw_snapshot.flush()
                except Exception:  # noqa: BLE001
                    pass

        emitted: list[dict[str, Any]] = []
        for job in ready_jobs:
            ev = self._finalize_job(job, now_mono=now)
            if ev is not None:
                emitted.append(ev)
        if emitted:
            self._emit_status(self.get_status())
        return emitted

    def _finalize_job(
        self,
        job: dict[str, Any],
        *,
        now_mono: float,
    ) -> dict[str, Any] | None:
        rule = job["rule"]
        watch_path = rule["path"]
        mode = job["mode"]
        pos_items: list[tuple[str, int]] = job["pos_items"]
        net_bytes = int(job["net_bytes"])
        written_bytes = int(job["written_bytes"])

        processes = self._attribute_processes(
            watch_path=watch_path,
            mode=mode,
            pos_items=pos_items,
            net_bytes=net_bytes,
            started_mono=float(job["started_mono"]),
            io_before=job.get("io_before"),
            io_peak=job.get("io_peak"),
            etw=job.get("etw"),
        )
        top_files = [
            {"rel": rel, "delta": int(delta)} for rel, delta in pos_items[:5]
        ]
        event_raw = {
            "id": uuid.uuid4().hex[:12],
            "rule_id": job["rule_id"],
            "watch_path": watch_path,
            "timestamp": time.time(),
            "net_bytes": net_bytes,
            "written_bytes": written_bytes,
            "file_count": len(pos_items),
            "overflowed": bool(job["overflowed"]),
            "top_files": top_files,
            "mode": mode,
            "processes": processes,
        }
        try:
            saved = dir_watch_store.append_event(event_raw)
        except Exception as exc:  # noqa: BLE001
            applog.warn(f"dir_watch append_event failed: {exc}")
            saved = event_raw

        should_notify = False
        with self._lock:
            st = self._entries.get(job["rule_id"])
            if st is not None:
                st.last_event = dict(saved)
                ev_id = str(saved.get("id") or "").strip()
                if ev_id:
                    self._unread_events[ev_id] = str(job["rule_id"])
                    if len(self._unread_events) > dir_watch_store.MAX_EVENTS:
                        oldest = next(iter(self._unread_events))
                        self._unread_events.pop(oldest, None)
                    self._unread_count = len(self._unread_events)
                else:
                    self._unread_count += 1
                if st.rule.get("notify"):
                    if (
                        st.last_notify_mono <= 0.0
                        or (now_mono - st.last_notify_mono) >= self._notify_cooldown_s
                    ):
                        st.last_notify_mono = now_mono
                        should_notify = True

        cb_ev = self._on_event
        if callable(cb_ev):
            try:
                cb_ev(dict(saved))
            except Exception as exc:  # noqa: BLE001
                applog.warn(f"dir_watch on_event failed: {exc}")

        if should_notify and callable(self._on_notify):
            try:
                self._on_notify(dict(saved))
            except Exception as exc:  # noqa: BLE001
                applog.warn(f"dir_watch on_notify failed: {exc}")

        return saved

    def _remember_file_actor(self, norm_path: str, pid: int, name: str, exe: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._recent_file_actors[norm_path] = (now, pid, name, exe)
            self._recent_file_actors.move_to_end(norm_path)
            cutoff = now - _RECENT_FILE_ACTOR_TTL_S
            while len(self._recent_file_actors) > _MAX_RECENT_FILE_ACTORS:
                self._recent_file_actors.popitem(last=False)
            while self._recent_file_actors:
                first_k = next(iter(self._recent_file_actors))
                if self._recent_file_actors[first_k][0] < cutoff:
                    self._recent_file_actors.pop(first_k, None)
                else:
                    break

    def _recall_file_actor(self, norm_path: str) -> tuple[int, str, str] | None:
        now = time.monotonic()
        with self._lock:
            rec = self._recent_file_actors.get(norm_path)
            if rec is None:
                return None
            if (now - rec[0]) > _RECENT_FILE_ACTOR_TTL_S:
                self._recent_file_actors.pop(norm_path, None)
                return None
            return (rec[1], rec[2], rec[3])

    def _attribute_processes(
        self,
        *,
        watch_path: str,
        mode: str,
        pos_items: list[tuple[str, int]],
        net_bytes: int,
        started_mono: float,
        io_before: dict[int, tuple[str, int, int]] | None,
        io_peak: dict[tuple[int, int], tuple[str, int]] | None,
        etw: Any = None,
    ) -> list[dict[str, Any]]:
        my_pid = os.getpid()
        top_abs = [os.path.join(watch_path, rel) for rel, _d in pos_items[:20]]
        delta_by_norm = {
            os.path.normcase(os.path.abspath(os.path.join(watch_path, rel))): int(delta)
            for rel, delta in pos_items[:20]
        }

        if mode == "etw":
            return self._attribute_admin_etw(
                top_abs=top_abs,
                delta_by_norm=delta_by_norm,
                net_bytes=net_bytes,
                started_mono=started_mono,
                my_pid=my_pid,
                etw=etw,
            )
        return self._attribute_basic(
            top_abs=top_abs[:10],
            net_bytes=net_bytes,
            io_before=io_before,
            io_peak=io_peak,
            my_pid=my_pid,
        )

    def _attribute_admin_etw(
        self,
        *,
        top_abs: list[str],
        delta_by_norm: dict[str, int],
        net_bytes: int,
        started_mono: float,
        my_pid: int,
        etw: Any = None,
    ) -> list[dict[str, Any]]:
        if etw is None:
            with self._lock:
                etw = self._etw
        pid_bytes: dict[int, int] = {}
        pid_hits: dict[int, int] = {}
        pid_identity: dict[int, tuple[str, str]] = {}
        unresolved: list[str] = []

        etw_map: dict[str, list[tuple[Any, ...]]] = {}
        if etw is not None and top_abs:
            try:
                since = max(0.0, started_mono - 5.0)
                etw_map = etw.query_path_actors(top_abs, since_mono=since)
                # 多核 ETW 实时排序交付在 flush 后实测约 100~300ms 完整落盘；
                # 仅在首次未命中时以命中即停方式最多等待 0.8s，平时已命中时 0ms 零延迟。
                if not etw_map and hasattr(etw, "flush"):
                    retry_deadline = time.monotonic() + 0.8
                    while not etw_map and time.monotonic() < retry_deadline:
                        etw.flush(wait_timeout_s=0.06)
                        etw_map = etw.query_path_actors(top_abs, since_mono=since)
                        if etw_map:
                            break
                        time.sleep(0.05)
            except Exception as exc:  # noqa: BLE001
                applog.debug(f"dir_watch ETW query failed: {exc}")

        for p in top_abs:
            key = os.path.normcase(os.path.abspath(p))
            raw_actors = etw_map.get(key, [])
            actors = []
            for a in raw_actors:
                pid = int(a[0])
                if pid <= 0 or pid == my_pid:
                    continue
                is_w = bool(a[1])
                ts = float(a[2])
                aname = str(a[3]) if len(a) >= 4 else ""
                aexe = str(a[4]) if len(a) >= 5 else ""
                actors.append((pid, is_w, ts, aname, aexe))
            if not actors:
                unresolved.append(p)
                continue
            write_actors = [a for a in actors if a[1]]
            chosen = None
            if write_actors:
                chosen = write_actors[0]
            else:
                for a in actors:
                    nm = a[3] or self._proc_cache.resolve(a[0])[0]
                    if nm.lower() not in KNOWN_READONLY_SCANNERS:
                        chosen = a
                        break
                if chosen is None:
                    chosen = actors[0]
            cpid, _cw, _cts, cname, cexe = chosen
            if not cname:
                cname, cexe = self._proc_cache.resolve(cpid)
            pid_identity.setdefault(cpid, (cname, cexe))
            pid_bytes[cpid] = pid_bytes.get(cpid, 0) + delta_by_norm.get(key, 0)
            pid_hits[cpid] = pid_hits.get(cpid, 0) + 1
            self._remember_file_actor(key, cpid, cname, cexe)

        # 补齐监控前已打开的持续写文件、或跨多窗口写入的次窗口未命中项
        still_unresolved: list[str] = []
        for p in unresolved:
            key = os.path.normcase(os.path.abspath(p))
            recalled = self._recall_file_actor(key)
            if recalled is not None:
                rpid, rname, rexe = recalled
                if rpid > 0 and rpid != my_pid:
                    pid_identity.setdefault(rpid, (rname, rexe))
                    pid_bytes[rpid] = pid_bytes.get(rpid, 0) + delta_by_norm.get(key, 0)
                    pid_hits[rpid] = pid_hits.get(rpid, 0) + 1
                    continue
            still_unresolved.append(p)

        probe_targets = (
            still_unresolved[:8] if still_unresolved else ([] if pid_bytes else top_abs[:8])
        )
        if probe_targets:
            try:
                holders = self._write_holders_fn(probe_targets, self._proc_cache) or []
            except Exception as exc:  # noqa: BLE001
                applog.debug(f"dir_watch admin write holders failed: {exc}")
                holders = []
            for h in holders:
                pid = int(h.get("pid") or 0)
                if pid <= 0 or pid == my_pid:
                    continue
                h_paths = h.get("paths") or []
                hname = str(h.get("name") or "").strip()
                hexe = str(h.get("exe") or "").strip()
                if not hname:
                    hname, hexe = self._proc_cache.resolve(pid)
                pid_identity.setdefault(pid, (hname, hexe))
                add_bytes = 0
                for hp in h_paths:
                    hkey = os.path.normcase(os.path.abspath(hp))
                    add_bytes += delta_by_norm.get(hkey, 0)
                    self._remember_file_actor(hkey, pid, hname, hexe)
                if add_bytes <= 0 and not pid_bytes:
                    add_bytes = net_bytes
                pid_bytes[pid] = pid_bytes.get(pid, 0) + add_bytes
                pid_hits[pid] = pid_hits.get(pid, 0) + max(1, len(h_paths))

        rows: list[dict[str, Any]] = []
        for pid, b in sorted(
            pid_bytes.items(), key=lambda kv: (kv[1], pid_hits.get(kv[0], 0)), reverse=True
        ):
            name, exe = pid_identity.get(pid) or self._proc_cache.resolve(pid)
            rows.append(
                {
                    "pid": pid,
                    "name": name,
                    "exe": exe,
                    "confidence": "exact",
                    "bytes": int(b),
                    "hits": int(pid_hits.get(pid, 1)),
                }
            )
        if len(rows) > 1:
            non_scan = [r for r in rows if r["name"].lower() not in KNOWN_READONLY_SCANNERS]
            if non_scan:
                rows = non_scan
        return rows[:5]

    def _attribute_basic(
        self,
        *,
        top_abs: list[str],
        net_bytes: int,
        io_before: dict[int, tuple[str, int, int]] | None,
        io_peak: dict[tuple[int, int], tuple[str, int]] | None,
        my_pid: int,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        seen_pids: set[int] = set()

        # 1. 在途占用查询
        if top_abs:
            try:
                holders = self._basic_holders_fn(top_abs, self._proc_cache) or []
            except Exception as exc:  # noqa: BLE001
                applog.debug(f"dir_watch basic holders failed: {exc}")
                holders = []
            for h in holders:
                pid = int(h.get("pid") or 0)
                if pid <= 0 or pid == my_pid or pid in seen_pids:
                    continue
                seen_pids.add(pid)
                name = str(h.get("name") or "").strip()
                exe = str(h.get("exe") or "").strip()
                if not name:
                    name, exe = self._proc_cache.resolve(pid)
                rows.append(
                    {
                        "pid": pid,
                        "name": name,
                        "exe": exe,
                        "confidence": "active",
                        "bytes": 0,
                        "hits": 1,
                    }
                )

        # 2. 合并结算快照与窗口内 2s 峰值快照（既抓短命进程又按 CreateTime 防 PID 复用）
        io_after = self._safe_proc_io()
        if io_after:
            self._proc_cache.seed_fallback_names(io_after)
        merged_after: dict[tuple[int, int], tuple[str, int]] = dict(io_peak or {})
        for pid, (iname, w_after, ctime) in io_after.items():
            key = (pid, ctime)
            prev_m = merged_after.get(key)
            if prev_m is None or w_after > prev_m[1]:
                merged_after[key] = (iname, w_after)

        if io_before is not None and merged_after:
            min_delta = max(_MIN_INFERRED_BYTES, int(net_bytes * _MIN_INFERRED_RATIO))
            candidates: list[tuple[int, int, int, str]] = []
            for (pid, ctime), (iname, w_after) in merged_after.items():
                if pid <= 0 or pid == my_pid:
                    continue
                prev = io_before.get(pid)
                if prev is not None and (ctime == 0 or prev[2] == 0 or prev[2] == ctime):
                    w_before = prev[1]
                else:
                    # 窗口期内新启动进程（或同 PID 已换新启动时间）：从 0 字节起算
                    w_before = 0
                diff = w_after - w_before
                if diff >= min_delta:
                    candidates.append((diff, pid, ctime, iname))
            candidates.sort(reverse=True)
            delta_map = {pid: diff for diff, pid, _ct, _n in candidates}
            for r in rows:
                if r["pid"] in delta_map:
                    r["bytes"] = int(delta_map[r["pid"]])
            for diff, pid, ctime, iname in candidates[:5]:
                if pid in seen_pids:
                    continue
                seen_pids.add(pid)
                name, exe = self._proc_cache.resolve(
                    pid, fallback_name=iname, expected_ctime=ctime
                )
                rows.append(
                    {
                        "pid": pid,
                        "name": name,
                        "exe": exe,
                        "confidence": "inferred",
                        "bytes": int(diff),
                        "hits": 0,
                    }
                )
        return rows[:5]

    # ---- 状态查询 --------------------------------------------------------

    def _build_status_unlocked(self) -> dict[str, Any]:
        rules_out: list[dict[str, Any]] = []
        active_count = 0
        enabled_count = 0
        for st in self._entries.values():
            if st.rule.get("enabled"):
                enabled_count += 1
            if st.active:
                active_count += 1
            item = dict(st.rule)
            item["active"] = bool(st.active)
            item["error"] = str(st.error or "")
            item["session_net_bytes"] = int(st.session_net_bytes)
            item["pending_net_bytes"] = max(0, int(st.window_net))
            item["last_event"] = dict(st.last_event) if st.last_event else None
            rules_out.append(item)
        return {
            "running": bool(self._running),
            "is_admin": bool(self._is_admin),
            "mode": self._mode,
            "etw_active": bool(self._etw is not None and getattr(self._etw, "started", False)),
            "total_count": len(rules_out),
            "enabled_count": enabled_count,
            "active_count": active_count,
            "unread_count": int(self._unread_count),
            "rules": rules_out,
        }

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return self._build_status_unlocked()

    def get_summary(self) -> dict[str, Any]:
        with self._lock:
            active_count = sum(1 for st in self._entries.values() if st.active)
            enabled_count = sum(
                1 for st in self._entries.values() if st.rule.get("enabled")
            )
            return {
                "running": bool(self._running),
                "is_admin": bool(self._is_admin),
                "mode": self._mode,
                "active_count": active_count,
                "enabled_count": enabled_count,
                "unread_count": int(self._unread_count),
            }

    def _emit_status(self, status: dict[str, Any]) -> None:
        cb = self._on_status
        if callable(cb):
            try:
                cb(status)
            except Exception as exc:  # noqa: BLE001
                applog.debug(f"dir_watch on_status failed: {exc}")
