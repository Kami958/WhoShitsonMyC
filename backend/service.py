"""唯一后端业务装配：把核心无界面能力注册到 3 模式调度器并对外提供本地 HTTP/SSE 服务。"""

from __future__ import annotations

import os
import sys
import threading
import time
import uuid
from typing import Any

from core import (
    applog,
    delete_history,
    dir_watch_store,
    fs_browse,
    fs_delete,
    fs_migrate,
    i18n,
    logsync,
    memprobe,
    migrate_journal,
    packenv,
    perf_probe,
    schedule_history,
    schedules,
    store,
    win_task,
    wingeom,
    winmsgs,
)
from core.dir_watch import DirWatchEngine
from core.compress import (
    CompressError,
    clear_session_cache,
    drop_cache_for,
    ensure_db_path,
    is_session_cached,
)
from core.differ import Diff, DiffError, SearchCancelled, build_diff_summary
from core.link_find import LinkFind, fixed_drives
from core.scanner import query_free_size
from core.snapshot import SnapshotError
from core.store_paths import _same_dir
from version import __version__ as APP_VERSION

from .danger_confirm import (
    CLI_DANGER_ACTIONS,
    build_danger_confirm_request,
    build_safety_risk_confirm_request,
    close_native_safety_risk_window,
    extract_delete_target_rels,
    show_native_danger_confirm,
    show_native_safety_risk_confirm,
)
from .events import EventHub
from .protocol import (
    ERR_ASK_EXPIRED,
    ERR_BUSY,
    ERR_CONFIRM_TIMEOUT,
    ERR_FORBIDDEN,
    ERR_GUI_UNAVAILABLE,
    ERR_GUI_INTERRUPTED,
    ERR_GUI_STEP_FAILED,
    ERR_GUI_DISCONNECTED,
    ERR_GUI_PAUSED,
    ERR_INTERNAL,
    ERR_INVALID_ARGS,
    ERR_SAFETY_RISK_REJECTED,
    ERR_SAFETY_RISK_TIMEOUT,
    ERR_USER_CANCELLED,
    MODE_DIRECT,
    MODE_LONG_TASK,
    MODE_SERIAL,
    err_envelope,
    ok_envelope,
)
from .runtime_state import install_file_for_runtime, remove_install_state
from .scan_worker import run_isolated_scan
from .scheduler import BackendScheduler, TaskContext
from .server import BackendHttpServer
from .trigger_engine import TriggerEngine


def _detect_system_lang() -> str:
    """无 UI 依赖地检测系统界面语言（zh / en，委托 ``core.i18n.detect_system_lang``）。"""
    return i18n.detect_system_lang()


def _with_settings_warnings(d: dict[str, Any]) -> dict[str, Any]:
    """给设置结果补上设置文件恢复与快照目录不可读的提示文案。"""
    if d.get("settings_recovered"):
        d["settings_warning"] = winmsgs._settings_recovered_message()
    if d.get("snapshot_dir_unavailable"):
        d["snapshot_dir_warning"] = winmsgs._snapshot_dir_error_message()
    return d


def _settings_error_payload(d: dict[str, Any]) -> dict[str, Any]:
    """把 store.apply_settings / reset 返回的错误码转为本地化错误载荷。"""
    code = str(d.get("error") or "")
    reason = str(d.get("reason") or "")
    if code == "snapshot_dir_not_saved":
        return {
            "ok": False,
            "error": winmsgs._snapshot_dir_not_saved_message(str(d.get("path") or "")),
            "code": code,
            "migrate": dict(d.get("migrate") or {}),
            "snapshot_dir_changed": False,
        }
    if code == "settings_write_failed":
        return {
            "ok": False,
            "error": winmsgs._settings_write_failed_message(reason),
            "code": code,
            "migrate": dict(d.get("migrate") or {}),
            "snapshot_dir_changed": False,
        }
    return {
        "ok": False,
        "error": winmsgs._data_dir_unavailable_message(str(d.get("path") or ""), reason),
        "code": code or "storage_unavailable",
    }


def _payload_has_bool_setting(args: Any, key: str, expected: bool) -> bool:
    """检查设置提交载荷中是否显式将指定布尔键设为 ``expected``（复用 ``store_values._as_bool``）。"""
    if not isinstance(args, dict):
        return False
    from core.store_values import _as_bool

    candidates = [args]
    nested = args.get("payload")
    if isinstance(nested, dict):
        candidates.append(nested)
    for item in candidates:
        if key not in item:
            continue
        parsed = _as_bool(item.get(key), default=not expected)
        if parsed is expected:
            return True
    return False


def _is_disabling_safety_risk_prompt(args: Any) -> bool:
    """判断设置提交载荷是否试图将 safety_risk_prompt 置为关闭。"""
    return _payload_has_bool_setting(args, "safety_risk_prompt", False)


def _is_enabling_ai_gui_allow_danger(args: Any) -> bool:
    """判断设置提交载荷是否试图将 ai_gui_allow_danger 置为开启。"""
    return _payload_has_bool_setting(args, "ai_gui_allow_danger", True)


def _is_enabling_cli_auto_approve_danger(args: Any) -> bool:
    """判断设置提交载荷是否试图将 cli_auto_approve_danger 置为开启。"""
    return _payload_has_bool_setting(args, "cli_auto_approve_danger", True)


def _cli_protected_setting_violation(args: Any) -> tuple[str, str, str] | None:
    """检查外部 CLI 设置提交是否越权修改桌面专属安全开关。"""
    if _is_disabling_safety_risk_prompt(args):
        return (
            "safety_risk_prompt",
            "安全限制：禁止通过外部命令行关闭数据安全风险提醒（safety_risk_prompt），仅支持由您本人在桌面弹窗或软件设置页更改。",
            "Disabling safety_risk_prompt via external CLI is forbidden. Please change it in desktop UI settings or the risk dialog.",
        )
    if _is_enabling_ai_gui_allow_danger(args):
        return (
            "ai_gui_allow_danger",
            "安全限制：禁止通过外部命令行开启允许 AI 操控界面执行危险操作（ai_gui_allow_danger），仅支持由您本人在桌面软件设置页更改。",
            "Enabling ai_gui_allow_danger via external CLI is forbidden. Please change it manually in desktop UI settings.",
        )
    if _is_enabling_cli_auto_approve_danger(args):
        return (
            "cli_auto_approve_danger",
            "安全限制：禁止通过外部命令行开启 CLI 高危操作免确认（cli_auto_approve_danger），仅支持由您本人在桌面软件设置页更改。",
            "Enabling cli_auto_approve_danger via external CLI is forbidden. Please change it manually in desktop UI settings.",
        )
    return None


def _enrich_snapshot_dict(
    item: dict[str, Any],
    pinned_keys: set[str],
    size_source: str,
) -> dict[str, Any]:
    """为快照摘要补齐权威 ``pinned`` 与按当前口径计算的 ``display_size``。"""
    out = dict(item)
    p = str(out.get("path") or "")
    key = os.path.normcase(os.path.abspath(p)) if p else ""
    out["pinned"] = bool(key and key in pinned_keys)
    actual_recorded = bool(out.get("actual_size_recorded"))
    if size_source == "actual" and actual_recorded:
        out["display_size"] = int(out.get("actual_size_total") or 0)
    else:
        out["display_size"] = int(out.get("total_size") or 0)
    return out


def _sort_and_slice_diff_nodes(
    nodes: list[Any],
    *,
    sort: str = "",
    limit: int = 0,
) -> tuple[list[Any], int]:
    """统一对比节点排序与截断口径（供 CLI 与桌面端共用）。"""
    total = len(nodes)
    key_name = str(sort or "").strip().lower()
    ordered = list(nodes)
    if key_name in ("delta", "delta-desc"):
        ordered.sort(
            key=lambda n: (
                -abs(int(getattr(n, "delta", 0) or 0)),
                -int(getattr(n, "new_size", 0) or 0),
                str(getattr(n, "path", "") or "").lower(),
            )
        )
    elif key_name in ("size", "size-desc"):
        ordered.sort(
            key=lambda n: (
                -int(getattr(n, "new_size", 0) or 0),
                -abs(int(getattr(n, "delta", 0) or 0)),
                str(getattr(n, "path", "") or "").lower(),
            )
        )
    elif key_name in ("name", "name-asc"):
        ordered.sort(key=lambda n: str(getattr(n, "path", "") or "").lower())
    elif key_name == "name-desc":
        ordered.sort(key=lambda n: str(getattr(n, "path", "") or "").lower(), reverse=True)
    elif key_name in ("mtime", "mtime-desc"):
        ordered.sort(
            key=lambda n: (
                -int(getattr(n, "mtime", 0) or 0),
                str(getattr(n, "path", "") or "").lower(),
            )
        )
    lim = int(limit or 0)
    if lim > 0:
        ordered = ordered[:lim]
    return ordered, total


def _normalize_safety_risk_decision(raw: Any) -> tuple[str, bool]:
    """统一解析原生风险确认弹窗或测试回调的返回值。"""
    if isinstance(raw, dict):
        dec = str(raw.get("decision") or raw.get("result") or "rejected").strip().lower()
        dont_remind = bool(raw.get("dont_remind", False))
    else:
        dec = str(raw or "rejected").strip().lower()
        dont_remind = False
    if dec in ("accepted", "confirmed", "ok", "yes"):
        return "accepted", dont_remind
    if dec == "timeout":
        return "timeout", False
    return "rejected", False


DEFAULT_CLI_COMPARE_IDLE_TTL_S = 1800.0


def _resolve_cli_compare_idle_ttl(override: float | None = None) -> float:
    """解析 CLI 对比会话无操作自动关闭阈值（秒）；<=0 表示禁用。"""
    if override is not None:
        return float(override)
    raw = os.environ.get("WSMC_CLI_COMPARE_IDLE_TTL_S", "").strip()
    if raw:
        try:
            return float(raw)
        except ValueError:
            pass
    return DEFAULT_CLI_COMPARE_IDLE_TTL_S


class BackendService:
    """无 UI 依赖的唯一后端核心服务（供桌面窗口、托盘常驻与外部 CLI 共用）。"""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        web_dir: str | None = None,
        cache_static: bool | None = None,
        runtime_file: str | None = None,
        use_isolated_scan: bool = True,
        enable_trigger_engine: bool = True,
        enable_dir_watch: bool = True,
        etw_session_name: str | None = None,
        on_no_gui_ask: Any = None,
        on_open_gui: Any = None,
        on_shutdown: Any = None,
        on_dir_watch_notify: Any = None,
        danger_confirmer: Any = None,
        safety_risk_confirmer: Any = None,
        cli_compare_idle_ttl_s: float | None = None,
    ) -> None:
        self.hub = EventHub()
        self._diff_lock = threading.Lock()
        self._danger_confirm_lock = threading.Lock()
        self._danger_confirmer = danger_confirmer
        self._safety_risk_lock = threading.Lock()
        self._safety_state_lock = threading.Lock()
        self._safety_risk_confirmer = safety_risk_confirmer
        self._safety_risk_accepted = False
        self._safety_risk_rejected_exiting = False
        self._active_safety_hwnd = 0
        self._safety_external_cancel = None
        self._diff: Diff | None = None
        self._diff_key: tuple[str, str, str] | None = None
        self._diff_source: str = ""
        self._cli_compare_idle_ttl_s = _resolve_cli_compare_idle_ttl(cli_compare_idle_ttl_s)
        self._diff_gui_attached = False
        self._diff_generation = 0
        self._diff_last_activity_mono = 0.0
        self._diff_idle_timer: threading.Timer | None = None
        self._preheat_token = 0
        self._last_link_find: LinkFind | None = None
        self._use_isolated_scan = bool(use_isolated_scan)
        self._uninstalled = False
        self._on_open_gui = on_open_gui
        self._gui_req_lock = threading.Lock()
        self._gui_exec_lock = threading.Lock()
        self._pending_gui_requests: dict[str, dict[str, Any]] = {}
        self._gui_control_disconnected: bool = False
        self._gui_disconnected_at: float = 0.0
        self._gui_disconnect_cooldown_s: float = 5.0
        self._gui_reject_cooldown_s: float = 30.0
        self._gui_active_cooldown_s: float = 5.0
        self._gui_collab_opening_until: float = 0.0
        self._on_dir_watch_notify = on_dir_watch_notify
        self._pending_open_dirwatch_tab: str = ""
        self._pending_open_dirwatch_until: float = 0.0
        self._schedule_runs_lock = threading.Lock()
        self._running_schedule_runs: dict[int, dict[str, Any]] = {}

        effective_no_gui_ask = (
            on_no_gui_ask
            if callable(on_no_gui_ask)
            else ((lambda _ask: on_open_gui()) if callable(on_open_gui) else None)
        )
        self.scheduler = BackendScheduler(
            self.hub,
            on_no_gui_ask=effective_no_gui_ask,
            status_extra_provider=self._status_extra,
        )
        self.server = BackendHttpServer(
            self.scheduler,
            self.hub,
            host=host,
            port=port,
            web_dir=web_dir,
            cache_static=cache_static,
            runtime_file=runtime_file,
            app_version=APP_VERSION,
            on_open_gui=on_open_gui,
            on_shutdown=self._on_server_shutdown(on_shutdown),
            pre_dispatch_guard=self._guard_cli_action,
        )
        self.trigger_engine = (
            TriggerEngine(
                dispatch_fn=self.scheduler.dispatch,
                is_idle_fn=self.scheduler.is_idle,
            )
            if enable_trigger_engine
            else None
        )
        resolved_etw_name = (
            str(etw_session_name or "").strip()
            or os.environ.get("WSMC_DIR_WATCH_ETW_SESSION", "").strip()
        )
        if not resolved_etw_name and (
            runtime_file is not None or os.environ.get("PYTEST_CURRENT_TEST")
        ):
            # 测试或多实例隔离态自动分配独立 ETW 会话名，绝不抢占/误杀正式托盘会话
            resolved_etw_name = f"WhoShitsOnMyC_DirWatch_{os.getpid()}_{uuid.uuid4().hex[:6]}"
        self.dir_watch = (
            DirWatchEngine(
                on_event=self._on_dir_watch_event,
                on_status=self._on_dir_watch_status,
                on_notify=self._on_dir_watch_notify_cb,
                etw_session_name=resolved_etw_name or None,
            )
            if enable_dir_watch
            else None
        )
        self._register_all_actions()

    @property
    def port(self) -> int:
        return self.server.port

    @property
    def instance_id(self) -> str:
        return self.server.instance_id

    @property
    def gui_token(self) -> str:
        return self.server.gui_token

    def start(self) -> int:
        try:
            schedule_history.reconcile_stale_running(self._active_schedule_run_ids())
        except Exception as exc:  # noqa: BLE001
            applog.warn(f"reconcile stale schedule history on start failed: {exc}")
        port = self.server.start()
        if self.trigger_engine is not None:
            self.trigger_engine.start()
        if self.dir_watch is not None:
            self.dir_watch.start()
        return port

    def stop(self) -> None:
        if self.dir_watch is not None:
            self.dir_watch.stop()
        if self.trigger_engine is not None:
            self.trigger_engine.stop()
        self.server.stop()

    def request_open_dir_watch_ui(self, tab: str = "events") -> None:
        """通知桌面主界面打开目录监控弹窗（兼容主窗正在启动的延迟拉取）。"""
        t = "events" if str(tab or "").strip() == "events" else "rules"
        self._pending_open_dirwatch_tab = t
        self._pending_open_dirwatch_until = time.monotonic() + 20.0
        self.hub.emit("open-dir-watch", {"tab": t})

    def _on_dir_watch_event(self, event: dict[str, Any]) -> None:
        self.hub.emit("dir-watch-event", event)

    def _on_dir_watch_status(self, status: dict[str, Any]) -> None:
        self.hub.emit("dir-watch-status", status)

    def _on_dir_watch_notify_cb(self, event: dict[str, Any]) -> None:
        cb = self._on_dir_watch_notify
        if callable(cb):
            try:
                cb(event)
            except Exception as exc:  # noqa: BLE001
                applog.warn(f"dir_watch notify callback failed: {exc}")

    def _on_server_shutdown(self, user_cb: Any):
        def _cb() -> None:
            with self._gui_req_lock:
                pending_gui = list(self._pending_gui_requests.values())
                self._pending_gui_requests.clear()
            for entry in pending_gui:
                entry["result"] = {
                    "error": i18n.t(
                        "后台服务正在退出，无法响应界面请求。",
                        "Backend service is shutting down; desktop GUI is unavailable.",
                    ),
                    "code": ERR_GUI_UNAVAILABLE,
                }
                entry["event"].set()
            try:
                drop_cache = bool(store.get_temp_cleanup())
            except Exception:  # noqa: BLE001
                drop_cache = False
            self._close_diff_locked(drop_decompress_cache=drop_cache)
            if drop_cache:
                try:
                    clear_session_cache()
                except Exception as exc:  # noqa: BLE001
                    applog.warn(f"shutdown clear session cache failed: {exc}")
            if callable(user_cb):
                user_cb()

        return _cb

    def is_safety_risk_accepted(self) -> bool:
        """本次运行是否已通过数据安全风险确认（永久不再提醒或本次已点同意）。"""
        if self._safety_risk_accepted:
            return True
        try:
            return not bool(store.get_safety_risk_prompt())
        except Exception:  # noqa: BLE001
            return False

    def _schedule_reject_shutdown(self) -> None:
        """用户拒绝或超时未确认数据安全风险时，在响应送达后退出后台与关联桌面窗口。"""
        def _do_stop() -> None:
            time.sleep(0.12)
            try:
                self.scheduler.cancel_task()
            except Exception:  # noqa: BLE001
                pass
            try:
                self.hub.emit("backend-shutdown", {"reason": "safety_risk_rejected"})
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.06)
            try:
                self.stop()
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(
            target=_do_stop,
            daemon=True,
            name="wsmc-safety-reject-shutdown",
        ).start()

    def _set_active_safety_hwnd(self, hwnd: int) -> None:
        with self._safety_state_lock:
            self._active_safety_hwnd = int(hwnd or 0)
            already_accepted = self._safety_risk_accepted
            already_rejected = self._safety_risk_rejected_exiting
        if hwnd and (already_accepted or already_rejected):
            close_native_safety_risk_window(int(hwnd), accepted=bool(already_accepted and not already_rejected))

    def _guard_cli_action(
        self,
        action: str,
        args: dict[str, Any],
        *,
        lang: str | None = None,
        source: str = "gui",
    ) -> dict[str, Any] | None:
        """外部 CLI 统一安全守卫：先防篡改安全开关，再验数据风险确认，最后验高危二次确认。"""
        if source != "cli":
            return None
        req_lang = lang or i18n.get_lang()

        # 1) 严禁外部 CLI 伪造桌面确认、伪造界面回执或关闭安全风险提醒开关
        if action == "safety.ack":
            msg = (
                "Data safety risk confirmation can only be completed by the user in the desktop UI."
                if req_lang == "en"
                else "数据安全风险确认只能由用户本人在软件桌面弹窗中完成，禁止外部命令行伪造提交。"
            )
            return err_envelope(ERR_FORBIDDEN, msg, details={"action": action})
        if action in ("gui.reply", "gui.keepalive", "gui.disconnect", "gui.resume"):
            msg = (
                "GUI control replies can only be sent by the desktop GUI client."
                if req_lang == "en"
                else "界面控制与回执只能由软件桌面端提交，禁止外部命令行伪造。"
            )
            return err_envelope(ERR_FORBIDDEN, msg, details={"action": action})
        if action in ("settings.apply", "settings.apply_migrate"):
            if isinstance(args, dict) and "payload" in args and args.get("payload") is not None and not isinstance(args.get("payload"), dict):
                msg = "Invalid settings payload." if req_lang == "en" else "设置参数格式无效。"
                return err_envelope(ERR_INVALID_ARGS, msg, details={"action": action})
            violation = _cli_protected_setting_violation(args)
            if violation is not None:
                setting_key, msg_zh, msg_en = violation
                msg = msg_en if req_lang == "en" else msg_zh
                return err_envelope(ERR_FORBIDDEN, msg, details={"action": action, "setting": setting_key})

        # 2) 数据安全风险确认门禁（与 GUI 共享设置项与本次运行确认状态）
        blocked_risk = self._guard_cli_safety_risk(action, args, lang=req_lang)
        if blocked_risk is not None:
            return blocked_risk

        # 3) 高危写操作逐次二次确认门禁
        return self._guard_cli_danger_action(action, args, lang=req_lang, source=source)

    def _guard_cli_safety_risk(
        self,
        action: str,
        args: dict[str, Any],
        *,
        lang: str = "zh",
    ) -> dict[str, Any] | None:
        """外部 CLI 首次调用数据安全风险确认门禁；拒绝或超时直接退出软件并阻断 AI。"""
        if self.is_safety_risk_accepted():
            return None

        # wsmc help config 的只读探测：不弹窗也不退后台，交由 help 降级提示
        if action == "settings.schema" and bool((args or {}).get("_help_probe")):
            msg = (
                "Data safety risk confirmation is still pending."
                if lang == "en"
                else "尚未完成数据安全风险确认。"
            )
            return err_envelope(ERR_SAFETY_RISK_REJECTED, msg, details={"action": action, "pending": True})

        confirmer = self._safety_risk_confirmer or show_native_safety_risk_confirm
        with self._safety_risk_lock:
            with self._safety_state_lock:
                if self.is_safety_risk_accepted():
                    return None
                if self._safety_risk_rejected_exiting:
                    msg = (
                        "User declined the data safety risk notice; WhoShitsOnMyC is exiting. AI must stop immediately and must not retry automatically; only retry via CLI if the user explicitly asks to try again, or after the user reopens the app and accepts."
                        if lang == "en"
                        else "用户已拒绝数据安全风险确认，软件正在退出。AI 必须立即停止所有磁盘操作且禁止自行重试；仅当用户明确要求再试一次，或重新打开软件并同意后方可继续。"
                    )
                    return err_envelope(
                        ERR_SAFETY_RISK_REJECTED,
                        msg,
                        details={"action": action, "dialog": "safety_risk", "exiting": True},
                    )
            try:
                theme = store.resolve_theme(store.get_theme())
            except Exception:  # noqa: BLE001
                theme = "light"
            confirm_timeout_s = self._get_cli_confirm_timeout_s()
            req = build_safety_risk_confirm_request(
                action=action, lang=lang, theme=theme, timeout_s=confirm_timeout_s
            )
            import inspect

            sig = inspect.signature(confirmer)
            accepts_on_hwnd = "on_hwnd" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            if accepts_on_hwnd:
                raw_res = confirmer(req, on_hwnd=self._set_active_safety_hwnd)
            else:
                raw_res = confirmer(req)
            decision, dont_remind = _normalize_safety_risk_decision(raw_res)

            with self._safety_state_lock:
                self._active_safety_hwnd = 0
                # 若弹窗期间用户已在 GUI 完成同意或拒绝，以最新共享状态为准
                if self.is_safety_risk_accepted():
                    return None
                if self._safety_risk_rejected_exiting:
                    decision = "rejected"
                elif decision == "accepted":
                    self._safety_risk_accepted = True
                else:
                    self._safety_risk_rejected_exiting = True

            if decision == "accepted":
                if dont_remind:
                    try:
                        store.set_safety_risk_prompt(False)
                        self.hub.emit("settings-applied", {"ok": True, **self._act_get_settings({})})
                    except Exception as exc:  # noqa: BLE001
                        applog.warn(f"persist safety_risk_prompt=False failed: {exc}")
                return None

            self._schedule_reject_shutdown()
            if decision == "timeout":
                msg = (
                    f"Data safety risk confirmation timed out ({confirm_timeout_s}s); WhoShitsOnMyC has exited. AI must stop immediately and must not retry automatically; only retry via CLI if the user explicitly asks to try again, or after the user reopens the app and accepts."
                    if lang == "en"
                    else f"等待数据安全风险确认超时（{confirm_timeout_s} 秒），软件已自动退出。AI 必须立即停止所有磁盘操作且禁止自行重试；仅当用户明确指示再试一次（重新拉起并弹窗确认），或重新打开软件并同意后方可继续。"
                )
                return err_envelope(
                    ERR_SAFETY_RISK_TIMEOUT,
                    msg,
                    details={"action": action, "dialog": "safety_risk", "exiting": True},
                )
            msg = (
                "User declined the data safety risk notice; WhoShitsOnMyC has exited. AI must stop immediately and must not retry automatically; only retry via CLI if the user explicitly asks to try again, or after the user reopens the app and accepts."
                if lang == "en"
                else "用户已拒绝数据安全风险确认，软件已退出。AI 必须立即停止所有磁盘操作且禁止自行重试；仅当用户明确要求重新发起确认，或重新打开软件并同意后方可继续。"
            )
            return err_envelope(
                ERR_SAFETY_RISK_REJECTED,
                msg,
                details={"action": action, "dialog": "safety_risk", "exiting": True},
            )

    def _get_cli_confirm_timeout_s(self) -> int:
        try:
            return max(15, int(store.get_cli_confirm_timeout() or 180))
        except Exception:  # noqa: BLE001
            return 180

    def _probe_delete_target_meta(
        self,
        target: str,
        *,
        hint_size: Any = None,
        hint_is_dir: Any = None,
    ) -> tuple[bool, int]:
        """删除执行前轻量探测目标是否为目录及已知体积，供删除日志留档。"""
        is_dir = False
        if isinstance(hint_is_dir, bool):
            is_dir = hint_is_dir
        elif target:
            try:
                is_dir = os.path.isdir(fs_delete._extended_path(target))
            except OSError:
                is_dir = False

        size = 0
        try:
            if hint_size is not None and int(hint_size) > 0:
                size = int(hint_size)
        except (TypeError, ValueError):
            size = 0
        if size <= 0 and target:
            with self._diff_lock:
                diff = self._diff
                if diff is not None and hasattr(diff, "lookup_path_size"):
                    try:
                        sz = diff.lookup_path_size(target)
                        if sz is not None and int(sz) > 0:
                            size = int(sz)
                    except Exception:  # noqa: BLE001
                        pass
            if size <= 0 and not is_dir:
                try:
                    st = os.lstat(fs_delete._extended_path(target))
                    if int(getattr(st, "st_size", 0) or 0) > 0:
                        size = int(st.st_size)
                except OSError:
                    pass
        return is_dir, size

    def _lookup_danger_known_sizes(self, action: str, args: dict[str, Any]) -> dict[str, int]:
        """高危确认前优先从当前活跃对比快照秒查已知精确体积，避免重新扫盘截断失真。"""
        payload = args or {}
        candidates: list[str] = []
        if action in ("compare.delete_path", "delete.start_batch"):
            root = str(payload.get("root") or "").strip()
            for rel in extract_delete_target_rels(action, payload):
                try:
                    candidates.append(fs_delete.resolve_compare_target(root, rel) if root else rel)
                except Exception:  # noqa: BLE001
                    candidates.append(os.path.join(root, rel) if root and rel else (rel or root))
            if action == "compare.delete_path" and root and not candidates:
                candidates.append(root)
        elif action in ("migrate.start", "migrate.remigrate", "migrate.restore"):
            src = str(payload.get("source") or payload.get("link") or "").strip()
            if src:
                candidates.append(src)
                if action in ("migrate.remigrate", "migrate.restore"):
                    rec = fs_migrate.get_link_record(src) or {}
                    if rec.get("target"):
                        candidates.append(str(rec.get("target") or ""))
        elif action in ("migrate.delete_old_target", "migrate.delete_link_backup"):
            link = str(payload.get("link") or payload.get("path") or "").strip()
            if link:
                rec = fs_migrate.get_link_record(link) or {}
                if action == "migrate.delete_old_target" and rec.get("old_target"):
                    candidates.append(str(rec.get("old_target") or ""))
                elif action == "migrate.delete_link_backup" and rec.get("backup"):
                    candidates.append(str(rec.get("backup") or ""))

        if not candidates:
            return {}
        known: dict[str, int] = {}
        with self._diff_lock:
            diff = self._diff
            if diff is None or not hasattr(diff, "lookup_path_size"):
                return {}
            for p in candidates:
                if not p:
                    continue
                try:
                    sz = diff.lookup_path_size(p)
                except Exception:  # noqa: BLE001
                    sz = None
                if sz is not None and sz >= 0:
                    known[p] = int(sz)
        return known

    def _guard_cli_danger_action(
        self,
        action: str,
        args: dict[str, Any],
        *,
        lang: str | None = None,
        source: str = "gui",
    ) -> dict[str, Any] | None:
        """外部 CLI 高危操作人工确认守卫（默认弹出独立原生确认窗；开启免确认开关后跳过）。"""
        if source != "cli" or action not in CLI_DANGER_ACTIONS:
            return None

        req_lang = lang or i18n.get_lang()
        is_ask_reply = action == "migrate.ask_reply"
        ask_id = 0
        ask_act = ""
        force_confirm = False

        if is_ask_reply:
            try:
                ask_id = int((args or {}).get("ask_id") or (args or {}).get("askId") or 0)
            except (TypeError, ValueError):
                ask_id = 0
            ask_act = str((args or {}).get("action") or "").strip().lower()
            if ask_act == "abort":
                ask_act = "cancel"
            with i18n.lang_scope(req_lang):
                if ask_act not in ("continue", "cancel", "force"):
                    return err_envelope(
                        ERR_INVALID_ARGS,
                        i18n.t(
                            "无效的回复动作，仅支持 continue / force / cancel。",
                            "Invalid reply action; expected continue, force, or cancel.",
                        ),
                    )
                pending = self.scheduler.get_pending_ask(ask_id)
                if pending is None:
                    return err_envelope(
                        ERR_ASK_EXPIRED,
                        i18n.t("这次询问已经过期", "This prompt has expired"),
                    )
                kind = str(pending.get("kind") or "").strip().lower()
                if kind in ("nowatch", "blocked") and ask_act != "cancel":
                    return err_envelope(
                        ERR_INVALID_ARGS,
                        i18n.t(
                            "当前暂停状态仅支持取消中止（cancel）。",
                            "This prompt only accepts 'cancel'.",
                        ),
                    )
                if kind in ("locks", "loop") and ask_act == "force":
                    return err_envelope(
                        ERR_INVALID_ARGS,
                        i18n.t(
                            "当前阶段不支持强制切换（force），请关闭占用程序后选 continue 或 cancel。",
                            "'force' is not allowed at this stage; use 'continue' or 'cancel'.",
                        ),
                    )
            if ask_act == "cancel":
                return None
            force_confirm = ask_act == "force"
        else:
            # 若当前已有长任务占用，直接返回忙碌而不白弹确认窗
            if not self.scheduler.is_idle():
                st = self.scheduler.get_status()
                return err_envelope(
                    ERR_BUSY,
                    i18n.t(
                        "当前有任务正在执行，请等待其完成或先取消。",
                        "Another task is currently running. Wait for it to finish or cancel it first.",
                    ),
                    details={"active_task": st.get("active_task")},
                )

        if not force_confirm:
            try:
                if store.get_cli_auto_approve_danger():
                    return None
            except Exception:  # noqa: BLE001
                pass

        confirmer = self._danger_confirmer or show_native_danger_confirm
        with self._danger_confirm_lock:
            # 锁内二次复核：防止等待锁期间免确认开关已打开或状态变更导致白弹确认窗
            if not force_confirm:
                try:
                    if store.get_cli_auto_approve_danger():
                        return None
                except Exception:  # noqa: BLE001
                    pass
            req_args = dict(args or {})
            if is_ask_reply:
                pending_locked = self.scheduler.get_pending_ask(ask_id)
                if pending_locked is None:
                    with i18n.lang_scope(req_lang):
                        return err_envelope(
                            ERR_ASK_EXPIRED,
                            i18n.t("这次询问已经过期", "This prompt has expired"),
                        )
                req_args = {**dict(pending_locked), **req_args, "ask_action": ask_act}
            elif not self.scheduler.is_idle():
                st = self.scheduler.get_status()
                return err_envelope(
                    ERR_BUSY,
                    i18n.t(
                        "当前有任务正在执行，请等待其完成或先取消。",
                        "Another task is currently running. Wait for it to finish or cancel it first.",
                    ),
                    details={"active_task": st.get("active_task")},
                )
            try:
                theme = store.resolve_theme(store.get_theme())
            except Exception:  # noqa: BLE001
                theme = "light"
            known_sizes = {} if is_ask_reply else self._lookup_danger_known_sizes(action, args)
            confirm_timeout_s = self._get_cli_confirm_timeout_s()
            req = build_danger_confirm_request(
                action,
                req_args,
                lang=req_lang,
                theme=theme,
                known_sizes=known_sizes,
                timeout_s=confirm_timeout_s,
            )
            decision = str(confirmer(req) or "cancelled").strip().lower()

        if decision == "confirmed":
            if is_ask_reply and self.scheduler.get_pending_ask(ask_id) is None:
                with i18n.lang_scope(req_lang):
                    return err_envelope(
                        ERR_ASK_EXPIRED,
                        i18n.t("这次询问已经过期", "This prompt has expired"),
                    )
            return None
        if decision == "timeout":
            msg = (
                f"Desktop danger confirmation timed out ({confirm_timeout_s}s); this operation was cancelled while the app remains running."
                if req_lang == "en"
                else f"等待桌面高危操作确认窗超时（{confirm_timeout_s} 秒），已自动取消本次操作（软件仍在运行，可与用户确认后重试或继续其他操作）。"
            )
            return err_envelope(
                ERR_CONFIRM_TIMEOUT,
                msg,
                details={"action": action, "dialog": "danger_confirm", "exiting": False},
            )
        msg = (
            "User cancelled this operation in the desktop danger confirmation dialog (the app remains running)."
            if req_lang == "en"
            else "用户已在桌面高危操作确认窗中取消本次操作（软件仍在运行，仅本次操作未执行）。"
        )
        return err_envelope(
            ERR_USER_CANCELLED,
            msg,
            details={"action": action, "dialog": "danger_confirm", "exiting": False},
        )

    def _active_compare_info_unlocked(self) -> dict[str, Any] | None:
        key = self._diff_key
        if not key:
            return None
        old_path, new_path, basis = key
        is_browse = bool(
            old_path
            and new_path
            and os.path.normcase(os.path.abspath(str(old_path)))
            == os.path.normcase(os.path.abspath(str(new_path)))
        )
        info: dict[str, Any] = {
            "old_path": old_path,
            "new_path": new_path,
            "basis": basis,
            "source": self._diff_source,
            "is_browse": is_browse,
        }
        diff = self._diff
        if diff is not None:
            old_meta = getattr(diff, "old_meta", None)
            new_meta = getattr(diff, "new_meta", None)
            root = (
                (getattr(new_meta, "root", "") if new_meta is not None else "")
                or (getattr(old_meta, "root", "") if old_meta is not None else "")
            )
            info["root"] = str(root or "")
            info["total_delta"] = int(getattr(diff, "total_delta", 0) or 0)
            if old_meta is not None:
                info["old_scanned_at"] = float(getattr(old_meta, "scanned_at", 0) or 0)
                info["old_note"] = str(getattr(old_meta, "note", "") or "")
                try:
                    info["old_total_size"] = int(diff.side_total(old_meta))
                except Exception:  # noqa: BLE001
                    info["old_total_size"] = int(getattr(old_meta, "total_size", 0) or 0)
            if new_meta is not None:
                info["new_scanned_at"] = float(getattr(new_meta, "scanned_at", 0) or 0)
                info["new_note"] = str(getattr(new_meta, "note", "") or "")
                try:
                    info["new_total_size"] = int(diff.side_total(new_meta))
                except Exception:  # noqa: BLE001
                    info["new_total_size"] = int(getattr(new_meta, "total_size", 0) or 0)
        if (
            diff is not None
            and self._diff_source == "cli"
            and not self._diff_gui_attached
            and self._cli_compare_idle_ttl_s > 0
        ):
            info["auto_close_after_s"] = int(round(self._cli_compare_idle_ttl_s))
        return info

    def _format_running_schedule_run_unlocked(self, entry: dict[str, Any], now_mono: float) -> dict[str, Any]:
        deadline = float(entry.get("countdown_deadline") or 0.0)
        phase = str(entry.get("phase") or "scanning")
        rem_s = 0
        if phase == "countdown" and deadline > 0.0:
            rem_s = max(0, int(round(max(0.0, deadline - now_mono))))
        detail = str(entry.get("trigger_detail") or "")
        return {
            "run_id": int(entry["run_id"]),
            "task_id": str(entry.get("task_id") or ""),
            "job_id": str(entry.get("job_id") or ""),
            "path": str(entry.get("path") or ""),
            "started_at": float(entry.get("started_at") or 0.0),
            "trigger_type": str(entry.get("trigger_type") or ""),
            "trigger_kind": str(entry.get("trigger_kind") or ""),
            "trigger_detail": detail,
            "reason": detail,
            "phase": phase,
            "countdown_remaining_s": rem_s,
        }

    def _get_running_schedule_runs(self) -> list[dict[str, Any]]:
        now_mono = time.monotonic()
        with self._schedule_runs_lock:
            items = [
                self._format_running_schedule_run_unlocked(entry, now_mono)
                for entry in self._running_schedule_runs.values()
            ]
        items.sort(key=lambda it: int(it["run_id"]), reverse=True)
        return items

    def _active_schedule_run_ids(self) -> set[int]:
        with self._schedule_runs_lock:
            return set(self._running_schedule_runs.keys())

    def _status_extra(self) -> dict[str, Any]:
        with self._diff_lock:
            active = self._active_compare_info_unlocked()
        return {
            "active_compare": active,
            "gui_auto_sync_compare": bool(active and time.monotonic() < float(self._gui_collab_opening_until or 0.0)),
            "safety_risk_accepted": self.is_safety_risk_accepted(),
            "dir_watch": self.dir_watch.get_summary() if self.dir_watch is not None else None,
            "running_schedule_runs": self._get_running_schedule_runs(),
        }

    # ---- 唯一活跃对比会话管理 --------------------------------------------

    def _cancel_diff_idle_timer_unlocked(self) -> None:
        timer = self._diff_idle_timer
        self._diff_idle_timer = None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:  # noqa: BLE001
                pass

    def _schedule_cli_diff_idle_timer_unlocked(self, delay_s: float, generation: int) -> None:
        self._cancel_diff_idle_timer_unlocked()
        timer = threading.Timer(
            max(0.01, float(delay_s)),
            self._on_cli_compare_idle_timeout,
            args=(generation,),
        )
        timer.daemon = True
        timer.name = f"wsmc-cli-diff-ttl-{generation}"
        self._diff_idle_timer = timer
        timer.start()

    def _touch_diff_session_unlocked(self, source: str) -> None:
        if self._diff is None:
            self._cancel_diff_idle_timer_unlocked()
            return
        src = str(source or "gui").strip().lower()
        if src != "cli":
            # 桌面 GUI 一旦打开、同步或操作对比会话，立即接管并不再受 CLI 超时回收影响
            self._diff_gui_attached = True
            self._cancel_diff_idle_timer_unlocked()
            return
        if self._diff_source == "cli" and not self._diff_gui_attached and self._cli_compare_idle_ttl_s > 0:
            self._diff_generation += 1
            self._diff_last_activity_mono = time.monotonic()
            self._schedule_cli_diff_idle_timer_unlocked(
                self._cli_compare_idle_ttl_s,
                self._diff_generation,
            )

    def _on_cli_compare_idle_timeout(self, expected_gen: int) -> None:
        if not self.scheduler.is_idle():
            with self._diff_lock:
                if (
                    self._diff_generation == expected_gen
                    and self._diff is not None
                    and self._diff_source == "cli"
                    and not self._diff_gui_attached
                    and self._cli_compare_idle_ttl_s > 0
                ):
                    self._schedule_cli_diff_idle_timer_unlocked(
                        min(60.0, max(0.05, self._cli_compare_idle_ttl_s)),
                        expected_gen,
                    )
            return
        with self._diff_lock:
            if (
                self._diff_generation != expected_gen
                or self._diff is None
                or self._diff_source != "cli"
                or self._diff_gui_attached
            ):
                return
            self._close_diff_unlocked(drop_decompress_cache=True)
        applog.info(
            f"cli compare session auto-closed after idle timeout | ttl_s={self._cli_compare_idle_ttl_s}"
        )
        self.hub.emit("compare-closed", {"source": "cli", "reason": "idle_timeout"})

    def _close_diff_unlocked(self, *, drop_decompress_cache: bool = False) -> None:
        self._diff_generation += 1
        self._cancel_diff_idle_timer_unlocked()
        self._diff_gui_attached = False
        self._diff_last_activity_mono = 0.0
        self._preheat_token += 1
        key = self._diff_key
        if self._diff is not None:
            try:
                self._diff.close()
            except Exception:  # noqa: BLE001
                pass
            self._diff = None
            self._diff_key = None
            self._diff_source = ""
        if drop_decompress_cache and key:
            for path in key[:2]:
                try:
                    if path:
                        drop_cache_for(path)
                except Exception:  # noqa: BLE001
                    pass

    def _close_diff_locked(self, *, drop_decompress_cache: bool = False) -> None:
        with self._diff_lock:
            self._close_diff_unlocked(drop_decompress_cache=drop_decompress_cache)

    def _close_diff_if_matches(self, path: str) -> None:
        raw = str(path or "").strip()
        if not raw:
            return
        norm_target = os.path.normcase(os.path.abspath(raw))
        with self._diff_lock:
            key = self._diff_key
            if not key:
                return
            for side in key[:2]:
                if side and os.path.normcase(os.path.abspath(str(side))) == norm_target:
                    self._close_diff_unlocked()
                    return

    @staticmethod
    def _scope_values(*values: Any) -> list[str] | None:
        """收集任务涉及的路径范围，无法确定时交给调度器按全局范围处理。"""
        out: list[str] = []
        for raw in values:
            if isinstance(raw, (list, tuple, set)):
                candidates = raw
            else:
                candidates = (raw,)
            for value in candidates:
                text = str(value or "").strip()
                if text and text not in out:
                    out.append(text)
        return out or None

    def _task_scope_root(self, args: dict[str, Any]) -> list[str] | None:
        return self._scope_values(args.get("root"))

    def _task_scope_delete(self, args: dict[str, Any]) -> list[str] | None:
        # 批量删除的 root 是统一安全边界。即使目标只有其中一项，扫描/查看同一根时
        # 仍需保守互斥，避免快照或目录树在修改过程中被读取。
        return self._scope_values(args.get("root"))

    def _task_scope_migrate(self, args: dict[str, Any]) -> list[str] | None:
        return self._scope_values(
            args.get("_pre_src"),
            args.get("_pre_dst"),
            args.get("_pre_target"),
            args.get("source"),
            args.get("dest"),
            args.get("link"),
        )

    def _task_scope_link_find(self, args: dict[str, Any]) -> list[str] | None:
        prepared = args.get("_prepared_lf")
        target = prepared.get("target") if isinstance(prepared, dict) else None
        mode = str(
            (prepared or {}).get("mode") if isinstance(prepared, dict) else args.get("mode") or "scan"
        ).strip().lower()
        values: list[str] = []
        if target:
            values.append(str(target))
        if mode == "snapshot":
            snapshot = str(
                (prepared or {}).get("snapshot")
                if isinstance(prepared, dict)
                else args.get("snapshot") or ""
            ).strip()
            if snapshot:
                try:
                    root = str(store.snapshot_info(snapshot).root or "").strip()
                except Exception:  # noqa: BLE001
                    return None
                if root:
                    values.append(root)
        else:
            drives = (
                (prepared or {}).get("drives")
                if isinstance(prepared, dict)
                else args.get("drives")
            )
            if isinstance(drives, (list, tuple, set)):
                values.extend(str(d) for d in drives if str(d or "").strip())
        return self._scope_values(values)

    def _compare_busy_scope(self, args: dict[str, Any]) -> list[str] | None:
        """解析 compare 请求对应的快照扫描根，用于与活跃任务做交集判断。"""
        roots: list[str] = []
        direct_root = str(args.get("root") or "").strip()
        if direct_root:
            roots.append(direct_root)
        for key in ("old_path", "new_path"):
            raw = str(args.get(key) or "").strip()
            if not raw:
                continue
            try:
                root = str(store.snapshot_info(raw).root or "").strip()
            except Exception:  # noqa: BLE001
                return None
            if root:
                roots.append(root)
        if roots:
            return self._scope_values(roots)
        with self._diff_lock:
            active = self._active_compare_info_unlocked()
        root = str((active or {}).get("root") or "").strip()
        return [root] if root else None

    def _session_key(self, old_path: str, new_path: str) -> tuple[str, str, str]:
        try:
            basis = store.get_size_source()
        except Exception:  # noqa: BLE001
            basis = "actual"
        return (os.path.abspath(old_path), os.path.abspath(new_path), basis)

    def _ensure_diff_unlocked(self, old_path: str, new_path: str, source: str = "gui") -> tuple[Diff, bool]:
        src = str(source or "gui").strip().lower()
        key = self._session_key(old_path, new_path)
        changed = self._diff is None or self._diff_key != key
        if changed:
            prev_key = self._diff_key
            self._close_diff_unlocked(drop_decompress_cache=False)
            if prev_key:
                keep = {
                    os.path.abspath(old_path or ""),
                    os.path.abspath(new_path or ""),
                }
                for path in prev_key[:2]:
                    try:
                        if path and os.path.abspath(path) not in keep:
                            drop_cache_for(path)
                    except Exception:  # noqa: BLE001
                        pass
            t_open0 = time.perf_counter()
            old_db = ensure_db_path(old_path)
            new_db = ensure_db_path(new_path)
            self._diff = Diff(old_db, new_db, size_source=key[2])
            self._diff_key = key
            self._diff_source = src
            self._diff_gui_attached = src != "cli"
            self._touch_diff_session_unlocked(src)
            applog.debug(
                "compare session opened"
                f" | old={old_path} | new={new_path} | basis={key[2]}"
                f" | source={src} | elapsed_ms={(time.perf_counter() - t_open0) * 1000:.1f}"
            )
        else:
            self._touch_diff_session_unlocked(src)
        return self._diff, changed

    def _reuse_active_diff_unlocked(self, source: str) -> Diff | None:
        if self._diff is None:
            return None
        self._touch_diff_session_unlocked(source)
        return self._diff

    # ---- 3 模式动作注册 ---------------------------------------------------

    def _register_all_actions(self) -> None:
        r = self.scheduler.register

        # 1) 直通模式（不拿业务锁、长任务期间照常服务）
        r("app.health", MODE_DIRECT, lambda _a: self.server.health_payload())
        r("app.status", MODE_DIRECT, lambda _a: self.scheduler.get_status())
        r("safety.status", MODE_DIRECT, self._act_safety_status)
        r("safety.ack", MODE_DIRECT, self._act_safety_ack)
        r("settings.get", MODE_DIRECT, self._act_get_settings)
        r("settings.schema", MODE_DIRECT, self._act_settings_schema)
        r("settings.storage_status", MODE_DIRECT, self._act_storage_status)
        r("settings.probe_snapshot_dir", MODE_DIRECT, self._act_probe_snapshot_dir)
        r("settings.legacy_data", MODE_DIRECT, lambda _a: {"candidates": store.legacy_data_candidates()})
        r("settings.scan_legacy_conflicts", MODE_DIRECT, self._act_scan_legacy_conflicts)
        r("snapshots.list", MODE_DIRECT, self._act_list_snapshots)
        r("snapshots.list_folders", MODE_DIRECT, self._act_list_snapshot_folders)
        r("snapshots.read_infos", MODE_DIRECT, self._act_read_snapshot_infos)
        r("links.list", MODE_DIRECT, self._act_list_links)
        r("links.history", MODE_DIRECT, self._act_list_link_history)
        r("delete.history", MODE_DIRECT, self._act_delete_history)
        r("migrate.validate", MODE_DIRECT, self._act_validate_migrate)
        r("migrate.validate_remigrate", MODE_DIRECT, self._act_validate_remigrate)
        r("migrate.list_incomplete", MODE_DIRECT, lambda _a: {"ok": True, "entries": migrate_journal.pending_entries()})
        r("perf.list_drives", MODE_DIRECT, lambda _a: perf_probe.list_perf_drives())
        r("linkfind.list_drives", MODE_DIRECT, self._act_list_fixed_drives)
        r("fs.quick_places", MODE_DIRECT, self._act_fs_quick_places)
        r("fs.list_dir", MODE_DIRECT, self._act_fs_list_dir)
        r("linkfind.status", MODE_DIRECT, self._act_link_find_status)
        r("linkfind.result", MODE_DIRECT, self._act_link_find_result)
        r("log.get", MODE_DIRECT, self._act_get_log)
        r("log.append", MODE_DIRECT, self._act_append_log)
        r("log.format_export", MODE_DIRECT, lambda _a: {"ok": True, "text": applog.format_export()})
        r("log.clear", MODE_DIRECT, self._act_clear_log)
        r("compare.cache_status", MODE_DIRECT, self._act_compare_cache_status)
        r("compare.preheat_status", MODE_DIRECT, self._act_compare_preheat_status)
        r("compare.check_pending_paths", MODE_DIRECT, self._act_check_pending_paths)
        r("system.task_status", MODE_DIRECT, self._act_system_task_status)
        r("schedules.list", MODE_DIRECT, self._act_schedules_list)
        r("schedules.cancel_run", MODE_DIRECT, self._act_schedules_cancel_run)
        r("schedules.history", MODE_DIRECT, self._act_schedules_history)
        r("schedules.history_clear", MODE_DIRECT, self._act_schedules_history_clear)
        r("dirwatch.status", MODE_DIRECT, self._act_dirwatch_status)
        r("dirwatch.rules_list", MODE_DIRECT, self._act_dirwatch_rules_list)
        r("dirwatch.events_list", MODE_DIRECT, self._act_dirwatch_events_list)
        r("dirwatch.mark_read", MODE_DIRECT, self._act_dirwatch_mark_read)
        r("dirwatch.consume_open_panel", MODE_DIRECT, self._act_dirwatch_consume_open_panel)
        r("gui.snapshot", MODE_DIRECT, self._act_gui_snapshot)
        r("gui.act", MODE_DIRECT, self._act_gui_act)
        r("gui.done", MODE_DIRECT, self._act_gui_done)
        r("gui.stop", MODE_DIRECT, self._act_gui_stop)
        r("gui.reply", MODE_DIRECT, self._act_gui_reply)
        r("gui.keepalive", MODE_DIRECT, self._act_gui_keepalive)
        r("gui.disconnect", MODE_DIRECT, self._act_gui_disconnect)
        r("gui.resume", MODE_DIRECT, self._act_gui_resume)
        r("feedback.submit", MODE_DIRECT, self._act_feedback_submit)

        # 2) 串行模式（短业务锁，长任务运行中立刻拒绝 BUSY）
        r("snapshots.create_folder", MODE_SERIAL, self._act_create_folder)
        r("snapshots.move_to_folder", MODE_SERIAL, self._act_move_snapshot)
        r("snapshots.rename_folder", MODE_SERIAL, self._act_rename_folder)
        r("snapshots.delete_folder", MODE_SERIAL, self._act_delete_folder)
        r("snapshots.delete", MODE_SERIAL, self._act_delete_snapshot)
        r("snapshots.set_note", MODE_SERIAL, self._act_set_snapshot_note)
        r("snapshots.set_pinned", MODE_SERIAL, self._act_set_pinned, allow_while_busy=True)
        r("snapshots.set_order", MODE_SERIAL, self._act_set_snapshot_order, allow_while_busy=True)
        r("snapshots.set_sort", MODE_SERIAL, self._act_set_snapshot_sort, allow_while_busy=True)

        r("settings.set_language", MODE_SERIAL, self._act_set_language, allow_while_busy=True)
        r("settings.dismiss_v2_welcome", MODE_SERIAL, self._act_dismiss_v2_welcome, allow_while_busy=True)
        r("settings.dismiss_ui_feedback", MODE_SERIAL, self._act_dismiss_ui_feedback, allow_while_busy=True)
        r("settings.set_theme", MODE_SERIAL, self._act_set_theme, allow_while_busy=True)
        r("settings.set_window_size", MODE_SERIAL, self._act_set_window_size, allow_while_busy=True)
        r("settings.set_tool_panel", MODE_SERIAL, self._act_set_tool_panel, allow_while_busy=True)
        r("settings.set_tool_panel_width", MODE_SERIAL, self._act_set_tool_panel_width, allow_while_busy=True)
        r("settings.sync_tool_panel_state", MODE_SERIAL, self._act_sync_tool_panel_state, allow_while_busy=True)
        r("settings.set_snapshot_dir", MODE_SERIAL, self._act_set_snapshot_dir)
        r("settings.switch_data_root", MODE_SERIAL, self._act_switch_data_root)
        r("settings.import_legacy_data", MODE_SERIAL, self._act_import_legacy_data)
        r("settings.reset", MODE_SERIAL, self._act_reset_settings)
        r("settings.apply", MODE_SERIAL, self._act_apply_settings_router, allow_while_busy=True)

        r(
            "compare.open",
            MODE_SERIAL,
            self._act_compare_open,
            busy_scope_resolver=self._compare_busy_scope,
        )
        r(
            "compare.children",
            MODE_SERIAL,
            self._act_compare_children,
            busy_scope_resolver=self._compare_busy_scope,
        )
        r(
            "compare.search",
            MODE_SERIAL,
            self._act_compare_search,
            busy_scope_resolver=self._compare_busy_scope,
        )
        r("compare.close", MODE_SERIAL, self._act_compare_close, allow_while_busy=True)
        r(
            "compare.start_preheat",
            MODE_SERIAL,
            self._act_compare_start_preheat,
            busy_scope_resolver=self._compare_busy_scope,
        )
        r(
            "compare.delete_path",
            MODE_SERIAL,
            self._act_compare_delete_path,
            busy_scope_resolver=self._compare_busy_scope,
        )
        r("delete.clear_history", MODE_SERIAL, self._act_clear_delete_history)

        r("migrate.delete_link", MODE_SERIAL, self._act_delete_link)
        r("migrate.remove_record", MODE_SERIAL, self._act_remove_link_record)
        r("migrate.delete_old_target", MODE_SERIAL, self._act_delete_old_target)
        r("migrate.delete_link_backup", MODE_SERIAL, self._act_delete_link_backup)
        r("migrate.import_link", MODE_SERIAL, self._act_import_link)
        r("migrate.import_links", MODE_SERIAL, self._act_import_links)
        r("migrate.clear_history", MODE_SERIAL, self._act_clear_link_history)
        r("migrate.recover_incomplete", MODE_SERIAL, self._act_recover_incomplete)

        r("uninstall.wipe", MODE_SERIAL, self._act_uninstall_wipe)
        r("system.register_task", MODE_SERIAL, self._act_system_register_task)
        r("system.unregister_task", MODE_SERIAL, self._act_system_unregister_task)
        r("schedules.add", MODE_SERIAL, self._act_schedules_add, allow_while_busy=True)
        r("schedules.update", MODE_SERIAL, self._act_schedules_update, allow_while_busy=True)
        r("schedules.toggle", MODE_SERIAL, self._act_schedules_toggle, allow_while_busy=True)
        r("schedules.delete", MODE_SERIAL, self._act_schedules_delete, allow_while_busy=True)
        r("dirwatch.rules_add", MODE_SERIAL, self._act_dirwatch_rules_add, allow_while_busy=True)
        r("dirwatch.rules_update", MODE_SERIAL, self._act_dirwatch_rules_update, allow_while_busy=True)
        r("dirwatch.rules_toggle", MODE_SERIAL, self._act_dirwatch_rules_toggle, allow_while_busy=True)
        r("dirwatch.rules_delete", MODE_SERIAL, self._act_dirwatch_rules_delete, allow_while_busy=True)
        r("dirwatch.events_clear", MODE_SERIAL, self._act_dirwatch_events_clear, allow_while_busy=True)

        # 3) 长任务模式（独占唯一活跃任务槽，后台执行并广播 SSE）
        r(
            "scan.start",
            MODE_LONG_TASK,
            self._task_scan,
            task_kind="scan",
            precheck=self._precheck_scan,
            scope_resolver=self._task_scope_root,
        )
        r("settings.apply_migrate", MODE_LONG_TASK, self._task_apply_settings_migrate, task_kind="settings_migrate")
        r(
            "delete.start_batch",
            MODE_LONG_TASK,
            self._task_delete_batch,
            task_kind="delete_batch",
            precheck=self._precheck_delete_batch,
            scope_resolver=self._task_scope_delete,
        )
        r(
            "migrate.start",
            MODE_LONG_TASK,
            self._task_dir_migrate,
            task_kind="dir_migrate",
            precheck=self._precheck_dir_migrate,
            scope_resolver=self._task_scope_migrate,
        )
        r(
            "migrate.remigrate",
            MODE_LONG_TASK,
            self._task_dir_remigrate,
            task_kind="dir_remigrate",
            precheck=self._precheck_dir_remigrate,
            scope_resolver=self._task_scope_migrate,
        )
        r(
            "migrate.restore",
            MODE_LONG_TASK,
            self._task_dir_restore,
            task_kind="dir_restore",
            precheck=self._precheck_dir_restore,
            scope_resolver=self._task_scope_migrate,
        )
        r(
            "linkfind.start",
            MODE_LONG_TASK,
            self._task_link_find,
            task_kind="link_find",
            precheck=self._precheck_link_find,
            scope_resolver=self._task_scope_link_find,
        )
        r(
            "perf.start",
            MODE_LONG_TASK,
            self._task_perf_probe,
            task_kind="perf_test",
            scope_resolver=self._task_scope_root,
        )

    # ---- 直通实现 ---------------------------------------------------------

    def _act_safety_status(self, _args: dict[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "safety_risk_prompt": bool(store.get_safety_risk_prompt()),
            "session_accepted": bool(self._safety_risk_accepted),
            "accepted": self.is_safety_risk_accepted(),
        }

    def _act_safety_ack(self, args: dict[str, Any]) -> dict[str, Any]:
        req_source = str(args.get("_source") or "gui").strip().lower()
        if req_source != "gui":
            return {
                "ok": False,
                "code": ERR_FORBIDDEN,
                "error": i18n.t(
                    "数据安全风险确认只能由用户本人在软件桌面弹窗中完成。",
                    "Data safety risk confirmation can only be submitted from the desktop UI.",
                ),
            }
        accepted = bool(args.get("accepted", False))
        dont_remind = bool(args.get("dont_remind", False))
        # 仅持微秒级状态锁，绝不等待阻塞中的 CLI 原生弹窗锁，彻底避免 GUI 点拒绝/同意时被卡死
        with self._safety_state_lock:
            active_hwnd = int(self._active_safety_hwnd or 0)
            if accepted:
                self._safety_risk_accepted = True
                self._safety_risk_rejected_exiting = False
            else:
                self._safety_risk_accepted = False
                self._safety_risk_rejected_exiting = True

        if active_hwnd:
            close_native_safety_risk_window(active_hwnd, accepted=accepted)

        if accepted:
            if dont_remind:
                store.set_safety_risk_prompt(False)
                self.hub.emit("settings-applied", {"ok": True, **self._act_get_settings({})})
            return {
                "ok": True,
                "accepted": True,
                "safety_risk_prompt": bool(store.get_safety_risk_prompt()),
            }

        self._schedule_reject_shutdown()
        return {
            "ok": True,
            "accepted": False,
            "exiting": True,
            "safety_risk_prompt": bool(store.get_safety_risk_prompt()),
        }

    def _act_get_settings(self, _args: dict[str, Any]) -> dict[str, Any]:
        d = store.settings_dict()
        if d.get("error"):
            return {
                "error": winmsgs._data_dir_unavailable_message(
                    str(d.get("path") or ""), str(d.get("reason") or "")
                ),
            }
        _with_settings_warnings(d)
        d.update(
            {
                "version": APP_VERSION,
                "cpu_count": os.cpu_count() or 2,
                "is_admin": self.server.is_admin,
                "mft_platform_ok": os.name == "nt",
                "lang": store.get_lang() or i18n.get_lang(),
                "safety_risk_accepted": self.is_safety_risk_accepted(),
                "exe_path": os.path.abspath(sys.executable) if getattr(sys, "frozen", False) else "",
            }
        )
        return d

    def _act_settings_schema(self, args: dict[str, Any]) -> dict[str, Any]:
        category = str(args.get("category") or "").strip()
        raw_include_ui = args.get("include_ui", True)
        if isinstance(raw_include_ui, str):
            include_ui = raw_include_ui.strip().lower() not in ("0", "false", "no", "off")
        else:
            include_ui = bool(raw_include_ui)
        lang = str(args.get("lang") or i18n.get_lang() or "zh").strip().lower()
        data = store.settings_schema(lang, category=category, include_ui=include_ui)
        return {"ok": True, "version": APP_VERSION, **data}

    def _act_storage_status(self, _args: dict[str, Any]) -> dict[str, Any]:
        status = store.storage_status()
        status["ok"] = bool(status.get("ok"))
        status.setdefault("app_data_dir", "")
        status.setdefault("path", "")
        status.setdefault("account", "")
        status.setdefault("pointer_invalid", False)
        reason = str(status.get("reason") or "")
        if status.get("snapshot_dir_unavailable"):
            status["problem_path"] = str(status.get("path") or "")
            status["path"] = str(status.get("app_data_dir") or status.get("path") or "")
            status["message"] = winmsgs._snapshot_dir_choice_error_message(reason)
        elif not status["ok"]:
            status["message"] = winmsgs._data_dir_unavailable_message(
                str(status.get("app_data_dir") or status.get("path") or ""),
                reason,
            )
        return status

    def _act_probe_snapshot_dir(self, args: dict[str, Any]) -> dict[str, Any]:
        raw = str(args.get("path") or "").strip()
        if not raw:
            return {"error": i18n.t("目录路径为空", "Folder path is empty")}
        abspath = os.path.abspath(raw)
        reason = store.snapshot_dir_writable(abspath)
        if reason:
            return {"error": winmsgs._snapshot_dir_choice_error_message(reason), "code": reason}
        try:
            builtin = store.builtin_snapshot_dir()
        except OSError:
            builtin = ""
        return {
            "ok": True,
            "path": abspath,
            "snapshot_dir": abspath,
            "snapshot_dir_configured": abspath,
            "snapshot_dir_builtin": builtin,
            "snapshot_dir_is_custom": True,
        }

    def _act_scan_legacy_conflicts(self, args: dict[str, Any]) -> dict[str, Any]:
        path = str(args.get("path") or "")
        try:
            conflicts = store.scan_legacy_conflicts(path)
        except (store.DataDirUnavailable, OSError):
            return {
                "error": i18n.t(
                    "旧数据文件夹无法读取，请用该账户打开程序后重试。",
                    "The old data folder cannot be read. Open the app with that account and try again.",
                )
            }
        return {"ok": True, **conflicts}

    def _act_list_snapshots(self, _args: dict[str, Any]) -> Any:
        try:
            pinned_keys = {
                os.path.normcase(os.path.abspath(p))
                for p in (store.get_pinned_snapshots() or [])
                if p
            }
            size_src = store.get_size_source()
            return [
                _enrich_snapshot_dict(i.to_dict(), pinned_keys, size_src)
                for i in store.list_snapshots()
            ]
        except store.SnapshotDirUnavailable as exc:
            return {"error": winmsgs._snapshot_dir_error_message(exc.reason)}
        except OSError:
            return {"error": winmsgs._snapshot_dir_error_message()}

    def _act_list_snapshot_folders(self, _args: dict[str, Any]) -> Any:
        try:
            return store.list_snapshot_folders()
        except store.SnapshotDirUnavailable as exc:
            return {"error": winmsgs._snapshot_dir_error_message(exc.reason)}
        except OSError:
            return {"error": winmsgs._snapshot_dir_error_message()}

    def _act_read_snapshot_infos(self, args: dict[str, Any]) -> dict[str, Any]:
        paths = list(args.get("paths") or [])
        pinned_keys = {
            os.path.normcase(os.path.abspath(p))
            for p in (store.get_pinned_snapshots() or [])
            if p
        }
        size_src = store.get_size_source()
        items: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for raw in paths:
            if not isinstance(raw, str) or not raw.strip():
                continue
            path = os.path.abspath(raw.strip())
            try:
                items.append(
                    _enrich_snapshot_dict(
                        store.snapshot_info(path).to_dict(), pinned_keys, size_src
                    )
                )
            except Exception as exc:  # noqa: BLE001
                errors.append({"path": path, "error": str(exc)})
        return {"ok": True, "items": items, "errors": errors, "failed": errors}

    def _act_list_links(self, _args: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": True, "links": fs_migrate.link_records()}
        if fs_migrate.link_registry_recovery():
            out["warning"] = winmsgs._link_registry_recovered_message()
            out["link_registry_recovered"] = True
        return out

    def _act_list_link_history(self, _args: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": True, "history": fs_migrate.load_history()}
        if fs_migrate.history_recovery():
            out["warning"] = winmsgs._history_recovered_message()
            out["history_recovered"] = True
        return out

    def _act_validate_migrate(self, args: dict[str, Any]) -> dict[str, Any]:
        pre = fs_migrate.validate_migrate(str(args.get("source") or ""), str(args.get("dest") or ""))
        if pre.get("ok"):
            pre["message"] = ""
            pre["dest_free"] = query_free_size(str(pre.get("dest") or ""))
        else:
            pre["message"] = winmsgs._migrate_error_message(str(pre.get("code") or "invalid_source"))
        return pre

    def _act_validate_remigrate(self, args: dict[str, Any]) -> dict[str, Any]:
        pre = fs_migrate.validate_remigrate(str(args.get("link") or ""), str(args.get("dest") or ""))
        if pre.get("ok"):
            pre["message"] = ""
            pre["dest_free"] = query_free_size(str(pre.get("dest") or ""))
        else:
            pre["message"] = winmsgs._migrate_error_message(str(pre.get("code") or "unknown_link"))
        return pre

    def _act_list_fixed_drives(self, _args: dict[str, Any]) -> dict[str, Any]:
        drives = fixed_drives()
        return {"ok": True, "drives": [{"root": d, "label": d.rstrip("\\/")} for d in drives]}

    def _act_fs_quick_places(self, _args: dict[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "places": fs_browse.list_quick_places(),
            "snapshot_roots": fs_browse.list_snapshot_roots(),
        }

    def _act_fs_list_dir(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_path = str(args.get("path") or "")
        base_dir = str(args.get("base_dir") or "")
        raw_mode = str(args.get("mode") or "folder")
        raw_exts = args.get("extensions")
        show_hidden = bool(args.get("show_hidden", False))
        raw_limit = args.get("limit")
        try:
            limit = int(raw_limit) if raw_limit is not None else 500
        except (TypeError, ValueError):
            limit = 500
        return fs_browse.list_directory(
            raw_path,
            base_dir=base_dir,
            mode=raw_mode,
            extensions=raw_exts,
            show_hidden=show_hidden,
            limit=limit,
        )

    def _act_link_find_status(self, _args: dict[str, Any]) -> dict[str, Any]:
        task = self._last_link_find
        if task is None:
            return {"ok": True, "state": "idle", "running": False}
        return {"ok": True, **task.status()}

    def _act_link_find_result(self, _args: dict[str, Any]) -> dict[str, Any]:
        task = self._last_link_find
        if task is None:
            return {"ok": True, "state": "idle", "hits": [], "total": 0}
        res = dict(task.result() or {})
        raw_hits = list(res.get("hits") or [])
        enriched_hits: list[dict[str, Any]] = []
        for h in raw_hits:
            item = dict(h) if isinstance(h, dict) else {}
            link_path = str(item.get("link") or "")
            item["managed"] = bool(link_path and fs_migrate.get_link_record(link_path))
            enriched_hits.append(item)
        res["hits"] = enriched_hits
        return res

    def _act_get_log(self, args: dict[str, Any]) -> dict[str, Any]:
        limit = int(args.get("limit") or 400)
        cap = int(applog.get_entries_cap())
        n = max(1, min(limit, cap))
        return {
            "ok": True,
            "entries": applog.get_entries(n),
            "count": applog.count(),
            "persisted": False,
            "entries_cap": cap,
            "env": applog.get_env_summary(),
            "min_level": applog.get_min_level(),
            "sanitize": applog.get_sanitize_enabled(),
        }

    def _act_append_log(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_msg = str(args.get("message") or "").strip()
        if not raw_msg:
            return {"ok": True, "recorded": False}
        if len(raw_msg) > 2000:
            raw_msg = raw_msg[:2000] + "…"
        raw_src = str(args.get("source") or "toast").strip().lower()
        tag = "Toast" if raw_src == "toast" else (raw_src[:24] or "UI")
        level = str(args.get("level") or "INFO").strip().upper()
        line = f"[{tag}] {raw_msg}"
        if level in ("ERROR", "ERR"):
            applog.error(line)
        elif level in ("WARN", "WARNING"):
            applog.warn(line)
        elif level == "DEBUG":
            applog.debug(line)
        else:
            applog.info(line)
        return {"ok": True, "recorded": True}

    def _act_clear_log(self, _args: dict[str, Any]) -> dict[str, Any]:
        n = applog.clear()
        return {"ok": True, "cleared": n, "count": applog.count()}

    def _act_compare_cache_status(self, args: dict[str, Any]) -> dict[str, Any]:
        old = str(args.get("old_path") or "")
        new = str(args.get("new_path") or "")
        key = self._session_key(old, new) if old and new else None
        with self._diff_lock:
            ready = key is not None and self._diff is not None and self._diff_key == key
        if ready:
            return {
                "ok": True,
                "need_decompress": False,
                "old_cached": True,
                "new_cached": True,
                "session_ready": True,
            }
        old_c = is_session_cached(old) if old else True
        new_c = is_session_cached(new) if new else True
        return {
            "ok": True,
            "need_decompress": not (old_c and new_c),
            "old_cached": old_c,
            "new_cached": new_c,
            "session_ready": False,
        }

    def _act_compare_preheat_status(self, args: dict[str, Any]) -> dict[str, Any]:
        if not store.get_search_memory_index():
            return {"ok": True, "status": "skipped", "enabled": False}
        old = str(args.get("old_path") or "")
        new = str(args.get("new_path") or "")
        key = self._session_key(old, new) if old and new else None
        with self._diff_lock:
            if self._diff is None or (key is not None and self._diff_key != key):
                return {"ok": True, "status": "idle", "enabled": True}
            st = self._diff.search_preheat_status()
            return {"ok": True, "status": st, "enabled": True}

    def _act_check_pending_paths(self, args: dict[str, Any]) -> dict[str, Any]:
        blacklist = store.get_delete_blacklist()
        raw = args.get("items")
        items = raw if isinstance(raw, list) else []
        cap = 200
        allowed: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        for idx, item in enumerate(items[:cap]):
            if not isinstance(item, dict):
                rejected.append(
                    {
                        "index": idx,
                        "code": "invalid",
                        "error": winmsgs._delete_error_message("invalid"),
                    }
                )
                continue
            root = str(item.get("root") or "").strip()
            rel = str(item.get("rel_path") or item.get("rel") or "").strip()
            name = str(item.get("name") or "").strip()
            is_dir = item.get("is_dir")
            ev = fs_delete.evaluate_pending_candidate(root, rel, blacklist, require_exists=False)
            row: dict[str, Any] = {
                "index": idx,
                "root": ev.get("root") or root,
                "rel": ev.get("rel") if ev.get("rel") is not None else rel,
                "path": ev.get("path") or "",
                "name": name or (ev.get("path") or rel or root),
                "is_dir": bool(is_dir) if is_dir is not None else False,
                "code": ev.get("code") or "invalid",
            }
            if item.get("reason") is not None:
                row["reason"] = str(item.get("reason") or "")
            if ev.get("ok"):
                row["ok"] = True
                if "exists" in ev:
                    row["exists"] = bool(ev.get("exists"))
                allowed.append(row)
            else:
                code = str(ev.get("code") or "invalid")
                row["ok"] = False
                row["error"] = winmsgs._delete_error_message(code, root=root, rel_path=rel)
                rejected.append(row)
        return {
            "ok": True,
            "allowed": allowed,
            "rejected": rejected,
            "truncated": len(items) > cap,
        }

    # ---- 串行实现 ---------------------------------------------------------

    def _act_create_folder(self, args: dict[str, Any]) -> dict[str, Any]:
        try:
            folder = store.create_snapshot_folder(str(args.get("name") or ""))
        except store.SnapshotDirUnavailable as exc:
            return {"error": winmsgs._snapshot_dir_error_message(exc.reason)}
        except ValueError as exc:
            return {"error": i18n.t(f"文件夹名称无效：{exc}", f"Invalid folder name: {exc}")}
        except OSError as exc:
            return {"error": i18n.t(f"创建文件夹失败：{exc}", f"Failed to create folder: {exc}")}
        return {"ok": True, "folder": folder}

    def _act_move_snapshot(self, args: dict[str, Any]) -> dict[str, Any]:
        path = str(args.get("path") or "")
        folder = args.get("folder")
        old_path = os.path.abspath(path.strip()) if path.strip() else ""
        self._close_diff_if_matches(path)
        try:
            new_path = store.move_snapshot_to_folder(path, "" if folder is None else str(folder))
            info = store.snapshot_info(new_path)
        except store.SnapshotDirUnavailable as exc:
            return {"error": winmsgs._snapshot_dir_error_message(exc.reason)}
        except (ValueError, store.StoreError, SnapshotError) as exc:
            return {"error": str(exc)}
        except OSError as exc:
            return {"error": i18n.t(f"移动失败：{exc}", f"Move failed: {exc}")}
        if old_path:
            store.remap_snapshot_path_refs(old_path=old_path, new_path=new_path)
        return {"ok": True, "path": new_path, "folder": info.folder or ""}

    def _act_rename_folder(self, args: dict[str, Any]) -> dict[str, Any]:
        self._close_diff_locked()
        old_name = str(args.get("old_name") or "")
        new_name = str(args.get("new_name") or "")
        try:
            old_clean = store.sanitize_folder_name(old_name)
            base = store.get_snapshot_dir()
            name = store.rename_snapshot_folder(old_name, new_name)
        except store.SnapshotDirUnavailable as exc:
            return {"error": winmsgs._snapshot_dir_error_message(exc.reason)}
        except ValueError as exc:
            return {"error": i18n.t(f"文件夹名称无效：{exc}", f"Invalid folder name: {exc}")}
        except SnapshotError as exc:
            return {"error": str(exc)}
        except OSError as exc:
            return {"error": i18n.t(f"重命名失败：{exc}", f"Rename failed: {exc}")}
        if old_clean and name and old_clean != name:
            store.remap_snapshot_path_refs(
                old_dir=os.path.join(base, old_clean),
                new_dir=os.path.join(base, name),
            )
        return {"ok": True, "folder": name}

    def _act_delete_folder(self, args: dict[str, Any]) -> dict[str, Any]:
        self._close_diff_locked()
        permanent = bool(args.get("permanent", False))
        force = bool(args.get("force", False))
        move_out = bool(args.get("move_out", False))
        raw_name = str(args.get("name") or "")
        try:
            folder_clean = store.sanitize_folder_name(raw_name)
            base = store.get_snapshot_dir()
            res = store.delete_snapshot_folder(
                raw_name,
                force=force,
                permanent=permanent,
                move_out=move_out,
            )
        except store.SnapshotDirUnavailable as exc:
            return {"error": winmsgs._snapshot_dir_error_message(exc.reason)}
        except (ValueError, SnapshotError) as exc:
            return {"error": str(exc)}
        except fs_delete.DeleteError as exc:
            code = str(exc.message or exc)
            return {"error": winmsgs._delete_error_message(code), "code": code}
        except OSError as exc:
            return {"error": i18n.t(f"删除文件夹失败：{exc}", f"Failed to delete folder: {exc}")}
        store.sync_deleted_folder_refs(
            base,
            folder_clean,
            move_out=move_out,
            force=force,
            result=res,
        )
        processed = int((res or {}).get("processed", 0))
        renamed = list((res or {}).get("renamed", []))
        return {
            "ok": True,
            "permanent": permanent,
            "count": processed,
            "processed": processed,
            "renamed": renamed,
        }

    def _act_delete_snapshot(self, args: dict[str, Any]) -> dict[str, Any]:
        path = str(args.get("path") or "")
        permanent = bool(args.get("permanent", False))
        self._close_diff_if_matches(path)
        try:
            store.delete_snapshot(path, permanent=permanent)
        except fs_delete.DeleteError as exc:
            code = str(exc.message or exc)
            return {"error": winmsgs._delete_error_message(code), "code": code}
        except OSError as exc:
            return {
                "error": i18n.t(
                    f"删除失败，文件可能正被其它程序占用：{exc}",
                    f"Delete failed; the file may be in use by another program: {exc}",
                )
            }
        if path.strip():
            store.remap_snapshot_path_refs(remove_path=os.path.abspath(path.strip()))
        return {"ok": True, "permanent": permanent, "recycled": not permanent}

    def _act_set_snapshot_note(self, args: dict[str, Any]) -> dict[str, Any]:
        path = str(args.get("path") or "")
        raw_note = args.get("note")
        note = "" if raw_note is None else str(raw_note)
        self._close_diff_if_matches(path)
        try:
            text = store.set_note(path, note)
        except ValueError as exc:
            return {"error": str(exc)}
        except (OSError, SnapshotError, CompressError) as exc:
            return {"error": i18n.t(f"保存备注失败：{exc}", f"Failed to save note: {exc}")}
        return {"ok": True, "note": text, "path": os.path.abspath(path)}

    def _act_set_pinned(self, args: dict[str, Any]) -> dict[str, Any]:
        paths = list(args.get("paths") or [])
        return {"ok": True, "pinned_snapshots": store.set_pinned_snapshots(paths)}

    def _act_set_snapshot_order(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_paths = args.get("paths")
        paths = list(raw_paths) if isinstance(raw_paths, (list, tuple)) else []
        raw_sort = args.get("sort_mode")
        sort_mode = None if raw_sort is None else str(raw_sort)
        order, effective_sort = store.set_snapshot_order_and_sort(paths, sort_mode)
        return {
            "ok": True,
            "snapshot_order": order,
            "snapshot_sort": effective_sort,
        }

    def _act_set_snapshot_sort(self, args: dict[str, Any]) -> dict[str, Any]:
        mode = str(args.get("mode") or "time-desc")
        return {"ok": True, "snapshot_sort": store.set_snapshot_sort(mode)}

    def _act_set_language(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_lang = str(args.get("lang") or "zh")
        try:
            code = store.set_lang(raw_lang, rollback_on_oserror=False)
        except OSError:
            code = store.get_lang()
        i18n.set_lang(code)
        return {"ok": True, "lang": code}

    def _act_dismiss_v2_welcome(self, _args: dict[str, Any]) -> dict[str, Any]:
        try:
            res = store.dismiss_v2_welcome(rollback_on_oserror=False)
        except OSError as exc:
            applog.warn(f"dismiss_v2_welcome persist failed: {exc}")
            res = {
                "ok": True,
                "last_app_version": store.get_last_app_version(),
                "ui_v2_welcome_seen": store.get_ui_v2_welcome_seen(),
                "should_show_v2_welcome": store.should_show_v2_welcome(),
            }
        return res

    def _act_dismiss_ui_feedback(self, _args: dict[str, Any]) -> dict[str, Any]:
        try:
            res = store.set_ui_feedback_v1_done(True, rollback_on_oserror=False)
        except OSError as exc:
            applog.warn(f"dismiss_ui_feedback persist failed: {exc}")
            res = {
                "ok": True,
                "ui_feedback_v1_done": store.get_ui_feedback_v1_done(),
            }
        return res

    def _act_feedback_submit(self, args: dict[str, Any]) -> dict[str, Any]:
        from core import feedback

        return feedback.submit_feedback(args)

    def _act_set_theme(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_theme = str(args.get("theme") or "light")
        try:
            code = store.set_theme(raw_theme)
        except OSError:
            code = store._normalize_theme(raw_theme)
        return {"ok": True, "theme": code, "resolved": store.resolve_theme(code)}

    def _act_set_window_size(self, args: dict[str, Any]) -> dict[str, Any]:
        if not store.get_remember_window_size():
            return {"ok": True, "saved": False, "remember_window_size": False}
        w = int(args.get("width") or 0)
        h = int(args.get("height") or 0)
        stored_w = wingeom.to_stored_width(
            w,
            panel_open=store.get_tool_panel_open(),
            panel_width=store.get_tool_panel_width(),
        )
        sw, sh = store.set_window_size(stored_w, h, persist=True)
        return {"ok": True, "saved": True, "window_width": sw, "window_height": sh}

    def _act_set_tool_panel(self, args: dict[str, Any]) -> dict[str, Any]:
        panel_open = bool(args.get("open", False))
        panel_w = wingeom.clamp_panel_width(int(args.get("width") or 340))
        store.set_tool_panel_width(panel_w)
        store.set_tool_panel_open(panel_open)
        return {
            "ok": True,
            "open": panel_open,
            "width": panel_w,
            "panel_open": panel_open,
            "panel_width": panel_w,
        }

    def _act_set_tool_panel_width(self, args: dict[str, Any]) -> dict[str, Any]:
        panel_w = store.set_tool_panel_width(int(args.get("width") or 340))
        return {"ok": True, "width": panel_w, "tool_panel_width": panel_w}

    def _act_sync_tool_panel_state(self, args: dict[str, Any]) -> dict[str, Any]:
        panel_open = bool(args.get("open", False))
        panel_w = wingeom.clamp_panel_width(int(args.get("width") or 340))
        store.migrate_tool_panel_state(panel_open, panel_w)
        cur_open = store.get_tool_panel_open()
        cur_w = store.get_tool_panel_width()
        return {
            "ok": True,
            "open": cur_open,
            "width": cur_w,
            "tool_panel_open": cur_open,
            "tool_panel_width": cur_w,
        }

    def _act_set_snapshot_dir(self, args: dict[str, Any]) -> dict[str, Any]:
        path = str(args.get("path") or "")
        self._close_diff_locked()
        try:
            effective = store.set_snapshot_dir(path)
        except store.SnapshotDirUnavailable as exc:
            msg = (
                winmsgs._snapshot_dir_reset_error_message(exc.reason)
                if not path.strip()
                else winmsgs._snapshot_dir_choice_error_message(exc.reason)
            )
            return {"error": msg, "code": exc.reason}
        except OSError:
            return {
                "error": i18n.t(
                    "这个文件夹无法使用，系统拒绝访问该位置；请另选一个可以写入的文件夹。",
                    "This folder cannot be used because the system refused access to that location; choose another folder the current account can write to.",
                )
            }
        try:
            builtin = store.builtin_snapshot_dir()
        except OSError:
            builtin = ""
        return {
            "ok": True,
            "snapshot_dir": effective,
            "snapshot_dir_configured": store.get_snapshot_dir_configured(),
            "snapshot_dir_builtin": builtin,
            "snapshot_dir_is_custom": bool(store.get_snapshot_dir_configured()),
        }

    def _act_switch_data_root(self, args: dict[str, Any]) -> dict[str, Any]:
        path = str(args.get("path") or "").strip()
        if not path:
            return {"cancelled": True}
        self._close_diff_locked()
        try:
            info = store.switch_data_root(path)
        except store.DataDirUnavailable as exc:
            return {"error": winmsgs._data_dir_choice_error_message(exc.reason), "code": exc.reason}
        except OSError:
            return {"error": winmsgs._data_dir_choice_error_message("")}
        if self.server is not None and info.get("app_data_dir"):
            self.server.relocate_state_files(str(info["app_data_dir"]))
        if self.dir_watch is not None:
            try:
                self.dir_watch.reload_rules()
            except Exception as exc:  # noqa: BLE001
                applog.warn(f"switch data root dir_watch reload failed: {exc}")
        i18n.set_lang(store.get_lang())
        return {"ok": True, **dict(info or {})}

    def _act_import_legacy_data(self, args: dict[str, Any]) -> dict[str, Any]:
        path = str(args.get("path") or "")
        choices = dict(args.get("choices") or {})
        try:
            res = store.import_legacy_data(path, choices)
        except (store.DataDirUnavailable, OSError):
            return {
                "error": i18n.t(
                    "旧数据文件夹无法读取，请用该账户打开程序后重试。",
                    "The old data folder cannot be read. Open the app with that account and try again.",
                )
            }
        return {"ok": True, **dict(res or {})}

    def _act_reset_settings(self, _args: dict[str, Any]) -> dict[str, Any]:
        self._close_diff_locked()
        default_lang = _detect_system_lang()
        if store.get_snapshot_dir_configured():
            try:
                builtin = store.builtin_snapshot_dir()
            except OSError as exc:
                info = store.storage_error_payload(exc)
                return {
                    "error": winmsgs._data_dir_unavailable_message(
                        str(info.get("path") or ""), str(info.get("reason") or "")
                    )
                }
            reason = store.snapshot_dir_writable(builtin)
            if reason:
                return {"error": winmsgs._snapshot_dir_reset_error_message(reason)}
        try:
            d = store.reset_settings_to_defaults(lang=default_lang)
        except store.SnapshotDirUnavailable as exc:
            return {"error": winmsgs._snapshot_dir_reset_error_message(exc.reason)}
        except OSError as exc:
            info = store.storage_error_payload(exc)
            return {
                "error": winmsgs._data_dir_unavailable_message(
                    str(info.get("path") or ""), str(info.get("reason") or "")
                )
            }
        if d.get("error"):
            return _settings_error_payload(d)
        i18n.set_lang(store.get_lang())
        logsync.sync_log_sanitize_to_applog()
        logsync.sync_log_level_to_applog()
        applog.log_settings_event("settings", "reset to defaults", level="INFO")
        _with_settings_warnings(d)
        d.update(
            {
                "ok": True,
                "version": APP_VERSION,
                "cpu_count": os.cpu_count() or 2,
                "is_admin": self.server.is_admin,
                "mft_platform_ok": os.name == "nt",
            }
        )
        return d

    def _act_apply_settings_router(self, args: dict[str, Any]) -> dict[str, Any]:
        """按是否实际修改快照目录自动分流：未改目录走同步串行并推终态，改目录异步拉起迁移长任务。"""
        req_source = str(args.get("_source") or "gui").strip().lower()
        payload = {k: v for k, v in args.items() if not k.startswith("_")}
        if req_source == "cli":
            violation = _cli_protected_setting_violation(payload)
            if violation is not None:
                _, msg_zh, msg_en = violation
                return {
                    "ok": False,
                    "code": ERR_FORBIDDEN,
                    "error": i18n.t(msg_zh, msg_en),
                }
        if "snapshot_dir" in payload:
            cur_cfg = str(store.get_snapshot_dir_configured() or "")
            new_cfg = str(payload.get("snapshot_dir") or "").strip()
            dir_changed = (
                bool(cur_cfg) != bool(new_cfg)
                or (bool(cur_cfg) and not _same_dir(cur_cfg, new_cfg))
            )
            if dir_changed:
                if not self.scheduler.is_idle():
                    return {
                        "error": i18n.t(
                            "当前有任务正在执行，请等待其完成或先取消。",
                            "Another task is currently running. Wait for it to finish or cancel it first.",
                        ),
                        "code": ERR_BUSY,
                    }
                # 串行锁释放后立刻由长任务通道接管迁移，前端只等统一的 settings-applied 事件；
                # 若转交瞬间被其他任务抢占导致失败，立即广播失败终态避免前端干等超时。
                req_lang = i18n.get_lang()
                req_source = str(args.get("_source") or "gui")

                def _handoff() -> None:
                    res = self.scheduler.dispatch(
                        "settings.apply_migrate",
                        {"payload": payload},
                        lang=req_lang,
                        source=req_source,
                    )
                    if not isinstance(res, dict) or not res.get("ok"):
                        err_obj = (res or {}).get("error") if isinstance(res, dict) else {}
                        msg = (
                            str(err_obj.get("message") or err_obj.get("code") or "Settings migrate failed")
                            if isinstance(err_obj, dict)
                            else str(err_obj or "Settings migrate failed")
                        )
                        self.hub.emit("settings-applied", {"ok": False, "error": msg})

                threading.Thread(
                    target=_handoff,
                    daemon=True,
                    name="wsmc-settings-migrate-handoff",
                ).start()
                return {"started": True, "migrating": True}

        before = store.settings_dict()
        try:
            d = store.apply_settings(payload)
        except store.SnapshotDirUnavailable as exc:
            err_payload = {"ok": False, "error": winmsgs._snapshot_dir_choice_error_message(exc.reason)}
            self.hub.emit("settings-applied", err_payload)
            return {"started": True, **err_payload}
        except (OSError, TypeError, ValueError) as exc:
            err_payload = {"ok": False, "error": str(exc)}
            self.hub.emit("settings-applied", err_payload)
            return {"started": True, **err_payload}
        if d.get("error"):
            err_payload = _settings_error_payload(d)
            self.hub.emit("settings-applied", err_payload)
            return {"started": True, **err_payload}
        i18n.set_lang(store.get_lang())
        logsync.sync_log_sanitize_to_applog()
        logsync.sync_log_level_to_applog()
        applog.log_settings_changed("settings", logsync.diff_common_settings(before, d))
        out = {
            "ok": True,
            **d,
            "version": APP_VERSION,
            "cpu_count": os.cpu_count() or 2,
            "is_admin": self.server.is_admin,
            "mft_platform_ok": os.name == "nt",
        }
        _with_settings_warnings(out)
        self.hub.emit("settings-applied", out)
        return {"started": True, **out}

    def _act_compare_open(self, args: dict[str, Any]) -> dict[str, Any]:
        old_path = str(args.get("old_path") or "")
        new_path = str(args.get("new_path") or "")
        need_marks = bool(args.get("need_marks", False))
        sort = str(args.get("sort") or "")
        limit = int(args.get("limit") or 0)
        source = str(args.get("_source") or "gui")
        try:
            with self._diff_lock:
                diff, changed = self._ensure_diff_unlocked(old_path, new_path, source=source)
                if need_marks:
                    diff.ensure_marks()
                nodes = diff.compare_children("")
                ordered, total = _sort_and_slice_diff_nodes(nodes, sort=sort, limit=limit)
                summary = build_diff_summary(diff)
                out: dict[str, Any] = {
                    "summary": summary,
                    "nodes": [n.to_dict() for n in ordered],
                    "total": total,
                }
                if sort:
                    out["sort"] = sort
                if limit > 0:
                    out["limit"] = limit
                active_payload = self._active_compare_info_unlocked() if changed else None
        except (DiffError, SnapshotError, CompressError) as exc:
            return {"error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            applog.exception("Compare failed", exc)
            return {"error": i18n.t(f"对比失败：{exc}", f"Comparison failed: {exc}")}
        if changed:
            payload = dict(active_payload or {})
            payload.update(
                {
                    "old_path": os.path.abspath(old_path),
                    "new_path": os.path.abspath(new_path),
                    "source": source,
                }
            )
            self.hub.emit("compare-changed", payload)
        return out

    def _act_compare_children(self, args: dict[str, Any]) -> dict[str, Any]:
        old_path = str(args.get("old_path") or "")
        new_path = str(args.get("new_path") or "")
        parent = str(args.get("parent") or "")
        need_marks = bool(args.get("need_marks", False))
        sort = str(args.get("sort") or "")
        limit = int(args.get("limit") or 0)
        source = str(args.get("_source") or "gui")
        try:
            with self._diff_lock:
                if not old_path and not new_path:
                    diff = self._reuse_active_diff_unlocked(source)
                    if diff is None:
                        return {
                            "error": i18n.t(
                                "当前没有已打开的对比会话，请先打开对比或传入两个快照路径。",
                                "No active compare session. Open a compare first or pass old_path and new_path.",
                            ),
                            "code": "NO_ACTIVE_COMPARE",
                        }
                else:
                    diff, _ = self._ensure_diff_unlocked(old_path, new_path, source=source)
                if need_marks:
                    diff.ensure_marks()
                nodes = diff.compare_children(parent)
                ordered, total = _sort_and_slice_diff_nodes(nodes, sort=sort, limit=limit)
                out: dict[str, Any] = {
                    "nodes": [n.to_dict() for n in ordered],
                    "total": total,
                }
                if sort:
                    out["sort"] = sort
                if limit > 0:
                    out["limit"] = limit
                return out
        except (DiffError, SnapshotError, CompressError) as exc:
            return {"error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            applog.exception("get_children failed", exc)
            return {"error": i18n.t(f"读取子目录失败：{exc}", f"Failed to read subfolder: {exc}")}

    def _act_compare_search(self, args: dict[str, Any]) -> dict[str, Any]:
        old_path = str(args.get("old_path") or "")
        new_path = str(args.get("new_path") or "")
        query = str(args.get("query") or "")
        limit = int(args.get("limit") or 50)
        offset = int(args.get("offset") or 0)
        sort = str(args.get("sort") or "delta-desc")
        case_sensitive = bool(args.get("case_sensitive", False))
        exact = bool(args.get("exact", False))
        include_unchanged = bool(args.get("include_unchanged", False))
        source = str(args.get("_source") or "gui")
        try:
            t0 = time.perf_counter()
            with self._diff_lock:
                if not old_path and not new_path:
                    diff = self._reuse_active_diff_unlocked(source)
                    if diff is None:
                        return {
                            "error": i18n.t(
                                "当前没有已打开的对比会话，请先打开对比或传入两个快照路径。",
                                "No active compare session. Open a compare first or pass old_path and new_path.",
                            ),
                            "code": "NO_ACTIVE_COMPARE",
                        }
                else:
                    diff, _ = self._ensure_diff_unlocked(old_path, new_path, source=source)
                self.scheduler.set_serial_interrupt(diff.cancel_search)
                nodes, total = diff.search_by_name(
                    query,
                    limit=limit,
                    offset=offset,
                    sort=sort,
                    case_sensitive=case_sensitive,
                    exact=exact,
                    include_unchanged=include_unchanged,
                )
                return {
                    "nodes": [n.to_dict() for n in nodes],
                    "total": total,
                    "query": query.strip(),
                    "limit": limit,
                    "offset": offset,
                    "sort": sort,
                    "case_sensitive": case_sensitive,
                    "exact": exact,
                    "include_unchanged": include_unchanged,
                    "truncated": bool(getattr(diff, "search_truncated", False)),
                    "elapsed_ms": int((time.perf_counter() - t0) * 1000),
                }
        except SearchCancelled:
            return {"cancelled": True}
        except (DiffError, SnapshotError, CompressError) as exc:
            return {"error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            applog.exception("search_diff failed", exc)
            return {"error": i18n.t(f"搜索失败：{exc}", f"Search failed: {exc}")}

    def _act_compare_close(self, args: dict[str, Any]) -> dict[str, Any]:
        with self._diff_lock:
            had_diff = self._diff is not None or self._diff_key is not None
            self._close_diff_unlocked(drop_decompress_cache=True)
        if had_diff:
            self.hub.emit("compare-closed", {"source": str((args or {}).get("_source") or "gui")})
        return {"ok": True, "closed": True}

    def _act_compare_start_preheat(self, args: dict[str, Any]) -> dict[str, Any]:
        old_path = str(args.get("old_path") or "")
        new_path = str(args.get("new_path") or "")
        source = str(args.get("_source") or "gui")
        if not store.get_search_memory_index():
            return {"ok": True, "status": "skipped", "enabled": False}
        try:
            with self._diff_lock:
                if not old_path and not new_path:
                    diff = self._reuse_active_diff_unlocked(source)
                    if diff is None:
                        return {
                            "error": i18n.t(
                                "当前没有已打开的对比会话，请先打开对比或传入两个快照路径。",
                                "No active compare session. Open a compare first or pass old_path and new_path.",
                            ),
                            "code": "NO_ACTIVE_COMPARE",
                        }
                else:
                    diff, _ = self._ensure_diff_unlocked(old_path, new_path, source=source)
                st = diff.search_preheat_status()
                if st == "ready":
                    self.hub.emit("search-preheat", {"status": "ready"})
                    return {"ok": True, "status": "ready", "enabled": True}
                if st == "started":
                    self.hub.emit("search-preheat", {"status": "started"})
                    return {"ok": True, "status": "started", "enabled": True}
                self._preheat_token += 1
                tok = self._preheat_token

                def _on_status(payload: dict[str, Any]) -> None:
                    if tok != self._preheat_token:
                        return
                    data = dict(payload or {})
                    data.setdefault("status", "")
                    self.hub.emit("search-preheat", data)

                diff.start_search_preheat(on_status=_on_status)
                return {"ok": True, "status": "started", "enabled": True}
        except (DiffError, SnapshotError, CompressError) as exc:
            return {"error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            applog.exception("start_search_preheat failed", exc)
            return {
                "error": i18n.t(
                    f"搜索索引准备失败：{exc}",
                    f"Failed to prepare search index: {exc}",
                )
            }

    def _act_delete_history(self, args: dict[str, Any]) -> dict[str, Any]:
        payload = args or {}
        out = delete_history.list_history(
            limit=payload.get("limit", 200),
            status=str(payload.get("status") or ""),
            mode=str(payload.get("mode") or ""),
            source=str(payload.get("source") or ""),
            query=str(payload.get("query") or ""),
        )
        if delete_history.history_recovery():
            out["warning"] = winmsgs._delete_history_recovered_message()
            out["history_recovered"] = True
        return out

    def _act_clear_delete_history(self, _args: dict[str, Any]) -> dict[str, Any]:
        res = delete_history.clear_history()
        if res.get("ok"):
            self.hub.emit("delete-history-updated", {"cleared": int(res.get("cleared") or 0)})
        return res

    def _act_compare_delete_path(self, args: dict[str, Any]) -> dict[str, Any]:
        root = str(args.get("root") or "").strip()
        rel = str(args.get("rel_path") or args.get("rel") or "")
        permanent = bool(args.get("permanent", False))
        source = str(args.get("_source") or "gui")
        mode_str = "permanent" if permanent else "recycle"
        if source != "cli":
            if not root:
                err_msg = winmsgs._delete_error_message("invalid_root")
                if rel:
                    delete_history.record_entry(
                        {
                            "source": source,
                            "op": "single",
                            "mode": mode_str,
                            "status": "failed",
                            "path": rel,
                            "root": root,
                            "rel_path": rel,
                            "code": "invalid_root",
                            "error": err_msg,
                        }
                    )
                    self.hub.emit("delete-history-updated", {"count": 1})
                return {"error": err_msg, "code": "invalid_root"}
            with self._diff_lock:
                session_root = str(self._diff.new_meta.root or "") if self._diff is not None else ""
            if session_root and not _same_dir(root, session_root):
                err_msg = winmsgs._delete_error_message("root_mismatch")
                delete_history.record_entry(
                    {
                        "source": source,
                        "op": "single",
                        "mode": mode_str,
                        "status": "failed",
                        "path": os.path.join(root, rel) if rel else root,
                        "root": root,
                        "rel_path": rel,
                        "code": "root_mismatch",
                        "error": err_msg,
                    }
                )
                self.hub.emit("delete-history-updated", {"count": 1})
                return {"error": err_msg, "code": "root_mismatch"}
        else:
            with self._diff_lock:
                if self._diff is not None:
                    self._touch_diff_session_unlocked("cli")
        blacklist = store.get_delete_blacklist()

        def _on_prog(info: dict[str, Any]) -> None:
            self.hub.emit(
                "delete-progress",
                {"root": root, "rel": rel, "items": int(info.get("items") or 0), **dict(info or {})},
            )

        target = ""
        is_dir = False
        known_size = 0
        try:
            target = fs_delete.resolve_compare_target(root, rel)
            is_dir, known_size = self._probe_delete_target_meta(
                target,
                hint_size=args.get("size"),
                hint_is_dir=args.get("is_dir"),
            )
            fs_delete.delete_guarded(
                target,
                permanent=permanent,
                channel=fs_delete.CHANNEL_USER,
                root=root,
                blacklist=blacklist,
                on_progress=_on_prog if permanent else None,
            )
            delete_history.record_entry(
                {
                    "source": source,
                    "op": "single",
                    "mode": mode_str,
                    "status": "ok",
                    "path": target,
                    "root": root,
                    "rel_path": rel,
                    "is_dir": is_dir,
                    "size": known_size,
                    "code": "",
                    "error": "",
                }
            )
            self.hub.emit("delete-history-updated", {"count": 1})
            self.hub.emit(
                "paths-deleted",
                {
                    "root": root,
                    "rel_paths": [rel],
                    "permanent": permanent,
                },
            )
            applog.info(
                f"delete path ok | mode={'permanent' if permanent else 'recycle'}"
                f" | source={source} | path={target}"
            )
            return {
                "ok": True,
                "path": target,
                "permanent": permanent,
                "recycled": not permanent,
            }
        except fs_delete.DeleteError as exc:
            code = str(exc.message or exc)
            err_msg = winmsgs._delete_error_message(code, root=root, rel_path=rel)
            delete_history.record_entry(
                {
                    "source": source,
                    "op": "single",
                    "mode": mode_str,
                    "status": "failed",
                    "path": target or (os.path.join(root, rel) if root and rel else (rel or root)),
                    "root": root,
                    "rel_path": rel,
                    "is_dir": is_dir,
                    "size": known_size,
                    "code": code,
                    "error": err_msg,
                }
            )
            self.hub.emit("delete-history-updated", {"count": 1})
            return {"error": err_msg, "code": code}
        except OSError:
            err_msg = winmsgs._delete_error_message("os", root=root, rel_path=rel)
            delete_history.record_entry(
                {
                    "source": source,
                    "op": "single",
                    "mode": mode_str,
                    "status": "failed",
                    "path": target or (os.path.join(root, rel) if root and rel else (rel or root)),
                    "root": root,
                    "rel_path": rel,
                    "is_dir": is_dir,
                    "size": known_size,
                    "code": "os",
                    "error": err_msg,
                }
            )
            self.hub.emit("delete-history-updated", {"count": 1})
            return {"error": err_msg, "code": "os"}

    def _act_delete_link(self, args: dict[str, Any]) -> dict[str, Any]:
        link = str(args.get("link") or "")
        try:
            fs_migrate.delete_junction(link)
        except fs_migrate.MigrateError as exc:
            code = str(exc.message or "fail")
            return {"error": winmsgs._migrate_error_message(code), "code": code}
        except OSError as exc:
            return {"error": str(exc), "code": "fail"}
        fs_migrate.remove_link_record(link)
        return {"ok": True, "link": link}

    def _act_remove_link_record(self, args: dict[str, Any]) -> dict[str, Any]:
        link = str(args.get("link") or "")
        if not fs_migrate.get_link_record(link):
            return {"error": winmsgs._migrate_error_message("unknown_link"), "code": "unknown_link"}
        fs_migrate.remove_link_record(link)
        return {"ok": True, "link": link}

    def _delete_link_artifact(
        self,
        *,
        kind: str,
        link_path: str,
        target_path: str,
        permanent: bool,
        on_deleted: Any = None,
    ) -> dict[str, Any] | None:
        """执行链接备份或旧迁移目标目录删除，并统一发射进度与终态事件。"""
        ok_flag = False

        def _on_prog(info: dict[str, Any]) -> None:
            self.hub.emit(
                "link-backup-progress",
                {
                    "link": link_path,
                    "kind": kind,
                    "path": target_path,
                    "permanent": permanent,
                    "items": int((info or {}).get("items") or 0),
                },
            )

        try:
            fs_delete.delete_guarded(
                target_path,
                permanent=permanent,
                channel=fs_delete.CHANNEL_MIGRATE,
                on_progress=_on_prog,
            )
            if callable(on_deleted):
                on_deleted()
            ok_flag = True
            return None
        except fs_delete.DeleteError as exc:
            code = str(exc.message or exc)
            return {"error": winmsgs._delete_error_message(code), "code": code}
        except OSError:
            return {"error": winmsgs._delete_error_message("os"), "code": "os"}
        finally:
            self.hub.emit(
                "link-backup-done",
                {
                    "link": link_path,
                    "kind": kind,
                    "path": target_path,
                    "permanent": permanent,
                    "ok": ok_flag,
                },
            )

    def _act_delete_old_target(self, args: dict[str, Any]) -> dict[str, Any]:
        link = str(args.get("link") or args.get("path") or "")
        permanent = bool(args.get("permanent", False))
        rec = fs_migrate.get_link_record(link)
        if rec:
            link_path = str(rec.get("link") or link)
            old_target = str(rec.get("old_target") or "")
            if not old_target:
                return {"error": winmsgs._migrate_error_message("no_old_target"), "code": "no_old_target"}
            if not os.path.isdir(old_target):
                fs_migrate.set_link_old_target(link_path, "")
                return {"ok": True, "link": link_path, "cleared": True}
            target_dir = old_target
        else:
            return {"error": winmsgs._migrate_error_message("unknown_link"), "code": "unknown_link"}

        def _after() -> None:
            fs_migrate.set_link_old_target(link_path, "")
            fs_migrate.record_history({
                "ts": time.time(), "op": "deloldtarget", "source": link_path, "target": target_dir,
                "backup": "", "files": 0, "bytes": 0, "status": "success", "error": "", "code": "",
                "backup_cleaned": False, "backup_permanent": False, "old_target_permanent": permanent,
            })

        err = self._delete_link_artifact(
            kind="deloldtarget",
            link_path=link_path,
            target_path=target_dir,
            permanent=permanent,
            on_deleted=_after,
        )
        if err is not None:
            return err
        return {"ok": True, "link": link_path, "old_target": target_dir, "permanent": permanent}

    def _act_delete_link_backup(self, args: dict[str, Any]) -> dict[str, Any]:
        link = str(args.get("link") or args.get("path") or "")
        permanent = bool(args.get("permanent", False))
        rec = fs_migrate.get_link_record(link)
        if not rec:
            return {"error": winmsgs._migrate_error_message("unknown_link"), "code": "unknown_link"}
        link_path = str(rec.get("link") or link)
        backup = str(rec.get("backup") or "")
        if not backup or not os.path.isdir(backup):
            return {"error": winmsgs._migrate_error_message("no_backup"), "code": "no_backup"}

        def _after() -> None:
            fs_migrate.record_history({
                "ts": time.time(), "op": "delbackup", "source": link_path,
                "target": str(rec.get("target") or ""), "backup": backup,
                "files": 0, "bytes": 0, "status": "success", "error": "", "code": "",
                "backup_cleaned": True, "backup_permanent": permanent,
            })

        err = self._delete_link_artifact(
            kind="delbackup",
            link_path=link_path,
            target_path=backup,
            permanent=permanent,
            on_deleted=_after,
        )
        if err is not None:
            return err
        return {"ok": True, "backup": backup, "permanent": permanent}

    def _act_import_link(self, args: dict[str, Any]) -> dict[str, Any]:
        try:
            rec = fs_migrate.import_link(str(args.get("link") or ""), str(args.get("target") or ""))
        except fs_migrate.MigrateError as exc:
            code = str(exc)
            return {"error": winmsgs._migrate_error_message(code), "code": code}
        except OSError:
            return {"error": winmsgs._import_link_failed_message(), "code": "registry_write_failed"}
        return {"ok": True, "record": rec}

    def _act_import_links(self, args: dict[str, Any]) -> dict[str, Any]:
        imported: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for link in list(args.get("links") or []):
            try:
                imported.append(fs_migrate.import_link(str(link)))
            except fs_migrate.MigrateError as exc:
                code = str(exc)
                failed.append({"link": str(link), "code": code, "error": winmsgs._migrate_error_message(code)})
            except OSError:
                failed.append({"link": str(link), "code": "registry_write_failed", "error": winmsgs._import_link_failed_message()})
        return {"ok": True, "imported": imported, "failed": failed}

    def _act_clear_link_history(self, _args: dict[str, Any]) -> dict[str, Any]:
        n = fs_migrate.clear_history()
        return {"ok": True, "cleared": n}

    def _act_recover_incomplete(self, args: dict[str, Any]) -> dict[str, Any]:
        entry_id = str(args.get("entry_id") or "")
        action = str(args.get("action") or "restore")
        try:
            res = dict(migrate_journal.recover(entry_id, action=action) or {})
        except OSError:
            return {"ok": False, "code": "os", "error": winmsgs._migrate_error_message("os")}
        if not res.get("ok"):
            code = str(res.get("code") or "os")
            return {"ok": False, "code": code, "error": winmsgs._migrate_error_message(code)}
        return res

    def _act_system_task_status(self, _args: dict[str, Any]) -> dict[str, Any]:
        return win_task.query_task_status()

    def _act_system_register_task(self, _args: dict[str, Any]) -> dict[str, Any]:
        return win_task.register_background_task()

    def _act_system_unregister_task(self, _args: dict[str, Any]) -> dict[str, Any]:
        return win_task.unregister_background_task()

    def _act_schedules_list(self, _args: dict[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "rules": schedules.attach_next_trigger(schedules.list_rules()),
            "running_runs": self._get_running_schedule_runs(),
        }

    def _act_schedules_add(self, args: dict[str, Any]) -> dict[str, Any]:
        try:
            rule = schedules.add_rule(args)
            applog.info(
                f"schedule added | id={rule.get('id')} | kind={rule.get('kind')}"
                f" | mode={rule.get('mode', '')} | root={rule.get('root')}"
            )
            return {
                "ok": True,
                "rule": schedules.attach_next_trigger_to_rule(rule),
                "rules": schedules.attach_next_trigger(schedules.list_rules()),
                "running_runs": self._get_running_schedule_runs(),
            }
        except schedules.ScheduleError as exc:
            return {"error": exc.message, "code": exc.code}

    def _act_schedules_update(self, args: dict[str, Any]) -> dict[str, Any]:
        try:
            rule = schedules.update_rule(str(args.get("id") or ""), args)
            applog.info(
                f"schedule updated | id={rule.get('id')} | kind={rule.get('kind')}"
                f" | mode={rule.get('mode', '')} | root={rule.get('root')}"
            )
            return {
                "ok": True,
                "rule": schedules.attach_next_trigger_to_rule(rule),
                "rules": schedules.attach_next_trigger(schedules.list_rules()),
                "running_runs": self._get_running_schedule_runs(),
            }
        except schedules.ScheduleError as exc:
            return {"error": exc.message, "code": exc.code}

    def _act_schedules_toggle(self, args: dict[str, Any]) -> dict[str, Any]:
        try:
            rule = schedules.toggle_rule(str(args.get("id") or ""), bool(args.get("enabled", True)))
            applog.info(
                f"schedule toggled | id={rule.get('id')} | enabled={rule.get('enabled')}"
            )
            return {
                "ok": True,
                "rule": schedules.attach_next_trigger_to_rule(rule),
                "rules": schedules.attach_next_trigger(schedules.list_rules()),
                "running_runs": self._get_running_schedule_runs(),
            }
        except schedules.ScheduleError as exc:
            return {"error": exc.message, "code": exc.code}

    def _act_schedules_delete(self, args: dict[str, Any]) -> dict[str, Any]:
        rid = str(args.get("id") or "")
        removed = schedules.delete_rule(rid)
        if removed:
            applog.info(f"schedule deleted | id={rid}")
        return {
            "ok": True,
            "removed": removed,
            "rules": schedules.attach_next_trigger(schedules.list_rules()),
            "running_runs": self._get_running_schedule_runs(),
        }

    def _act_schedules_cancel_run(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_run_id = args.get("run_id") if isinstance(args, dict) else None
        target_run_id: int | None = None
        if raw_run_id not in (None, ""):
            if isinstance(raw_run_id, bool):
                return {
                    "ok": False,
                    "code": ERR_INVALID_ARGS,
                    "error": i18n.t("无效的任务运行编号。", "Invalid schedule run_id."),
                }
            try:
                parsed = int(raw_run_id)
            except (TypeError, ValueError):
                return {
                    "ok": False,
                    "code": ERR_INVALID_ARGS,
                    "error": i18n.t("无效的任务运行编号。", "Invalid schedule run_id."),
                }
            if parsed <= 0:
                return {
                    "ok": False,
                    "code": ERR_INVALID_ARGS,
                    "error": i18n.t("无效的任务运行编号。", "Invalid schedule run_id."),
                }
            target_run_id = parsed
        target_task_id = str((args or {}).get("task_id") or "").strip() if isinstance(args, dict) else ""

        matched_entries: list[dict[str, Any]] = []
        with self._schedule_runs_lock:
            for entry in self._running_schedule_runs.values():
                if target_run_id is not None:
                    if int(entry["run_id"]) != target_run_id:
                        continue
                elif target_task_id:
                    if str(entry.get("task_id") or "") != target_task_id:
                        continue
                entry["phase"] = "cancelling"
                matched_entries.append(dict(entry))

        cancelled_run_ids: list[int] = []
        for entry in matched_entries:
            rid = int(entry["run_id"])
            cancelled_run_ids.append(rid)
            ev = entry.get("cancel_event")
            if isinstance(ev, threading.Event):
                ev.set()
            job_id = str(entry.get("job_id") or "")
            if job_id:
                self.scheduler.cancel_task(task_id=job_id)

        # 兜底：若按空参数请求取消且调度器正运行 schedule 扫描，同样立刻发出取消信号
        fallback_cancelled = False
        if not matched_entries and target_run_id is None and not target_task_id:
            st = self.scheduler.get_status()
            active = st.get("active_task")
            if (
                isinstance(active, dict)
                and active.get("kind") == "scan"
                and active.get("source") == "schedule"
            ):
                cancel_res = self.scheduler.cancel_task(task_id=str(active.get("task_id") or "") or None)
                fallback_cancelled = bool((cancel_res.get("data") or {}).get("matched"))

        running_now = self._get_running_schedule_runs()
        for entry in matched_entries:
            detail = str(entry.get("trigger_detail") or "")
            self.hub.emit(
                "schedule-run-updated",
                {
                    "action": "cancelling",
                    "run_id": int(entry["run_id"]),
                    "task_id": str(entry.get("task_id") or ""),
                    "path": str(entry.get("path") or ""),
                    "trigger_type": str(entry.get("trigger_type") or ""),
                    "trigger_detail": detail,
                    "reason": detail,
                    "status": "running",
                    "snapshot_path": "",
                    "error": "",
                    "elapsed_s": None,
                    "running_runs": running_now,
                },
            )
        matched = bool(cancelled_run_ids or fallback_cancelled)
        if matched:
            applog.info(f"schedule run cancel requested | run_ids={cancelled_run_ids}")
        return {
            "ok": True,
            "cancelled": matched,
            "matched": matched,
            "run_ids": cancelled_run_ids,
            "running_runs": running_now,
        }

    def _act_schedules_history(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_limit = (args or {}).get("limit", 100) if isinstance(args, dict) else 100
        try:
            limit = int(raw_limit) if raw_limit not in (None, "") else 100
        except (TypeError, ValueError):
            limit = 100
        with self._schedule_runs_lock:
            active_ids = set(self._running_schedule_runs.keys())
            data = schedule_history.list_history(
                limit=limit,
                active_run_ids=active_ids,
            )
            now_mono = time.monotonic()
            running_runs = [
                self._format_running_schedule_run_unlocked(entry, now_mono)
                for entry in self._running_schedule_runs.values()
            ]
        running_runs.sort(key=lambda it: int(it["run_id"]), reverse=True)
        return {
            "ok": True,
            **data,
            "running_runs": running_runs,
        }

    def _act_schedules_history_clear(self, _args: dict[str, Any]) -> dict[str, Any]:
        try:
            res = schedule_history.clear_history()
        except OSError as exc:
            return {
                "error": i18n.t(
                    f"清空触发历史失败：{exc}",
                    f"Failed to clear schedule history: {exc}",
                )
            }
        return {
            "ok": True,
            **res,
            "running_runs": self._get_running_schedule_runs(),
        }

    def _dirwatch_status_payload(self) -> dict[str, Any]:
        if self.dir_watch is not None:
            return self.dir_watch.get_status()
        rules = dir_watch_store.list_rules()
        from core.win_env import is_admin as _is_admin

        adm = bool(_is_admin(default_non_win=False))
        return {
            "running": False,
            "is_admin": adm,
            "mode": "etw" if adm else "basic",
            "etw_active": False,
            "total_count": len(rules),
            "enabled_count": sum(1 for r in rules if r.get("enabled")),
            "active_count": 0,
            "unread_count": 0,
            "rules": [
                dict(
                    r,
                    active=False,
                    error="",
                    session_net_bytes=0,
                    pending_net_bytes=0,
                    last_event=None,
                )
                for r in rules
            ],
        }

    def _act_dirwatch_status(self, _args: dict[str, Any]) -> dict[str, Any]:
        st = self._dirwatch_status_payload()
        return {"ok": True, **st}

    def _act_dirwatch_rules_list(self, _args: dict[str, Any]) -> dict[str, Any]:
        st = self._dirwatch_status_payload()
        return {"ok": True, **st}

    def _act_dirwatch_rules_add(self, args: dict[str, Any]) -> dict[str, Any]:
        try:
            rule = dir_watch_store.add_rule(args or {})
        except dir_watch_store.DirWatchError as exc:
            return {"error": exc.message, "code": exc.code}
        st = (
            self.dir_watch.reload_rules()
            if self.dir_watch is not None
            else self._dirwatch_status_payload()
        )
        return {"ok": True, "rule": rule, **st}

    def _act_dirwatch_rules_update(self, args: dict[str, Any]) -> dict[str, Any]:
        rid = str((args or {}).get("id") or "").strip()
        try:
            rule = dir_watch_store.update_rule(rid, args or {})
        except dir_watch_store.DirWatchError as exc:
            return {"error": exc.message, "code": exc.code}
        st = (
            self.dir_watch.reload_rules()
            if self.dir_watch is not None
            else self._dirwatch_status_payload()
        )
        return {"ok": True, "rule": rule, **st}

    def _act_dirwatch_rules_toggle(self, args: dict[str, Any]) -> dict[str, Any]:
        rid = str((args or {}).get("id") or "").strip()
        enabled = dir_watch_store._parse_bool((args or {}).get("enabled"), False)
        try:
            rule = dir_watch_store.toggle_rule(rid, enabled)
        except dir_watch_store.DirWatchError as exc:
            return {"error": exc.message, "code": exc.code}
        st = (
            self.dir_watch.reload_rules()
            if self.dir_watch is not None
            else self._dirwatch_status_payload()
        )
        return {"ok": True, "rule": rule, **st}

    def _act_dirwatch_rules_delete(self, args: dict[str, Any]) -> dict[str, Any]:
        rid = str((args or {}).get("id") or "").strip()
        try:
            removed = dir_watch_store.delete_rule(rid)
        except dir_watch_store.DirWatchError as exc:
            return {"error": exc.message, "code": exc.code}
        st = (
            self.dir_watch.reload_rules()
            if self.dir_watch is not None
            else self._dirwatch_status_payload()
        )
        return {"ok": True, "removed": removed, **st}

    def _act_dirwatch_events_list(self, args: dict[str, Any]) -> dict[str, Any]:
        payload = args if isinstance(args, dict) else {}
        rid = str(payload.get("rule_id") or "").strip() or None
        proc = str(payload.get("process") or "").strip() or None
        time_query = str(payload.get("time_query") or "").strip() or None
        since_ts = payload.get("since_ts")
        until_ts = payload.get("until_ts")
        raw_limit = payload.get("limit")
        limit = (
            dir_watch_store._safe_int(raw_limit, 0)
            if raw_limit not in (None, "")
            else None
        )
        if limit is not None and limit <= 0:
            limit = None
        res = dir_watch_store.query_events(
            rule_id=rid,
            process=proc,
            since_ts=since_ts,
            until_ts=until_ts,
            time_query=time_query,
            limit=limit,
        )
        return {"ok": True, **res}

    def _act_dirwatch_events_clear(self, args: dict[str, Any]) -> dict[str, Any]:
        payload = args if isinstance(args, dict) else {}
        rid = str(payload.get("rule_id") or "").strip() or None
        mode = str(payload.get("mode") or "all").strip().lower()
        dry_run = dir_watch_store._parse_bool(payload.get("dry_run"), False)
        try:
            pruned = dir_watch_store.prune_events_by_policy(
                rule_id=rid,
                mode=mode,
                days=payload.get("days"),
                since_ts=payload.get("since_ts"),
                until_ts=payload.get("until_ts"),
                keep_count=payload.get("keep_count"),
                dry_run=dry_run,
            )
        except dir_watch_store.DirWatchError as exc:
            return {"error": exc.message, "code": exc.code}

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "mode": pruned["mode"],
                "rule_id": pruned["rule_id"],
                "removed": pruned["removed"],
                "remaining": pruned["remaining"],
                "scope_total": pruned["scope_total"],
                "scope_remaining": pruned["scope_remaining"],
            }

        rem_events = pruned.get("remaining_events")
        if self.dir_watch is not None:
            self.dir_watch.clear_cached_events(
                rule_id=rid,
                remaining_events=rem_events if isinstance(rem_events, list) else None,
            )
        res = dir_watch_store.query_events(rule_id=rid, limit=None)
        return {
            "ok": True,
            "dry_run": False,
            "mode": pruned["mode"],
            "removed": pruned["removed"],
            "remaining": pruned["remaining"],
            **res,
        }

    def _act_dirwatch_mark_read(self, _args: dict[str, Any]) -> dict[str, Any]:
        if self.dir_watch is not None:
            self.dir_watch.mark_events_read()
        return {"ok": True, "unread_count": 0}

    def _act_dirwatch_consume_open_panel(self, _args: dict[str, Any]) -> dict[str, Any]:
        tab = ""
        if self._pending_open_dirwatch_tab and time.monotonic() < self._pending_open_dirwatch_until:
            tab = self._pending_open_dirwatch_tab
        self._pending_open_dirwatch_tab = ""
        self._pending_open_dirwatch_until = 0.0
        return {"ok": True, "tab": tab}

    def _act_uninstall_wipe(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.dir_watch is not None:
            try:
                self.dir_watch.stop()
            except Exception as exc:  # noqa: BLE001
                applog.warn(f"uninstall dir watch stop failed: {exc}")
        if self.trigger_engine is not None:
            try:
                self.trigger_engine.stop()
            except Exception as exc:  # noqa: BLE001
                applog.warn(f"uninstall trigger engine stop failed: {exc}")
        self._close_diff_locked()
        task_removed = False
        task_warning = ""
        try:
            st = win_task.query_task_status()
            if st.get("installed"):
                unreg = win_task.unregister_background_task()
                task_removed = bool(unreg.get("removed") or unreg.get("ok"))
                if not task_removed:
                    task_warning = i18n.t(
                        "未能移除开机自启计划任务（可能需要管理员权限），请手动以管理员身份移除。",
                        "Could not remove the startup scheduled task (administrator rights may be required).",
                    )
        except Exception as exc:  # noqa: BLE001
            applog.warn(f"uninstall scheduled task cleanup failed: {exc}")
        res = store.wipe_app_data(delete_data=bool(args.get("delete_data", True)))
        if not res.get("ok") and "unsafe_root" in (res.get("errors") or []):
            return {
                "error": i18n.t(
                    "数据目录指向磁盘根目录或网络共享的最外层目录，清理已取消。请重新选择数据文件夹后再试。",
                    "The data folder points at a drive root or the top level of a network share, so cleanup was cancelled. Choose the data folder again and retry.",
                ),
                **res,
            }
        try:
            install_path = self.server.install_file_actual or install_file_for_runtime(
                self.server.runtime_file_actual or self.server._runtime_file_requested
            )
            remove_install_state(install_path)
            self.server.install_file_actual = ""
        except Exception as exc:  # noqa: BLE001
            applog.warn(f"uninstall install state cleanup failed: {exc}")
        self._uninstalled = True
        out = {"ok": bool(res.get("ok")), "task_removed": task_removed, **res}
        if task_warning:
            out["task_warning"] = task_warning
        # CLI 直接卸载清空后若继续常驻（且 runtime.json 已被删），会变成无头孤儿锁死 exe；
        # 仅在有真实 HTTP 监听端口且来自 CLI 时，延迟 0.2s 等响应发回后再退出。
        if (
            out.get("ok")
            and str(args.get("_source") or "") == "cli"
            and self.server is not None
            and self.server.port > 0
            and callable(self.server._on_shutdown)
        ):
            def _delayed_stop() -> None:
                try:
                    self.stop()
                except Exception:  # noqa: BLE001
                    pass

            t = threading.Timer(0.2, _delayed_stop)
            t.daemon = True
            t.start()
        return out

    # ---- 长任务前置同步预检 ------------------------------------------------

    def _precheck_scan(self, args: dict[str, Any]) -> dict[str, Any] | None:
        root = str(args.get("root") or "").strip()
        source = str(args.get("_source") or "gui")
        # CLI 流式扫描允许在任务入口秒发 scan-error SSE 终态；GUI/定时任务同步拦截
        if source != "cli" and (not root or not os.path.isdir(root)):
            return {
                "error": i18n.t(f"目录不存在：{root}", f"Folder does not exist: {root}"),
                "code": ERR_INVALID_ARGS,
            }
        out_dir = str(args.get("out_dir") or "").strip()
        if not out_dir:
            status = store.storage_status()
            if status.get("snapshot_dir_unavailable"):
                return {
                    "error": winmsgs._snapshot_dir_error_message(str(status.get("reason") or "")),
                    "code": "snapshot_dir_unavailable",
                }
            if not status.get("ok"):
                return {
                    "error": winmsgs._data_dir_unavailable_message(
                        str(status.get("path") or ""), str(status.get("reason") or "")
                    ),
                    "code": "storage_unavailable",
                }
        if self._use_isolated_scan and packenv.is_frozen():
            ok_env, _detail = packenv.check_pack_env(retry=False)
            if not ok_env:
                return {
                    "error": i18n.t(
                        "程序的临时运行环境已被系统清理，请退出并重新打开软件后再扫描。",
                        "The app's temporary runtime files were cleaned up by the system. Please exit and reopen the app before scanning.",
                    ),
                    "code": "packenv_missing",
                }
        return None

    def _precheck_dir_migrate(self, args: dict[str, Any]) -> dict[str, Any] | None:
        source = str(args.get("source") or "")
        dest = str(args.get("dest") or "")
        pre = fs_migrate.validate_migrate(source, dest)
        if not pre.get("ok"):
            code = str(pre.get("code") or "invalid_source")
            return {"error": winmsgs._migrate_error_message(code), "code": code}
        src = str(pre["source"])
        dst = str(pre["dest"])
        try:
            space_ok = fs_migrate.free_space_ok(src, dst)
        except fs_migrate.MigrateError as exc:
            code = exc.message.split(":", 1)[0]
            return {"error": winmsgs._migrate_error_message(exc.message), "code": code}
        if not space_ok:
            return {"error": winmsgs._migrate_error_message("not_enough_space"), "code": "not_enough_space"}
        return {"_pre_src": src, "_pre_dst": dst}

    def _precheck_dir_remigrate(self, args: dict[str, Any]) -> dict[str, Any] | None:
        link = str(args.get("link") or "")
        dest = str(args.get("dest") or "")
        pre = fs_migrate.validate_remigrate(link, dest)
        if not pre.get("ok"):
            code = str(pre.get("code") or "unknown_link")
            return {"error": winmsgs._migrate_error_message(code), "code": code}
        old_target = str(pre["old_target"])
        src_link = str(pre["link"])
        dst = str(pre["dest"])
        try:
            space_ok = fs_migrate.free_space_ok(old_target, dst)
        except fs_migrate.MigrateError as exc:
            code = exc.message.split(":", 1)[0]
            return {"error": winmsgs._migrate_error_message(exc.message), "code": code}
        if not space_ok:
            return {"error": winmsgs._migrate_error_message("not_enough_space"), "code": "not_enough_space"}
        return {"_pre_link": src_link, "_pre_dst": dst, "_pre_target": old_target}

    def _precheck_dir_restore(self, args: dict[str, Any]) -> dict[str, Any] | None:
        link = str(args.get("link") or "")
        rec = fs_migrate.get_link_record(link)
        if not rec:
            return {"error": winmsgs._migrate_error_message("unknown_link"), "code": "unknown_link"}
        src_link = str(rec.get("link") or "")
        target = str(rec.get("target") or "")
        if not fs_migrate._is_reparse(src_link):
            return {"error": winmsgs._migrate_error_message("not_a_link"), "code": "not_a_link"}
        if not target or not os.path.isdir(target):
            return {"error": winmsgs._migrate_error_message("target_missing"), "code": "target_missing"}
        return {"_pre_target": target}

    def _precheck_link_find(self, args: dict[str, Any]) -> dict[str, Any] | None:
        raw_target = str(args.get("target") or "").strip().strip('"')
        mode = str(args.get("mode") or "scan").strip().lower()
        drives = [str(d) for d in (args.get("drives") or []) if d]
        snapshot = str(args.get("snapshot") or "").strip()

        if not raw_target:
            return {"error": i18n.t("请先填写要查的目录", "Enter a folder first"), "code": ERR_INVALID_ARGS}
        target = os.path.abspath(raw_target)
        if not os.path.isdir(target):
            return {
                "error": i18n.t(f"目录不存在：{target}", f"Folder does not exist: {target}"),
                "code": ERR_INVALID_ARGS,
            }
        if mode == "snapshot":
            if not snapshot:
                return {"error": i18n.t("请先选择快照", "Pick a snapshot first"), "code": ERR_INVALID_ARGS}
            if not os.path.isfile(snapshot):
                return {
                    "error": i18n.t(f"快照文件不存在：{snapshot}", f"Snapshot file does not exist: {snapshot}"),
                    "code": ERR_INVALID_ARGS,
                }
        else:
            mode = "scan"
            if not drives:
                return {"error": i18n.t("请至少勾选一个盘", "Select at least one drive"), "code": ERR_INVALID_ARGS}

        # 在主调线程返回 {"started": True} 之前同步启动 LinkFind 并挂载 _last_link_find，
        # 彻底消除前端首次轮询 link_find_status 读到 idle/旧实例导致立即停止轮询的竞态。
        done_evt = threading.Event()
        result_box: dict[str, Any] = {}

        def _done(res: dict[str, Any]) -> None:
            result_box.update(res or {})
            done_evt.set()

        task = LinkFind(target, mode, drives=drives, snapshot=snapshot, on_done=_done)
        self._last_link_find = task
        task.start()
        return {
            "_prepared_lf": {
                "task": task,
                "done_evt": done_evt,
                "result_box": result_box,
                "target": target,
                "mode": mode,
                "drives": list(drives),
                "snapshot": snapshot,
            }
        }

    def _precheck_delete_batch(self, args: dict[str, Any]) -> dict[str, Any] | None:
        root = str(args.get("root") or "").strip()
        source = str(args.get("_source") or "gui").strip().lower()
        if not root:
            return {"error": winmsgs._delete_error_message("invalid_root"), "code": "invalid_root"}
        rels = extract_delete_target_rels("delete.start_batch", args)
        if not rels:
            return {
                "error": i18n.t("请至少指定一个待删除路径", "Provide at least one target path to delete"),
                "code": ERR_INVALID_ARGS,
            }
        if source != "cli":
            with self._diff_lock:
                session_root = str(self._diff.new_meta.root or "") if self._diff is not None else ""
            if session_root and not _same_dir(root, session_root):
                return {"error": winmsgs._delete_error_message("root_mismatch"), "code": "root_mismatch"}
        else:
            with self._diff_lock:
                if self._diff is not None:
                    self._touch_diff_session_unlocked("cli")
        return None

    # ---- 长任务实现 -------------------------------------------------------

    def _task_scan(self, ctx: TaskContext, args: dict[str, Any]) -> dict[str, Any]:
        root = str(args.get("root") or "").strip()
        schedule_id = str(args.get("schedule_id") or "").strip()
        is_scheduled = ctx.source == "schedule" or bool(schedule_id)
        trigger_kind = str(args.get("trigger_kind") or "").strip()
        if not trigger_kind and is_scheduled:
            trigger_kind = "time"

        schedule_run_id: int | None = None
        trigger_type = ""
        trigger_detail = ""
        run_started_wall = time.time()
        run_t0_mono = time.perf_counter()
        final_run_status = "error"
        final_snapshot_path = ""
        final_run_error = ""

        if is_scheduled:
            rule_obj: dict[str, Any] | None = None
            if schedule_id:
                try:
                    for item in schedules.list_rules():
                        if str(item.get("id") or "") == schedule_id:
                            rule_obj = item
                            break
                except Exception:  # noqa: BLE001
                    rule_obj = None
            rule_mode = str(args.get("rule_mode") or (rule_obj or {}).get("mode") or "").strip()
            trigger_type = schedule_history.normalize_trigger_type(
                str(args.get("trigger_type") or ""),
                trigger_kind=trigger_kind,
                mode=rule_mode,
            )
            trigger_detail = str(args.get("trigger_detail") or "").strip()
            if not trigger_detail:
                raw_free = args.get("free_bytes")
                free_b = int(raw_free) if isinstance(raw_free, (int, float)) and raw_free >= 0 else None
                trigger_detail = schedule_history.format_trigger_detail(
                    rule_obj,
                    trigger_kind=trigger_kind,
                    free_bytes=free_b,
                    threshold_gb=args.get("threshold_gb"),
                )
            countdown_s_preview = int(args.get("countdown_s") or 0)
            will_countdown = bool(
                ctx.source == "schedule"
                and countdown_s_preview > 0
                and self.hub.gui_subscriber_count() > 0
            )
            with self._schedule_runs_lock:
                run_rec = schedule_history.start_run(
                    task_id=schedule_id,
                    path=root,
                    trigger_type=trigger_type,
                    trigger_kind=trigger_kind,
                    mode=rule_mode,
                    trigger_detail=trigger_detail,
                    started_at=run_started_wall,
                )
                schedule_run_id = int(run_rec["run_id"])
                self._running_schedule_runs[schedule_run_id] = {
                    "run_id": schedule_run_id,
                    "task_id": schedule_id,
                    "job_id": ctx.task_id,
                    "path": root,
                    "started_at": run_started_wall,
                    "trigger_type": trigger_type,
                    "trigger_kind": trigger_kind,
                    "trigger_detail": trigger_detail,
                    "phase": "countdown" if will_countdown else "scanning",
                    "countdown_deadline": (
                        time.monotonic() + countdown_s_preview if will_countdown else 0.0
                    ),
                    "cancel_event": ctx.cancel_event,
                }
            self.hub.emit(
                "schedule-run-updated",
                {
                    "action": "started",
                    "run_id": schedule_run_id,
                    "task_id": schedule_id,
                    "path": root,
                    "trigger_type": trigger_type,
                    "trigger_detail": trigger_detail,
                    "reason": trigger_detail,
                    "status": "running",
                    "snapshot_path": "",
                    "error": "",
                    "elapsed_s": 0.0,
                    "running_runs": self._get_running_schedule_runs(),
                },
            )

        def _sched_meta() -> dict[str, Any]:
            if schedule_run_id is None:
                return {}
            return {
                "schedule_run_id": schedule_run_id,
                "schedule_task_id": schedule_id,
            }

        try:
            if not root or not os.path.isdir(root):
                msg = i18n.t(f"目录不存在：{root}", f"Folder does not exist: {root}")
                final_run_status = "error"
                final_run_error = msg
                ctx.emit("scan-error", {"message": msg, **_sched_meta()})
                return {"ok": False, "error": msg}

            countdown_s = int(args.get("countdown_s") or 0)
            if ctx.source == "schedule" and countdown_s > 0 and self.hub.gui_subscriber_count() > 0:
                deadline = time.monotonic() + countdown_s
                if schedule_run_id is not None:
                    with self._schedule_runs_lock:
                        cur_entry = self._running_schedule_runs.get(schedule_run_id)
                        if cur_entry is not None:
                            cur_entry["phase"] = "countdown"
                            cur_entry["countdown_deadline"] = deadline
                ctx.emit(
                    "schedule-countdown",
                    {
                        "seconds": countdown_s,
                        "root": root,
                        "run_id": schedule_run_id,
                        "task_id": schedule_id,
                        "trigger_type": trigger_type,
                        "trigger_detail": trigger_detail,
                        "reason": trigger_detail,
                    },
                )
                while time.monotonic() < deadline:
                    if ctx.is_cancelled():
                        final_run_status = "cancelled"
                        ctx.emit("scan-cancelled", {**_sched_meta()})
                        return {"cancelled": True, **_sched_meta()}
                    time.sleep(0.1)

            if ctx.is_cancelled():
                final_run_status = "cancelled"
                ctx.emit("scan-cancelled", {**_sched_meta()})
                return {"cancelled": True, **_sched_meta()}

            if schedule_run_id is not None:
                with self._schedule_runs_lock:
                    cur_entry = self._running_schedule_runs.get(schedule_run_id)
                    if cur_entry is not None and cur_entry.get("phase") != "cancelling":
                        cur_entry["phase"] = "scanning"
                        cur_entry["countdown_deadline"] = 0.0
                self.hub.emit(
                    "schedule-run-updated",
                    {
                        "action": "scanning",
                        "run_id": schedule_run_id,
                        "task_id": schedule_id,
                        "path": root,
                        "trigger_type": trigger_type,
                        "trigger_detail": trigger_detail,
                        "reason": trigger_detail,
                        "status": "running",
                        "snapshot_path": "",
                        "error": "",
                        "elapsed_s": round(max(0.0, time.perf_counter() - run_t0_mono), 2),
                        "running_runs": self._get_running_schedule_runs(),
                    },
                )

            def _on_prog(info: dict[str, Any]) -> None:
                ctx.update_progress(info)
                ctx.emit("scan-progress", info)

            out_dir = str(args.get("out_dir") or "").strip()
            if not out_dir:
                try:
                    out_dir = store.get_snapshot_dir()
                except Exception:  # noqa: BLE001
                    out_dir = ""

            if args.get("compress") is None:
                try:
                    do_compress = bool(store.get_compress_snapshots())
                except Exception:  # noqa: BLE001
                    do_compress = False
            else:
                do_compress = bool(args.get("compress"))

            explicit_no_mft = bool(args.get("no_mft", False)) or bool(args.get("no_parallel", False))
            try:
                scan_params = store.resolve_scan_params(
                    root,
                    use_mft=False if explicit_no_mft else None,
                    workers=int(args.get("workers") or 0) or None,
                    mft_procs=int(args.get("mft_procs") or 0) or None,
                    mft_read=int(args.get("mft_read") or 0) or None,
                )
            except Exception:  # noqa: BLE001
                scan_params = {
                    "workers": int(args.get("workers") or 0),
                    "mft_procs": int(args.get("mft_procs") or 0),
                    "mft_read": int(args.get("mft_read") or 0),
                    "no_mft": explicit_no_mft,
                }
            no_mft = bool(scan_params.get("no_mft", explicit_no_mft))
            workers = int(scan_params.get("workers") or 0)
            mft_procs = int(scan_params.get("mft_procs") or 0)
            mft_read = int(scan_params.get("mft_read") or 0)

            ctx.update_progress(
                {
                    "root": root,
                    "files": 0,
                    "current": root,
                    "scan_mode": "walk" if no_mft else "",
                }
            )

            res = run_isolated_scan(
                root=root,
                out_dir=out_dir,
                follow_symlinks=bool(args.get("follow_symlinks", False)),
                no_mft=no_mft,
                compress=do_compress,
                workers=workers,
                mft_procs=mft_procs,
                mft_read=mft_read,
                lang=i18n.get_lang(),
                trigger_kind=trigger_kind,
                schedule_run_id=schedule_run_id,
                cancel_event=ctx.cancel_event,
                on_progress=_on_prog,
            )
            if res.get("cancelled") or ctx.is_cancelled():
                final_run_status = "cancelled"
                ctx.emit("scan-cancelled", {**_sched_meta()})
                return {**res, "cancelled": True, **_sched_meta()}
            if not res.get("ok"):
                err_msg = str(res.get("error") or "scan failed")
                final_run_status = "error"
                final_run_error = err_msg
                ctx.emit("scan-error", {"message": err_msg, **_sched_meta()})
                return {**res, **_sched_meta()}
            snap_obj = res.get("snapshot")
            if isinstance(snap_obj, dict):
                final_snapshot_path = str(snap_obj.get("path") or "")
            final_run_status = "ok"
            ctx.emit(
                "scan-done",
                {
                    "snapshot": snap_obj,
                    "elapsed_s": res.get("elapsed_s", 0.0),
                    "warning": res.get("warning", ""),
                    "timings": res.get("timings") or {},
                    **_sched_meta(),
                },
            )
            return {**res, **_sched_meta()}
        except Exception as exc:  # noqa: BLE001
            final_run_status = "cancelled" if ctx.is_cancelled() else "error"
            final_run_error = "" if final_run_status == "cancelled" else str(exc)
            raise
        finally:
            if schedule_run_id is not None:
                elapsed_final = round(max(0.0, time.perf_counter() - run_t0_mono), 2)
                schedule_history.finish_run(
                    schedule_run_id,
                    status=final_run_status,
                    finished_at=time.time(),
                    elapsed_s=elapsed_final,
                    snapshot_path=final_snapshot_path,
                    error=final_run_error,
                )
                with self._schedule_runs_lock:
                    self._running_schedule_runs.pop(schedule_run_id, None)
                self.hub.emit(
                    "schedule-run-updated",
                    {
                        "action": "finished",
                        "run_id": schedule_run_id,
                        "task_id": schedule_id,
                        "path": root,
                        "trigger_type": trigger_type,
                        "trigger_detail": trigger_detail,
                        "reason": trigger_detail,
                        "status": final_run_status,
                        "snapshot_path": final_snapshot_path,
                        "error": final_run_error,
                        "elapsed_s": elapsed_final,
                        "running_runs": self._get_running_schedule_runs(),
                    },
                )

    def _task_apply_settings_migrate(self, ctx: TaskContext, args: dict[str, Any]) -> dict[str, Any]:
        req_source = str(args.get("_source") or "gui").strip().lower()
        if "payload" in args and args.get("payload") is not None:
            raw_nested = args.get("payload")
            if not isinstance(raw_nested, dict):
                err_payload = {
                    "ok": False,
                    "code": ERR_INVALID_ARGS,
                    "error": i18n.t("设置参数格式无效。", "Invalid settings payload."),
                }
                ctx.emit("settings-applied", err_payload)
                return err_payload
            payload = {k: v for k, v in raw_nested.items() if not str(k).startswith("_")}
        else:
            payload = {k: v for k, v in args.items() if not str(k).startswith("_")}
        if req_source == "cli":
            violation = _cli_protected_setting_violation(payload)
            if violation is not None:
                _, msg_zh, msg_en = violation
                err_payload = {
                    "ok": False,
                    "code": ERR_FORBIDDEN,
                    "error": i18n.t(msg_zh, msg_en),
                }
                ctx.emit("settings-applied", err_payload)
                return err_payload
        self._close_diff_locked()
        before = store.settings_dict()

        def _on_prog(info: dict[str, Any]) -> None:
            ctx.update_progress(info)
            ctx.emit("migrate-progress", dict(info or {}))

        try:
            d = store.apply_settings(payload, progress=_on_prog)
        except store.SnapshotDirUnavailable as exc:
            err_payload = {"ok": False, "error": winmsgs._snapshot_dir_choice_error_message(exc.reason)}
            ctx.emit("settings-applied", err_payload)
            return err_payload
        except Exception as exc:  # noqa: BLE001
            ctx.emit("settings-applied", {"ok": False, "error": str(exc)})
            return {"ok": False, "error": str(exc)}
        if d.get("error"):
            err_payload = _settings_error_payload(d)
            ctx.emit("settings-applied", err_payload)
            return err_payload
        i18n.set_lang(store.get_lang())
        logsync.sync_log_sanitize_to_applog()
        logsync.sync_log_level_to_applog()
        applog.log_settings_changed("settings", logsync.diff_common_settings(before, d))
        mig = d.get("migrate") or {}
        if d.get("snapshot_dir_changed"):
            ctx.emit(
                "migrate-done",
                {
                    "moved": int(mig.get("moved") or 0),
                    "skipped": int(mig.get("skipped") or 0),
                    "failed": int(mig.get("failed") or 0),
                    "total": int(mig.get("total") or 0),
                    "errors": list(mig.get("errors") or []),
                    "snapshot_dir": d.get("snapshot_dir") or "",
                },
            )
        out = {
            "ok": True,
            **d,
            "version": APP_VERSION,
            "cpu_count": os.cpu_count() or 2,
            "is_admin": self.server.is_admin,
            "mft_platform_ok": os.name == "nt",
        }
        _with_settings_warnings(out)
        ctx.emit("settings-applied", out)
        return out

    def _task_delete_batch(self, ctx: TaskContext, args: dict[str, Any]) -> dict[str, Any]:
        root = str(args.get("root") or "").strip()
        rels = extract_delete_target_rels("delete.start_batch", args)
        permanent = bool(args.get("permanent", False))
        source = str(args.get("_source") or "gui")
        mode_str = "permanent" if permanent else "recycle"
        task_id = str(getattr(ctx, "task_id", "") or "")

        item_hints: dict[str, dict[str, Any]] = {}
        raw_items = args.get("items")
        if isinstance(raw_items, list):
            for entry in raw_items:
                if isinstance(entry, dict):
                    rk = str(entry.get("rel_path") or entry.get("rel") or "").strip()
                    if rk and rk not in item_hints:
                        item_hints[rk] = entry

        total = len(rels)
        deleted = 0
        failed = 0
        errors: list[dict[str, Any]] = []
        results: list[dict[str, Any]] = []
        deleted_rels: list[str] = []
        log_entries: list[dict[str, Any]] = []
        try:
            blacklist = store.get_delete_blacklist()
            for idx, rel in enumerate(rels, start=1):
                if ctx.is_cancelled():
                    break

                def _on_item_progress(info: dict[str, Any], _rel: str = rel, _idx: int = idx) -> None:
                    ctx.emit(
                        "delete-progress",
                        {
                            "task_id": task_id,
                            "root": root,
                            "rel": _rel,
                            "items": int((info or {}).get("items") or 0),
                            "done": _idx - 1,
                            "total": total,
                            "deleted": deleted,
                            "failed": failed,
                            "current": _rel,
                        },
                    )

                item_ok = False
                item_code = ""
                item_err = ""
                target = ""
                hint = item_hints.get(rel) or {}
                is_dir = False
                known_size = 0
                try:
                    target = fs_delete.resolve_compare_target(root, rel)
                    is_dir, known_size = self._probe_delete_target_meta(
                        target,
                        hint_size=hint.get("size"),
                        hint_is_dir=hint.get("is_dir"),
                    )
                    fs_delete.delete_guarded(
                        target,
                        permanent=permanent,
                        channel=fs_delete.CHANNEL_USER,
                        root=root,
                        blacklist=blacklist,
                        on_progress=_on_item_progress,
                    )
                    deleted += 1
                    item_ok = True
                    if rel:
                        deleted_rels.append(rel)
                    results.append(
                        {
                            "rel_path": rel,
                            "ok": True,
                            "path": target,
                            "permanent": permanent,
                            "recycled": not permanent,
                        }
                    )
                except fs_delete.DeleteError as exc:
                    failed += 1
                    item_code = str(exc.message or exc)
                    item_err = winmsgs._delete_error_message(item_code, root=root, rel_path=rel)
                    err_row = {"rel_path": rel, "code": item_code, "error": item_err}
                    errors.append(err_row)
                    results.append({"ok": False, **err_row})
                except OSError:
                    failed += 1
                    item_code = "os"
                    item_err = winmsgs._delete_error_message("os", root=root, rel_path=rel)
                    err_row = {"rel_path": rel, "code": item_code, "error": item_err}
                    errors.append(err_row)
                    results.append({"ok": False, **err_row})

                log_entries.append(
                    {
                        "ts": time.time(),
                        "source": source,
                        "op": "batch",
                        "mode": mode_str,
                        "status": "ok" if item_ok else "failed",
                        "path": target or (os.path.join(root, rel) if root and rel else (rel or root)),
                        "root": root,
                        "rel_path": rel,
                        "is_dir": is_dir,
                        "size": known_size,
                        "batch_id": task_id,
                        "code": item_code,
                        "error": item_err,
                    }
                )
                prog = {
                    "task_id": task_id,
                    "root": root,
                    "rel": rel,
                    "done": idx,
                    "total": total,
                    "deleted": deleted,
                    "failed": failed,
                    "current": rel,
                    "item_ok": item_ok,
                    "item_code": item_code,
                    "item_error": item_err,
                }
                ctx.update_progress(prog)
                ctx.emit("delete-progress", prog)

            if deleted_rels:
                self.hub.emit(
                    "paths-deleted",
                    {
                        "root": root,
                        "rel_paths": deleted_rels,
                        "permanent": permanent,
                    },
                )

            out = {
                "task_id": task_id,
                "ok": True,
                "root": root,
                "permanent": permanent,
                "total": total,
                "deleted": deleted,
                "failed": failed,
                "cancelled": ctx.is_cancelled(),
                "deleted_rels": deleted_rels,
                "results": results,
                "errors": errors,
            }
            ctx.emit("delete-done", out)
            return out
        except Exception as exc:  # noqa: BLE001
            applog.exception("_task_delete_batch failed unexpectedly", exc)
            if deleted_rels:
                try:
                    self.hub.emit(
                        "paths-deleted",
                        {
                            "root": root,
                            "rel_paths": deleted_rels,
                            "permanent": permanent,
                        },
                    )
                except Exception:  # noqa: BLE001
                    pass
            err_out = {
                "task_id": task_id,
                "ok": False,
                "aborted": True,
                "error": str(exc),
                "root": root,
                "permanent": permanent,
                "total": total,
                "deleted": deleted,
                "failed": failed,
                "cancelled": ctx.is_cancelled(),
                "deleted_rels": deleted_rels,
                "results": results,
                "errors": errors,
            }
            ctx.emit("delete-done", err_out)
            return err_out
        finally:
            if log_entries:
                delete_history.append_entries(log_entries)
                try:
                    self.hub.emit(
                        "delete-history-updated",
                        {"count": len(log_entries), "task_id": task_id},
                    )
                except Exception:  # noqa: BLE001
                    pass

    def _task_dir_migrate(self, ctx: TaskContext, args: dict[str, Any]) -> dict[str, Any]:
        source = str(args.get("source") or "")
        dest = str(args.get("dest") or "")
        backup_action = str(args.get("backup_action") or "keep").strip().lower()
        backup_action = {"trash": "recycle", "permanent": "purge"}.get(backup_action, backup_action)
        fs_migrate.set_backup_suffix(i18n.t("原目录备份", " original backup"))
        fs_migrate.set_old_target_suffix(i18n.t("旧迁移", " old migration"))
        verify_info: dict[str, Any] = {}

        def _fail_early(code: str, msg: str, *, src_val: str = "", dst_val: str = "") -> dict[str, Any]:
            s = src_val or source
            d = dst_val or dest
            out = {"ok": False, "source": s, "dest": d, "error": msg, "code": code}
            fs_migrate.record_history({
                "ts": time.time(), "verify": "", "op": "migrate",
                "source": s, "target": d, "backup": "", "files": 0, "bytes": 0,
                "status": "failed", "error": msg, "code": code, "backup_cleaned": False,
            })
            ctx.emit("migrate-dir-done", out)
            return out

        pre = fs_migrate.validate_migrate(source, dest)
        if not pre.get("ok"):
            code = str(pre.get("code") or "invalid_source")
            return _fail_early(code, winmsgs._migrate_error_message(code))
        src = str(pre["source"])
        dst = str(pre["dest"])
        try:
            space_ok = fs_migrate.free_space_ok(src, dst)
        except fs_migrate.MigrateError as exc:
            code = exc.message.split(":", 1)[0]
            return _fail_early(code, winmsgs._migrate_error_message(exc.message), src_val=src, dst_val=dst)
        if not space_ok:
            return _fail_early("not_enough_space", winmsgs._migrate_error_message("not_enough_space"), src_val=src, dst_val=dst)

        def _on_prog(info: dict[str, Any]) -> None:
            ctx.update_progress(info)
            ctx.emit("migrate-dir-progress", dict(info or {}))

        def _on_ask(kind: str, payload: dict[str, Any]) -> str:
            return ctx.ask_user(kind, payload)

        try:
            res = fs_migrate.migrate_directory(
                src,
                dst,
                backup_action=backup_action,
                progress=_on_prog,
                cancel=ctx.is_cancelled,
                ask=_on_ask,
                verify_out=verify_info,
            )
        except fs_migrate.MigrateError as exc:
            code = str(exc.message or "fail")
            msg = winmsgs._migrate_error_message(code)
            out = {"ok": False, "source": src, "dest": dst, "error": msg, "code": code}
            fs_migrate.record_history({
                "ts": time.time(), "verify": verify_info.get("mode") or "", "op": "migrate",
                "source": src, "target": dst, "backup": "", "files": 0, "bytes": 0,
                "status": "cancelled" if ctx.is_cancelled() or code in ("cancelled", "aborted") else "failed",
                "error": msg, "code": code, "backup_cleaned": False,
            })
            ctx.emit("migrate-dir-done", out)
            return out
        except Exception as exc:  # noqa: BLE001
            msg = i18n.t(f"目录迁移失败：{exc}", f"Directory migration failed: {exc}")
            out = {"ok": False, "source": src, "dest": dst, "error": msg, "code": "fail"}
            fs_migrate.record_history({
                "ts": time.time(), "verify": verify_info.get("mode") or "", "op": "migrate",
                "source": src, "target": dst, "backup": "", "files": 0, "bytes": 0,
                "status": "failed", "error": str(exc), "code": "fail", "backup_cleaned": False,
            })
            ctx.emit("migrate-dir-done", out)
            return out
        try:
            fs_migrate.register_link(
                str(res.get("source") or src),
                str(res.get("dest") or dst),
                str(res.get("aside") or ""),
                files=int(res.get("files") or 0),
                bytes_=int(res.get("bytes") or 0),
            )
            res["link_registered"] = True
        except OSError:
            res["link_registered"] = False
            res["link_error_code"] = "registry_write_failed"
            res["link_error"] = winmsgs._migrate_error_message("registry_write_failed")
        rec = fs_migrate.record_history({
            "ts": time.time(), "verify": verify_info.get("mode") or "", "op": "migrate",
            "source": str(res.get("source") or src), "target": str(res.get("dest") or dst),
            "backup": str(res.get("aside") or ""), "files": int(res.get("files") or 0),
            "bytes": int(res.get("bytes") or 0), "links": int(res.get("links") or 0),
            "skipped": int(res.get("skipped") or 0), "status": "success", "error": "", "code": "",
            "backup_cleaned": bool(res.get("backup_cleaned") or False),
            "backup_permanent": bool(res.get("backup_permanent") or False),
        })
        res["history_saved"] = rec is not None
        ctx.emit("migrate-dir-done", dict(res))
        return dict(res)

    def _task_dir_remigrate(self, ctx: TaskContext, args: dict[str, Any]) -> dict[str, Any]:
        link = str(args.get("link") or "")
        dest = str(args.get("dest") or "")
        old_target_action = str(args.get("old_target_action") or "keep").strip().lower()
        old_target_action = {"trash": "recycle", "permanent": "purge"}.get(
            old_target_action, old_target_action
        )
        fs_migrate.set_backup_suffix(i18n.t("原目录备份", " original backup"))
        fs_migrate.set_old_target_suffix(i18n.t("旧迁移", " old migration"))
        verify_info: dict[str, Any] = {}
        rec_snap = fs_migrate.get_link_record(link) or {}
        backup = str(rec_snap.get("backup") or "")

        def _fail_early(code: str, msg: str, *, src_val: str = "", dst_val: str = "") -> dict[str, Any]:
            s = src_val or link
            d = dst_val or dest
            out = {"ok": False, "source": s, "dest": d, "error": msg, "code": code}
            fs_migrate.record_history({
                "ts": time.time(), "verify": "", "op": "migrate",
                "source": s, "target": d, "backup": backup, "files": 0, "bytes": 0,
                "status": "failed", "error": msg, "code": code, "backup_cleaned": False,
            })
            ctx.emit("migrate-dir-done", out)
            return out

        pre = fs_migrate.validate_remigrate(link, dest)
        if not pre.get("ok"):
            code = str(pre.get("code") or "unknown_link")
            return _fail_early(code, winmsgs._migrate_error_message(code))
        old_target = str(pre["old_target"])
        src_link = str(pre["link"])
        dst = str(pre["dest"])
        try:
            space_ok = fs_migrate.free_space_ok(old_target, dst)
        except fs_migrate.MigrateError as exc:
            code = exc.message.split(":", 1)[0]
            return _fail_early(code, winmsgs._migrate_error_message(exc.message), src_val=src_link, dst_val=dst)
        if not space_ok:
            return _fail_early("not_enough_space", winmsgs._migrate_error_message("not_enough_space"), src_val=src_link, dst_val=dst)

        def _on_prog(info: dict[str, Any]) -> None:
            ctx.update_progress(info)
            ctx.emit("migrate-dir-progress", dict(info or {}))

        def _on_ask(kind: str, payload: dict[str, Any]) -> str:
            return ctx.ask_user(kind, payload)

        try:
            res = fs_migrate.remigrate_link(
                src_link,
                dst,
                old_target_action=old_target_action,
                progress=_on_prog,
                cancel=ctx.is_cancelled,
                ask=_on_ask,
                verify_out=verify_info,
            )
        except fs_migrate.MigrateError as exc:
            code = str(exc.message or "fail")
            msg = winmsgs._migrate_error_message(code)
            cancelled = ctx.is_cancelled() or code in ("cancelled", "aborted")
            out = {"ok": False, "source": src_link, "dest": dst, "error": msg, "code": code}
            fs_migrate.record_history({
                "ts": time.time(), "verify": verify_info.get("mode") or "", "op": "migrate",
                "source": src_link, "target": dst, "backup": backup, "files": 0, "bytes": 0,
                "status": "cancelled" if cancelled else "failed",
                "error": msg, "code": code, "backup_cleaned": False,
            })
            ctx.emit("migrate-dir-done", out)
            return out
        except Exception as exc:  # noqa: BLE001
            msg = i18n.t(f"迁移失败：{exc}", f"Migration failed: {exc}")
            out = {"ok": False, "source": src_link, "dest": dst, "error": msg, "code": "fail"}
            fs_migrate.record_history({
                "ts": time.time(), "verify": verify_info.get("mode") or "", "op": "migrate",
                "source": src_link, "target": dst, "backup": backup, "files": 0, "bytes": 0,
                "status": "failed", "error": str(exc), "code": "fail", "backup_cleaned": False,
            })
            ctx.emit("migrate-dir-done", out)
            return out
        payload = dict(res or {})
        payload["source"] = str(payload.get("link") or src_link)
        payload["dest"] = str(payload.get("target") or dst)
        if payload.get("link_registered") is False:
            code = str(payload.get("link_error_code") or "registry_write_failed")
            payload["link_error"] = winmsgs._migrate_error_message(code)
        rec = fs_migrate.record_history({
            "ts": time.time(), "verify": verify_info.get("mode") or "", "op": "migrate",
            "source": payload["source"], "target": payload["dest"],
            "backup": backup, "files": int(payload.get("files") or 0),
            "bytes": int(payload.get("bytes") or 0), "links": int(payload.get("links") or 0),
            "skipped": int(payload.get("skipped") or 0), "status": "success", "error": "", "code": "",
            "backup_cleaned": False,
        })
        payload["history_saved"] = rec is not None
        ctx.emit("migrate-dir-done", payload)
        return payload

    def _task_dir_restore(self, ctx: TaskContext, args: dict[str, Any]) -> dict[str, Any]:
        link = str(args.get("link") or "")
        permanent = bool(args.get("permanent", False))
        verify_info: dict[str, Any] = {}
        rec_snap = fs_migrate.get_link_record(link) or {}

        def _on_prog(info: dict[str, Any]) -> None:
            ctx.update_progress(info)
            ctx.emit("migrate-dir-restore-progress", dict(info or {}))

        def _on_ask(kind: str, payload: dict[str, Any]) -> str:
            return ctx.ask_user(kind, payload)

        try:
            res = fs_migrate.restore_link(
                link,
                permanent=permanent,
                progress=_on_prog,
                cancel=ctx.is_cancelled,
                ask=_on_ask,
                verify_out=verify_info,
            )
        except fs_migrate.MigrateError as exc:
            code = str(exc.message or "fail")
            msg = winmsgs._migrate_error_message(code)
            cancelled = ctx.is_cancelled() or code in ("cancelled", "aborted")
            out = {"ok": False, "link": link, "error": msg, "code": code}
            fs_migrate.record_history({
                "ts": time.time(), "verify": verify_info.get("mode") or "", "op": "restore",
                "source": str(rec_snap.get("link") or link),
                "target": str(rec_snap.get("target") or ""),
                "backup": str(rec_snap.get("backup") or ""), "files": 0, "bytes": 0,
                "status": "cancelled" if cancelled else "failed",
                "error": msg, "code": code, "backup_cleaned": False,
            })
            ctx.emit("migrate-dir-restore-done", out)
            return out
        except Exception as exc:  # noqa: BLE001
            msg = i18n.t(f"还原失败：{exc}", f"Restore failed: {exc}")
            out = {"ok": False, "link": link, "error": msg, "code": "fail"}
            fs_migrate.record_history({
                "ts": time.time(), "verify": verify_info.get("mode") or "", "op": "restore",
                "source": str(rec_snap.get("link") or link),
                "target": str(rec_snap.get("target") or ""),
                "backup": str(rec_snap.get("backup") or ""), "files": 0, "bytes": 0,
                "status": "failed", "error": str(exc), "code": "fail", "backup_cleaned": False,
            })
            ctx.emit("migrate-dir-restore-done", out)
            return out
        fs_migrate.record_history({
            "ts": time.time(), "verify": verify_info.get("mode") or "", "op": "restore",
            "source": str(res.get("link") or link),
            "target": str(res.get("target") or rec_snap.get("target") or ""),
            "backup": str(rec_snap.get("backup") or ""), "files": int(rec_snap.get("files") or 0),
            "bytes": int(rec_snap.get("bytes") or 0), "links": int(res.get("links") or 0),
            "skipped": int(res.get("skipped") or 0), "status": "success", "error": "", "code": "",
            "backup_cleaned": bool(res.get("recycled_backup") or False),
            "backup_permanent": bool(res.get("backup_permanent") or False),
        })
        ctx.emit("migrate-dir-restore-done", dict(res or {}))
        return dict(res or {})

    def _task_link_find(self, ctx: TaskContext, args: dict[str, Any]) -> dict[str, Any]:
        prepared = args.get("_prepared_lf")
        if isinstance(prepared, dict) and prepared.get("task") is not None:
            task = prepared["task"]
            done_evt = prepared["done_evt"]
            result_box = prepared["result_box"]
            target = str(prepared.get("target") or "")
            mode = str(prepared.get("mode") or "scan")
        else:
            raw_target = str(args.get("target") or "").strip().strip('"')
            mode = str(args.get("mode") or "scan").strip().lower()
            drives = [str(d) for d in (args.get("drives") or []) if d]
            snapshot = str(args.get("snapshot") or "").strip()
            target = os.path.abspath(raw_target) if raw_target else ""
            done_evt = threading.Event()
            result_box = {}

            def _done(res: dict[str, Any]) -> None:
                result_box.update(res or {})
                done_evt.set()

            task = LinkFind(target, mode, drives=drives, snapshot=snapshot, on_done=_done)
            self._last_link_find = task
            task.start()

        while not done_evt.wait(0.1):
            if ctx.is_cancelled():
                task.cancel()

        state = str(result_box.get("state") or "")
        status = {"done": "success", "failed": "failed", "cancelled": "cancelled"}.get(state, "failed")
        err_hist = str(result_box.get("error") or "")
        if not err_hist and result_box.get("errors"):
            err_hist = str(result_box["errors"][0].get("message") or "")
        try:
            fs_migrate.record_history({
                "op": "linkfind",
                "ts": float(result_box.get("started_at") or time.time()),
                "status": status,
                "source": str(result_box.get("target") or target),
                "mode": str(result_box.get("mode") or mode),
                "roots": list(result_box.get("roots") or []),
                "snapshot": str(result_box.get("snapshot") or ""),
                "hits": list(result_box.get("hits") or []),
                "hit_total": int(result_box.get("total") or 0),
                "unresolved": list(result_box.get("unresolved") or []),
                "unresolved_total": int(result_box.get("unresolved_total") or 0),
                "elapsed_s": float(result_box.get("elapsed_s") or 0.0),
                "error": err_hist,
            })
        except Exception as exc:  # noqa: BLE001
            applog.warn(f"link find history record failed: {exc}")
        ctx.emit("link-find-done", result_box)
        return result_box

    def _task_perf_probe(self, ctx: TaskContext, args: dict[str, Any]) -> dict[str, Any]:
        root = str(args.get("root") or "")
        mode = str(args.get("mode") or "all").strip().lower()
        if mode == "procs":
            mode = "mft"
        elif mode == "walk":
            mode = "threads"
        save = bool(args.get("save", True))
        t0 = time.perf_counter()
        max_pct = [0]

        def _map_pct(phase: str, done: float, total: int) -> int:
            raw = int(min(100, max(1, (float(done) / total) * 100))) if total else 5
            if mode == "all":
                if phase == "read":
                    lo, hi = 0, 12
                elif phase == "parse_read":
                    lo, hi = 12, 24
                elif phase == "parse":
                    lo, hi = 24, 55
                else:
                    lo, hi = 55, 99
                val = int(lo + (hi - lo) * max(0, min(100, raw)) / 100.0)
            elif mode == "mft":
                if phase == "read":
                    lo, hi = 0, 20
                elif phase == "parse_read":
                    lo, hi = 20, 40
                else:
                    lo, hi = 40, 99
                val = int(lo + (hi - lo) * max(0, min(100, raw)) / 100.0)
            else:
                val = min(99, raw)
            val = min(99, max(1, val))
            if val < max_pct[0]:
                return max_pct[0]
            max_pct[0] = val
            return val

        def _prog(phase: str, done: float, total: int) -> None:
            pct = _map_pct(phase, done, total)
            info: dict[str, Any] = {
                "phase": phase,
                "done": round(float(done), 2),
                "total": int(total),
                "pct": pct,
                "elapsed_s": round(time.perf_counter() - t0, 1),
            }
            try:
                info.update(memprobe.sample())
            except Exception:  # noqa: BLE001
                info["cpu_pct"] = 0.0
                info["mem_mb"] = 0.0
            ctx.update_progress(info)
            ctx.emit("mft-proc-test-progress", info)

        try:
            res = perf_probe.run_perf_probe(
                root,
                mode=mode,
                cancel=ctx.cancel_event,
                on_progress=_prog,
                save=save,
            )
        except Exception as exc:  # noqa: BLE001
            ctx.emit("mft-proc-test-error", {"message": str(exc)})
            return {"ok": False, "error": str(exc)}
        if ctx.is_cancelled() and not res.get("timed_out"):
            ctx.emit("mft-proc-test-cancelled", {})
            return {"cancelled": True}
        ctx.emit("mft-proc-test-done", res)
        return res

    # ---- AI 桌面界面协同双向桥接 ------------------------------------------

    def _ensure_gui_connected(self, *, open_gui: bool = True, timeout_s: float = 10.0) -> bool:
        """确保桌面窗口前端已连入实时事件通道；未打开且允许时自动唤起并等待就绪。"""
        if self.hub.gui_subscriber_count() > 0:
            return True
        if not open_gui or not callable(self._on_open_gui):
            return False
        self._gui_collab_opening_until = time.monotonic() + 20.0
        deadline = time.monotonic() + max(0.5, float(timeout_s))
        try:
            self._on_open_gui()
        except Exception as exc:  # noqa: BLE001
            applog.warn(f"open_gui failed while preparing GUI collab: {exc}")
            return False
        while time.monotonic() < deadline:
            if self.hub.gui_subscriber_count() > 0:
                rem = max(0.0, deadline - time.monotonic())
                if float(timeout_s) >= 1.0 and rem > 0.05:
                    time.sleep(min(0.15, rem))
                return True
            time.sleep(0.08)
        return self.hub.gui_subscriber_count() > 0

    def _request_gui_bridge(
        self,
        op: str,
        payload: dict[str, Any],
        *,
        open_gui: bool = True,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        """向桌面前端派发界面协同指令并阻塞等待单次回执（不占业务串行锁）。"""
        connect_budget = min(10.0, max(0.5, float(timeout_s)))
        if not self._ensure_gui_connected(open_gui=open_gui, timeout_s=connect_budget):
            return {
                "error": i18n.t(
                    "桌面主窗口未打开或连接超时，无法感知界面。",
                    "Desktop window is unavailable or timed out.",
                ),
                "code": ERR_GUI_UNAVAILABLE,
            }
        req_id = uuid.uuid4().hex[:12]
        ev = threading.Event()
        now0 = time.monotonic()
        base_timeout = max(0.2, float(timeout_s))
        entry: dict[str, Any] = {
            "event": ev,
            "result": None,
            "op": str(op),
            "timeout_s": base_timeout,
            "deadline": now0 + base_timeout,
            "max_deadline": now0 + max(base_timeout, 1800.0),
            "paused": False,
        }
        with self._gui_req_lock:
            self._pending_gui_requests[req_id] = entry
        disconnected = False
        disconnected_since: float | None = None
        disconnect_grace = min(1.0, max(0.3, float(timeout_s) * 0.4))
        try:
            self.hub.emit("gui-request", {"req_id": req_id, "op": str(op), **dict(payload or {})})
            while not ev.is_set():
                now = time.monotonic()
                if self.hub.gui_subscriber_count() <= 0:
                    if disconnected_since is None:
                        disconnected_since = now
                    elif now - disconnected_since >= disconnect_grace:
                        disconnected = True
                        break
                else:
                    disconnected_since = None
                with self._gui_req_lock:
                    cur_deadline = float(entry["deadline"])
                rem = cur_deadline - now
                if rem <= 0:
                    break
                ev.wait(min(0.15, rem))
        finally:
            with self._gui_req_lock:
                self._pending_gui_requests.pop(req_id, None)

        if not ev.is_set() or entry.get("result") is None:
            if disconnected:
                return {
                    "error": i18n.t(
                        "桌面主窗口已关闭或断开连接，界面协同请求已中止。",
                        "Desktop window disconnected; GUI collaboration request aborted.",
                    ),
                    "code": ERR_GUI_UNAVAILABLE,
                }
            return {
                "error": i18n.t(
                    "等待桌面界面响应超时。",
                    "Timed out waiting for desktop GUI response.",
                ),
                "code": ERR_GUI_UNAVAILABLE,
            }
        res = entry["result"]
        return dict(res) if isinstance(res, dict) else {"value": res}

    @staticmethod
    def _normalize_gui_steps(args: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
        raw_steps = args.get("steps")
        if raw_steps is None and args.get("action"):
            raw_steps = [args]
        if not isinstance(raw_steps, list) or not raw_steps:
            return [], i18n.t(
                "请提供至少一个有效的界面动作步骤。",
                "Provide at least one valid GUI action step.",
            )
        if len(raw_steps) > 20:
            return [], i18n.t(
                "单次最多执行 20 步界面动作，请拆分后调用。",
                "At most 20 GUI steps are allowed per call.",
            )
        valid_actions = {"point", "click", "right_click", "input", "scroll", "drag"}
        out: list[dict[str, Any]] = []
        for idx, raw in enumerate(raw_steps):
            if not isinstance(raw, dict):
                return [], i18n.t(
                    f"第 {idx + 1} 步动作参数格式无效。",
                    f"Invalid GUI step payload at index {idx}.",
                )
            act = str(raw.get("action") or "").strip().lower()
            if act in ("right-click", "contextmenu"):
                act = "right_click"
            if act not in valid_actions:
                return [], i18n.t(
                    f"第 {idx + 1} 步动作类型不支持：{act}（仅支持 point / click / right_click / input / scroll / drag）。",
                    f"Unsupported GUI action at index {idx}: {act} (expected point, click, right_click, input, scroll, or drag).",
                )
            step: dict[str, Any] = {"action": act}
            for key in ("ref", "path", "id", "selector", "label", "area", "to_ref", "to_id", "to_selector", "to_path"):
                val = raw.get(key)
                if val is not None and str(val).strip() != "":
                    step[key] = str(val).strip()
            if "to_folder" in raw and raw["to_folder"] is not None:
                step["to_folder"] = str(raw["to_folder"]).strip()
            raw_pos = raw.get("position")
            if raw_pos is not None:
                pos_norm = str(raw_pos).strip().lower()
                if pos_norm in ("before", "after", "inside"):
                    step["position"] = pos_norm
            if "text" in raw and raw["text"] is not None:
                step["text"] = str(raw["text"])
            elif "value" in raw and raw["value"] is not None:
                step["text"] = str(raw["value"])
            for key in ("danger", "enter", "select", "range", "add_pending"):
                if key in raw:
                    step[key] = bool(raw[key])
            if raw.get("wait_ms") is not None:
                try:
                    step["wait_ms"] = max(0, min(30000, int(raw["wait_ms"])))
                except (TypeError, ValueError):
                    pass
            if raw.get("delta_y") is not None:
                try:
                    step["delta_y"] = int(raw["delta_y"])
                except (TypeError, ValueError):
                    pass
            raw_dx = raw.get("dx") if raw.get("dx") is not None else raw.get("delta_x")
            if raw_dx is not None:
                try:
                    step["dx"] = max(-4000, min(4000, int(raw_dx)))
                except (TypeError, ValueError):
                    pass
            raw_dy = raw.get("dy") if raw.get("dy") is not None else (raw.get("delta_y") if act == "drag" else None)
            if raw_dy is not None:
                try:
                    step["dy"] = max(-4000, min(4000, int(raw_dy)))
                except (TypeError, ValueError):
                    pass
            out.append(step)
        return out, None

    def _act_gui_snapshot(self, args: dict[str, Any]) -> dict[str, Any]:
        open_gui = bool(args.get("open_gui", True))
        try:
            max_elements = max(10, min(300, int(args.get("max_elements") or 160)))
        except (TypeError, ValueError):
            max_elements = 160
        try:
            timeout_s = max(0.5, min(60.0, float(args.get("timeout_s") or 12.0)))
        except (TypeError, ValueError):
            timeout_s = 12.0
        return self._request_gui_bridge(
            "snapshot",
            {"max_elements": max_elements},
            open_gui=open_gui,
            timeout_s=timeout_s,
        )

    def _act_gui_act(self, args: dict[str, Any]) -> dict[str, Any]:
        steps, err_msg = self._normalize_gui_steps(args)
        if err_msg:
            return {"error": err_msg, "code": ERR_INVALID_ARGS}
        open_gui = bool(args.get("open_gui", True))
        return_snapshot = bool(args.get("return_snapshot", True))
        try:
            max_elements = max(10, min(300, int(args.get("max_elements") or 160)))
        except (TypeError, ValueError):
            max_elements = 160
        total_wait_s = sum(int(s.get("wait_ms") or 1200) for s in steps) / 1000.0
        adaptive_timeout_s = max(60.0, min(180.0, total_wait_s + len(steps) * 2.0 + 30.0))
        if args.get("timeout_s") is not None:
            try:
                timeout_s = max(0.5, min(180.0, float(args["timeout_s"])))
            except (TypeError, ValueError):
                timeout_s = adaptive_timeout_s
        else:
            timeout_s = adaptive_timeout_s
        if not self._gui_exec_lock.acquire(blocking=False):
            return {
                "error": i18n.t(
                    "当前桌面正在执行另一组 AI 界面动作队列，请等待完成或先调用 wsmc gui stop 中止。",
                    "Another AI GUI action queue is currently running; wait for it to finish or run wsmc gui stop.",
                ),
                "code": ERR_BUSY,
            }
        try:
            if self._gui_control_disconnected:
                elapsed = time.monotonic() - float(self._gui_disconnected_at or 0.0)
                if elapsed < self._gui_active_cooldown_s:
                    return {
                        "error": i18n.t(
                            "用户已在界面点击「停止操作」断开了 AI 控制，请立即停手等待用户新指示。",
                            "User clicked Stop to disconnect AI GUI control; stop and wait for new user instructions.",
                        ),
                        "code": ERR_GUI_DISCONNECTED,
                        "disconnected": True,
                    }
                confirm_res = self._request_gui_bridge(
                    "resume_confirm",
                    {},
                    open_gui=open_gui,
                    timeout_s=min(timeout_s, 20.0),
                )
                if confirm_res.get("allowed") is True:
                    self._gui_control_disconnected = False
                    self._gui_disconnected_at = 0.0
                    self._gui_active_cooldown_s = self._gui_disconnect_cooldown_s
                else:
                    self._gui_disconnected_at = time.monotonic()
                    self._gui_active_cooldown_s = self._gui_reject_cooldown_s
                    return {
                        "error": i18n.t(
                            "用户选择保持断开 AI 界面控制，当前操作已拒绝。",
                            "User chose to keep AI GUI control disconnected; action rejected.",
                        ),
                        "code": ERR_GUI_DISCONNECTED,
                        "disconnected": True,
                    }
            res = self._request_gui_bridge(
                "act",
                {
                    "steps": steps,
                    "return_snapshot": return_snapshot,
                    "max_elements": max_elements,
                    "timeout_ms": int(round(timeout_s * 1000)),
                },
                open_gui=open_gui,
                timeout_s=timeout_s,
            )
        finally:
            self._gui_exec_lock.release()
        if res.get("paused_by_user") is True:
            return {
                "error": i18n.t(
                    "用户正在桌面界面暂停细看当前演示，请暂停后续操作等待指示。",
                    "User paused playback to inspect the UI; pause further actions and wait for instructions.",
                ),
                "code": ERR_GUI_PAUSED,
                "paused_by_user": True,
                "total_steps": int(res.get("total_steps") or len(steps)),
                "completed_steps": int(res.get("completed_steps") or 0),
                "results": list(res.get("results") or []),
                "snapshot": res.get("snapshot"),
            }
        if res.get("interrupted") is True:
            return {
                "error": i18n.t(
                    "用户已接手或手动停止了当前界面操作，请立即停手等待新指示。",
                    "User interrupted the GUI action; stop and wait for further instructions.",
                ),
                "code": ERR_GUI_INTERRUPTED,
                "interrupted": True,
                "interrupted_by": str(res.get("interrupted_by") or "user"),
                "total_steps": int(res.get("total_steps") or len(steps)),
                "completed_steps": int(res.get("completed_steps") or 0),
                "results": list(res.get("results") or []),
                "snapshot": res.get("snapshot"),
            }
        if res.get("ok") is False and not res.get("error"):
            failed_msg = ""
            for item in list(res.get("results") or []):
                if isinstance(item, dict) and item.get("ok") is False and item.get("error"):
                    failed_msg = str(item.get("error"))
                    break
            res = dict(res)
            res["code"] = str(res.get("code") or ERR_GUI_STEP_FAILED)
            res["error"] = i18n.t(
                f"界面操作步骤执行失败：{failed_msg}" if failed_msg else "界面操作步骤执行失败。",
                f"GUI action step failed: {failed_msg}" if failed_msg else "GUI action step failed.",
            )
        elif res.get("ok") is False and not res.get("code"):
            res = dict(res)
            res["code"] = ERR_GUI_STEP_FAILED
        return res

    def _act_gui_done(self, args: dict[str, Any]) -> dict[str, Any]:
        summary = str((args or {}).get("summary") or "").strip()[:120]
        self.hub.emit("gui-done", {"summary": summary})
        return {"ok": True, "done": True, "summary": summary}

    def _act_gui_stop(self, args: dict[str, Any]) -> dict[str, Any]:
        reason = str((args or {}).get("reason") or "stop")
        self.hub.emit("gui-stop", {"reason": reason})
        with self._gui_req_lock:
            for entry in self._pending_gui_requests.values():
                if entry.get("op") in ("act", "resume_confirm") and not entry["event"].is_set():
                    entry["result"] = {
                        "interrupted": True,
                        "interrupted_by": "cli_stop",
                        "completed_steps": 0,
                        "results": [],
                    }
                    entry["event"].set()
        return {"ok": True, "stopped": True}

    def _act_gui_disconnect(self, _args: dict[str, Any]) -> dict[str, Any]:
        self._gui_control_disconnected = True
        self._gui_disconnected_at = time.monotonic()
        self._gui_active_cooldown_s = self._gui_disconnect_cooldown_s
        self.hub.emit("gui-stop", {"reason": "user_disconnect"})
        with self._gui_req_lock:
            for entry in self._pending_gui_requests.values():
                if entry.get("op") in ("act", "resume_confirm") and not entry["event"].is_set():
                    entry["result"] = {
                        "interrupted": True,
                        "interrupted_by": "user_disconnect",
                        "completed_steps": 0,
                        "results": [],
                    }
                    entry["event"].set()
        return {"ok": True, "disconnected": True}

    def _act_gui_resume(self, _args: dict[str, Any]) -> dict[str, Any]:
        self._gui_control_disconnected = False
        self._gui_disconnected_at = 0.0
        self._gui_active_cooldown_s = self._gui_disconnect_cooldown_s
        return {"ok": True, "disconnected": False}

    def _act_gui_reply(self, args: dict[str, Any]) -> dict[str, Any]:
        req_id = str((args or {}).get("req_id") or "").strip()
        if not req_id:
            return {"error": "Missing req_id", "code": ERR_INVALID_ARGS}
        if "result" in (args or {}):
            result_payload = args.get("result")
        else:
            result_payload = {k: v for k, v in (args or {}).items() if k != "req_id"}
        matched = False
        with self._gui_req_lock:
            entry = self._pending_gui_requests.get(req_id)
            if entry is not None:
                entry["result"] = result_payload
                entry["event"].set()
                matched = True
        return {"ok": True, "matched": matched}

    def _act_gui_keepalive(self, args: dict[str, Any]) -> dict[str, Any]:
        """前端在长步骤或悬停暂停期间续期等待窗口，避免后台提前超时掐断会话。"""
        req_id = str((args or {}).get("req_id") or "").strip()
        if not req_id:
            return {"error": "Missing req_id", "code": ERR_INVALID_ARGS}
        try:
            extend_s = float((args or {}).get("extend_s") or 60.0)
        except (TypeError, ValueError):
            extend_s = 60.0
        extend_s = max(5.0, min(300.0, extend_s))
        paused = bool((args or {}).get("paused", False))
        now = time.monotonic()
        matched = False
        remaining_s = 0.0
        with self._gui_req_lock:
            entry = self._pending_gui_requests.get(req_id)
            if entry is not None and not entry["event"].is_set():
                new_deadline = min(
                    float(entry.get("max_deadline") or (now + 1800.0)),
                    max(float(entry.get("deadline") or now), now + extend_s),
                )
                entry["deadline"] = new_deadline
                entry["paused"] = paused
                remaining_s = max(0.0, new_deadline - now)
                matched = True
        return {"ok": True, "matched": matched, "remaining_s": round(remaining_s, 2)}


def create_backend_service(**kwargs: Any) -> BackendService:
    """工厂方法：创建并装配好全部动作的唯一后端服务实例。"""
    return BackendService(**kwargs)
